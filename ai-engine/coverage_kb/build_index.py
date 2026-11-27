"""Chunk the loaded documents and build both search indexes:

  * keyword index: SQLite FTS5 (BM25) in coverage.db  -> exact codes, drug names, NCD numbers
  * vector index:  ChromaDB collection "cms_policy"    -> paraphrased questions

Embeddings are computed in batches and written to Chroma together with
metadata (doc id, type, section, effective date, national flag), so results can
be filtered and cited.

Usage (from Nexus-AI/ai-engine):
    python -m coverage_kb.build_index                                  # all documents, default embedder
    python -m coverage_kb.build_index --embedder st:BAAI/bge-small-en-v1.5
    python -m coverage_kb.build_index --limit-docs 50                  # quick smoke test
    python -m coverage_kb.build_index --skip-embed                     # keyword index only
"""
from __future__ import annotations

import argparse
import time
from datetime import date
from pathlib import Path

from .common import CHROMA_DIR, chunk_text, connect, log, set_meta
from .embedders import get_embedder

COLLECTION = "cms_policy"
TYPE_LABEL = {"LCD": "LCD", "ARTICLE": "Article", "NCD": "NCD", "GUIDE": "Guide"}


def iter_sections(conn, doc_types: list[str], include_retired: bool, limit_docs: int | None):
    today = date.today().isoformat()
    sql = f"""SELECT d.doc_key, d.doc_type, d.display_id, d.title, d.effective_date, d.is_national,
                     s.ord, s.section, s.text
              FROM documents d JOIN doc_sections s USING (doc_key)
              WHERE d.doc_type IN ({",".join("?" * len(doc_types))})"""
    params: list = list(doc_types)
    if not include_retired:
        sql += " AND (d.retired_date IS NULL OR d.retired_date > ?)"
        params.append(today)
    if limit_docs:
        sql += f" AND d.doc_key IN (SELECT doc_key FROM documents WHERE doc_type IN ({','.join('?' * len(doc_types))}) " \
               f"ORDER BY doc_key LIMIT ?)"
        params += list(doc_types) + [limit_docs]
    sql += " ORDER BY d.doc_key, s.ord"
    return conn.execute(sql, params).fetchall()


def build_chunks(conn, rows, max_words: int, overlap: int) -> list[dict]:
    conn.execute("DELETE FROM chunks")
    conn.execute("DELETE FROM chunks_fts")
    chunks = []
    for r in rows:
        header = f"{TYPE_LABEL[r['doc_type']]} {r['display_id']}: {r['title']} - {r['section']}"
        for n, body in enumerate(chunk_text(r["text"], max_words=max_words, overlap=overlap)):
            cid = f"{r['doc_key']}#{r['ord']}-{n}"
            text = f"{header}\n{body}"
            chunks.append({
                "chunk_id": cid, "doc_key": r["doc_key"], "section": r["section"], "ord": r["ord"], "text": text,
                "meta": {"doc_key": r["doc_key"], "doc_type": r["doc_type"], "display_id": r["display_id"] or "",
                         "section": r["section"], "effective_date": r["effective_date"] or "",
                         "is_national": int(r["is_national"])},
            })
    conn.executemany("INSERT INTO chunks(chunk_id, doc_key, section, ord, text, n_words) VALUES (?,?,?,?,?,?)",
                     [(c["chunk_id"], c["doc_key"], c["section"], c["ord"], c["text"], len(c["text"].split()))
                      for c in chunks])
    conn.executemany("INSERT INTO chunks_fts(chunk_id, text) VALUES (?,?)", [(c["chunk_id"], c["text"]) for c in chunks])
    conn.commit()
    return chunks


def open_collection(chroma_dir: Path, reset: bool, embedder_name: str):
    import chromadb

    client = chromadb.PersistentClient(path=str(chroma_dir))
    if reset:
        try:
            client.delete_collection(COLLECTION)
        except Exception:
            pass
    return client.get_or_create_collection(
        COLLECTION, embedding_function=None,
        metadata={"hnsw:space": "cosine", "embedder": embedder_name},
    )


def embed_into_chroma(chunks: list[dict], embedder, collection, batch_size: int) -> None:
    t0 = time.time()
    total = len(chunks)
    for i in range(0, total, batch_size):
        batch = chunks[i:i + batch_size]
        vecs = embedder.embed_documents([c["text"] for c in batch])
        collection.add(ids=[c["chunk_id"] for c in batch], embeddings=vecs,
                       documents=[c["text"] for c in batch], metadatas=[c["meta"] for c in batch])
        done = i + len(batch)
        if done == total or (i // batch_size) % 20 == 0:
            rate = done / max(time.time() - t0, 1e-6)
            log(f"  embedded {done}/{total} chunks ({rate:.0f}/s, ETA {(total - done) / max(rate, 1e-6):.0f}s)")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--embedder", default="chroma-default")
    ap.add_argument("--doc-types", default="LCD,ARTICLE,NCD,GUIDE")
    ap.add_argument("--chunk-words", type=int, help="default depends on the embedder's token limit")
    ap.add_argument("--overlap", type=int, default=30)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--include-retired", action="store_true")
    ap.add_argument("--limit-docs", type=int)
    ap.add_argument("--skip-embed", action="store_true")
    ap.add_argument("--db", type=Path)
    ap.add_argument("--chroma-dir", type=Path, default=CHROMA_DIR)
    args = ap.parse_args(argv)

    conn = connect(args.db) if args.db else connect()
    embedder = None if args.skip_embed else get_embedder(args.embedder)
    max_words = args.chunk_words or (embedder.max_words if embedder else 200)

    doc_types = [t.strip().upper() for t in args.doc_types.split(",") if t.strip()]
    rows = iter_sections(conn, doc_types, args.include_retired, args.limit_docs)
    chunks = build_chunks(conn, rows, max_words, args.overlap)
    n_docs = len({c["doc_key"] for c in chunks})
    avg = sum(len(c["text"].split()) for c in chunks) / max(len(chunks), 1)
    log(f"{len(rows)} sections from {n_docs} documents -> {len(chunks)} chunks "
        f"(max {max_words} words, avg {avg:.0f}); FTS5 index rebuilt")

    if embedder:
        collection = open_collection(args.chroma_dir, reset=True, embedder_name=embedder.name)
        embed_into_chroma(chunks, embedder, collection, args.batch_size)
        set_meta(conn, "embedder", embedder.name)
        set_meta(conn, "chroma_collection", COLLECTION)
        log(f"Chroma collection '{COLLECTION}': {collection.count()} vectors at {args.chroma_dir}")
    set_meta(conn, "chunk_words", str(max_words))
    set_meta(conn, "indexed_at", date.today().isoformat())
    conn.commit()


if __name__ == "__main__":
    main()
