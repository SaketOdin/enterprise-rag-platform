"""Core domain models shared across layers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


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


class Chunk(BaseModel):
    id: str = Field(default_factory=new_id)
    tenant_id: str
    document_id: str
    filename: str
    ordinal: int
    text: str
    embedding: list[float] | None = None


class ScoredChunk(BaseModel):
    chunk: Chunk
    score: float
    vector_rank: int | None = None
    keyword_rank: int | None = None


class IngestJob(BaseModel):
    document_id: str
    tenant_id: str
    filename: str
    payload_b64: str
    attempt: int = 0


# ---------- API schemas ----------


class QueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    stream: bool = False


class Citation(BaseModel):
    index: int
    document_id: str
    filename: str
    chunk_id: str
    snippet: str
    score: float


class QueryResponse(BaseModel):
    answer: str
    citations: list[Citation]
    cached: bool = False
    model: str
    latency_ms: int
