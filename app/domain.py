"""Core domain models shared across layers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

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


class DocumentText(BaseModel):
    document: Document
    chunks: list[str]  # in document order; neighbours may overlap slightly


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
