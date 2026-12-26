"""Application services: the use-cases the API and worker call.

Keeping orchestration here (not in route handlers) means the HTTP layer, the
background worker and the eval harness all share exactly the same logic.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections.abc import AsyncIterator

import structlog

from app.config import Settings
from app.domain import (
    Chunk,
    Citation,
    Document,
    DocumentStatus,
    IngestJob,
    QueryResponse,
    ScoredChunk,
)
from app.embeddings import Embedder
from app.guardrails import check_prompt_injection
from app.infra import Cache, JobQueue
from app.ingestion.chunker import chunk_text
from app.ingestion.parsers import parse
from app.llm import NO_CONTEXT_ANSWER, Generator
from app.observability import (
    CACHE_EVENTS,
    CHUNKS_INDEXED,
    GENERATION_LATENCY,
    INGEST_EVENTS,
    RETRIEVAL_LATENCY,
)
from app.retrieval import HybridRetriever
from app.store.base import Store
from app.versioning import UploadAction

log = structlog.get_logger()
MAX_ATTEMPTS = 3


class IngestionService:
    def __init__(
        self, settings: Settings, store: Store, embedder: Embedder, queue: JobQueue, cache: Cache
    ) -> None:
        self._s = settings
        self._store = store
        self._embedder = embedder
        self._queue = queue
        self._cache = cache

    async def submit(
        self,
        tenant_id: str,
        filename: str,
        data: bytes,
        replaces: str | None = None,
        new_document: bool = False,
    ) -> tuple[Document, bool]:
        """Register an upload and enqueue it. Returns (document, is_duplicate).

        Re-uploading the newest content is a no-op, which makes client retries safe
        (idempotency), unless its ingestion failed: then it starts a new attempt. Changed
        content under a known filename becomes the document's next version.
        """
        content_hash = hashlib.sha256(data).hexdigest()
        plan = await self._store.register_upload(
            tenant_id, filename, content_hash, replaces, new_document
        )
        doc = plan.document
        if plan.action is UploadAction.DUPLICATE:
            return doc, True
        await self._queue.enqueue(
            IngestJob(
                document_id=doc.id,
                tenant_id=tenant_id,
                filename=filename,
                payload_b64=base64.b64encode(data).decode(),
            )
        )
        return doc, False

    async def process(self, job: IngestJob) -> Document:
        """Parse -> chunk -> embed -> publish. Safe to retry: publishing is atomic, and until
        then search keeps using the previous version."""
        doc = await self._store.get_document(job.tenant_id, job.document_id)
        if doc is None:  # deleted while queued
            raise LookupError(f"document {job.document_id} no longer exists")
        doc.status = DocumentStatus.PROCESSING
        await self._save(doc)

        text = parse(job.filename, base64.b64decode(job.payload_b64))
        pieces = chunk_text(text, self._s.chunk_size_tokens, self._s.chunk_overlap_tokens)
        if not pieces:
            # Publishing nothing would silently replace a good version with an empty one.
            raise ValueError("No text found in the file (a scanned PDF needs OCR first)")
        embeddings = await self._embedder.embed_documents(pieces)
        chunks = [
            Chunk(
                tenant_id=job.tenant_id,
                document_id=doc.id,
                filename=job.filename,
                ordinal=i,
                text=piece,
                embedding=emb,
            )
            for i, (piece, emb) in enumerate(zip(pieces, embeddings, strict=True))
        ]
        doc = await self._store.publish(doc, chunks)
        await bump_corpus_version(self._cache, job.tenant_id)
        CHUNKS_INDEXED.inc(len(chunks))
        INGEST_EVENTS.labels("success").inc()
        log.info(
            "document_indexed", document_id=doc.id, tenant=job.tenant_id, chunks=len(chunks),
            version=doc.version, is_current=doc.is_current,
        )
        return doc

    async def _save(self, doc: Document) -> None:
        """Never re-creates the row: a document deleted while it was processed stays deleted."""
        if not await self._store.update_document(doc):
            raise LookupError(f"document {doc.id} no longer exists")

    async def handle_failure(self, job: IngestJob, error: Exception) -> None:
        INGEST_EVENTS.labels("failure").inc()
        job.attempt += 1
        if job.attempt < MAX_ATTEMPTS and not isinstance(error, ValueError | LookupError):
            log.warning("ingest_retry", document_id=job.document_id, attempt=job.attempt)
            await self._queue.enqueue(job)
            return
        await self._queue.dead_letter(job, repr(error))
        doc = await self._store.get_document(job.tenant_id, job.document_id)
        if doc:
            doc.status = DocumentStatus.FAILED
            doc.error = str(error)[:500]
            await self._store.update_document(doc)
        log.error("ingest_dead_lettered", document_id=job.document_id, error=str(error))

    async def delete(self, tenant_id: str, document_id: str) -> bool:
        deleted = await self._store.delete_document(tenant_id, document_id)
        if deleted:
            await bump_corpus_version(self._cache, tenant_id)
        return deleted


async def bump_corpus_version(cache: Cache, tenant_id: str) -> None:
    """Invalidate every cached answer for a tenant in O(1): the version is part of
    the cache key, so bumping it orphans old entries (they expire via TTL)."""
    await cache.incr(f"corpus_version:{tenant_id}")


class QueryService:
    def __init__(
        self, settings: Settings, retriever: HybridRetriever, generator: Generator, cache: Cache
    ) -> None:
        self._s = settings
        self._retriever = retriever
        self._generator = generator
        self._cache = cache

    async def _cache_key(self, tenant_id: str, question: str, top_k: int) -> str:
        version = await self._cache.get(f"corpus_version:{tenant_id}") or "0"
        normalized = " ".join(question.lower().split())
        digest = hashlib.sha256(f"{normalized}|{top_k}|{self._generator.model}".encode()).hexdigest()
        return f"answer:{tenant_id}:v{version}:{digest}"

    async def retrieve(self, tenant_id: str, question: str, top_k: int) -> list[ScoredChunk]:
        with RETRIEVAL_LATENCY.time():
            results = await self._retriever.retrieve(tenant_id, question, top_k)
        return [r for r in results if r.score >= self._s.min_relevance]

    async def answer(self, tenant_id: str, question: str, top_k: int | None = None) -> QueryResponse:
        check_prompt_injection(question)
        start = time.perf_counter()
        k = top_k or self._s.retrieval_top_k
        key = await self._cache_key(tenant_id, question, k)
        if cached := await self._cache.get(key):
            CACHE_EVENTS.labels("hit").inc()
            resp = QueryResponse.model_validate_json(cached)
            resp.cached = True
            resp.latency_ms = int((time.perf_counter() - start) * 1000)
            return resp
        CACHE_EVENTS.labels("miss").inc()

        contexts = await self.retrieve(tenant_id, question, k)
        with GENERATION_LATENCY.time():
            if contexts:
                answer = "".join([t async for t in self._generator.stream(question, contexts)])
            else:
                answer = NO_CONTEXT_ANSWER
        resp = QueryResponse(
            answer=answer.strip(),
            citations=to_citations(contexts),
            model=self._generator.model,
            latency_ms=int((time.perf_counter() - start) * 1000),
        )
        await self._cache.set(key, resp.model_dump_json(), self._s.answer_cache_ttl_seconds)
        return resp

    async def answer_stream(
        self, tenant_id: str, question: str, top_k: int | None = None
    ) -> AsyncIterator[str]:
        """Server-Sent Events: citations first, then answer tokens, then a done event.
        Streaming cuts *perceived* latency - the first token arrives in ~1s instead
        of waiting for the full answer."""
        check_prompt_injection(question)
        contexts = await self.retrieve(tenant_id, question, top_k or self._s.retrieval_top_k)
        citations = [c.model_dump() for c in to_citations(contexts)]
        yield _sse("citations", json.dumps(citations))
        if not contexts:
            yield _sse("token", json.dumps(NO_CONTEXT_ANSWER))
        else:
            async for token in self._generator.stream(question, contexts):
                yield _sse("token", json.dumps(token))
        yield _sse("done", json.dumps({"model": self._generator.model}))


def to_citations(contexts: list[ScoredChunk]) -> list[Citation]:
    return [
        Citation(
            index=i,
            document_id=c.chunk.document_id,
            filename=c.chunk.filename,
            chunk_id=c.chunk.id,
            snippet=c.chunk.text[:240],
            score=round(c.score, 5),
        )
        for i, c in enumerate(contexts, start=1)
    ]


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"
