"""Core domain models shared across layers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


def new_id() -> str:
    return uuid.uuid4().hex


class DocumentStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class Document(BaseModel):
    id: str = Field(default_factory=new_id)
    tenant_id: str
    filename: str
    content_hash: str
    status: DocumentStatus = DocumentStatus.QUEUED
    chunk_count: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Versions of one logical document share a family_id (the id of the first version).
    family_id: str = ""
    version: int = 1
    is_current: bool = False  # the one version of the family that search uses
    allowed_groups: list[str] = Field(default_factory=lambda: ["everyone"])  # see access.py
    warning: str | None = None  # it was indexed, but something was left out

    @model_validator(mode="after")
    def _start_own_family(self) -> Document:
        self.family_id = self.family_id or self.id
        return self


class Chunk(BaseModel):
    id: str = Field(default_factory=new_id)
    tenant_id: str
    document_id: str
    filename: str
    ordinal: int
    text: str
    embedding: list[float] | None = None
    location: str = ""  # e.g. "page 3" or "slides 4-5"


class ScoredChunk(BaseModel):
    chunk: Chunk
    score: float
    vector_rank: int | None = None
    keyword_rank: int | None = None
    relevance: float | None = None  # 0..1 from the reranker


class IngestJob(BaseModel):
    document_id: str
    tenant_id: str
    filename: str
    payload_b64: str
    attempt: int = 0


# ---------- Activity ----------


class AuditEvent(BaseModel):
    id: int = 0  # assigned by the store
    tenant_id: str
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    user_id: str
    action: str
    document_id: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class QueryRecord(BaseModel):
    id: str = Field(default_factory=new_id)
    tenant_id: str
    user_id: str
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    question: str
    answer: str = ""
    document_ids: list[str] = Field(default_factory=list)
    model: str
    cached: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    helpful: bool | None = None
    comment: str | None = None


class UsageRow(BaseModel):
    user_id: str
    questions: int = 0
    from_cache: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


class SyncItem(BaseModel):
    tenant_id: str
    source: str
    external_id: str
    revision: str
    document_id: str
    allowed_groups: list[str]  # as last applied from the sync configuration


# ---------- API schemas ----------


class Me(BaseModel):
    tenant_id: str
    user_id: str
    groups: list[str]
    is_admin: bool
    can_edit: bool


class AccessUpdate(BaseModel):
    allowed_groups: list[str] = Field(min_length=1, max_length=100)


class Feedback(BaseModel):
    helpful: bool
    comment: str | None = Field(default=None, max_length=2000)


class UsageReport(BaseModel):
    month: str
    budget_usd: float | None  # None: no limit
    cost_usd: float
    users: list[UsageRow]


class Turn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    answer: str = Field(max_length=20_000)


class DocumentText(BaseModel):
    document: Document
    chunks: list[str]  # in document order; neighbours may overlap slightly


class QueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    stream: bool = False
    history: list[Turn] = Field(default_factory=list, max_length=10)  # oldest first


class Citation(BaseModel):
    index: int
    document_id: str
    filename: str
    location: str = ""
    chunk_id: str
    snippet: str
    score: float


class QueryResponse(BaseModel):
    query_id: str = ""  # use it to send feedback
    searched_for: str = ""  # the full question, when a follow-up was filled in from the history
    answer: str
    citations: list[Citation]
    cached: bool = False
    model: str
    latency_ms: int
