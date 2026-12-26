"""Ingestion: the use-cases for getting documents in, updated and out.

Keeping orchestration here (not in route handlers) means the HTTP layer, the background worker,
the sync job and the eval harness all share exactly the same logic.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib

import structlog

from app.access import UNRESTRICTED, Access
from app.config import Settings
from app.domain import Chunk, Document, DocumentStatus, IngestJob
from app.embeddings import Embedder
from app.guardrails import redact_pii
from app.infra import Cache, JobQueue
from app.ingestion.chunker import chunk_sections
from app.ingestion.parsers import OcrEngine, Section, parse
from app.observability import CHUNKS_INDEXED, INGEST_EVENTS
from app.store.base import Store
from app.versioning import UploadAction

log = structlog.get_logger()
MAX_ATTEMPTS = 3


class IngestionService:
    def __init__(
        self, settings: Settings, store: Store, embedder: Embedder, queue: JobQueue, cache: Cache,
        ocr: OcrEngine | None = None,
    ) -> None:
        self._s = settings
        self._store = store
        self._embedder = embedder
        self._queue = queue
        self._cache = cache
        self._ocr = ocr

    async def submit(
        self,
        tenant_id: str,
        filename: str,
        data: bytes,
        replaces: str | None = None,
        new_document: bool = False,
        access: Access = UNRESTRICTED,
        allowed_groups: list[str] | None = None,
        origin: str = "",
    ) -> tuple[Document, bool]:
        """Register an upload and enqueue it. Returns (document, is_duplicate).

        Re-uploading the newest content is a no-op, which makes client retries safe
        (idempotency), unless its ingestion failed: then it starts a new attempt. Changed
        content under a known filename becomes the document's next version.

        ``origin`` names the outside file that a synced document comes from. Files from different
        origins never count as duplicates: deleting one there must not delete the other here.
        """
        content_hash = hashlib.sha256(origin.encode() + data).hexdigest()
        plan = await self._store.register_upload(
            tenant_id, filename, content_hash, replaces, new_document, access, allowed_groups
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
        doc = await self._store.get_document(job.tenant_id, job.document_id, UNRESTRICTED)
        if doc is None:  # deleted while queued
            raise LookupError(f"document {job.document_id} no longer exists")
        doc.status = DocumentStatus.PROCESSING
        await self._save(doc)

        # In a thread: reading a big file must not hold up everything else in this process.
        parsed = await asyncio.to_thread(
            parse, job.filename, base64.b64decode(job.payload_b64), self._ocr
        )
        sections = parsed.sections
        if self._s.pii_redaction == "all":
            sections = [Section(redact_pii(s.text), s.location) for s in sections]
        pieces = await asyncio.to_thread(
            chunk_sections, sections, self._s.chunk_size_tokens, self._s.chunk_overlap_tokens
        )
        if not pieces:
            # Publishing nothing would silently replace a good version with an empty one.
            raise ValueError(parsed.warning or "No text found in the file")
        doc.warning = parsed.warning
        embeddings = await self._embedder.embed_documents([p.text for p in pieces])
        chunks = [
            Chunk(
                tenant_id=job.tenant_id,
                document_id=doc.id,
                filename=job.filename,
                ordinal=i,
                text=piece.text,
                location=piece.location,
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
        doc = await self._store.get_document(job.tenant_id, job.document_id, UNRESTRICTED)
        if doc:
            doc.status = DocumentStatus.FAILED
            doc.error = str(error)[:500]
            await self._store.update_document(doc)
        log.error("ingest_dead_lettered", document_id=job.document_id, error=str(error))

    async def set_access(
        self, tenant_id: str, document_id: str, allowed_groups: list[str]
    ) -> Document | None:
        doc = await self._store.set_access(tenant_id, document_id, allowed_groups)
        if doc:
            await bump_corpus_version(self._cache, tenant_id)
        return doc

    async def delete(self, tenant_id: str, document_id: str) -> bool:
        deleted = await self._store.delete_document(tenant_id, document_id)
        if deleted:
            await bump_corpus_version(self._cache, tenant_id)
        return deleted


async def bump_corpus_version(cache: Cache, tenant_id: str) -> None:
    """Invalidate every cached answer for a tenant in O(1): the version is part of
    the cache key, so bumping it orphans old entries (they expire via TTL)."""
    await cache.incr(f"corpus_version:{tenant_id}")
