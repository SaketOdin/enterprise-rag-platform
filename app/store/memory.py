"""In-process store: brute-force cosine search + BM25. For tests and demos."""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter

from app.domain import Chunk, Document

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

    async def upsert_document(self, doc: Document) -> None:
        self._docs[doc.id] = doc.model_copy()

    async def update_document(self, doc: Document) -> bool:
        if doc.id not in self._docs:
            return False
        self._docs[doc.id] = doc.model_copy()
        return True

    async def get_document(self, tenant_id: str, document_id: str) -> Document | None:
        doc = self._docs.get(document_id)
        return doc.model_copy() if doc and doc.tenant_id == tenant_id else None

    async def find_document_by_hash(self, tenant_id: str, content_hash: str) -> Document | None:
        for doc in self._docs.values():
            if doc.tenant_id == tenant_id and doc.content_hash == content_hash:
                return doc.model_copy()
        return None

    async def list_documents(self, tenant_id: str, limit: int = 100) -> list[Document]:
        docs = [d for d in self._docs.values() if d.tenant_id == tenant_id]
        return sorted(docs, key=lambda d: d.created_at, reverse=True)[:limit]

    async def delete_document(self, tenant_id: str, document_id: str) -> bool:
        async with self._lock:
            doc = self._docs.get(document_id)
            if not doc or doc.tenant_id != tenant_id:
                return False
            del self._docs[document_id]
            self._chunks.pop(document_id, None)
            return True

    async def replace_chunks(self, tenant_id: str, document_id: str, chunks: list[Chunk]) -> None:
        async with self._lock:
            if document_id not in self._docs:
                raise LookupError(f"document {document_id} no longer exists")
            self._chunks[document_id] = [c for c in chunks if c.tenant_id == tenant_id]

    def _tenant_chunks(self, tenant_id: str) -> list[Chunk]:
        return [
            c
            for doc_id, chunks in self._chunks.items()
            if (d := self._docs.get(doc_id)) and d.tenant_id == tenant_id
            for c in chunks
        ]

    async def vector_search(
        self, tenant_id: str, embedding: list[float], k: int
    ) -> list[tuple[Chunk, float]]:
        scored = [
            (c, sum(a * b for a, b in zip(embedding, c.embedding or [], strict=False)))
            for c in self._tenant_chunks(tenant_id)
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:k]

    async def keyword_search(self, tenant_id: str, query: str, k: int) -> list[tuple[Chunk, float]]:
        chunks = self._tenant_chunks(tenant_id)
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
