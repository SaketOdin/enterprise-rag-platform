from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

SAMPLES = Path(__file__).resolve().parents[1] / "data" / "sample"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        env="test",
        vector_backend="memory",
        cache_backend="memory",
        queue_backend="memory",
        llm_provider="fake",
        embedding_provider="hashing",
        api_keys="key-a:tenant-a,key-b:tenant-b",
        rate_limit_per_minute=1000,
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c


def upload(client: TestClient, key: str, name: str, content: bytes) -> dict:
    resp = client.post(
        "/v1/documents", headers={"X-API-Key": key}, files={"file": (name, content, "text/plain")}
    )
    assert resp.status_code in (200, 202), resp.text
    return resp.json()


def wait_ready(client: TestClient, key: str, doc_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        doc = client.get(f"/v1/documents/{doc_id}", headers={"X-API-Key": key}).json()
        if doc["status"] in ("ready", "failed"):
            return doc
        time.sleep(0.05)
    raise AssertionError("document did not finish processing")
