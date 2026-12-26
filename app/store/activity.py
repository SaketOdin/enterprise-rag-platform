"""Activity records: audit events, the question log (cost, feedback) and sync state."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import asyncpg

from app.domain import AuditEvent, QueryRecord, SyncItem, UsageRow
from app.store.postgres import PostgresStore


def month_start() -> datetime:
    return datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


class ActivityStore(Protocol):
    async def record(self, event: AuditEvent) -> None: ...
    async def list_events(
        self, tenant_id: str, limit: int, before: int | None = None,
        action: str | None = None, user_id: str | None = None,
    ) -> list[AuditEvent]: ...

    async def save_query(self, query: QueryRecord) -> None:
        """Insert, or complete the row that was saved when the question came in."""
        ...

    async def rate_query(
        self, tenant_id: str, user_id: str, query_id: str, helpful: bool, comment: str | None
    ) -> bool:
        """False if this user never asked that question."""
        ...

    async def list_queries(
        self, tenant_id: str, limit: int, helpful: bool | None = None
    ) -> list[QueryRecord]: ...
    async def month_cost(self, tenant_id: str) -> float: ...
    async def month_usage(self, tenant_id: str) -> list[UsageRow]: ...

    async def sync_items(self, tenant_id: str, source: str) -> list[SyncItem]: ...
    async def save_sync_item(self, item: SyncItem) -> None: ...
    async def delete_sync_item(self, item: SyncItem) -> None: ...

    async def purge(self, days: int) -> int:
        """Delete audit events and questions older than ``days``. Returns how many."""
        ...


class MemoryActivity:
    def __init__(self) -> None:
        self._events: list[AuditEvent] = []
        self._queries: dict[str, QueryRecord] = {}
        self._sync: dict[tuple[str, str, str], SyncItem] = {}
        self._next_id = 1

    async def record(self, event: AuditEvent) -> None:
        self._events.append(event.model_copy(update={"id": self._next_id}))
        self._next_id += 1

    async def list_events(
        self, tenant_id: str, limit: int, before: int | None = None,
        action: str | None = None, user_id: str | None = None,
    ) -> list[AuditEvent]:
        found = [
            e for e in reversed(self._events)
            if e.tenant_id == tenant_id
            and (before is None or e.id < before)
            and (action is None or e.action == action)
            and (user_id is None or e.user_id == user_id)
        ]
        return found[:limit]

    async def save_query(self, query: QueryRecord) -> None:
        old = self._queries.get(query.id)
        # Feedback may arrive before the answer is saved; never lose it.
        keep = {"helpful": old.helpful, "comment": old.comment} if old else {}
        self._queries[query.id] = query.model_copy(update=keep)

    async def rate_query(
        self, tenant_id: str, user_id: str, query_id: str, helpful: bool, comment: str | None
    ) -> bool:
        q = self._queries.get(query_id)
        if q is None or (q.tenant_id, q.user_id) != (tenant_id, user_id):
            return False
        q.helpful, q.comment = helpful, comment
        return True

    async def list_queries(
        self, tenant_id: str, limit: int, helpful: bool | None = None
    ) -> list[QueryRecord]:
        found = [
            q.model_copy() for q in self._queries.values()
            if q.tenant_id == tenant_id and (helpful is None or q.helpful is helpful)
        ]
        return sorted(found, key=lambda q: q.at, reverse=True)[:limit]

    def _this_month(self, tenant_id: str) -> list[QueryRecord]:
        start = month_start()
        return [q for q in self._queries.values() if q.tenant_id == tenant_id and q.at >= start]

    async def month_cost(self, tenant_id: str) -> float:
        return sum(q.cost_usd for q in self._this_month(tenant_id))

    async def month_usage(self, tenant_id: str) -> list[UsageRow]:
        rows: dict[str, UsageRow] = {}
        for q in self._this_month(tenant_id):
            row = rows.setdefault(q.user_id, UsageRow(user_id=q.user_id))
            row.questions += 1
            row.from_cache += int(q.cached)
            row.tokens_in += q.tokens_in
            row.tokens_out += q.tokens_out
            row.cost_usd += q.cost_usd
        return sorted(rows.values(), key=lambda r: (-r.cost_usd, -r.questions))

    async def sync_items(self, tenant_id: str, source: str) -> list[SyncItem]:
        return [i for (t, s, _), i in self._sync.items() if (t, s) == (tenant_id, source)]

    async def save_sync_item(self, item: SyncItem) -> None:
        self._sync[item.tenant_id, item.source, item.external_id] = item

    async def delete_sync_item(self, item: SyncItem) -> None:
        self._sync.pop((item.tenant_id, item.source, item.external_id), None)

    async def purge(self, days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        before = len(self._events) + len(self._queries)
        self._events = [e for e in self._events if e.at >= cutoff]
        self._queries = {k: q for k, q in self._queries.items() if q.at >= cutoff}
        return before - len(self._events) - len(self._queries)


class PostgresActivity:
    """Uses the document store's connection pool and migrations."""

    def __init__(self, store: PostgresStore) -> None:
        self._store = store

    @property
    def _pool(self) -> asyncpg.Pool:
        return self._store.pool

    async def record(self, event: AuditEvent) -> None:
        await self._pool.execute(
            """INSERT INTO audit_events (tenant_id, at, user_id, action, document_id, detail)
            VALUES ($1,$2,$3,$4,$5,$6::jsonb)""",
            event.tenant_id, event.at, event.user_id, event.action, event.document_id,
            json.dumps(event.detail),
        )

    async def list_events(
        self, tenant_id: str, limit: int, before: int | None = None,
        action: str | None = None, user_id: str | None = None,
    ) -> list[AuditEvent]:
        rows = await self._pool.fetch(
            """SELECT * FROM audit_events WHERE tenant_id=$1
            AND ($3::bigint IS NULL OR id < $3) AND ($4::text IS NULL OR action=$4)
            AND ($5::text IS NULL OR user_id=$5) ORDER BY id DESC LIMIT $2""",
            tenant_id, limit, before, action, user_id,
        )
        return [AuditEvent.model_validate({**r, "detail": json.loads(r["detail"])}) for r in rows]

    async def save_query(self, query: QueryRecord) -> None:
        q = query
        await self._pool.execute(
            """INSERT INTO query_log (id, tenant_id, user_id, at, question, answer, document_ids,
                model, cached, tokens_in, tokens_out, cost_usd, latency_ms)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
            ON CONFLICT (id) DO UPDATE SET answer=EXCLUDED.answer, cached=EXCLUDED.cached,
                document_ids=EXCLUDED.document_ids, tokens_in=EXCLUDED.tokens_in,
                tokens_out=EXCLUDED.tokens_out, cost_usd=EXCLUDED.cost_usd,
                latency_ms=EXCLUDED.latency_ms""",
            q.id, q.tenant_id, q.user_id, q.at, q.question, q.answer, q.document_ids, q.model,
            q.cached, q.tokens_in, q.tokens_out, q.cost_usd, q.latency_ms,
        )

    async def rate_query(
        self, tenant_id: str, user_id: str, query_id: str, helpful: bool, comment: str | None
    ) -> bool:
        result = await self._pool.execute(
            "UPDATE query_log SET helpful=$4, comment=$5 WHERE tenant_id=$1 AND user_id=$2 AND id=$3",
            tenant_id, user_id, query_id, helpful, comment,
        )
        return result.endswith("1")

    async def list_queries(
        self, tenant_id: str, limit: int, helpful: bool | None = None
    ) -> list[QueryRecord]:
        rows = await self._pool.fetch(
            """SELECT * FROM query_log WHERE tenant_id=$1 AND ($3::boolean IS NULL OR helpful=$3)
            ORDER BY at DESC LIMIT $2""",
            tenant_id, limit, helpful,
        )
        return [QueryRecord.model_validate(dict(r)) for r in rows]

    async def month_cost(self, tenant_id: str) -> float:
        return await self._pool.fetchval(
            "SELECT coalesce(sum(cost_usd), 0) FROM query_log WHERE tenant_id=$1 AND at >= $2",
            tenant_id, month_start(),
        )

    async def month_usage(self, tenant_id: str) -> list[UsageRow]:
        rows: list[Any] = await self._pool.fetch(
            """SELECT user_id, count(*) AS questions, count(*) FILTER (WHERE cached) AS from_cache,
                sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost_usd) AS cost_usd
            FROM query_log WHERE tenant_id=$1 AND at >= $2
            GROUP BY user_id ORDER BY cost_usd DESC, questions DESC""",
            tenant_id, month_start(),
        )
        return [UsageRow.model_validate(dict(r)) for r in rows]

    async def sync_items(self, tenant_id: str, source: str) -> list[SyncItem]:
        rows = await self._pool.fetch(
            "SELECT * FROM sync_items WHERE tenant_id=$1 AND source=$2", tenant_id, source
        )
        return [SyncItem.model_validate(dict(r)) for r in rows]

    async def save_sync_item(self, item: SyncItem) -> None:
        await self._pool.execute(
            """INSERT INTO sync_items (tenant_id, source, external_id, revision, document_id,
                allowed_groups)
            VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (tenant_id, source, external_id)
            DO UPDATE SET revision=EXCLUDED.revision, document_id=EXCLUDED.document_id,
                allowed_groups=EXCLUDED.allowed_groups""",
            item.tenant_id, item.source, item.external_id, item.revision, item.document_id,
            item.allowed_groups,
        )

    async def delete_sync_item(self, item: SyncItem) -> None:
        await self._pool.execute(
            "DELETE FROM sync_items WHERE tenant_id=$1 AND source=$2 AND external_id=$3",
            item.tenant_id, item.source, item.external_id,
        )

    async def purge(self, days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        removed = 0
        for table in ("audit_events", "query_log"):
            result = await self._pool.execute(f"DELETE FROM {table} WHERE at < $1", cutoff)
            removed += int(result.split()[-1])
        return removed
