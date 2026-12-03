import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time
import types

QUESTIONS = "eval/questions_draft.txt"
OUT_ROOT = "eval/llm"
MAX_CHUNKS = 8
MAX_PER_CASE = 2
MINUTE_LIMIT_RETRIES = 3
MINUTE_LIMIT_WAIT = 30
GROQ_MAX_COMPLETION_TOKENS = int(os.environ.get("GROQ_MAX_TOKENS", "6000"))   # soch + jawab dono isi me ginte hain

KEY_NAMES = {"gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "groq": ("GROQ_API_KEY",)}
DEFAULT_MODELS = {"gemini": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"), "groq": os.environ.get("GROQ_MODEL", "")}
DEFAULT_SLEEP = {"gemini": 5.0, "groq": 2.0}

RAG_TEMPLATE = """You are a careful legal research assistant for Indian civil law. Answer the QUESTION using ONLY the SOURCES below, which are excerpts from Supreme Court of India judgments.

Rules:
1. Every factual or legal statement must be supported by a source. Put the source label in square brackets right after the statement, for example [S2]. Use several labels if needed.
2. Do not use knowledge from outside the sources. Do not mention any case unless it appears in the sources. If a source itself refers to another case, you may say "as cited in [S3]".
3. If the sources do not contain enough to answer the question, say so plainly and set "insufficient" to true. Do not guess.
4. Be concise: at most about 200 words.
5. This is research support, not legal advice.

Return ONLY valid JSON in exactly this shape:
{{"answer": "...", "citations": [{{"source": "S1", "proposition": "the point this source supports"}}], "insufficient": false}}

QUESTION: {question}

SOURCES:
{sources}
"""

NORAG_TEMPLATE = """You are a legal research assistant for Indian civil law. Answer the QUESTION and support your answer with Indian Supreme Court cases. For every case you rely on, give the case name, the year and the citation.

Return ONLY valid JSON in exactly this shape:
{{"answer": "...", "citations": [{{"case_name": "...", "year": 2000, "citation": "...", "proposition": "the point this case supports"}}], "insufficient": false}}

If you do not know, say so plainly and set "insufficient" to true. Be concise: at most about 200 words.

QUESTION: {question}
"""


# ---------------------------------------------------------------- pure helpers
def load_questions(path):
    qs = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|", 3)]
        if len(parts) == 4:
            qs.append(dict(zip(("id", "type", "sub_area", "question"), parts)))
    return qs


def load_key(names, env_path=".env"):
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    if os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if k.strip() in names and v:
                return v
    return None


def select_sources(ranked_hits, max_chunks=MAX_CHUNKS, max_per_case=MAX_PER_CASE):
    """Reranked chunks me se top chunks, ek case ke max_per_case se zyada nahi (taaki ek hi case sab ghere nahi)."""
    picked, per_case = [], {}
    for h in ranked_hits:
        f = h.get("file")
        if not f or per_case.get(f, 0) >= max_per_case:
            continue
        picked.append(h)
        per_case[f] = per_case.get(f, 0) + 1
        if len(picked) >= max_chunks:
            break
    return picked


def build_rag_prompt(question, sources):
    """sources: list of {label, title, case_id, citation, year, paras, text}."""
    blocks = []
    for s in sources:
        head = (f"[{s['label']}] Case: {s['title']} | Neutral citation: {s['case_id'] or 'n/a'} | "
                f"Reported: {s['citation'] or 'n/a'} | Year: {s['year']} | Paras: {s['paras']}")
        blocks.append(head + "\n" + s["text"].strip())
    return RAG_TEMPLATE.format(question=question, sources="\n\n".join(blocks))


def build_norag_prompt(question):
    return NORAG_TEMPLATE.format(question=question)


def parse_json(text):
    """Model ke jawab se JSON nikalo (code fence, <think> ya aage-peeche ka text ho to bhi). Return (obj, error)."""
    if not text:
        return None, "empty response"
    t = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    candidates = [t]
    braces = re.search(r"\{.*\}", t, flags=re.S)     # aage-peeche text ho to pehle { se aakhri } tak
    if braces:
        candidates.append(braces.group(0))
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj, None
    return None, "could not parse JSON"


def is_quota_error(ex):
    msg = str(ex).lower()
    return any(x in msg for x in ("429", "resource_exhausted", "quota", "rate limit", "rate_limit"))


def is_daily_limit(ex):
    msg = str(ex).lower()
    return any(x in msg for x in ("per day", "perday", "(tpd)", "(rpd)", "daily"))


def out_path(out_root, label, condition, qid):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", label)
    return os.path.join(out_root, safe, condition, f"{qid}.json")


# ---------------------------------------------------------------- providers
class GeminiProvider:
    name = "gemini"

    def __init__(self, model, key):
        from google import genai
        self.model = model
        self.client = genai.Client(api_key=key)
        try:
            from google.genai import types as gtypes
            self.config = gtypes.GenerateContentConfig(response_mime_type="application/json")
        except Exception:       # noqa: BLE001
            self.config = None
        self.label = f"{self.name}_{model}"

    def generate(self, prompt):
        t0 = time.time()
        kwargs = {"model": self.model, "contents": prompt}
        if self.config is not None:
            kwargs["config"] = self.config
        resp = self.client.models.generate_content(**kwargs)
        u = getattr(resp, "usage_metadata", None)
        return {
            "text": resp.text or "",
            "model_version": getattr(resp, "model_version", None),
            "tokens": {k: getattr(u, k, None) for k in ("prompt_token_count", "candidates_token_count", "total_token_count")} if u else {},
            "seconds": round(time.time() - t0, 1),
        }


class GroqProvider:
    name = "groq"

    def __init__(self, model, key):
        from groq import Groq
        self.model = model
        self.client = Groq(api_key=key)
        self.label = f"{self.name}_{model}"

    def generate(self, prompt):
        t0 = time.time()
        msgs = [{"role": "user", "content": prompt}]
        try:
            resp = self.client.chat.completions.create(model=self.model, messages=msgs,
                                                       max_completion_tokens=GROQ_MAX_COMPLETION_TOKENS,
                                                       response_format={"type": "json_object"})
        except Exception as ex:     # noqa: BLE001
            m = str(ex).lower()
            if is_quota_error(ex) or not ("response_format" in m or "json" in m):
                raise
            # is model par JSON mode nahi chala, bina uske ek baar try (prompt me JSON likhne ko pehle se kaha hai)
            resp = self.client.chat.completions.create(model=self.model, messages=msgs,
                                                       max_completion_tokens=GROQ_MAX_COMPLETION_TOKENS)
        u = getattr(resp, "usage", None)
        return {
            "text": resp.choices[0].message.content or "",
            "finish_reason": getattr(resp.choices[0], "finish_reason", None),
            "model_version": getattr(resp, "model", None),
            "tokens": {"prompt_token_count": getattr(u, "prompt_tokens", None),
                       "candidates_token_count": getattr(u, "completion_tokens", None),
                       "total_token_count": getattr(u, "total_tokens", None)} if u else {},
            "seconds": round(time.time() - t0, 1),
        }


PROVIDERS = {"gemini": GeminiProvider, "groq": GroqProvider}


# ---------------------------------------------------------------- retrieval for the RAG condition
def fetch_sources(retriever, question):
    """Retrieval chalao, top chunks chuno, aur unka text aur metadata Chroma se lo."""
    hits = select_sources(retriever.retrieve(question))
    got = retriever.base.dense.col.get(ids=[h["chunk_id"] for h in hits], include=["documents", "metadatas"])
    by_id = dict(zip(got["ids"], zip(got["documents"], got["metadatas"])))
    sources = []
    for i, h in enumerate(hits, 1):
        text, m = by_id.get(h["chunk_id"], ("", {}))
        pf, pt = m.get("para_from", -1), m.get("para_to", -1)
        sources.append({"label": f"S{i}", "chunk_id": h["chunk_id"], "file": h["file"], "title": m.get("title", h["title"]),
                        "case_id": m.get("case_id", ""), "citation": m.get("citation", ""), "year": m.get("year"),
                        "section": m.get("section", ""), "paras": f"{pf}-{pt}" if pf != -1 else "n/a", "text": text})
    return sources


# ---------------------------------------------------------------- main loop
def run(questions, conditions, provider, get_retriever, out_root=OUT_ROOT, max_calls=10, sleep=2.0,
        show_prompt=False, log=print, sleep_fn=time.sleep):
    """provider: object with .generate(prompt), .label, .name, .model. Return dict: calls, skipped, stopped."""
    stats = {"calls": 0, "skipped": 0, "stopped": None}
    for q in questions:
        for cond in conditions:
            path = out_path(out_root, provider.label, cond, q["id"])
            if os.path.exists(path) and not show_prompt:
                stats["skipped"] += 1
                continue

            sources = None
            if cond == "rag":
                sources = fetch_sources(get_retriever(), q["question"])
                prompt = build_rag_prompt(q["question"], sources)
            else:
                prompt = build_norag_prompt(q["question"])

            if show_prompt:
                log(f"\n===== {q['id']} | {cond} | prompt ({len(prompt)} characters) =====\n{prompt}")
                continue
            if stats["calls"] >= max_calls:
                stats["stopped"] = f"--max-calls {max_calls} poora ho gaya"
                return stats

            res = None
            for attempt in range(MINUTE_LIMIT_RETRIES + 1):
                try:
                    res = provider.generate(prompt)
                    break
                except Exception as ex:     # noqa: BLE001
                    if is_quota_error(ex) and not is_daily_limit(ex) and attempt < MINUTE_LIMIT_RETRIES:
                        log(f"  per-minute limit. {MINUTE_LIMIT_WAIT} sec ruk ke dobara ({attempt + 1}/{MINUTE_LIMIT_RETRIES}) ...")
                        sleep_fn(MINUTE_LIMIT_WAIT)
                        continue
                    if is_quota_error(ex):
                        stats["stopped"] = ("limit (429) aa gayi. Daily limit ho to kal dobara chalao; jo ho chuka wo save hai. "
                                            f"({str(ex)[:150]})")
                    else:
                        stats["stopped"] = f"error: {type(ex).__name__}: {str(ex)[:200]}"
                    return stats
            stats["calls"] += 1

            parsed, err = parse_json(res["text"])
            rec = {
                "id": q["id"], "question": q["question"], "type": q["type"], "condition": cond,
                "provider": provider.name, "model": provider.model,
                "model_version": res["model_version"], "date": datetime.date.today().isoformat(),
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "sources": [{k: v for k, v in s.items() if k != "text"} for s in sources] if sources else None,
                "raw_text": res["text"], "parsed": parsed, "parse_error": err,
                "finish_reason": res.get("finish_reason"),
                "tokens": res["tokens"], "seconds": res["seconds"],
            }
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
            n_cit = len(parsed.get("citations", [])) if parsed else 0
            log(f"{q['id']:<4} {cond:<6} citations={n_cit} tokens={res['tokens'].get('total_token_count')} "
                f"{res['seconds']}s{'  PARSE ERROR' if err else ''}"
                f"{'  finish=' + str(res.get('finish_reason')) if res.get('finish_reason') not in (None, 'stop') else ''}")
            sleep_fn(sleep)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=sorted(PROVIDERS), default="groq")
    ap.add_argument("--model", default=None, help="Groq ke liye zaroori (groq_check.py --list se naam lo)")
    ap.add_argument("--questions", default=QUESTIONS)
    ap.add_argument("--only", default="", help="comma se alag sawaal ids, jaise Q01,Q07")
    ap.add_argument("--conditions", default="rag,norag")
    ap.add_argument("--max-calls", type=int, default=10, help="is run me max LLM calls (daily limit ke liye)")
    ap.add_argument("--sleep", type=float, default=None, help="do calls ke beech second (default provider ke hisaab se)")
    ap.add_argument("--show-prompt", action="store_true", help="sirf prompt dikhao, LLM call mat karo")
    args = ap.parse_args()

    model = args.model or DEFAULT_MODELS[args.provider]
    if not model:
        sys.exit(f"{args.provider} ke liye --model do. Naam dekhne ke liye:  python src/{args.provider}_check.py --list")

    qs = load_questions(args.questions)
    if args.only:
        want = {x.strip().upper() for x in args.only.split(",")}
        qs = [q for q in qs if q["id"].upper() in want]
    conds = [c.strip() for c in args.conditions.split(",") if c.strip()]
    sleep = DEFAULT_SLEEP[args.provider] if args.sleep is None else args.sleep
    print(f"Provider: {args.provider} | model: {model} | sawaal: {len(qs)} | conditions: {conds} | max-calls: {args.max_calls}")

    if args.show_prompt:
        provider = types.SimpleNamespace(label=f"{args.provider}_{model}", name=args.provider, model=model, generate=None)
    else:
        key = load_key(KEY_NAMES[args.provider])
        if not key:
            sys.exit(f"{KEY_NAMES[args.provider][0]} nahi mili (environment ya .env file).")
        provider = PROVIDERS[args.provider](model, key)

    cache = {}

    def get_retriever():
        if "r" not in cache:
            import rerank as rk
            print("Retrieval load ho raha hai (hybrid + MiniLM reranker) ...")
            cache["r"] = rk.Reranked(model_name=rk.FAST_MODEL)
        return cache["r"]

    stats = run(qs, conds, provider, get_retriever, max_calls=args.max_calls, sleep=sleep, show_prompt=args.show_prompt)
    if not args.show_prompt:
        print(f"\nCalls: {stats['calls']} | pehle se ho chuke (skip): {stats['skipped']}")
        if stats["stopped"]:
            print("Ruka kyunki:", stats["stopped"])


if __name__ == "__main__":
    main()