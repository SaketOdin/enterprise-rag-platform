"""Hybrid retrieval: dense vectors + sparse keywords, fused with Reciprocal Rank Fusion.

Why hybrid? Dense embeddings capture meaning ("annual leave" ~ "vacation days") but
miss exact identifiers (error codes, SKUs, policy numbers). BM25 / full-text search
nails exact terms but misses paraphrase. RRF combines the two *rankings* without
needing their scores to be on the same scale:

    rrf(d) = sum over rankers r of 1 / (k + rank_r(d))
"""

from __future__ import annotations

import asyncio

import structlog

from app.access import Access
from app.domain import Chunk, ScoredChunk
from app.embeddings import Embedder
from app.observability import RERANK_FAILURES
from app.rerank import Reranker
from app.store.base import Store

log = structlog.get_logger()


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
        self, store: Store, embedder: Embedder, candidates: int = 30, rrf_k: int = 60,
        reranker: Reranker | None = None, min_relevance: float | None = None,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._candidates = candidates
        self._rrf_k = rrf_k
        self._reranker = reranker
        self._min_relevance = (
            min_relevance if min_relevance is not None
            else reranker.default_min_relevance if reranker else 0.0
        )

    async def retrieve(
        self, tenant_id: str, query: str, top_k: int, access: Access
    ) -> list[ScoredChunk]:
        embedding = await self._embedder.embed_query(query)
        # Both searches are independent I/O - run them concurrently.
        vector_hits, keyword_hits = await asyncio.gather(
            self._store.vector_search(tenant_id, embedding, self._candidates, access),
            self._store.keyword_search(tenant_id, query, self._candidates, access),
        )
        fused = _dedupe_adjacent(reciprocal_rank_fusion(vector_hits, keyword_hits, self._rrf_k))
        return (await self._rerank(query, fused[: self._candidates]))[:top_k]

    async def _rerank(self, query: str, results: list[ScoredChunk]) -> list[ScoredChunk]:
        """Best first, without chunks below the relevance cut-off."""
        if self._reranker is None or not results:
            return results
        try:
            scores = await self._reranker.score(query, [r.chunk.text for r in results])
        except Exception as exc:
            # A reranker outage should make answers a little worse, not stop them.
            RERANK_FAILURES.inc()
            log.warning("rerank_failed", error=repr(exc)[:200])
            return results
        for result, score in zip(results, scores, strict=True):
            result.relevance = score
        kept = [r for r in results if (r.relevance or 0.0) >= self._min_relevance]
        # The sort is stable: equal scores keep the order search gave them.
        return sorted(kept, key=lambda r: r.relevance or 0.0, reverse=True)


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
