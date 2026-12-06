import argparse
import csv
import json
import os
import re
import sys
import time

import generate_answers as ga
import label_support as ls

LLM_ROOT = "eval/llm"
MIN_QUOTE_CHARS = 20
RETRIES = 3
WAIT = 30

PROMPT = """You are checking whether a SOURCE TEXT supports a CLAIM.

Rules:
- Use ONLY the SOURCE TEXT. Ignore anything you know from elsewhere.
- The claim is "supported" only if the source text itself states it (the wording may differ). A related topic is NOT enough.
- Use "partial" if the source states only part of the claim.
- If the verdict is "supported" or "partial", copy ONE sentence or phrase from the source text that states it. Copy it exactly, character for character. Do not paraphrase.

Return ONLY valid JSON in exactly this shape:
{{"verdict": "supported", "quote": "exact text copied from the source text, or empty", "reason": "one short sentence"}}
where verdict is one of "supported", "partial", "unsupported".

CLAIM: {claim}

SOURCE TEXT:
{source}
"""


# ---------------------------------------------------------------- pure helpers
def norm(s):
    """Quote match ke liye: chhota akshar, curly quotes/dashes seedhe, whitespace ek."""
    s = (s or "").lower()
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'),
                 ("\u2010", "-"), ("\u2011", "-"), ("\u2013", "-"), ("\u2014", "-"), ("\u00a0", " ")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def quote_in_source(quote, source):
    q = norm(quote).strip(" .\"'")
    return len(q) >= MIN_QUOTE_CHARS and q in norm(source)


def decide(parsed, source):
    """Judge ke JSON se final verdict. Return (verdict, quote_valid)."""
    v = str((parsed or {}).get("verdict", "")).strip().lower()
    if v not in ("supported", "partial", "unsupported"):
        return "unparsed", False
    if v == "unsupported":
        return "unsupported", False
    ok = quote_in_source((parsed or {}).get("quote", ""), source)
    return (v if ok else "quote_invalid"), ok


def human_to_verdict(label):
    return {"y": "supported", "p": "partial", "n": "unsupported"}.get(label)


# ---------------------------------------------------------------- calling the judge
def judge_item(provider, item, sleep_fn=time.sleep, log=print):
    """Return (record, stop_reason). stop_reason None ho to record valid hai."""
    prompt = PROMPT.format(claim=item["proposition"], source=item["chunk_text"])
    res = None
    for attempt in range(RETRIES + 1):
        try:
            res = provider.generate(prompt)
            break
        except Exception as ex:     # noqa: BLE001
            if ga.is_quota_error(ex) and not ga.is_daily_limit(ex) and attempt < RETRIES:
                log(f"  per-minute limit. {WAIT} sec ruk ke dobara ({attempt + 1}/{RETRIES}) ...")
                sleep_fn(WAIT)
                continue
            return None, (("limit (429): " if ga.is_quota_error(ex) else "error: ") + f"{type(ex).__name__}: {str(ex)[:150]}")
    parsed, err = ga.parse_json(res["text"])
    verdict, quote_ok = decide(parsed, item["chunk_text"])
    rec = {"key": item["key"], "id": item["id"], "ref": item["ref"], "verdict": verdict, "quote_valid": quote_ok,
           "quote": (parsed or {}).get("quote", ""), "reason": (parsed or {}).get("reason", ""),
           "raw_verdict": (parsed or {}).get("verdict"), "parse_error": err, "nli_prob": item.get("nli_prob"),
           "tokens": res["tokens"].get("total_token_count"), "finish_reason": res.get("finish_reason")}
    return rec, None


def load_jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()] if os.path.exists(path) else []


def run(items, provider, out_path, max_calls, sleep, sleep_fn=time.sleep, log=print):
    done = {r["key"] for r in load_jsonl(out_path)}
    todo = [it for it in items if it["key"] not in done]
    log(f"Citations: {len(items)} | judge ho chuke: {len(done)} | baaki: {len(todo)}")
    calls, stopped = 0, None
    for it in todo:
        if calls >= max_calls:
            stopped = f"--max-calls {max_calls} poora ho gaya"
            break
        rec, stop = judge_item(provider, it, sleep_fn, log)
        if stop:
            stopped = stop
            break
        calls += 1
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log(f"{it['id']:<4} {it['ref']:<4} {rec['verdict']}" + ("  (quote nahi mila)" if rec["verdict"] == "quote_invalid" else ""))
        sleep_fn(sleep)
    return {"calls": calls, "stopped": stopped}


# ---------------------------------------------------------------- report
def agreement(judged, human):
    """judged: judge ke records. human: haath ke labels. Return dict."""
    h = {r["key"]: human_to_verdict(r["label"]) for r in human if human_to_verdict(r.get("label"))}
    pairs = [(h[j["key"]], j["verdict"]) for j in judged if j["key"] in h]
    n = len(pairs)
    table = {}
    for hv, jv in pairs:
        table.setdefault(hv, {}).setdefault(jv, 0)
        table[hv][jv] += 1
    # binary: supported (strict) vs not
    tp = sum(1 for hv, jv in pairs if hv == "supported" and jv == "supported")
    fn = sum(1 for hv, jv in pairs if hv == "supported" and jv != "supported")
    fp = sum(1 for hv, jv in pairs if hv != "supported" and jv == "supported")
    tn = sum(1 for hv, jv in pairs if hv != "supported" and jv != "supported")
    return {"n": n, "table": table, "tp": tp, "fn": fn, "fp": fp, "tn": tn,
            "agree": (tp + tn) / n if n else None,
            "recall_on_human_supported": tp / (tp + fn) if tp + fn else None}


def print_report(judged, human, population_probs=None):
    from collections import Counter
    c = Counter(j["verdict"] for j in judged)
    print(f"\nJudge ne {len(judged)} citations dekhe:")
    for v, n in sorted(c.items(), key=lambda kv: -kv[1]):
        print(f"  {v:<15}{n:>5}  ({100 * n / max(len(judged), 1):.1f}%)")
    print(f"  => 'supported' (quote ke saath verified): {100 * c['supported'] / max(len(judged), 1):.1f}%   "
          f"| supported ya partial: {100 * (c['supported'] + c['partial']) / max(len(judged), 1):.1f}%")
    a = agreement(judged, human)
    if not a["n"]:
        print("\nInsaani labels se koi milan nahi mila (label_support.py se labels chahiye).")
        return a
    print(f"\n--- Insaani labels se milan ({a['n']} citations jo dono ne dekhe) ---")
    print("Insaan (rows) bana Judge (columns):")
    cols = ["supported", "partial", "unsupported", "quote_invalid", "unparsed"]
    print(f"{'':<14}" + "".join(f"{x[:11]:>13}" for x in cols))
    for hv in ("supported", "partial", "unsupported"):
        row = a["table"].get(hv, {})
        print(f"{hv:<14}" + "".join(f"{row.get(x, 0):>13}" for x in cols))
    print(f"\nInsaan ne jinhe 'supported' kaha, unme se judge ne 'supported' kaha: {a['tp']} / {a['tp'] + a['fn']}"
          + (f"  ({100 * a['recall_on_human_supported']:.0f}%)" if a["recall_on_human_supported"] is not None else ""))
    print(f"Insaan ne jinhe 'supported' NAHI kaha, unme se judge ne 'supported' kaha (galat sahmati): {a['fp']} / {a['fp'] + a['tn']}")
    print(f"Milan (supported vs baaki): {100 * a['agree']:.0f}%")
    print("NOTE: insaani labels me kharab citations bahut kam hain, isliye 'galat sahmati' wala hissa kamzor naapa gaya hai.")
    return a


def write_csv(path, judged, items_by_key):
    cols = ["id", "ref", "verdict", "quote_valid", "nli_prob", "claim", "quote", "reason"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for j in judged:
            w.writerow({"id": j["id"], "ref": j["ref"], "verdict": j["verdict"], "quote_valid": j["quote_valid"],
                        "nli_prob": j.get("nli_prob"), "claim": items_by_key.get(j["key"], {}).get("proposition", ""),
                        "quote": j["quote"], "reason": j["reason"]})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="eval/llm ke andar ka folder (jawab likhne wale model ka)")
    ap.add_argument("--model", required=True, help="judge ka Groq model, jaise openai/gpt-oss-120b")
    ap.add_argument("--max-calls", type=int, default=10)
    ap.add_argument("--sleep", type=float, default=8.0)
    ap.add_argument("--labels", default=ls.LABELS)
    ap.add_argument("--chunks", default=ls.CHUNKS)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()

    dir_ = os.path.join(LLM_ROOT, args.label)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", args.model)
    out_path = os.path.join(dir_, f"judge_{safe}.jsonl")
    items = ls.load_items(dir_, args.chunks)
    by_key = {it["key"]: it for it in items}

    if args.report:
        judged = load_jsonl(out_path)
        if not judged:
            sys.exit(f"{out_path} nahi mila ya khali hai. Pehle judge chalao.")
        print_report(judged, ls.load_labels(args.labels))
        write_csv(os.path.join(dir_, f"judge_{safe}.csv"), judged, by_key)
        print(f"\nSaved: {dir_}\\judge_{safe}.csv")
        return

    key = ga.load_key(ga.KEY_NAMES["groq"])
    if not key:
        sys.exit("GROQ_API_KEY nahi mili (environment ya .env).")
    provider = ga.GroqProvider(args.model, key)
    stats = run(items, provider, out_path, args.max_calls, args.sleep)
    print(f"\nCalls: {stats['calls']}")
    if stats["stopped"]:
        print("Ruka kyunki:", stats["stopped"])
    print("Jab sab ho jaye:  python src/judge_support.py --label ... --model ... --report")


if __name__ == "__main__":
    main()