"""
verify_citations.py

Kaam: LLM ke jawabon ke citations ko check karna (bina kisi LLM call ke, sab local).

RAG jawab ka har citation  [S#] + proposition:
    invalid_source   : wo S# prompt me tha hi nahi
    supported        : cited chunk (premise) proposition ko entail karta hai (NLI probability >= threshold)
    unsupported      : chunk me wo baat nahi (NLI probability < threshold)

Norag jawab ka har citation  case_name + year + citation + proposition:
    in_corpus_supported   : case humare corpus me naam+saal se mila, aur uske text me proposition ka samarthan mila
    in_corpus_unsupported : case mila, par proposition ka samarthan nahi
    corroborated_only     : naam se nahi mila, par uska SCC citation humare judgments ke text me kisi jagah likha hai
    not_found             : na naam se mila, na citation corpus me

"Not found" ka matlab "fake" NAHI hai: humara corpus sirf SC ke civil cases 2015 se 2026 hai. Isliye metric ka naam
"verified rate" hai, aur jo verify nahi hua use "unverified" kehte hain, "fake" nahi.

NLI (entailment) model pehli baar ~700 MB download karta hai. Pehle --no-nli se dekh sakte ho (sirf structure check).
Threshold abhi CALIBRATED NAHI hai (default 0.5); isko haath se label kiye hue citations pe parakhna agla step hai.

Chalao (project ke root folder se, .venv ke Python se):
    .venv\\Scripts\\python.exe src/verify_citations.py --label groq_openai_gpt-oss-20b --no-nli
    .venv\\Scripts\\python.exe src/verify_citations.py --label groq_openai_gpt-oss-20b
"""
import argparse
import csv
import datetime
import glob
import json
import os
import re
from collections import Counter, defaultdict

LLM_ROOT = "eval/llm"
CHUNKS = "data/processed/chunks.jsonl"
DEFAULT_NLI = "cross-encoder/nli-deberta-v3-base"
VERIFIED = {"supported", "in_corpus_supported"}

NAME_STOP = {
    "the", "of", "and", "ors", "anr", "others", "another", "state", "union", "india", "ltd", "pvt", "limited", "dead",
    "lrs", "lr", "through", "by", "smt", "shri", "sri", "mr", "mrs", "dr", "versus", "vs", "co", "company", "corporation",
    "govt", "government", "etc", "since", "deceased", "his", "her", "rep", "for", "in", "re", "appellant", "respondent",
}
SCC_A = re.compile(r"\((\d{4})\)\s*(\d{1,3})\s*(?:SCC|S\.C\.C\.)\s*(\d{1,4})", re.I)       # (1997) 3 SCC 1
SCC_B = re.compile(r"(\d{4})\s*\(\s*(\d{1,3})\s*\)\s*(?:SCC|S\.C\.C\.)\s*(\d{1,4})", re.I)  # 1997 (3) SCC 1
SCC_C = re.compile(r"(?<![\d(])(\d{1,3})\s*(?:SCC|S\.C\.C\.)\s*(\d{1,4})", re.I)             # 3 SCC 1 (saal alag se)


# ---------------------------------------------------------------- name and citation helpers
def name_tokens(name):
    t = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    return {w for w in t.split() if len(w) >= 3 and w not in NAME_STOP and not w.isdigit()}


def parse_year(y):
    m = re.search(r"(1[89]\d\d|20\d\d)", str(y or ""))
    return int(m.group(1)) if m else None


def parse_scc(citation, year=None):
    """Citation string se 'saal|volume|page' key. SCC format hi samajhta hai (humare corpus me SCR hai, par judgments SCC cite karte hain)."""
    c = str(citation or "")
    m = SCC_A.search(c)
    if m:
        return f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
    m = SCC_B.search(c)
    if m:
        return f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
    m = SCC_C.search(c)
    y = parse_year(year)
    if m and y:
        return f"{y}|{m.group(1)}|{m.group(2)}"
    return None


def split_labels(answer):
    """Jawab ke text me jo [S1] ya [S1, S3] jaise labels hain."""
    found = []
    for grp in re.findall(r"\[([^\]]*)\]", answer or ""):
        found += re.findall(r"\bS\d+\b", grp.upper())
    return found


# ---------------------------------------------------------------- corpus
class Corpus:
    def __init__(self):
        self.cases = {}                 # file -> {title, case_id, citation, year, tokens, chunk_ids}
        self.chunk_text = {}            # chunk_id -> text
        self.scc = defaultdict(list)    # 'saal|vol|page' -> [snippet] (corpus ke text me jahan ye citation likha hai)

    @classmethod
    def from_chunks(cls, path=CHUNKS):
        c = cls()
        for line in open(path, encoding="utf-8"):
            r = json.loads(line)
            f = r["file"]
            case = c.cases.setdefault(f, {"title": r.get("title") or "", "case_id": r.get("case_id") or "",
                                          "citation": r.get("citation") or "", "year": parse_year(r.get("year")),
                                          "tokens": name_tokens(r.get("title")), "chunk_ids": []})
            case["chunk_ids"].append(r["chunk_id"])
            c.chunk_text[r["chunk_id"]] = r["text"]
            for rx in (SCC_A, SCC_B):
                for m in rx.finditer(r["text"]):
                    key = f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
                    if len(c.scc[key]) < 4:
                        s = max(0, m.start() - 150)      # case ka naam aam taur par citation se pehle likha hota hai
                        c.scc[key].append(re.sub(r"\s+", " ", r["text"][s:m.end() + 20]))
        return c

    def match_case(self, name, year=None):
        """Case ka naam (aur saal) se corpus ka case dhoondo. Return (file, score) ya None."""
        a = name_tokens(name)
        if not a:
            return None                 # sirf initials ya khali naam: match nahi ho sakta
        y = parse_year(year)
        best = None
        for f, case in self.cases.items():
            b = case["tokens"]
            if not b:
                continue
            if y and case["year"] and abs(case["year"] - y) > 1:
                continue
            inter = len(a & b)
            if inter < min(2, len(a), len(b)):
                continue
            jac = inter / len(a | b)
            if jac >= 0.6 and (best is None or jac > best[1]):
                best = (f, jac)
        return best

    def best_chunks(self, file, proposition, k=3):
        """Us case ke wo k chunks jo proposition ke shabdon se sabse zyada milte hain."""
        want = {w for w in re.findall(r"[a-z0-9]+", (proposition or "").lower()) if len(w) >= 4}
        scored = []
        for cid in self.cases[file]["chunk_ids"]:
            text = self.chunk_text[cid]
            have = set(re.findall(r"[a-z0-9]+", text.lower()))
            scored.append((len(want & have), cid))
        scored.sort(reverse=True)
        return [self.chunk_text[cid] for _, cid in scored[:k]]


# ---------------------------------------------------------------- NLI (entailment) scorer
class NLIScorer:
    def __init__(self, model_name=DEFAULT_NLI, batch_size=8):
        from sentence_transformers import CrossEncoder
        self.batch_size = batch_size
        self.ce = CrossEncoder(model_name, max_length=512, device="cpu")
        cfg = getattr(self.ce, "config", None) or getattr(getattr(self.ce, "model", None), "config", None)
        id2label = (getattr(cfg, "id2label", None) or {}) if cfg is not None else {}
        self.ent = next((int(k) for k, v in id2label.items() if str(v).lower().startswith("entail")), 1)

    def entail(self, pairs):
        """pairs: [(premise, hypothesis)]. Return: har pair ke liye entailment ki probability."""
        import numpy as np
        if not pairs:
            return []
        arr = np.asarray(self.ce.predict(pairs, batch_size=self.batch_size, show_progress_bar=False), dtype=float)
        if arr.ndim != 2 or arr.shape[1] < 2:
            raise ValueError("Ye model NLI jaisa nahi lag raha (3 labels wala output chahiye).")
        if (arr < 0).any() or not np.allclose(arr.sum(axis=1), 1.0, atol=1e-3):    # raw logits hain to softmax
            e = np.exp(arr - arr.max(axis=1, keepdims=True))
            arr = e / e.sum(axis=1, keepdims=True)
        return arr[:, self.ent].tolist()


# ---------------------------------------------------------------- verification
def _base(rec, cond, ref, proposition):
    return {"id": rec["id"], "condition": cond, "type": rec.get("type"), "ref": ref, "proposition": proposition,
            "title": "", "year": None, "citation": "", "nli_prob": None, "premises": [], "status": None, "note": ""}


def collect_rag(rec, corpus):
    out = []
    labels = {s["label"].upper(): s for s in (rec.get("sources") or [])}
    for c in (rec.get("parsed") or {}).get("citations") or []:
        if not isinstance(c, dict):
            continue
        label = str(c.get("source", "")).strip().upper()
        r = _base(rec, "rag", label, str(c.get("proposition", "")).strip())
        src = labels.get(label)
        if not src:
            r["status"] = "invalid_source"
        else:
            r.update(title=src.get("title", ""), year=src.get("year"), citation=src.get("citation", ""))
            text = corpus.chunk_text.get(src.get("chunk_id"))
            if text:
                r["premises"], r["status"] = [text], "needs_nli"
            else:
                r["status"] = "no_text"
        out.append(r)
    return out


def collect_norag(rec, corpus):
    out = []
    for c in (rec.get("parsed") or {}).get("citations") or []:
        if not isinstance(c, dict):
            continue
        name, year, cit = c.get("case_name"), parse_year(c.get("year")), str(c.get("citation") or "")
        r = _base(rec, "norag", str(name or ""), str(c.get("proposition", "")).strip())
        r.update(year=year, citation=cit)
        m = corpus.match_case(name, year)
        if m:
            f, score = m
            r["title"], r["note"] = corpus.cases[f]["title"], f"naam match {score:.2f}"
            r["premises"] = corpus.best_chunks(f, r["proposition"])
            r["status"] = "needs_nli" if r["premises"] else "no_text"
        else:
            key, toks, hit = parse_scc(cit, year), name_tokens(name), None
            if key and toks:                 # naam aur citation DONO saath me corpus ke text me hone chahiye
                for snippet in corpus.scc.get(key, []):
                    if len(toks & name_tokens(snippet)) >= min(2, len(toks)):
                        hit = snippet
                        break
            if hit:
                r["status"], r["note"] = "corroborated_only", "naam+citation corpus ke text me saath mile: " + hit[:140]
            else:
                r["status"] = "not_found"
        out.append(r)
    return out


def score_nli(results, scorer):
    pairs, owner = [], []
    for i, r in enumerate(results):
        if r["status"] == "needs_nli":
            for p in r["premises"]:
                pairs.append((p, r["proposition"]))
                owner.append(i)
    best = {}
    for i, prob in zip(owner, scorer.entail(pairs)):
        best[i] = max(best.get(i, 0.0), prob)
    for i, v in best.items():
        results[i]["nli_prob"] = round(v, 4)


def finalize(results, threshold, nli_used):
    for r in results:
        if r["status"] == "needs_nli":
            rag = r["condition"] == "rag"
            if not nli_used:
                r["status"] = "valid_source_unchecked" if rag else "in_corpus_unchecked"
            else:
                ok = (r["nli_prob"] or 0.0) >= threshold
                r["status"] = ("supported" if ok else "unsupported") if rag else ("in_corpus_supported" if ok else "in_corpus_unsupported")
        r.pop("premises", None)         # judgment ka text kisi report me nahi jaata
    return results


def summarize(results):
    out = {}
    for cond in ("rag", "norag"):
        rs = [r for r in results if r["condition"] == cond]
        counts = Counter(r["status"] for r in rs)
        checked = not any(s.endswith("unchecked") for s in counts)
        out[cond] = {"citations": len(rs), "counts": dict(counts),
                     "verified_rate": (sum(counts[s] for s in VERIFIED) / len(rs)) if rs and checked else None}
    return out


# ---------------------------------------------------------------- reading and reporting
def read_records(dir_, cond):
    return [json.load(open(p, encoding="utf-8")) for p in sorted(glob.glob(os.path.join(dir_, cond, "Q*.json")))]


def answer_stats(records):
    return {"answers": len(records),
            "parse_errors": sum(1 for r in records if r.get("parse_error")),
            "insufficient": sum(1 for r in records if (r.get("parsed") or {}).get("insufficient") is True),
            "no_citations": sum(1 for r in records if r.get("parsed") and not (r["parsed"].get("citations") or [])),
            "truncated": sum(1 for r in records if r.get("finish_reason") not in (None, "stop"))}


def bad_answer_labels(records):
    """RAG jawab ke text me aise [S#] labels jo prompt ke sources me the hi nahi."""
    bad = 0
    for r in records:
        have = {s["label"].upper() for s in (r.get("sources") or [])}
        bad += sum(1 for lab in split_labels((r.get("parsed") or {}).get("answer", "")) if lab not in have)
    return bad


def write_reports(dir_, results, summary, meta):
    with open(os.path.join(dir_, "verification.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": summary, "results": results}, f, ensure_ascii=False, indent=2)
    cols = ["id", "condition", "type", "status", "nli_prob", "ref", "title", "year", "citation", "proposition", "note"]
    with open(os.path.join(dir_, "verification.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="eval/llm ke andar ka folder, jaise groq_openai_gpt-oss-20b")
    ap.add_argument("--chunks", default=CHUNKS)
    ap.add_argument("--no-nli", action="store_true", help="NLI model ke bina sirf structure check")
    ap.add_argument("--nli-model", default=DEFAULT_NLI)
    ap.add_argument("--threshold", type=float, default=0.5)
    args = ap.parse_args()

    dir_ = os.path.join(LLM_ROOT, args.label)
    if not os.path.isdir(dir_):
        raise SystemExit(f"{dir_} nahi mila. Pehle generate_answers.py chalao.")

    print("Corpus load ho raha hai (chunks.jsonl) ...")
    corpus = Corpus.from_chunks(args.chunks)
    print(f"  {len(corpus.cases)} cases, {len(corpus.chunk_text)} chunks, {len(corpus.scc)} alag SCC citations text me mile")

    rag_recs, norag_recs = read_records(dir_, "rag"), read_records(dir_, "norag")
    results = []
    for rec in rag_recs:
        results += collect_rag(rec, corpus)
    for rec in norag_recs:
        results += collect_norag(rec, corpus)

    nli_used = not args.no_nli
    if nli_used:
        print(f"NLI model load ho raha hai: {args.nli_model} (pehli baar download hoga) ...")
        score_nli(results, NLIScorer(args.nli_model))
    finalize(results, args.threshold, nli_used)
    summary = summarize(results)

    for cond, recs in (("rag", rag_recs), ("norag", norag_recs)):
        st, sm = answer_stats(recs), summary[cond]
        print(f"\n===== {cond}: {st['answers']} jawab | {sm['citations']} citations =====")
        print(f"  parse error: {st['parse_errors']} | kat gaye (finish!=stop): {st['truncated']} | 'insufficient': {st['insufficient']} | bina citation: {st['no_citations']}")
        if cond == "rag":
            print(f"  jawab ke text me galat [S#] labels: {bad_answer_labels(recs)}")
        for status, n in sorted(sm["counts"].items(), key=lambda kv: -kv[1]):
            print(f"  {status:<24}{n:>5}  ({100 * n / max(sm['citations'], 1):.1f}%)")
        vr = sm["verified_rate"]
        print("  verified rate:", f"{100 * vr:.1f}%" if vr is not None else "n/a (--no-nli, ya koi citation nahi)")

    oos = [r for r in results if r["type"] == "out_of_scope"]
    if oos:
        print("\nOut-of-scope sawaalon pe citations:", dict(Counter((r["id"], r["condition"]) for r in oos)))

    meta = {"label": args.label, "date": datetime.date.today().isoformat(), "nli_model": None if args.no_nli else args.nli_model,
            "threshold": args.threshold, "threshold_calibrated": False}
    write_reports(dir_, results, summary, meta)
    print(f"\nSaved: {dir_}\\verification.json  aur  verification.csv")
    if nli_used:
        print("NOTE: threshold abhi calibrated nahi hai. Haath se ~30 citations check karke dekhna padega ki NLI sahi hai ya nahi.")


if __name__ == "__main__":
    main()