"""Answering a question: guardrails, follow-ups, cache, budget, search, answer, records."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import structlog

from app.access import Access, Principal
from app.activity import ActivityService
from app.config import Settings
from app.domain import Citation, QueryRecord, QueryRequest, QueryResponse, ScoredChunk
from app.guardrails import GuardrailViolation, check_prompt_injection, redact_pii
from app.infra import Cache
from app.llm import NO_CONTEXT_ANSWER, Generator, LlmUsage
from app.observability import CACHE_EVENTS, GENERATION_LATENCY, RETRIEVAL_LATENCY
from app.retrieval import HybridRetriever

log = structlog.get_logger()


@dataclass
class PreparedAnswer:
    """Everything decided before the first word of the answer."""

    question: str
    record: QueryRecord
    response: QueryResponse  # complete when it came from the cache
    cache_key: str
    started: float
    contexts: list[ScoredChunk] = field(default_factory=list)
    usage: LlmUsage = field(default_factory=LlmUsage)
    saving: asyncio.Task[None] | None = None


class QueryService:
    def __init__(
        self, settings: Settings, retriever: HybridRetriever, generator: Generator, cache: Cache,
        activity: ActivityService,
    ) -> None:
        self._s = settings
        self._retriever = retriever
        self._generator = generator
        self._cache = cache
        self._activity = activity
        self._saving: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        if self._saving:
            await asyncio.gather(*self._saving, return_exceptions=True)

    async def _cache_key(self, who: Principal, question: str, top_k: int) -> str:
        """People with different access must never share an answer, so it is part of the key."""
        version = await self._cache.get(f"corpus_version:{who.tenant_id}") or "0"
        normalized = " ".join(question.lower().split())
        access = "all" if who.access is None else sorted(who.access)
        parts = json.dumps([normalized, top_k, self._generator.model, access])
        digest = hashlib.sha256(parts.encode()).hexdigest()
        return f"answer:{who.tenant_id}:v{version}:{digest}"

    async def retrieve(
        self, tenant_id: str, question: str, top_k: int, access: Access
    ) -> list[ScoredChunk]:
        with RETRIEVAL_LATENCY.time():
            return await self._retriever.retrieve(tenant_id, question, top_k, access)

    async def prepare(self, who: Principal, request: QueryRequest) -> PreparedAnswer:
        """Raises ``GuardrailViolation`` or ``BudgetExceeded`` before anything is sent back."""
        started = time.perf_counter()
        question = request.question
        try:
            for text in (question, *(t.question for t in request.history)):
                check_prompt_injection(text)
        except GuardrailViolation:
            await self._activity.audit(who, "question_blocked", question=question)
            raise
        if self._s.pii_redaction == "all":
            question = redact_pii(question)

        usage = LlmUsage()
        if request.history:
            await self._activity.check_budget(who.tenant_id)
            question = await self._generator.rewrite(question, request.history, usage)

        top_k = request.top_k or self._s.retrieval_top_k
        key = await self._cache_key(who, question, top_k)
        record = QueryRecord(
            tenant_id=who.tenant_id, user_id=who.user_id, question=question,
            model=self._generator.model,
        )
        if cached := await self._cache.get(key):
            CACHE_EVENTS.labels("hit").inc()
            response = QueryResponse.model_validate_json(cached)
            response.cached = record.cached = True
            contexts: list[ScoredChunk] = []
        else:
            CACHE_EVENTS.labels("miss").inc()
            await self._activity.check_budget(who.tenant_id)
            contexts = await self.retrieve(who.tenant_id, question, top_k, who.access)
            response = QueryResponse(
                answer="", citations=to_citations(contexts), model=self._generator.model, latency_ms=0
            )
        response.query_id = record.id
        response.searched_for = question if question != request.question else ""
        record.document_ids = list(dict.fromkeys(c.document_id for c in response.citations))
        # Saved before the answer is sent: a user who disconnects has still seen the sources.
        await self._activity.audit(
            who, "question", query_id=record.id, question=question, document_ids=record.document_ids
        )
        return PreparedAnswer(question, record, response, key, started, contexts, usage)

    async def _tokens(self, p: PreparedAnswer) -> AsyncIterator[str]:
        """The answer in pieces. Whatever happens, what it cost is recorded at the end."""
        parts: list[str] = []
        try:
            if p.response.cached:
                parts.append(p.response.answer)
                yield p.response.answer
            elif not p.contexts:
                p.usage.complete = True
                parts.append(NO_CONTEXT_ANSWER)
                yield NO_CONTEXT_ANSWER
            else:
                with GENERATION_LATENCY.time():
                    async for token in self._generator.stream(p.question, p.contexts, p.usage):
                        parts.append(token)
                        yield token
        finally:
            p.response.answer = p.record.answer = "".join(parts).strip()
            p.response.latency_ms = p.record.latency_ms = int((time.perf_counter() - p.started) * 1000)
            # A task of its own, because this one may be getting cancelled.
            p.saving = asyncio.create_task(self._save(p))
            self._saving.add(p.saving)
            p.saving.add_done_callback(self._saving.discard)

    async def _save(self, p: PreparedAnswer) -> None:
        try:
            await self._activity.save_query(p.record, p.usage)
        except Exception:
            log.exception("query_log_failed", query_id=p.record.id)
        if p.usage.complete and not p.response.cached:
            stored = p.response.model_copy(update={"query_id": "", "searched_for": ""})
            await self._cache.set(p.cache_key, stored.model_dump_json(), self._s.answer_cache_ttl_seconds)

    async def finish(self, p: PreparedAnswer) -> QueryResponse:
        async for _ in self._tokens(p):
            pass
        if p.saving:
            await p.saving
        return p.response

    async def answer(self, who: Principal, request: QueryRequest) -> QueryResponse:
        return await self.finish(await self.prepare(who, request))

    async def stream(self, p: PreparedAnswer) -> AsyncIterator[str]:
        """Server-Sent Events: citations first, then answer tokens, then a done event.
        Streaming cuts *perceived* latency - the first token arrives in ~1s instead
        of waiting for the full answer."""
        r = p.response
        yield _sse("citations", json.dumps([c.model_dump() for c in r.citations]))
        tokens = self._tokens(p)
        try:
            async for token in tokens:
                yield _sse("token", json.dumps(token))
        except Exception:
            # The response has started, so an HTTP error code is no longer possible.
            log.exception("answer_failed", query_id=r.query_id)
            yield _sse("error", json.dumps("The answer could not be completed. Please try again."))
            return
        finally:
            await tokens.aclose()  # type: ignore[attr-defined]
        done = {
            "model": r.model, "query_id": r.query_id, "searched_for": r.searched_for, "cached": r.cached
        }
        yield _sse("done", json.dumps(done))


def to_citations(contexts: list[ScoredChunk]) -> list[Citation]:
    return [
        Citation(
            index=i,
            document_id=c.chunk.document_id,
            filename=c.chunk.filename,
            location=c.chunk.location,
            chunk_id=c.chunk.id,
            snippet=c.chunk.text[:240],
            score=round(c.relevance if c.relevance is not None else c.score, 5),
        )
        for i, c in enumerate(contexts, start=1)
    ]


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"
