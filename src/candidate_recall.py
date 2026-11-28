import argparse
import json
import statistics

import eval_retrieval as e
import run_eval as r

DEPTHS = (10, 20, 30, 50, 100)


def recall_at_depths(rel_files, hits, depths=DEPTHS):
    """Top K chunks me kitne alag sahi cases aaye / kul sahi cases (har K ke liye)."""
    out = {}
    for k in depths:
        found = {h["file"] for h in hits[:k]} & rel_files
        out[k] = len(found) / len(rel_files)
    return out


def evaluate_depths(scored, systems, depths=DEPTHS):
    """
    scored: golden records (answerable, relevant_cases bhare).
    systems: {name: object with .retrieve(question)}.
    Return: (table, hard_misses). table[name][K] = sawaalon ka average recall.
            hard_misses[name] = [(question id, title), ...] jo top max(depths) chunks me bhi nahi aaye.
    """
    table, hard_misses = {}, {}
    for name, system in systems.items():
        per_k = {k: [] for k in depths}
        misses = []
        for rec in scored:
            rel = {c["file"] for c in rec["relevant_cases"]}
            titles = {c["file"]: c["title"] for c in rec["relevant_cases"]}
            hits = system.retrieve(rec["question"])
            for k, v in recall_at_depths(rel, hits, depths).items():
                per_k[k].append(v)
            reached = {h["file"] for h in hits[: max(depths)]}
            misses += [(rec["id"], titles[f]) for f in sorted(rel - reached)]
        table[name] = {k: statistics.mean(v) for k, v in per_k.items()}
        hard_misses[name] = misses
    return table, hard_misses


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--golden", default=e.GOLDEN)
    args = ap.parse_args()

    rows = [json.loads(l) for l in open(args.golden, encoding="utf-8") if l.strip()]
    scored = [x for x in rows if x.get("answerable") and x.get("relevant_cases")]

    e.N_CHUNKS = max(DEPTHS) + 50       # systems itne chunks lautaayenge (150)
    print("Loading systems ...")
    dense = r.DenseWithIds()
    sparse = r.BM25System()
    systems = {"naive": dense, "bm25": sparse, "hybrid": r.Hybrid(dense=dense, sparse=sparse)}

    table, hard = evaluate_depths(scored, systems)

    print(f"\nTop K chunks me sahi cases ka recall ({len(scored)} sawaal, average)")
    print(f"{'system':<8}" + "".join(f"{'K=' + str(k):>8}" for k in DEPTHS))
    for name in systems:
        print(f"{name:<8}" + "".join(f"{table[name][k]:>8.2f}" for k in DEPTHS))

    print(f"\nHard misses: sahi cases jo top {max(DEPTHS)} chunks me bhi nahi aaye (reranker inhe nahi bacha sakta)")
    for name in systems:
        print(f"  {name}: {len(hard[name])}")
        for qid, title in hard[name]:
            print(f"     {qid}: {title[:80]}")


if __name__ == "__main__":
    main()