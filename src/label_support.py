
import argparse
import datetime
import hashlib
import json
import os
import random

LLM_ROOT = "eval/llm"
CHUNKS = "data/processed/chunks.jsonl"
LABELS = "eval/support_labels.jsonl"
BINS = [(0.0, 0.2), (0.2, 0.8), (0.8, 1.0001)]       # NLI probability ke teen hisse: kam / beech / zyada
THRESHOLDS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def bin_of(p):
    for i, (lo, hi) in enumerate(BINS):
        if lo <= p < hi:
            return i
    return len(BINS) - 1


def item_key(qid, ref, proposition):
    return f"{qid}|{ref}|{hashlib.sha1(proposition.encode('utf-8')).hexdigest()[:8]}"


def load_items(dir_, chunks_path=CHUNKS):
    """verification.json ke RAG citations, unke chunk ka text aur sawaal ke saath."""
    ver = json.load(open(os.path.join(dir_, "verification.json"), encoding="utf-8"))["results"]
    rag = [r for r in ver if r["condition"] == "rag" and r.get("nli_prob") is not None]
    if not rag:
        raise SystemExit("verification.json me NLI wale RAG citations nahi mile. Pehle verify_citations.py bina --no-nli ke chalao.")
    src, question = {}, {}
    for name in os.listdir(os.path.join(dir_, "rag")):
        if name.startswith("Q") and name.endswith(".json"):
            rec = json.load(open(os.path.join(dir_, "rag", name), encoding="utf-8"))
            question[rec["id"]] = rec["question"]
            for s in rec.get("sources") or []:
                src[(rec["id"], s["label"].upper())] = s
    need = {src[(r["id"], r["ref"])]["chunk_id"] for r in rag if (r["id"], r["ref"]) in src}
    text = {}
    for line in open(chunks_path, encoding="utf-8"):
        c = json.loads(line)
        if c["chunk_id"] in need:
            text[c["chunk_id"]] = c["text"]
    items = []
    for r in rag:
        s = src.get((r["id"], r["ref"]))
        if not s or s["chunk_id"] not in text:
            continue
        items.append({"key": item_key(r["id"], r["ref"], r["proposition"]), "id": r["id"], "ref": r["ref"],
                      "question": question.get(r["id"], ""), "proposition": r["proposition"], "title": s.get("title", ""),
                      "year": s.get("year"), "chunk_id": s["chunk_id"], "chunk_text": text[s["chunk_id"]],
                      "nli_prob": r["nli_prob"]})
    return items


def stratified_sample(items, n=30, seed=11):
    """NLI probability ke teen hisson se barabar-barabar, taaki 'kam' aur 'zyada' dono taraf ki galtiyan dikhein."""
    rng = random.Random(seed)
    bins = [[it for it in items if bin_of(it["nli_prob"]) == b] for b in range(len(BINS))]
    per = n // len(BINS)
    picked = []
    for b in bins:
        picked += rng.sample(b, min(per, len(b)))
    rest = [it for it in items if it not in picked]
    rng.shuffle(rest)
    picked += rest[: max(0, n - len(picked))]
    rng.shuffle(picked)                       # label karte waqt order mixed rahe
    return picked


def load_labels(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()] if os.path.exists(path) else []


def label_session(todo, labels_path):
    for n, it in enumerate(todo, 1):
        print("\n" + "=" * 100)
        print(f"[{n}/{len(todo)}] {it['id']} | case: {it['title'][:70]} ({it['year']})")
        print("SAWAAL:", it["question"])
        print("\nAI NE KAHA (proposition):\n  ", it["proposition"])
        print("\nCHUNK KA TEXT:\n" + it["chunk_text"])
        while True:
            ans = input("\nKya chunk ke text me ye baat likhi hai?  y = haan | p = aanshik | n = nahi | s = skip | q = quit : ").strip().lower()
            if ans in ("y", "p", "n", "s", "q"):
                break
            print("  y, p, n, s ya q likho.")
        if ans == "q":
            raise SystemExit("Band kar raha hu. Jo ho chuka wo save hai.")
        if ans == "s":
            continue
        rec = {k: it[k] for k in ("key", "id", "ref", "proposition", "chunk_id", "nli_prob")}
        rec.update(label=ans, labeled_by="self", date=datetime.date.today().isoformat())
        with open(labels_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"Saved ({ans}).")


# ---------------------------------------------------------------- calibration report
def auc(pos, neg):
    if not pos or not neg:
        return None
    wins = sum((p > q) + 0.5 * (p == q) for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


def confusion(labels, truth_fn, t):
    tp = fp = fn = tn = 0
    for r in labels:
        truth, pred = truth_fn(r["label"]), r["nli_prob"] >= t
        tp += truth and pred
        fp += (not truth) and pred
        fn += truth and (not pred)
        tn += (not truth) and (not pred)
    return tp, fp, fn, tn


def report(labels, population):
    """labels: haath ke label. population: saare RAG citations ke nli_prob (ek list)."""
    labels = [r for r in labels if r["label"] in ("y", "p", "n")]
    if len(labels) < 10:
        print(f"Abhi sirf {len(labels)} labels hain. Kam se kam 20 se 30 chahiye.")
        return None
    cnt = {k: sum(1 for r in labels if r["label"] == k) for k in "ypn"}
    print(f"Labels: {len(labels)} | y (haan): {cnt['y']} | p (aanshik): {cnt['p']} | n (nahi): {cnt['n']}")
    out = {}
    for name, truth_fn in (("STRICT (sirf y = supported)", lambda x: x == "y"), ("LENIENT (y ya p = supported)", lambda x: x in ("y", "p"))):
        pos = [r["nli_prob"] for r in labels if truth_fn(r["label"])]
        neg = [r["nli_prob"] for r in labels if not truth_fn(r["label"])]
        a = auc(pos, neg)
        print(f"\n--- {name} ---")
        print("AUC (NLI score insaan ke faisle se kitna milta hai; 0.5 = andaaza, 1.0 = pakka):", "n/a" if a is None else f"{a:.2f}")
        print(f"{'threshold':>9} {'TP':>4} {'FP':>4} {'FN':>4} {'TN':>4} {'precision':>10} {'recall':>8} {'accuracy':>9}")
        best = None
        for t in THRESHOLDS:
            tp, fp, fn, tn = confusion(labels, truth_fn, t)
            prec = tp / (tp + fp) if tp + fp else float("nan")
            rec = tp / (tp + fn) if tp + fn else float("nan")
            acc = (tp + tn) / len(labels)
            print(f"{t:>9.1f} {tp:>4} {fp:>4} {fn:>4} {tn:>4} {prec:>10.2f} {rec:>8.2f} {acc:>9.2f}")
            if best is None or acc > best[1]:
                best = (t, acc)
        print(f"Is sample me sabse achha accuracy wala threshold: {best[0]} (accuracy {best[1]:.2f}). Sample chhota hai, ise pakka na maano.")
        # stratified estimate: har hisse ka insaani 'supported' rate x us hisse ke kul citations
        num = den = 0.0
        for b in range(len(BINS)):
            N = sum(1 for p in population if bin_of(p) == b)
            rs = [r for r in labels if bin_of(r["nli_prob"]) == b]
            if N and not rs:
                print(f"  (hisse {b}: {N} citations hain par koi label nahi, estimate me nahi gine)")
                continue
            if rs:
                num += N * sum(1 for r in rs if truth_fn(r["label"])) / len(rs)
                den += N
        est = num / den if den else None
        nli_rate = sum(1 for p in population if p >= 0.5) / len(population) if population else None
        out[name] = {"auc": a, "best_threshold": best[0], "estimated_supported_rate": est}
        if est is not None:
            print(f"Poore {len(population)} RAG citations me insaani hisaab se SUPPORTED ka andaaza: {100 * est:.0f}%  "
                  f"(NLI 0.5 pe bolta hai: {100 * nli_rate:.0f}%)")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="eval/llm ke andar ka folder, jaise groq_openai_gpt-oss-20b")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--labels", default=LABELS)
    ap.add_argument("--chunks", default=CHUNKS)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()

    dir_ = os.path.join(LLM_ROOT, args.label)
    labels = load_labels(args.labels)
    if args.report:
        items = load_items(dir_, args.chunks)
        report(labels, [it["nli_prob"] for it in items])
        return

    items = load_items(dir_, args.chunks)
    sample = stratified_sample(items, args.n)
    done = {r["key"] for r in labels}
    todo = [it for it in sample if it["key"] not in done]
    print(f"Sample: {len(sample)} citations | ho chuke: {len(sample) - len(todo)} | baaki: {len(todo)}")
    if not todo:
        print("Sab ho chuka. Ab --report chalao.")
        return
    print("\nNiyam: sirf chunk ke TEXT se faisla karo. y = baat saaf likhi hai | p = aanshik | n = nahi | s = skip | q = quit")
    label_session(todo, args.labels)
    print("\nSab ho gaye. Ab --report chalao.")


if __name__ == "__main__":
    main()