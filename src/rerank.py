import os

import eval_retrieval as e
import run_eval as r

DEPTH = int(os.environ.get("RERANK_DEPTH", "50"))
BASE_MODEL = "BAAI/bge-reranker-base"
FAST_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"


class Reranked:
    """Hybrid ke top `depth` chunks ko cross-encoder se dobara score karke order badalta hai."""

    def __init__(self, base=None, scorer=None, depth=None, model_name=BASE_MODEL):
        self.base = base or r.Hybrid()
        self.depth = depth or DEPTH
        self.model_name = model_name
        self._scorer = scorer
        short = "".join(ch if ch.isalnum() else "_" for ch in model_name.split("/")[-1])
        self.name = f"hybrid_rerank_{short}"

    @property
    def scorer(self):
        if self._scorer is None:
            from sentence_transformers import CrossEncoder
            print(f"Loading reranker: {self.model_name} (pehli baar download hoga) ...")
            self._scorer = CrossEncoder(self.model_name, max_length=512, device="cpu")
        return self._scorer

    def fetch_texts(self, chunk_ids):
        got = self.base.dense.col.get(ids=chunk_ids, include=["documents"])
        return dict(zip(got["ids"], got["documents"]))

    def retrieve(self, question):
        hits = self.base.retrieve(question)
        pool, rest = hits[: self.depth], hits[self.depth:]
        texts = self.fetch_texts([h["chunk_id"] for h in pool])
        pairs = [(question, texts.get(h["chunk_id"], "")) for h in pool]
        scores = self.scorer.predict(pairs, batch_size=8, show_progress_bar=False)
        order = sorted(range(len(pool)), key=lambda i: -float(scores[i]))
        # pool ke baad ke chunks (jo reranker ne nahi dekhe) neeche jaise the waise rahenge
        return [dict(pool[i], score=float(scores[i])) for i in order] + rest


def main():
    e.SYSTEMS.update({
        "bm25": r.BM25System,
        "hybrid": r.Hybrid,
        "rerank_fast": lambda: Reranked(model_name=FAST_MODEL),
        "rerank": lambda: Reranked(model_name=BASE_MODEL),
    })
    e.main()


if __name__ == "__main__":
    main()
