"""Storage port. Every method is tenant-scoped: tenant isolation is enforced at the
storage boundary, not left to callers."""

from __future__ import annotations

from typing import Protocol

from app.domain import Chunk, Document
from app.versioning import UploadPlan


class Store(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> bool: ...

    async def register_upload(
        self,
        tenant_id: str,
        filename: str,
        content_hash: str,
        replaces: str | None = None,
        new_document: bool = False,
    ) -> UploadPlan:
        """Apply ``versioning.plan_upload`` and save its document, as one atomic step."""
        ...

    async def update_document(self, doc: Document) -> bool:
        """Save status, chunk count and error of an existing document. False if it was deleted."""
        ...

    async def get_document(self, tenant_id: str, document_id: str) -> Document | None: ...
    async def list_versions(self, tenant_id: str, document_id: str) -> list[Document]:
        """Every version of the document that ``document_id`` belongs to, newest first."""
        ...

    async def get_chunks(self, tenant_id: str, document_id: str) -> list[Chunk]: ...
    async def list_documents(self, tenant_id: str, limit: int = 100) -> list[Document]:
        """Newest first, without versions that a newer one has replaced."""
        ...

    async def delete_document(self, tenant_id: str, document_id: str) -> bool:
        """Deleting the current version deletes the whole document with its history, so old
        content never comes back into search. Any other version is deleted on its own."""
        ...

    async def publish(self, doc: Document, chunks: list[Chunk]) -> Document:
        """Atomically store the chunks, mark the version ready and make it current, unless a
        newer version already is. Safe to repeat. ``LookupError`` if the document was deleted."""
        ...

    async def vector_search(
        self, tenant_id: str, embedding: list[float], k: int
    ) -> list[tuple[Chunk, float]]: ...

    async def keyword_search(self, tenant_id: str, query: str, k: int) -> list[tuple[Chunk, float]]: ...
