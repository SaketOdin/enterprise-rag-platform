"""In-process store: brute-force cosine search + BM25. For tests and demos."""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter

from app.access import UNRESTRICTED, Access, can_read
from app.domain import Chunk, Document, DocumentStatus
from app.versioning import UploadAction, UploadPlan, plan_upload

_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


class MemoryStore:
    def __init__(self) -> None:
        self._docs: dict[str, Document] = {}
        self._chunks: dict[str, list[Chunk]] = {}  # document_id -> chunks
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ping(self) -> bool:
        return True

    def _family(self, tenant_id: str, family_id: str) -> list[Document]:
        return [d for d in self._docs.values() if d.tenant_id == tenant_id and d.family_id == family_id]

    async def register_upload(
        self,
        tenant_id: str,
        filename: str,
        content_hash: str,
        replaces: str | None = None,
        new_document: bool = False,
        access: Access = UNRESTRICTED,
        allowed_groups: list[str] | None = None,
    ) -> UploadPlan:
        async with self._lock:
            mine = [d.model_copy() for d in self._docs.values() if d.tenant_id == tenant_id]
            plan = plan_upload(
                mine, tenant_id, filename, content_hash, replaces, new_document, access, allowed_groups
            )
            if plan.action is not UploadAction.DUPLICATE:
                self._docs[plan.document.id] = plan.document.model_copy()
            return plan

    async def update_document(self, doc: Document) -> bool:
        stored = self._docs.get(doc.id)
        if stored is None:
            return False
        # Only these fields: which version is current may have changed since the caller read it.
        stored.status, stored.chunk_count, stored.error = doc.status, doc.chunk_count, doc.error
        stored.warning = doc.warning
        return True

    async def get_document(
        self, tenant_id: str, document_id: str, access: Access
    ) -> Document | None:
        doc = self._docs.get(document_id)
        return doc.model_copy() if doc and doc.tenant_id == tenant_id and can_read(doc, access) else None

    async def list_versions(self, tenant_id: str, document_id: str) -> list[Document]:
        doc = await self.get_document(tenant_id, document_id, UNRESTRICTED)
        if doc is None:
            return []
        versions = sorted(self._family(tenant_id, doc.family_id), key=lambda d: d.version, reverse=True)
        return [d.model_copy() for d in versions]

    async def get_chunks(self, tenant_id: str, document_id: str) -> list[Chunk]:
        if await self.get_document(tenant_id, document_id, UNRESTRICTED) is None:
            return []
        return sorted(self._chunks.get(document_id, []), key=lambda c: c.ordinal)

    async def list_documents(
        self, tenant_id: str, access: Access, limit: int = 100
    ) -> list[Document]:
        docs = [d for d in self._docs.values() if d.tenant_id == tenant_id and can_read(d, access)]
        current = {d.family_id: d.version for d in docs if d.is_current}
        docs = [d.model_copy() for d in docs if d.version >= current.get(d.family_id, 0)]
        return sorted(docs, key=lambda d: d.created_at, reverse=True)[:limit]

    async def set_access(
        self, tenant_id: str, document_id: str, allowed_groups: list[str]
    ) -> Document | None:
        async with self._lock:
            doc = self._docs.get(document_id)
            if not doc or doc.tenant_id != tenant_id:
                return None
            for d in self._family(tenant_id, doc.family_id):
                d.allowed_groups = list(allowed_groups)
            return doc.model_copy()

    async def delete_document(self, tenant_id: str, document_id: str) -> bool:
        async with self._lock:
            doc = self._docs.get(document_id)
            if not doc or doc.tenant_id != tenant_id:
                return False
            for d in self._family(tenant_id, doc.family_id) if doc.is_current else [doc]:
                del self._docs[d.id]
                self._chunks.pop(d.id, None)
            return True

    async def publish(self, doc: Document, chunks: list[Chunk]) -> Document:
        async with self._lock:
            stored = self._docs.get(doc.id)
            if stored is None or stored.tenant_id != doc.tenant_id:
                raise LookupError(f"document {doc.id} no longer exists")
            self._chunks[doc.id] = [c for c in chunks if c.tenant_id == doc.tenant_id]
            stored.status, stored.chunk_count, stored.error = DocumentStatus.READY, len(chunks), None
            stored.warning = doc.warning
            family = self._family(doc.tenant_id, stored.family_id)
            if not any(d.is_current and d.version > stored.version for d in family):
                for d in family:
                    d.is_current = d.id == stored.id
            return stored.model_copy()

    def _searchable(self, tenant_id: str, access: Access) -> list[Chunk]:
        return [
            c
            for doc_id, chunks in self._chunks.items()
            if (d := self._docs.get(doc_id))
            and d.tenant_id == tenant_id and d.is_current and can_read(d, access)
            for c in chunks
        ]

    async def vector_search(
        self, tenant_id: str, embedding: list[float], k: int, access: Access
    ) -> list[tuple[Chunk, float]]:
        scored = [
            (c, sum(a * b for a, b in zip(embedding, c.embedding or [], strict=False)))
            for c in self._searchable(tenant_id, access)
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:k]

    async def keyword_search(
        self, tenant_id: str, query: str, k: int, access: Access
    ) -> list[tuple[Chunk, float]]:
        chunks = self._searchable(tenant_id, access)
        if not chunks:
            return []
        q_terms = set(_tokens(query))
        docs = [Counter(_tokens(c.text)) for c in chunks]
        n = len(docs)
        avgdl = sum(sum(d.values()) for d in docs) / n
        df = Counter(t for d in docs for t in q_terms if t in d)
        k1, b = 1.5, 0.75
        scored: list[tuple[Chunk, float]] = []
        for chunk, tf in zip(chunks, docs, strict=True):
            dl = sum(tf.values())
            score = 0.0
            for term in q_terms:
                if term not in tf:
                    continue
                idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
                score += idf * tf[term] * (k1 + 1) / (tf[term] + k1 * (1 - b + b * dl / avgdl))
            if score > 0:
                scored.append((chunk, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:k]
