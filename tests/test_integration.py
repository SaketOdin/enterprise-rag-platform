"""End-to-end tests against real Postgres/pgvector and Redis.

Skipped unless RAG_INTEGRATION=1 (CI starts both as service containers; locally run
`docker compose up -d postgres redis` first).
"""

from __future__ import annotations

import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.conftest import SAMPLES

pytestmark = pytest.mark.skipif(
    os.getenv("RAG_INTEGRATION") != "1", reason="set RAG_INTEGRATION=1 to run"
)


def test_full_stack_postgres_redis() -> None:
    tenant_key = f"key-{uuid.uuid4().hex[:8]}"
    settings = Settings(
        env="test",
        vector_backend="postgres",
        cache_backend="redis",
        queue_backend="memory",  # in-process worker keeps the test self-contained
        llm_provider="fake",
        api_keys=f"{tenant_key}:tenant-{tenant_key}",
        rate_limit_per_minute=1000,
    )
    headers = {"X-API-Key": tenant_key}
    with TestClient(create_app(settings)) as client:
        assert client.get("/readyz").json()["ready"] is True
        body = client.post(
            "/v1/documents",
            headers=headers,
            files={"file": ("runbook.md", (SAMPLES / "incident_runbook.md").read_bytes())},
        ).json()
        doc_id = body["document"]["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if client.get(f"/v1/documents/{doc_id}", headers=headers).json()["status"] == "ready":
                break
            time.sleep(0.1)

        resp = client.post(
            "/v1/query", headers=headers, json={"question": "What does error PAY-5021 mean?"}
        ).json()
        assert resp["citations"][0]["filename"] == "runbook.md"
        assert "timed out" in resp["answer"]
        cached = client.post(
            "/v1/query", headers=headers, json={"question": "What does error PAY-5021 mean?"}
        ).json()
        assert cached["cached"] is True
