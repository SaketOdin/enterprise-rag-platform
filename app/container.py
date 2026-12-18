"""Composition root: builds concrete adapters from settings (dependency injection)."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

from app.config import Settings
from app.embeddings import Embedder, HashingEmbedder, VoyageEmbedder
from app.infra import (
    Cache,
    JobQueue,
    MemoryCache,
    MemoryQueue,
    MemoryTokenBucket,
    RateLimiter,
    RedisCache,
    RedisStreamQueue,
    RedisTokenBucket,
)
from app.llm import ClaudeGenerator, FakeGenerator, Generator
from app.retrieval import HybridRetriever
from app.services import IngestionService, QueryService
from app.store.base import Store
from app.store.memory import MemoryStore
from app.store.postgres import PostgresStore


@dataclass
class Container:
    settings: Settings
    store: Store
    cache: Cache
    queue: JobQueue
    limiter: RateLimiter
    embedder: Embedder
    generator: Generator
    ingestion: IngestionService
    query: QueryService
    redis: Redis | None = None

    async def start(self) -> None:
        await self.store.start()

    async def close(self) -> None:
        await self.store.close()
        if self.redis is not None:
            await self.redis.aclose()


def build_container(settings: Settings) -> Container:
    needs_redis = "redis" in (settings.cache_backend, settings.queue_backend)
    redis = Redis.from_url(settings.redis_url) if needs_redis else None

    store: Store = (
        PostgresStore(settings.database_url, settings.embedding_dim)
        if settings.vector_backend == "postgres"
        else MemoryStore()
    )
    cache: Cache = RedisCache(redis) if settings.cache_backend == "redis" and redis else MemoryCache()
    limiter: RateLimiter = (
        RedisTokenBucket(redis, settings.rate_limit_per_minute)
        if settings.cache_backend == "redis" and redis
        else MemoryTokenBucket(settings.rate_limit_per_minute)
    )
    queue: JobQueue = (
        RedisStreamQueue(redis) if settings.queue_backend == "redis" and redis else MemoryQueue()
    )

    embedder: Embedder
    if settings.embedding_provider == "voyage":
        if not settings.voyage_api_key:
            raise ValueError("RAG_VOYAGE_API_KEY is required for the voyage embedding provider")
        embedder = VoyageEmbedder(settings.voyage_api_key, settings.voyage_model, settings.embedding_dim)
    else:
        embedder = HashingEmbedder(settings.embedding_dim)

    generator: Generator = (
        ClaudeGenerator(settings.claude_model, settings.claude_effort, settings.claude_max_tokens)
        if settings.llm_provider == "claude"
        else FakeGenerator()
    )

    retriever = HybridRetriever(store, embedder, settings.retrieval_candidates, settings.rrf_k)
    return Container(
        settings=settings,
        store=store,
        cache=cache,
        queue=queue,
        limiter=limiter,
        embedder=embedder,
        generator=generator,
        ingestion=IngestionService(settings, store, embedder, queue, cache),
        query=QueryService(settings, retriever, generator, cache),
        redis=redis,
    )
