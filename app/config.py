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
    # "auto": voyage when embeddings use voyage, otherwise a free word-based one.
    reranker: Literal["auto", "voyage", "lexical", "none"] = "auto"
    voyage_rerank_model: str = "rerank-2.5"
    # Chunks scored below this (0..1) are dropped, so an unrelated question gets "I couldn't find
    # this". Unset: a default for the reranker in use. Tune it with `python -m evals.run_eval`.
    min_relevance: float | None = None

    # --- Reading documents
    ocr_provider: Literal["none", "tesseract"] = "none"  # the Docker image includes tesseract
    ocr_languages: str = "eng"
    ocr_max_pages: int = 300
    # Personal data (emails, phone and card numbers): "logs" masks it in the audit and question
    # logs; "all" also masks it in documents before they are indexed, which can't be undone.
    pii_redaction: Literal["off", "logs", "all"] = "logs"

    # --- Platform controls
    answer_cache_ttl_seconds: int = 3600
    rate_limit_per_minute: int = 60
    max_upload_mb: int = 20
    # Comma-separated. "key:tenant" has full access to that company; "key:tenant:user:group1|group2"
    # acts as one user. Keep them in a secrets manager; people should sign in with OIDC instead.
    api_keys: str = Field(default="dev-key:acme,dev-key-2:globex")

    # --- Company sign-in (OpenID Connect: Microsoft Entra ID, Okta, ...)
    oidc_issuer: str | None = None
    oidc_audience: str = ""  # usually the client id
    oidc_client_id: str = ""  # set it to show a sign-in button on the web page
    oidc_jwks_url: str | None = None  # found through the issuer when unset
    oidc_tenants: str = ""  # comma-separated "claim value:tenant"
    oidc_tenant_claim: str = "tid"
    oidc_groups_claim: str = "groups"
    oidc_user_claim: str = "preferred_username"
    admin_groups: str = "rag-admins"  # read everything, manage access, see activity
    editor_groups: str = "rag-editors"  # upload, update and delete what they can read

    # --- Cost. Prices in USD per million tokens, for claude_model.
    price_input: float = 4.0
    price_output: float = 20.0
    price_cache_read: float = 0.20
    price_cache_write: float = 5.0
    monthly_budget_usd: float = 0.0  # per company; 0 means no limit
    tenant_budgets: str = ""  # comma-separated "tenant:usd", overrides the line above
    activity_retention_days: int = 365

    # --- Automatic sync: a JSON file, see docs/SYNC.md
    sources_file: str | None = None

    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4317"

    @staticmethod
    def csv(value: str) -> set[str]:
        return {v.strip() for v in value.split(",") if v.strip()}

    @classmethod
    def pairs(cls, value: str) -> dict[str, str]:
        """"a:x,b:y" -> {"a": "x", "b": "y"}. Splits at the last colon: the key may contain one."""
        parts = (v.rpartition(":") for v in cls.csv(value))
        return {k.strip(): v.strip() for k, _, v in parts if k.strip() and v.strip()}

    def budget(self, tenant_id: str) -> float | None:
        usd = float(self.pairs(self.tenant_budgets).get(tenant_id, self.monthly_budget_usd))
        return usd if usd > 0 else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
