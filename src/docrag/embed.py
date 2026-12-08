"""Lightweight CPU-first local embeddings via fastembed (ONNX Runtime)."""

from __future__ import annotations

from functools import lru_cache
from typing import Sequence

DEFAULT_EMBED_MODEL = "BAAI/bge-small-en-v1.5"


class Embedder:
    """Thin wrapper around fastembed.TextEmbedding."""

    def __init__(self, model_name: str = DEFAULT_EMBED_MODEL, threads: int = 8) -> None:
        from fastembed import TextEmbedding

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name, threads=threads)
        # Probe dimension once
        sample = next(self._model.embed(["probe"]))
        self.dim = int(len(sample))

    def embed_passages(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        if not texts:
            return []
        return [vec.tolist() for vec in self._model.embed(list(texts), batch_size=batch_size)]

    def embed_query(self, query: str) -> list[float]:
        # BGE models perform slightly better with query_embed if available
        if hasattr(self._model, "query_embed"):
            return next(self._model.query_embed([query])).tolist()
        return next(self._model.embed([query])).tolist()


@lru_cache(maxsize=2)
def get_embedder(model_name: str = DEFAULT_EMBED_MODEL) -> Embedder:
    return Embedder(model_name=model_name)
