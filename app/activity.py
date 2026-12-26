"""Records who did what and what it cost, with personal data masked."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.access import Principal
from app.config import Settings
from app.domain import AuditEvent, QueryRecord, UsageReport
from app.guardrails import redact_pii
from app.llm import LlmUsage
from app.observability import LLM_COST, LLM_TOKENS
from app.store.activity import ActivityStore


class BudgetExceeded(Exception):
    pass


class ActivityService:
    def __init__(self, settings: Settings, store: ActivityStore) -> None:
        self._s = settings
        self.store = store

    def _mask(self, text: str) -> str:
        return text if self._s.pii_redaction == "off" else redact_pii(text)

    async def audit(
        self, who: Principal, action: str, document_id: str | None = None, **detail: Any
    ) -> None:
        masked = {k: self._mask(v) if isinstance(v, str) else v for k, v in detail.items()}
        await self.store.record(AuditEvent(
            tenant_id=who.tenant_id, user_id=who.user_id, action=action,
            document_id=document_id, detail=masked,
        ))

    async def save_query(self, query: QueryRecord, usage: LlmUsage | None = None) -> None:
        if usage:
            query.tokens_in = usage.tokens_in + usage.cache_read + usage.cache_write
            query.tokens_out = usage.tokens_out
            query.cost_usd = usage.cost(self._s)
            LLM_TOKENS.labels("input").inc(query.tokens_in)
            LLM_TOKENS.labels("output").inc(query.tokens_out)
            LLM_COST.inc(query.cost_usd)
        masked = {"question": self._mask(query.question), "answer": self._mask(query.answer)}
        await self.store.save_query(query.model_copy(update=masked))

    async def rate(self, who: Principal, query_id: str, helpful: bool, comment: str | None) -> bool:
        masked = self._mask(comment) if comment else None
        return await self.store.rate_query(who.tenant_id, who.user_id, query_id, helpful, masked)

    async def check_budget(self, tenant_id: str) -> None:
        """Requests already running can take the total slightly over the limit."""
        budget = self._s.budget(tenant_id)
        if budget is not None and await self.store.month_cost(tenant_id) >= budget:
            raise BudgetExceeded("Your company has used its AI budget for this month")

    async def usage_report(self, tenant_id: str) -> UsageReport:
        users = await self.store.month_usage(tenant_id)
        return UsageReport(
            month=datetime.now(UTC).strftime("%Y-%m"), budget_usd=self._s.budget(tenant_id),
            cost_usd=sum(u.cost_usd for u in users), users=users,
        )
