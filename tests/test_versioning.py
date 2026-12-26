"""Document versions. The store tests run against memory, and also Postgres with RAG_INTEGRATION=1."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain import Chunk, Document
from app.embeddings import HashingEmbedder
from app.store.base import Store
from app.store.memory import MemoryStore
from app.store.postgres import PostgresStore
from app.versioning import AmbiguousFilenameError, UploadAction
from tests.conftest import upload, wait_ready

A = {"X-API-Key": "key-a"}
B = {"X-API-Key": "key-b"}
DIM = 64
needs_postgres = pytest.mark.skipif(
    os.getenv("RAG_INTEGRATION") != "1", reason="set RAG_INTEGRATION=1 to run"
)


# ---------------------------------------------------------------- storage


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


async def add(store: Store, name: str, text: str, **kwargs) -> Document:
    return (await store.register_upload("t", name, text, **kwargs)).document


async def publish(store: Store, doc: Document, text: str) -> Document:
    embedding = await HashingEmbedder(DIM).embed_query(text)
    chunk = Chunk(
        tenant_id="t", document_id=doc.id, filename=doc.filename, ordinal=0, text=text,
        embedding=embedding,
    )
    return await store.publish(doc, [chunk])


async def searchable(store: Store) -> set[str]:
    """What both halves of the hybrid search can see; they must always agree."""
    embedding = await HashingEmbedder(DIM).embed_query("leave")
    dense = {c.text for c, _ in await store.vector_search("t", embedding, 10)}
    sparse = {c.text for c, _ in await store.keyword_search("t", "leave", 10)}
    assert dense == sparse
    return dense


async def test_new_version_takes_over_only_when_published(store: Store) -> None:
    v1 = await add(store, "a.md", "leave 24")
    await publish(store, v1, "leave 24")
    v2 = await add(store, "a.md", "leave 30")
    assert (v2.family_id, v2.version, v2.is_current) == (v1.id, 2, False)
    assert await searchable(store) == {"leave 24"}
    assert (await publish(store, v2, "leave 30")).is_current
    assert await searchable(store) == {"leave 30"}
    assert [d.id for d in await store.list_documents("t")] == [v2.id]
    assert [(d.version, d.is_current) for d in await store.list_versions("t", v1.id)] == [
        (2, True), (1, False),
    ]
    assert [c.text for c in await store.get_chunks("t", v1.id)] == ["leave 24"]


async def test_versions_finishing_out_of_order_keep_the_newest(store: Store) -> None:
    v1 = await add(store, "a.md", "leave 1")
    v2 = await add(store, "a.md", "leave 2")
    v3 = await add(store, "a.md", "leave 3")
    assert (await publish(store, v3, "leave 3")).is_current
    assert not (await publish(store, v2, "leave 2")).is_current
    assert not (await publish(store, v1, "leave 1")).is_current
    assert await searchable(store) == {"leave 3"}
    # The queue can deliver a job twice.
    assert (await publish(store, v3, "leave 3")).is_current
    assert await searchable(store) == {"leave 3"}


async def test_publishing_versions_at_the_same_time(store: Store) -> None:
    docs = [await add(store, "a.md", f"leave {i}") for i in range(6)]
    await asyncio.gather(*(publish(store, d, d.content_hash) for d in docs))
    assert await searchable(store) == {"leave 5"}


async def test_uploads_at_the_same_time_get_different_versions(store: Store) -> None:
    docs = await asyncio.gather(*(add(store, "a.md", f"leave {i}") for i in range(8)))
    assert len({d.family_id for d in docs}) == 1
    assert sorted(d.version for d in docs) == list(range(1, 9))
    plans = await asyncio.gather(*(store.register_upload("t", "b.md", "same") for _ in range(5)))
    assert sorted(p.action for p in plans) == ["create"] + ["duplicate"] * 4


async def test_going_back_to_old_content_is_a_new_version(store: Store) -> None:
    for text in ("leave 24", "leave 30"):
        await publish(store, await add(store, "a.md", text), text)
    v3 = await add(store, "a.md", "leave 24")
    assert v3.version == 3
    await publish(store, v3, "leave 24")
    assert await searchable(store) == {"leave 24"}


async def test_replaces_links_a_renamed_file_and_checks_the_tenant(store: Store) -> None:
    v1 = await add(store, "policy.md", "leave 24")
    await publish(store, v1, "leave 24")
    v2 = await add(store, "policy_final.md", "leave 30", replaces=v1.id)
    assert (v2.family_id, v2.version) == (v1.id, 2)
    with pytest.raises(LookupError):
        await add(store, "x.md", "x", replaces="unknown")
    with pytest.raises(LookupError):
        await store.register_upload("other-tenant", "x.md", "x", replaces=v1.id)
    assert (await store.register_upload("other-tenant", "policy.md", "leave 24")).document.version == 1
    assert await store.list_versions("other-tenant", v1.id) == []
    assert await store.get_chunks("other-tenant", v1.id) == []


async def test_separate_documents_with_one_name_are_never_guessed(store: Store) -> None:
    first = await add(store, "readme.md", "leave team one")
    second = await add(store, "readme.md", "leave team two", new_document=True)
    assert second.family_id != first.family_id
    for doc in (first, second):
        await publish(store, doc, doc.content_hash)
    assert await searchable(store) == {"leave team one", "leave team two"}
    with pytest.raises(AmbiguousFilenameError) as err:
        await add(store, "readme.md", "leave changed")
    assert set(err.value.document_ids) == {first.id, second.id}
    again = await store.register_upload("t", "readme.md", "leave team one")
    assert (again.action, again.document.id) == (UploadAction.DUPLICATE, first.id)
    assert (await add(store, "readme.md", "leave changed", replaces=second.id)).version == 2


async def test_delete_never_brings_an_old_version_back(store: Store) -> None:
    v1, v2 = [await add(store, "a.md", t) for t in ("leave 1", "leave 2")]
    await publish(store, v1, "leave 1")
    await publish(store, v2, "leave 2")
    v3 = await add(store, "a.md", "leave 3")
    assert await store.delete_document("t", v3.id)  # cancelling an update changes nothing else
    assert await store.delete_document("t", v1.id)  # nor does removing one old version
    assert await searchable(store) == {"leave 2"}
    v3 = await add(store, "a.md", "leave 3")
    await publish(store, v3, "leave 3")
    assert not await store.delete_document("other-tenant", v3.id)
    assert await store.delete_document("t", v3.id)
    assert await searchable(store) == set()
    assert await store.get_document("t", v2.id) is None
    with pytest.raises(LookupError):
        await publish(store, v2, "leave 2")


INIT_SQL = (Path(__file__).resolve().parents[1] / "migrations" / "001_init.sql").read_text()


@needs_postgres
async def test_migration_keeps_existing_documents(pg_dsn: str) -> None:
    conn = await asyncpg.connect(pg_dsn)
    await conn.execute(INIT_SQL.replace("{{DIM}}", str(DIM)))
    await conn.execute(
        """CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
        INSERT INTO documents (id, tenant_id, filename, content_hash, status)
        VALUES ('old', 't', 'a.md', 'leave 24', 'ready'), ('bad', 't', 'b.md', 'b', 'failed')"""
    )
    vector = str(await HashingEmbedder(DIM).embed_query("leave 24"))
    await conn.execute(
        """INSERT INTO chunks (id, tenant_id, document_id, filename, ordinal, text, embedding)
        VALUES ('c', 't', 'old', 'a.md', 0, 'leave 24', $1::text::vector)""", vector,
    )
    stores = [PostgresStore(pg_dsn, DIM) for _ in range(3)]
    try:
        await asyncio.gather(*(s.start() for s in stores))  # API and workers start together
        store = stores[0]
        assert await searchable(store) == {"leave 24"}
        assert {d.id: d.is_current for d in await store.list_documents("t")} == {"old": True, "bad": False}
        v2 = await add(store, "a.md", "leave 30")
        assert (v2.family_id, v2.version) == ("old", 2)
        await publish(store, v2, "leave 30")
        again = PostgresStore(pg_dsn, DIM)
        stores.append(again)
        await again.start()  # a restart must not make the old version current again
        assert await searchable(again) == {"leave 30"}
        indexes = await conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename='chunks'")
        assert "chunks_embedding_hnsw" not in {r["indexname"] for r in indexes}
    finally:
        for s in stores:
            await s.close()
        await conn.close()


# ---------------------------------------------------------------- API


def _ask(client: TestClient) -> dict:
    question = {"question": "How many days of annual leave?"}
    return client.post("/v1/query", headers=A, json=question).json()


def _post(client: TestClient, content: bytes, name: str = "leave.md", **form):
    return client.post("/v1/documents", headers=A, files={"file": (name, content)}, data=form)


def test_updated_document_replaces_the_old_answer(client: TestClient) -> None:
    old = upload(client, "key-a", "leave.md", b"Employees get 24 days of annual leave.")["document"]
    wait_ready(client, "key-a", old["id"])
    assert "24" in _ask(client)["answer"]
    new = upload(client, "key-a", "leave.md", b"Employees get 30 days of annual leave.")["document"]
    assert (new["version"], new["family_id"]) == (2, old["id"])
    wait_ready(client, "key-a", new["id"])
    answer = _ask(client)
    assert "30" in answer["answer"] and answer["cached"] is False
    assert [c["document_id"] for c in answer["citations"]] == [new["id"]]
    assert [d["id"] for d in client.get("/v1/documents", headers=A).json()] == [new["id"]]
    history = client.get(f"/v1/documents/{new['id']}/versions", headers=A).json()
    assert [(d["version"], d["is_current"]) for d in history] == [(2, True), (1, False)]
    text = client.get(f"/v1/documents/{old['id']}/text", headers=A).json()
    assert text["chunks"] == ["Employees get 24 days of annual leave."]
    for path in ("versions", "text"):
        assert client.get(f"/v1/documents/{old['id']}/{path}", headers=B).status_code == 404


def test_failed_update_keeps_the_old_version(client: TestClient) -> None:
    old = upload(client, "key-a", "leave.md", b"Employees get 24 days of annual leave.")["document"]
    wait_ready(client, "key-a", old["id"])
    empty = upload(client, "key-a", "leave.md", b"  \n ")["document"]
    failed = wait_ready(client, "key-a", empty["id"])
    assert failed["status"] == "failed" and "No text" in failed["error"]
    assert "24" in _ask(client)["answer"]
    shown = {d["id"]: d["status"] for d in client.get("/v1/documents", headers=A).json()}
    assert shown == {old["id"]: "ready", empty["id"]: "failed"}


def test_upload_options(client: TestClient) -> None:
    first = _post(client, b"Team one rules.").json()["document"]
    assert _post(client, b"x", replaces=first["id"], new_document="true").status_code == 422
    assert _post(client, b"x", replaces="unknown").status_code == 404
    second = _post(client, b"Team two rules.", new_document="true").json()["document"]
    assert second["family_id"] != first["family_id"]
    conflict = _post(client, b"Which team?")
    assert conflict.status_code == 409 and first["id"] in conflict.json()["detail"]
    renamed = _post(client, b"Team one, new rules.", name="final.md", replaces=first["id"]).json()
    assert (renamed["document"]["version"], renamed["document"]["family_id"]) == (2, first["id"])
