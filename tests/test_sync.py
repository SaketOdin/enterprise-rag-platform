from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from app.config import Settings
from app.container import Container, build_container
from app.domain import DocumentStatus
from app.sync import connectors
from app.sync.connectors import RemoteFile, SourcesFile, SyncError, build_connector
from app.sync.engine import SyncEngine, SyncReport

MB = 1024 * 1024


@pytest.fixture
async def container(settings: Settings) -> AsyncIterator[Container]:
    c = build_container(settings)
    yield c
    await c.close()


class FakeSource:
    def __init__(self, **files: str) -> None:
        self.files = {f"{k}.md": v for k, v in files.items()}
        self.broken: set[str] = set()
        self.down = False

    async def list_files(self) -> list[RemoteFile]:
        if self.down:
            raise SyncError("HTTP 503")
        return [RemoteFile(f"id-{n}", n, str(hash(t)), len(t)) for n, t in self.files.items()]

    async def download(self, file: RemoteFile) -> bytes:
        if file.name in self.broken:
            raise SyncError("HTTP 500")
        return self.files[file.name].encode()


async def run(c: Container, source: FakeSource, groups: list[str] | None = None, **kw) -> SyncReport:
    report = await SyncEngine(c, **kw).run("t", "src", groups or ["hr"], source)
    while item := await c.queue.consume("test", block_ms=10):
        try:
            await c.ingestion.process(item[1])
        except Exception as exc:
            await c.ingestion.handle_failure(item[1], exc)
    return report


async def current(c: Container) -> dict[str, tuple[int, list[str]]]:
    docs = await c.store.list_documents("t", None)
    return {d.filename: (d.version, d.allowed_groups) for d in docs}


async def test_add_change_and_delete(container: Container) -> None:
    source = FakeSource(a="one", b="two", c="three")
    assert await run(container, source) == SyncReport(added=3)
    assert await run(container, source) == SyncReport(unchanged=3)
    source.files["a.md"] = "one changed"
    del source.files["b.md"]
    assert await run(container, source) == SyncReport(updated=1, unchanged=1, deleted=1)
    assert await current(container) == {"a.md": (2, ["hr"]), "c.md": (1, ["hr"])}
    events = await container.activity.store.list_events("t", 10, user_id="sync:src")
    assert [e.action for e in events] == ["delete", "upload", "upload", "upload", "upload"]


async def test_outages_and_mass_disappearance_delete_nothing(container: Container) -> None:
    source = FakeSource(a="one", b="two", c="three")
    await run(container, source)
    source.down = True
    with pytest.raises(SyncError):
        await run(container, source)
    source.down, source.files = False, {"a.md": "one"}
    assert await run(container, source) == SyncReport(unchanged=1, deletions_held=2)
    source.files = {}
    assert (await run(container, source)).deletions_held == 3
    assert len(await current(container)) == 3
    assert (await run(container, source, confirm_deletes=True)).deleted == 3
    assert await current(container) == {}


async def test_one_bad_file_does_not_stop_the_rest_and_is_retried(container: Container) -> None:
    source = FakeSource(a="one", b="two")
    source.broken = {"a.md"}
    assert await run(container, source) == SyncReport(added=1, failed=1)
    source.broken = set()
    assert await run(container, source) == SyncReport(added=1, unchanged=1)
    source.files["b.md"] = "   "  # ingestion fails: no text
    await run(container, source)
    assert (await run(container, source)).updated == 1  # tried again
    docs = {d.filename: d for d in await container.store.list_documents("t", None)}
    assert docs["b.md"].is_current and docs["b.md"].status is DocumentStatus.READY
    # Deleting must also remove the older good version, not only the failed one.
    del source.files["b.md"]
    assert (await run(container, source)).deleted == 1
    assert list(await current(container)) == ["a.md"]


async def test_configured_groups_and_manual_changes(container: Container) -> None:
    source = FakeSource(a="one", b="two")
    await run(container, source, ["everyone"])
    [doc] = [d for d in await container.store.list_documents("t", None) if d.filename == "a.md"]
    await container.ingestion.set_access("t", doc.id, ["board"])
    source.files["a.md"] = "one changed"
    await run(container, source, ["everyone"])
    assert await current(container) == {"a.md": (2, ["board"]), "b.md": (1, ["everyone"])}
    source.broken = {"a.md", "b.md"}
    await run(container, source, ["hr"])
    assert {g for _, groups in (await current(container)).values() for g in groups} == {"hr"}


async def test_same_name_twice_unsupported_and_removed_here(container: Container) -> None:
    class Two(FakeSource):
        async def list_files(self) -> list[RemoteFile]:
            return [
                RemoteFile("1", "same.md", "1"), RemoteFile("2", "same.md", "1"),
                RemoteFile("3", "film.mp4", "1"), RemoteFile("4", "same.md", "1", size=999 * MB),
            ]

    source = Two(same="text")
    assert await run(container, source) == SyncReport(added=2, skipped=2)
    docs = await container.store.list_documents("t", None)
    assert len(docs) == 2  # the same name and text, but two files that can change separately
    await container.ingestion.delete("t", docs[0].id)
    assert await run(container, source) == SyncReport(unchanged=2, skipped=2)
    assert len(await container.store.list_documents("t", None)) == 1


# ---------------------------------------------------------------- connectors, against fake services


def connector(respond, max_bytes: int = MB, **fields):
    config = {"name": "n", "tenant": "t", "allowed_groups": ["hr"], **fields}
    source = SourcesFile.model_validate({"sources": [config]}).sources[0]
    return build_connector(source, httpx.AsyncClient(transport=httpx.MockTransport(respond)), max_bytes)


SHAREPOINT = {
    "type": "sharepoint", "directory_id": "dir", "client_id": "app", "client_secret_env": "SP_SECRET",
    "drive_id": "d!1", "folder": "Policies/HR docs",
}


async def test_sharepoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SP_SECRET", "s3cret")

    def respond(request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "login.microsoftonline.com":
            form = parse_qs(request.content.decode())
            assert form["client_secret"] == ["s3cret"] and url.path == "/dir/oauth2/v2.0/token"
            return httpx.Response(200, json={"access_token": "tok"})
        if url.host == "files.example.test":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=b"data")
        assert request.headers["authorization"] == "Bearer tok"
        file = {"id": "f1", "name": "a.docx", "cTag": "c1", "size": 4, "file": {}}
        match url.raw_path.decode():
            case "/v1.0/drives/d%211/root:/Policies/HR%20docs:/children":
                return httpx.Response(200, json={
                    "value": [file, {"id": "sub", "name": "Sub", "folder": {}}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/page2",
                })
            case "/v1.0/page2":
                return httpx.Response(200, json={"value": [{**file, "id": "f2"}]})
            case "/v1.0/drives/d%211/items/sub/children":
                return httpx.Response(200, json={"value": [{**file, "id": "f3"}]})
            case "/v1.0/drives/d%211/items/f1/content":
                return httpx.Response(302, headers={"location": "https://files.example.test/x"})
        raise AssertionError(url)

    c = connector(respond, **SHAREPOINT)
    files = await c.list_files()
    assert {f.id for f in files} == {"f1", "f2", "f3"} and files[0].revision == "c1"
    assert await c.download(files[0]) == b"data"


async def test_google_drive(tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    account = tmp_path / "account.json"
    account.write_text(json.dumps({"client_email": "bot@x.test", "private_key": pem, "type": "x"}))
    doc = "application/vnd.google-apps.document"

    def respond(request: httpx.Request) -> httpx.Response:
        url, q = request.url, request.url.params
        if url.host == "oauth2.googleapis.com":
            assertion = parse_qs(request.content.decode())["assertion"][0]
            claims = jwt.decode(assertion, key.public_key(), ["RS256"], audience=str(url))
            assert claims["scope"].endswith("drive.readonly")
            return httpx.Response(200, json={"access_token": "tok"})
        if url.path.endswith("/export"):
            assert q["mimeType"].endswith("wordprocessingml.document")
            return httpx.Response(200, content=b"docx")
        if q.get("alt") == "media":
            return httpx.Response(200, content=b"pdf")
        if q["q"].startswith("'sub'"):
            loop = {"id": "root", "name": "loop", "mimeType": connectors.GoogleDrive.FOLDER}
            return httpx.Response(200, json={"files": [loop]})
        if "pageToken" not in q:
            native = {"id": "1", "name": "Plan", "mimeType": doc, "modifiedTime": "m1"}
            return httpx.Response(200, json={"files": [native], "nextPageToken": "p2"})
        return httpx.Response(200, json={"files": [
            {"id": "sub", "name": "Sub", "mimeType": connectors.GoogleDrive.FOLDER},
            {"id": "2", "name": "b.pdf", "mimeType": "application/pdf", "md5Checksum": "h", "size": "9"},
        ]})

    c = connector(respond, type="google_drive", folder_id="root", service_account_file=str(account))
    plan, pdf = await c.list_files()
    assert (plan.name, plan.revision, pdf.revision, pdf.size) == ("Plan.docx", "m1", "h", 9)
    assert [await c.download(plan), await c.download(pdf)] == [b"docx", b"pdf"]


CONFLUENCE = {
    "type": "confluence", "base_url": "https://acme.atlassian.net/", "space_key": "HR",
    "email": "bot@x.test", "api_token_env": "CF_TOKEN",
}


async def test_confluence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_TOKEN", "t0ken")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Basic ")
        page = {"id": 7, "title": "Q&A <new>", "version": {"number": 3}}
        path = request.url.path
        if path == "/wiki/api/v2/spaces":
            return httpx.Response(200, json={"results": [{"id": "55"}]})
        if path == "/wiki/api/v2/spaces/55/pages":
            links = {} if "cursor" in request.url.params else {
                "next": "/wiki/api/v2/spaces/55/pages?cursor=x"
            }
            return httpx.Response(200, json={"results": [page], "_links": links})
        assert path == "/wiki/api/v2/pages/7"
        return httpx.Response(200, json={**page, "body": {"view": {"value": "<p>Text</p>"}}})

    c = connector(respond, **CONFLUENCE)
    files = await c.list_files()
    assert len(files) == 2 and files[0].revision == "3" and files[0].name == "Q&A <new>.html"
    assert await c.download(files[0]) == b"<h1>Q&amp;A &lt;new&gt;</h1>\n<p>Text</p>"


async def test_errors_retries_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(connectors.asyncio, "sleep", no_sleep)
    replies = [httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(503)]

    def flaky(request: httpx.Request) -> httpx.Response:
        return replies.pop(0) if replies else httpx.Response(200, json={"results": []})

    monkeypatch.delenv("CF_TOKEN", raising=False)
    with pytest.raises(SyncError, match="CF_TOKEN"):
        await connector(flaky, **CONFLUENCE).list_files()
    monkeypatch.setenv("CF_TOKEN", "x")
    with pytest.raises(SyncError, match="not found"):
        await connector(flaky, **CONFLUENCE).list_files()
    assert waits == [7, 4]

    file = RemoteFile("1", "a", "1")
    monkeypatch.setenv("SP_SECRET", "x")
    for reply, message in (
        (httpx.Response(500), "after 4 tries"),
        (httpx.Response(403, text="secret detail"), "HTTP 403"),
        (httpx.Response(200, content=b"x" * 100), "too large"),
        (httpx.Response(200, json={"value": [], "@odata.nextLink": "https://evil.test/x"}), "evil.test"),
    ):
        def respond(request: httpx.Request, reply=reply) -> httpx.Response:
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "tok"})
            assert request.url.host == "graph.microsoft.com"
            return httpx.Response(reply.status_code, content=reply.content)

        c = connector(respond, 90, **SHAREPOINT)
        with pytest.raises(SyncError, match=message):
            await (c.list_files() if "evil" in message else c.download(file))


def test_configuration_mistakes_are_found_at_start() -> None:
    good = {"name": "n", "tenant": "t", "allowed_groups": ["hr"], **CONFLUENCE}
    SourcesFile.model_validate({"sources": [good]})
    for bad in (
        {k: v for k, v in good.items() if k != "allowed_groups"},
        {**good, "allowed_groups": []},
        {**good, "base_url": "http://acme.test"},
        {**good, "api_token": "typed in by mistake"},
    ):
        with pytest.raises(ValidationError):
            SourcesFile.model_validate({"sources": [bad]})
    with pytest.raises(ValidationError):
        SourcesFile.model_validate({"sources": [good, good]})
