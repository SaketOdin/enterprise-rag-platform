from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.store.base import Store
from app.store.memory import MemoryStore
from app.store.postgres import PostgresStore

SAMPLES = Path(__file__).resolve().parents[1] / "data" / "sample"
DIM = 64
needs_postgres = pytest.mark.skipif(
    os.getenv("RAG_INTEGRATION") != "1", reason="set RAG_INTEGRATION=1 to run"
)


@asynccontextmanager
async def temporary_database() -> AsyncIterator[str]:
    """A throwaway database, so these tests never touch existing data."""
    dsn = Settings().database_url
    name = f"rag_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(dsn)
    await admin.execute(f"CREATE DATABASE {name}")
    try:
        yield dsn.rsplit("/", 1)[0] + "/" + name
    finally:
        await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await admin.close()


@pytest.fixture
async def pg_dsn() -> AsyncIterator[str]:
    async with temporary_database() as dsn:
        yield dsn


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_postgres)])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Store]:
    if request.param == "memory":
        yield MemoryStore()
        return
    async with temporary_database() as dsn:
        pg = PostgresStore(dsn, DIM)
        await pg.start()
        yield pg
        await pg.close()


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
