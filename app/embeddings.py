"""Embedding providers behind one interface.

* ``HashingEmbedder`` - deterministic feature-hashing embedder. No network, no
  model download: used for tests, CI and offline demos.
* ``VoyageEmbedder`` - production embeddings via the Voyage AI REST API
  (Anthropic's recommended embeddings partner).
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

import httpx

_TOKEN = re.compile(r"[a-z0-9]+")


class Embedder(Protocol):
    dim: int

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class HashingEmbedder:
    """Signed feature hashing over unigrams + bigrams, L2-normalised."""

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim

    def _embed(self, text: str) -> list[float]:
        tokens = _TOKEN.findall(text.lower())
        features = tokens + [f"{a}_{b}" for a, b in zip(tokens, tokens[1:], strict=False)]
        vec = [0.0] * self.dim
        for feat in features:
            h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "big")
            vec[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        return _normalize(vec)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class VoyageEmbedder:
    URL = "https://api.voyageai.com/v1/embeddings"
    BATCH = 128

    def __init__(self, api_key: str, model: str, dim: int = 1024) -> None:
        self.dim = dim
        self._model = model
        self._client = httpx.AsyncClient(
            timeout=30.0, headers={"Authorization": f"Bearer {api_key}"}
        )

    async def _call(self, texts: list[str], input_type: str) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            resp = await self._client.post(
                self.URL,
                json={
                    "model": self._model,
                    "input": texts[i : i + self.BATCH],
                    "input_type": input_type,
                    "output_dimension": self.dim,
                },
            )
            resp.raise_for_status()
            out.extend(item["embedding"] for item in resp.json()["data"])
        return out

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._call(texts, "document")

    async def embed_query(self, text: str) -> list[float]:
        return (await self._call([text], "query"))[0]
