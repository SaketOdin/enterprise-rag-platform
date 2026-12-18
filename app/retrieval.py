"""Hybrid retrieval: dense vectors + sparse keywords, fused with Reciprocal Rank Fusion.

Why hybrid? Dense embeddings capture meaning ("annual leave" ~ "vacation days") but
miss exact identifiers (error codes, SKUs, policy numbers). BM25 / full-text search
nails exact terms but misses paraphrase. RRF combines the two *rankings* without
needing their scores to be on the same scale:

    rrf(d) = sum over rankers r of 1 / (k + rank_r(d))
"""

from __future__ import annotations

import asyncio

from app.domain import Chunk, ScoredChunk
from app.embeddings import Embedder
from app.store.base import Store


def reciprocal_rank_fusion(
    vector_hits: list[tuple[Chunk, float]],
    keyword_hits: list[tuple[Chunk, float]],
    k: int = 60,
) -> list[ScoredChunk]:
    fused: dict[str, ScoredChunk] = {}
    for rank, (chunk, _) in enumerate(vector_hits, start=1):
        entry = fused.setdefault(chunk.id, ScoredChunk(chunk=chunk, score=0.0))
        entry.score += 1.0 / (k + rank)
        entry.vector_rank = rank
    for rank, (chunk, _) in enumerate(keyword_hits, start=1):
        entry = fused.setdefault(chunk.id, ScoredChunk(chunk=chunk, score=0.0))
        entry.score += 1.0 / (k + rank)
        entry.keyword_rank = rank
    return sorted(fused.values(), key=lambda s: s.score, reverse=True)


class HybridRetriever:
    def __init__(
        self, store: Store, embedder: Embedder, candidates: int = 30, rrf_k: int = 60
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._candidates = candidates
        self._rrf_k = rrf_k

    async def retrieve(self, tenant_id: str, query: str, top_k: int) -> list[ScoredChunk]:
        embedding = await self._embedder.embed_query(query)
        # Both searches are independent I/O - run them concurrently.
        vector_hits, keyword_hits = await asyncio.gather(
            self._store.vector_search(tenant_id, embedding, self._candidates),
            self._store.keyword_search(tenant_id, query, self._candidates),
        )
        fused = reciprocal_rank_fusion(vector_hits, keyword_hits, self._rrf_k)
        return _dedupe_adjacent(fused)[:top_k]


def _dedupe_adjacent(results: list[ScoredChunk]) -> list[ScoredChunk]:
    """Drop near-duplicate chunks (identical text) so the context window isn't wasted."""
    seen: set[str] = set()
    out: list[ScoredChunk] = []
    for r in results:
        key = r.chunk.text.strip()[:200]
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out
