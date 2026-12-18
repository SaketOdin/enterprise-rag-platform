"""Typed configuration loaded from environment variables (12-factor)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="RAG_", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    service_name: str = "enterprise-rag-platform"

    # --- Backends: "memory" runs everything in-process (tests, demos);
    # "postgres"/"redis" are the production backends started by docker-compose.
    vector_backend: Literal["memory", "postgres"] = "memory"
    cache_backend: Literal["memory", "redis"] = "memory"
    queue_backend: Literal["memory", "redis"] = "memory"

    database_url: str = "postgresql://rag:rag@localhost:5432/rag"
    redis_url: str = "redis://localhost:6379/0"

    # --- Embeddings
    embedding_provider: Literal["hashing", "voyage"] = "hashing"
    embedding_dim: int = 1024
    voyage_api_key: str | None = None
    voyage_model: str = "voyage-3.5"

    # --- LLM
    llm_provider: Literal["claude", "fake"] = "fake"
    claude_model: str = "claude-opus-5-5"
    claude_effort: Effort = "medium"
    claude_max_tokens: int = 16000

    # --- Chunking & retrieval
    chunk_size_tokens: int = 400
    chunk_overlap_tokens: int = 60
    retrieval_top_k: int = 6
    retrieval_candidates: int = 30
    rrf_k: int = 60
    min_relevance: float = 0.0

    # --- Platform controls
    answer_cache_ttl_seconds: int = 3600
    rate_limit_per_minute: int = 60
    max_upload_mb: int = 20
    # Comma-separated "api_key:tenant_id" pairs. In production these come from a
    # secrets manager / identity provider; see docs/ARCHITECTURE.md.
    api_keys: str = Field(default="dev-key:acme,dev-key-2:globex")

    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4317"

    def api_key_map(self) -> dict[str, str]:
        pairs = (p.split(":", 1) for p in self.api_keys.split(",") if ":" in p)
        return {k.strip(): t.strip() for k, t in pairs}


@lru_cache
def get_settings() -> Settings:
    return Settings()
