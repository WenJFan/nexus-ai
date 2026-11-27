"""Hybrid search over the coverage knowledge base (BM25 + vectors, fused with RRF).

Usage (from Nexus-AI/ai-engine):
    python -m coverage_kb.search "documentation required for facet joint injection" --state OH
    python -m coverage_kb.search "64493" --k 3
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from .common import CHROMA_DIR, DB_PATH, connect, log

RRF_K = 60
STOPWORDS = {
    "the", "a", "an", "of", "for", "to", "in", "on", "and", "or", "is", "are", "do", "does", "did", "what", "which",
    "when", "how", "why", "who", "i", "my", "me", "we", "our", "need", "needs", "with", "be", "it", "this", "that",
    "can", "could", "should", "would", "will", "there", "any", "about", "under", "if", "at", "by", "from", "as",
    "medicare", "patient", "patients", "please", "tell", "much", "many", "get", "have", "has", "there", "than",
}


def query_terms(text: str) -> list[str]:
    return [t for t in re.findall(r"[A-Za-z0-9]+", text) if t.lower() not in STOPWORDS and len(t) > 1]


def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 query: quoted terms joined by OR."""
    return " OR ".join(f'"{t}"' for t in query_terms(text))


class CoverageSearch:
    """Keyword + vector search with state and document filters.

    The serving path shares one Chroma collection and embedder across threads
    and gives each thread its own read-only SQLite connection (pass `conn`)."""

    def __init__(self, db: Path | None = None, chroma_dir: Path = CHROMA_DIR, use_vectors: bool = True,
                 conn=None, collection=None, embedder=None):
        self.conn = conn or connect(db or DB_PATH)
        self.collection, self.embedder = collection, embedder
        self._last_query: tuple[str, list[float]] | None = None
        self.meta = dict(self.conn.execute("SELECT key, value FROM meta").fetchall())
        if use_vectors and self.collection is None and self.meta.get("embedder"):
            self.collection, self.embedder = open_vector_index(chroma_dir, self.meta)

    # -- candidate generation -------------------------------------------------
    def _keyword(self, query: str, n: int, doc_keys: list[str] | None) -> list[str]:
        q = fts_query(query)
        if not q:
            return []
        if doc_keys:
            ph = ",".join("?" * len(doc_keys))
            sql = f"""SELECT f.chunk_id FROM chunks_fts f JOIN chunks c ON c.chunk_id = f.chunk_id
                      WHERE chunks_fts MATCH ? AND c.doc_key IN ({ph}) ORDER BY bm25(chunks_fts) LIMIT ?"""
            rows = self.conn.execute(sql, [q, *doc_keys, n]).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?", (q, n)
            ).fetchall()
        return [r[0] for r in rows]

    def _dense(self, query: str, n: int, doc_keys: list[str] | None,
               qvec: list[float] | None = None) -> tuple[list[str], dict[str, float]]:
        if not self.collection:
            return [], {}
        kwargs = {"query_embeddings": [qvec or self._embed(query)], "n_results": n}
        if doc_keys:
            kwargs["where"] = {"doc_key": {"$in": list(doc_keys)}}
        res = self.collection.query(**kwargs)
        ids = res["ids"][0]
        dists = res.get("distances") or [[None] * len(ids)]
        return ids, {i: d for i, d in zip(ids, dists[0]) if d is not None}

    def _embed(self, query: str) -> list[float]:
        # One instance per thread, so a one-entry cache is safe; focus() re-queries with the same text.
        if self._last_query is None or self._last_query[0] != query:
            self._last_query = (query, self.embedder.embed_query(query))
        return self._last_query[1]

    def _allowed(self, chunk_ids: list[str], state: str | None, doc_types: list[str] | None,
                 exclude_docs: list[str] | None = None) -> set[str]:
        if not chunk_ids:
            return set()
        ph = ",".join("?" * len(chunk_ids))
        sql = f"""SELECT c.chunk_id FROM chunks c JOIN documents d USING (doc_key) WHERE c.chunk_id IN ({ph})"""
        params: list = list(chunk_ids)
        if doc_types:
            sql += f" AND d.doc_type IN ({','.join('?' * len(doc_types))})"
            params += doc_types
        if exclude_docs:
            sql += f" AND d.doc_key NOT IN ({','.join('?' * len(exclude_docs))})"
            params += list(exclude_docs)
        if state:
            # National docs always apply; local docs only where their MAC covers the state;
            # local docs with no state data are kept rather than silently dropped.
            sql += """ AND (d.is_national = 1
                       OR EXISTS (SELECT 1 FROM doc_states s WHERE s.doc_key = d.doc_key AND s.state = ?)
                       OR NOT EXISTS (SELECT 1 FROM doc_states s WHERE s.doc_key = d.doc_key))"""
            params.append(state.upper())
        return {r[0] for r in self.conn.execute(sql, params).fetchall()}

    # -- public API -----------------------------------------------------------
    def search(self, query: str, k: int = 5, state: str | None = None, doc_types: list[str] | None = None,
               candidates: int = 50, max_per_doc: int = 2, doc_keys: list[str] | None = None,
               qvec: list[float] | None = None, exclude_docs: list[str] | None = None) -> list[dict]:
        kw = self._keyword(query, candidates, doc_keys)
        dn, dist = self._dense(query, candidates, doc_keys, qvec)
        allowed = self._allowed(list(dict.fromkeys(kw + dn)), state, doc_types, exclude_docs)
        scores: dict[str, float] = {}
        for ranked in (kw, dn):
            ranked = [c for c in ranked if c in allowed]
            for rank, cid in enumerate(ranked):
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
        if not scores:
            return []
        # Long LCDs produce many similar chunks; cap per document so other sources get a slot.
        doc_of = dict(self.conn.execute(
            f"SELECT chunk_id, doc_key FROM chunks WHERE chunk_id IN ({','.join('?' * len(scores))})",
            list(scores)).fetchall())
        top, per_doc = [], {}
        for cid in sorted(scores, key=scores.get, reverse=True):
            d = doc_of[cid]
            if per_doc.get(d, 0) < max_per_doc:
                top.append(cid)
                per_doc[d] = per_doc.get(d, 0) + 1
            if len(top) == k:
                break
        kw_set, dn_set = set(kw), set(dn)
        out = []
        for cid in top:
            r = self.conn.execute(
                """SELECT c.chunk_id, c.text, c.section, d.doc_key, d.doc_type, d.display_id, d.title,
                          d.effective_date, d.url FROM chunks c JOIN documents d USING (doc_key)
                   WHERE c.chunk_id = ?""", (cid,)).fetchone()
            d = dict(r)
            d.update(score=round(scores[cid], 5), in_keyword=cid in kw_set, in_vector=cid in dn_set,
                     distance=dist.get(cid))
            out.append(d)
        return out


    def focus(self, query: str, hits: list[dict], k: int, state: str | None = None,
              top_docs: int = 2, per_doc: int = 5) -> list[dict]:
        """Second pass inside the best documents.

        The first pass usually finds the right LCD or guide, but a long document has many similar
        passages and the one holding the numeric criteria (an AHI range, "4 sessions per rolling
        12 months") often ranks below the others and is cut by max_per_doc. Re-ranking only that
        document's passages against the question brings it back. Other documents keep their
        first-pass passages after these, up to k + per_doc passages in total."""
        docs = list(dict.fromkeys(h["doc_key"] for h in hits))[:top_docs]
        if not docs:
            return hits
        qvec = self._embed(query) if self.collection else None
        out: list[dict] = []
        for d in docs:
            inner = self.search(query, k=per_doc, state=state, doc_keys=[d], max_per_doc=per_doc, qvec=qvec)
            out += inner or [h for h in hits if h["doc_key"] == d]
        seen = {h["chunk_id"] for h in out}
        for h in hits:
            if len(out) >= k + per_doc:
                break
            if h["doc_key"] not in docs and h["chunk_id"] not in seen:
                out.append(h)
                seen.add(h["chunk_id"])
        return out


def open_vector_index(chroma_dir: Path, meta: dict):
    import chromadb
    from .embedders import get_embedder

    client = chromadb.PersistentClient(path=str(chroma_dir))
    collection = client.get_collection(meta.get("chroma_collection", "cms_policy"))
    return collection, get_embedder(meta["embedder"])


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--state")
    ap.add_argument("--doc-types")
    ap.add_argument("--max-per-doc", type=int, default=2)
    ap.add_argument("--keyword-only", action="store_true")
    ap.add_argument("--db", type=Path)
    ap.add_argument("--chroma-dir", type=Path, default=CHROMA_DIR)
    args = ap.parse_args(argv)
    s = CoverageSearch(args.db, args.chroma_dir, use_vectors=not args.keyword_only)
    types = [t.strip().upper() for t in args.doc_types.split(",")] if args.doc_types else None
    for i, h in enumerate(s.search(args.query, args.k, args.state, types, max_per_doc=args.max_per_doc), 1):
        via = "+".join(n for n, f in (("bm25", h["in_keyword"]), ("vector", h["in_vector"])) if f)
        log(f"\n[{i}] {h['doc_type']} {h['display_id']} | {h['title']} | {h['section']} | "
            f"eff {h['effective_date']} | score {h['score']} via {via}\n    {h['url']}")
        body = h["text"].split("\n", 1)[-1]
        log("    " + body[:400].replace("\n", " ") + ("..." if len(body) > 400 else ""))


if __name__ == "__main__":
    main()
