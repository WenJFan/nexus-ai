"""Embedding back-ends. The name is stored in coverage.db (meta.embedder) so
search always embeds queries with the same model that built the index.

  chroma-default   all-MiniLM-L6-v2 via ONNX (what Nexus AI used before; 384-d, 256-token limit)
  st:<model>       any sentence-transformers model, e.g. st:BAAI/bge-small-en-v1.5 (384-d, 512 tokens)
  hash             deterministic hashing vectors, for tests only (no download)
"""
from __future__ import annotations

import hashlib
import math
import re

# Models that expect an instruction prefix on the query side only.
QUERY_PREFIX = {
    "BAAI/bge-small-en-v1.5": "Represent this sentence for searching relevant passages: ",
    "BAAI/bge-base-en-v1.5": "Represent this sentence for searching relevant passages: ",
}


class Embedder:
    name: str
    max_words: int          # chunk size that fits the model's token limit

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


class ChromaDefault(Embedder):
    name = "chroma-default"
    max_words = 160

    def __init__(self):
        from chromadb.utils import embedding_functions
        self._fn = embedding_functions.DefaultEmbeddingFunction()

    def embed_documents(self, texts):
        return [list(map(float, v)) for v in self._fn(texts)]


class SentenceTransformerEmbedder(Embedder):
    max_words = 300

    def __init__(self, model: str, batch_size: int = 32):
        from sentence_transformers import SentenceTransformer
        self.name = f"st:{model}"
        self.model_name = model
        self._m = SentenceTransformer(model)
        self.batch_size = batch_size

    def embed_documents(self, texts):
        vecs = self._m.encode(texts, batch_size=self.batch_size, normalize_embeddings=True, show_progress_bar=False)
        return vecs.tolist()

    def embed_query(self, text):
        return self.embed_documents([QUERY_PREFIX.get(self.model_name, "") + text])[0]


class HashEmbedder(Embedder):
    name = "hash"
    max_words = 160
    dim = 256

    def embed_documents(self, texts):
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for tok in re.findall(r"[a-z0-9]+", t.lower()):
                h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
                v[h % self.dim] += 1.0 if (h >> 8) & 1 else -1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


def get_embedder(name: str) -> Embedder:
    if name == "chroma-default":
        return ChromaDefault()
    if name == "hash":
        return HashEmbedder()
    if name.startswith("st:"):
        return SentenceTransformerEmbedder(name[3:])
    raise ValueError(f"unknown embedder: {name}")
