"""PostgreSQL + pgvector store.

* Vectors: HNSW index with cosine distance (``vector_cosine_ops``).
* Keywords: generated ``tsvector`` column with a GIN index, ranked by ``ts_rank_cd``.
* Isolation: every query filters on ``tenant_id``. ``migrations/001_init.sql`` also defines
  Row-Level Security policies, but they are NOT active here: this store connects as the table
  owner, which Postgres exempts, and does not set ``app.tenant_id``.
"""

from __future__ import annotations

from pathlib import Path

import asyncpg

from app.domain import Chunk, Document, DocumentStatus

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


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
        async with self.pool.acquire() as conn:
            for path in sorted(MIGRATIONS.glob("*.sql")):
                await conn.execute(path.read_text().replace("{{DIM}}", str(self._dim)))

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def ping(self) -> bool:
        try:
            return await self.pool.fetchval("SELECT 1") == 1
        except Exception:
            return False

    async def upsert_document(self, doc: Document) -> None:
        await self.pool.execute(
            """
            INSERT INTO documents (id, tenant_id, filename, content_hash, status,
                                   chunk_count, error, created_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status,
                chunk_count = EXCLUDED.chunk_count, error = EXCLUDED.error
            """,
            doc.id, doc.tenant_id, doc.filename, doc.content_hash, doc.status.value,
            doc.chunk_count, doc.error, doc.created_at,
        )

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

    async def find_document_by_hash(self, tenant_id: str, content_hash: str) -> Document | None:
        r = await self.pool.fetchrow(
            "SELECT * FROM documents WHERE tenant_id=$1 AND content_hash=$2",
            tenant_id, content_hash,
        )
        return _row_to_doc(r) if r else None

    async def list_documents(self, tenant_id: str, limit: int = 100) -> list[Document]:
        rows = await self.pool.fetch(
            "SELECT * FROM documents WHERE tenant_id=$1 ORDER BY created_at DESC LIMIT $2",
            tenant_id, limit,
        )
        return [_row_to_doc(r) for r in rows]

    async def delete_document(self, tenant_id: str, document_id: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM documents WHERE tenant_id=$1 AND id=$2", tenant_id, document_id
        )
        return result.endswith("1")

    async def replace_chunks(self, tenant_id: str, document_id: str, chunks: list[Chunk]) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            # Lock the document so it cannot be deleted between this check and the inserts.
            if not await conn.fetchval(
                "SELECT 1 FROM documents WHERE tenant_id=$1 AND id=$2 FOR UPDATE",
                tenant_id, document_id,
            ):
                raise LookupError(f"document {document_id} no longer exists")
            await conn.execute(
                "DELETE FROM chunks WHERE tenant_id=$1 AND document_id=$2", tenant_id, document_id
            )
            await conn.executemany(
                """
                INSERT INTO chunks (id, tenant_id, document_id, filename, ordinal, text, embedding)
                VALUES ($1,$2,$3,$4,$5,$6,$7::vector)
                """,
                [
                    (c.id, tenant_id, document_id, c.filename, c.ordinal, c.text,
                     _vec(c.embedding or []))
                    for c in chunks
                ],
            )

    async def vector_search(
        self, tenant_id: str, embedding: list[float], k: int
    ) -> list[tuple[Chunk, float]]:
        rows = await self.pool.fetch(
            """
            SELECT *, 1 - (embedding <=> $2::vector) AS score
            FROM chunks WHERE tenant_id=$1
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
            WHERE tenant_id=$1 AND tsv @@ q
            ORDER BY score DESC LIMIT $3
            """,
            tenant_id, query, k,
        )
        return [(_row_to_chunk(r), float(r["score"])) for r in rows]
