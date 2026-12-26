"""PostgreSQL + pgvector store.

* Vectors: HNSW index with cosine distance (``vector_cosine_ops``).
* Keywords: generated ``tsvector`` column with a GIN index, ranked by ``ts_rank_cd``.
* Isolation: every query filters on ``tenant_id``. ``migrations/001_init.sql`` also defines
  Row-Level Security policies, but they are NOT active here: this store connects as the table
  owner, which Postgres exempts, and does not set ``app.tenant_id``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg

from app.domain import Chunk, Document, DocumentStatus
from app.versioning import UploadAction, UploadPlan, plan_upload

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
MIGRATION_LOCK = 7_240_001  # any fixed number: one process migrates at a time


def _vec(embedding: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in embedding) + "]"


def _row_to_doc(r: asyncpg.Record) -> Document:
    return Document(
        id=r["id"],
        tenant_id=r["tenant_id"],
        filename=r["filename"],
        content_hash=r["content_hash"],
        status=DocumentStatus(r["status"]),
        chunk_count=r["chunk_count"],
        error=r["error"],
        created_at=r["created_at"],
        family_id=r["family_id"],
        version=r["version"],
        is_current=r["is_current"],
    )


def _row_to_chunk(r: asyncpg.Record) -> Chunk:
    return Chunk(
        id=r["id"],
        tenant_id=r["tenant_id"],
        document_id=r["document_id"],
        filename=r["filename"],
        ordinal=r["ordinal"],
        text=r["text"],
    )


class PostgresStore:
    def __init__(self, dsn: str, embedding_dim: int) -> None:
        self._dsn = dsn
        self._dim = embedding_dim
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PostgresStore.start() was not called")
        return self._pool

    async def start(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=2, max_size=20)
        async with self.pool.acquire() as conn, conn.transaction():
            # API and workers start together; without the lock their DDL can deadlock.
            await conn.execute("SELECT pg_advisory_xact_lock($1)", MIGRATION_LOCK)
            for path in sorted(MIGRATIONS.glob("*.sql")):
                sql = path.read_text(encoding="utf-8")
                await conn.execute(sql.replace("{{DIM}}", str(self._dim)))

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def ping(self) -> bool:
        try:
            return await self.pool.fetchval("SELECT 1") == 1
        except Exception:
            return False

    async def register_upload(
        self,
        tenant_id: str,
        filename: str,
        content_hash: str,
        replaces: str | None = None,
        new_document: bool = False,
    ) -> UploadPlan:
        async with self.pool.acquire() as conn, conn.transaction():
            # One registration per tenant at a time, so that two uploads of the same file
            # can't both become version 2 (or both start a new document).
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", tenant_id)
            rows = await conn.fetch(
                """
                SELECT * FROM documents WHERE tenant_id=$1 AND family_id IN (
                    SELECT family_id FROM documents
                    WHERE tenant_id=$1 AND (filename=$2 OR content_hash=$3 OR id=$4))
                """,
                tenant_id, filename, content_hash, replaces,
            )
            related = [_row_to_doc(r) for r in rows]
            plan = plan_upload(related, tenant_id, filename, content_hash, replaces, new_document)
            doc = plan.document
            if plan.action is UploadAction.CREATE:
                await conn.execute(
                    """
                    INSERT INTO documents (id, tenant_id, filename, content_hash, status,
                                           created_at, family_id, version)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                    """,
                    doc.id, tenant_id, filename, content_hash, doc.status.value,
                    doc.created_at, doc.family_id, doc.version,
                )
            elif plan.action is UploadAction.RETRY:
                await conn.execute(
                    "UPDATE documents SET status=$3, error=NULL WHERE tenant_id=$1 AND id=$2",
                    tenant_id, doc.id, doc.status.value,
                )
            return plan

    async def update_document(self, doc: Document) -> bool:
        result = await self.pool.execute(
            """
            UPDATE documents SET status=$3, chunk_count=$4, error=$5
            WHERE tenant_id=$1 AND id=$2
            """,
            doc.tenant_id, doc.id, doc.status.value, doc.chunk_count, doc.error,
        )
        return result.endswith("1")

    async def get_document(self, tenant_id: str, document_id: str) -> Document | None:
        r = await self.pool.fetchrow(
            "SELECT * FROM documents WHERE tenant_id=$1 AND id=$2", tenant_id, document_id
        )
        return _row_to_doc(r) if r else None

    async def list_versions(self, tenant_id: str, document_id: str) -> list[Document]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM documents WHERE tenant_id=$1 AND family_id =
                (SELECT family_id FROM documents WHERE tenant_id=$1 AND id=$2)
            ORDER BY version DESC
            """,
            tenant_id, document_id,
        )
        return [_row_to_doc(r) for r in rows]

    async def get_chunks(self, tenant_id: str, document_id: str) -> list[Chunk]:
        rows = await self.pool.fetch(
            "SELECT * FROM chunks WHERE tenant_id=$1 AND document_id=$2 ORDER BY ordinal",
            tenant_id, document_id,
        )
        return [_row_to_chunk(r) for r in rows]

    async def list_documents(self, tenant_id: str, limit: int = 100) -> list[Document]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM documents d WHERE tenant_id=$1 AND NOT EXISTS (
                SELECT 1 FROM documents c WHERE c.tenant_id=d.tenant_id
                AND c.family_id=d.family_id AND c.is_current AND c.version > d.version)
            ORDER BY created_at DESC LIMIT $2
            """,
            tenant_id, limit,
        )
        return [_row_to_doc(r) for r in rows]

    @staticmethod
    async def _lock_family(conn: Any, tenant_id: str, document_id: str) -> list[Document]:
        """Lock the whole document, so that publish and delete take turns, and read its versions."""
        family_id = await conn.fetchval(
            "SELECT family_id FROM documents WHERE tenant_id=$1 AND id=$2", tenant_id, document_id
        )
        if family_id is None:
            return []
        # Row locks alone would miss a version added while we wait for them. Reading in a new
        # statement, after the lock, sees everything the previous holder committed.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", family_id)
        rows = await conn.fetch(
            "SELECT * FROM documents WHERE tenant_id=$1 AND family_id=$2 ORDER BY version FOR UPDATE",
            tenant_id, family_id,
        )
        return [_row_to_doc(r) for r in rows]

    async def delete_document(self, tenant_id: str, document_id: str) -> bool:
        async with self.pool.acquire() as conn, conn.transaction():
            family = await self._lock_family(conn, tenant_id, document_id)
            doc = next((d for d in family if d.id == document_id), None)
            if doc is None:
                return False
            if doc.is_current:
                await conn.execute(
                    "DELETE FROM documents WHERE tenant_id=$1 AND family_id=$2",
                    tenant_id, doc.family_id,
                )
            else:
                await conn.execute(
                    "DELETE FROM documents WHERE tenant_id=$1 AND id=$2", tenant_id, document_id
                )
            return True

    async def publish(self, doc: Document, chunks: list[Chunk]) -> Document:
        tenant_id = doc.tenant_id
        async with self.pool.acquire() as conn, conn.transaction():
            family = await self._lock_family(conn, tenant_id, doc.id)
            stored = next((d for d in family if d.id == doc.id), None)
            if stored is None:
                raise LookupError(f"document {doc.id} no longer exists")
            current = next((d for d in family if d.is_current), None)
            stored.is_current = current is None or current.version <= stored.version
            if stored.is_current and current and current.id != stored.id:
                await conn.execute(
                    "UPDATE documents SET is_current=false WHERE tenant_id=$1 AND id=$2",
                    tenant_id, current.id,
                )
                await conn.execute(
                    "UPDATE chunks SET is_current=false WHERE tenant_id=$1 AND document_id=$2",
                    tenant_id, current.id,
                )
            stored.status, stored.chunk_count, stored.error = DocumentStatus.READY, len(chunks), None
            await conn.execute(
                """
                UPDATE documents SET status=$3, chunk_count=$4, error=NULL, is_current=$5
                WHERE tenant_id=$1 AND id=$2
                """,
                tenant_id, stored.id, stored.status.value, stored.chunk_count, stored.is_current,
            )
            await conn.execute(
                "DELETE FROM chunks WHERE tenant_id=$1 AND document_id=$2", tenant_id, stored.id
            )
            await conn.executemany(
                """
                INSERT INTO chunks (id, tenant_id, document_id, filename, ordinal, text,
                                    embedding, is_current)
                VALUES ($1,$2,$3,$4,$5,$6,$7::vector,$8)
                """,
                [
                    (c.id, tenant_id, stored.id, c.filename, c.ordinal, c.text,
                     _vec(c.embedding or []), stored.is_current)
                    for c in chunks
                ],
            )
            return stored

    async def vector_search(
        self, tenant_id: str, embedding: list[float], k: int
    ) -> list[tuple[Chunk, float]]:
        rows = await self.pool.fetch(
            """
            SELECT *, 1 - (embedding <=> $2::vector) AS score
            FROM chunks WHERE tenant_id=$1 AND is_current
            ORDER BY embedding <=> $2::vector LIMIT $3
            """,
            tenant_id, _vec(embedding), k,
        )
        return [(_row_to_chunk(r), float(r["score"])) for r in rows]

    async def keyword_search(self, tenant_id: str, query: str, k: int) -> list[tuple[Chunk, float]]:
        rows = await self.pool.fetch(
            """
            SELECT *, ts_rank_cd(tsv, q) AS score
            FROM chunks, websearch_to_tsquery('english', $2) q
            WHERE tenant_id=$1 AND is_current AND tsv @@ q
            ORDER BY score DESC LIMIT $3
            """,
            tenant_id, query, k,
        )
        return [(_row_to_chunk(r), float(r["score"])) for r in rows]
