"""Reading files from outside systems. Every connector can only list and download."""

from __future__ import annotations

import asyncio
import html
import os
import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import quote, urljoin, urlsplit

import httpx
import jwt
from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_TRIES = 4
MAX_WAIT_SECONDS = 60


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class RemoteFile:
    id: str
    name: str
    revision: str  # changes whenever the content changes
    size: int = 0
    kind: str = ""  # connector specific


class Connector(Protocol):
    async def list_files(self) -> list[RemoteFile]:
        """Every file. Must raise, not return a part, when something goes wrong: files missing
        from this list are deleted here too."""
        ...

    async def download(self, file: RemoteFile) -> bytes: ...


# ---------------------------------------------------------------- configuration


class _Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    tenant: str = Field(min_length=1)
    # Required: permissions in the outside system are not copied, so someone has to decide this.
    allowed_groups: list[str] = Field(min_length=1)


class SharePointSource(_Source):
    type: Literal["sharepoint"]
    directory_id: str
    client_id: str
    client_secret_env: str
    drive_id: str
    folder: str = ""


class GoogleDriveSource(_Source):
    type: Literal["google_drive"]
    folder_id: str
    service_account_file: str


class ConfluenceSource(_Source):
    type: Literal["confluence"]
    base_url: str  # https://your-company.atlassian.net
    space_key: str
    email: str
    api_token_env: str

    @field_validator("base_url")
    @classmethod
    def _https(cls, value: str) -> str:
        if urlsplit(value).scheme != "https":
            raise ValueError("must start with https://")
        return value.rstrip("/")


Source = Annotated[SharePointSource | GoogleDriveSource | ConfluenceSource, Field(discriminator="type")]


class SourcesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Source]

    @field_validator("sources")
    @classmethod
    def _unique(cls, value: list[Any]) -> list[Any]:
        names = [(s.tenant, s.name) for s in value]
        if len(set(names)) != len(names):
            raise ValueError("two sources of one tenant have the same name")
        return value


def _secret(variable: str) -> str:
    value = os.environ.get(variable, "")
    if not value:
        raise SyncError(f"The environment variable {variable} is not set")
    return value


# ---------------------------------------------------------------- HTTP


class _Http:
    def __init__(self, base: str, client: httpx.AsyncClient, max_bytes: int) -> None:
        self.base = base
        self._client = client
        self._max_bytes = max_bytes
        self.headers: dict[str, str] = {}

    def _same_host(self, url: str) -> str:
        """Next-page links come from the response, so don't send our credentials just anywhere."""
        full = urljoin(self.base + "/", url)
        ours, theirs = urlsplit(self.base), urlsplit(full)
        if (theirs.scheme, theirs.netloc) != (ours.scheme, ours.netloc):
            raise SyncError(f"Refusing to follow a link to {theirs.netloc}")
        return full

    async def request(self, method: str, url: str, **kwargs: Any) -> bytes:
        full = self._same_host(url)
        for attempt in range(1, MAX_TRIES + 1):
            wait: float = 2**attempt
            try:
                # Authorization is dropped by httpx when a download redirects to another host.
                async with self._client.stream(
                    method, full, headers=self.headers, follow_redirects=True, **kwargs
                ) as resp:
                    if resp.status_code == 429 or resp.status_code >= 500:
                        after = resp.headers.get("retry-after", "")
                        wait = float(after) if after.isdigit() else wait
                        error = f"HTTP {resp.status_code}"
                    elif resp.is_error:
                        raise SyncError(f"{urlsplit(full).path}: HTTP {resp.status_code}")
                    else:
                        body = bytearray()
                        async for part in resp.aiter_bytes():
                            body += part
                            if len(body) > self._max_bytes:
                                raise SyncError("The file is too large")
                        return bytes(body)
            except httpx.TransportError as exc:
                error = repr(exc)
            if attempt < MAX_TRIES:
                await asyncio.sleep(min(wait, MAX_WAIT_SECONDS))
        raise SyncError(f"{urlsplit(full).path}: {error} after {MAX_TRIES} tries")

    async def json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return httpx.Response(200, content=await self.request("GET", url, **kwargs)).json()


async def _token(client: httpx.AsyncClient, url: str, form: dict[str, str]) -> str:
    try:
        resp = await client.post(url, data=form)
    except httpx.TransportError as exc:
        raise SyncError(f"Could not reach the sign-in service: {exc!r}") from exc
    if resp.is_error:  # the body may repeat what was sent, so don't include it
        raise SyncError(f"Sign-in failed: HTTP {resp.status_code}")
    return resp.json()["access_token"]


# ---------------------------------------------------------------- connectors


class SharePoint:
    """A document library, through Microsoft Graph with an app registration."""

    def __init__(self, source: SharePointSource, client: httpx.AsyncClient, max_bytes: int) -> None:
        self._s = source
        self._client = client
        self._http = _Http("https://graph.microsoft.com", client, max_bytes)
        self._signed_in_at = float("-inf")

    async def _sign_in(self) -> None:
        if time.monotonic() - self._signed_in_at < 1800:  # tokens last about an hour
            return
        token = await _token(
            self._client,
            f"https://login.microsoftonline.com/{quote(self._s.directory_id, safe='')}/oauth2/v2.0/token",
            {
                "grant_type": "client_credentials", "client_id": self._s.client_id,
                "client_secret": _secret(self._s.client_secret_env),
                "scope": "https://graph.microsoft.com/.default",
            },
        )
        self._http.headers = {"Authorization": f"Bearer {token}"}
        self._signed_in_at = time.monotonic()

    async def list_files(self) -> list[RemoteFile]:
        await self._sign_in()
        drive = f"/v1.0/drives/{quote(self._s.drive_id, safe='')}"
        folder = quote(self._s.folder.strip("/"))
        waiting = [f"{drive}/root:/{folder}:/children" if folder else f"{drive}/root/children"]
        files: list[RemoteFile] = []
        while waiting:
            await self._sign_in()
            page = await self._http.json(waiting.pop())
            if following := page.get("@odata.nextLink"):
                waiting.append(following)
            for item in page["value"]:
                if "folder" in item:
                    waiting.append(f"{drive}/items/{quote(item['id'], safe='')}/children")
                elif "file" in item:
                    revision = item.get("cTag") or item["lastModifiedDateTime"]
                    files.append(RemoteFile(item["id"], item["name"], revision, item.get("size", 0)))
        return files

    async def download(self, file: RemoteFile) -> bytes:
        await self._sign_in()
        drive, item = quote(self._s.drive_id, safe=""), quote(file.id, safe="")
        return await self._http.request("GET", f"/v1.0/drives/{drive}/items/{item}/content")


class GoogleDrive:
    """A folder shared with a service account. Google's own formats are exported as Office files."""

    FOLDER = "application/vnd.google-apps.folder"
    _OFFICE = "application/vnd.openxmlformats-officedocument."
    EXPORTS = {
        "application/vnd.google-apps.document": (".docx", _OFFICE + "wordprocessingml.document"),
        "application/vnd.google-apps.spreadsheet": (".xlsx", _OFFICE + "spreadsheetml.sheet"),
        "application/vnd.google-apps.presentation": (".pptx", _OFFICE + "presentationml.presentation"),
    }

    def __init__(self, source: GoogleDriveSource, client: httpx.AsyncClient, max_bytes: int) -> None:
        self._s = source
        self._client = client
        self._http = _Http("https://www.googleapis.com", client, max_bytes)
        self._signed_in_at = float("-inf")

    async def _sign_in(self) -> None:
        if time.monotonic() - self._signed_in_at < 1800:
            return
        try:
            text = await asyncio.to_thread(_read_text, self._s.service_account_file)
            account = SourceAccount.model_validate_json(text)
        except (OSError, ValueError) as exc:
            raise SyncError(f"Can't read the service account file: {type(exc).__name__}") from exc
        now = int(time.time())
        url = "https://oauth2.googleapis.com/token"
        assertion = jwt.encode(
            {
                "iss": account.client_email, "aud": url, "iat": now, "exp": now + 3600,
                "scope": "https://www.googleapis.com/auth/drive.readonly",
            },
            account.private_key, algorithm="RS256",
        )
        grant = "urn:ietf:params:oauth:grant-type:jwt-bearer"
        token = await _token(self._client, url, {"grant_type": grant, "assertion": assertion})
        self._http.headers = {"Authorization": f"Bearer {token}"}
        self._signed_in_at = time.monotonic()

    async def list_files(self) -> list[RemoteFile]:
        files: dict[str, RemoteFile] = {}
        folders, seen = [self._s.folder_id], {self._s.folder_id}
        while folders:
            folder = folders.pop().replace("\\", "\\\\").replace("'", "\\'")
            params = {
                "q": f"'{folder}' in parents and trashed=false", "pageSize": "1000",
                "fields": "nextPageToken,incompleteSearch,"
                "files(id,name,mimeType,md5Checksum,modifiedTime,size)",
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }
            while True:
                await self._sign_in()
                page = await self._http.json("/drive/v3/files", params=params)
                if page.get("incompleteSearch"):
                    raise SyncError("Google returned an incomplete list")
                for f in page["files"]:
                    if f["mimeType"] == self.FOLDER:
                        if f["id"] not in seen:
                            seen.add(f["id"])
                            folders.append(f["id"])
                        continue
                    suffix = self.EXPORTS.get(f["mimeType"], ("", ""))[0]
                    files[f["id"]] = RemoteFile(
                        f["id"], f["name"] + suffix, f.get("md5Checksum") or f["modifiedTime"],
                        int(f.get("size", 0)), f["mimeType"],
                    )
                if not page.get("nextPageToken"):
                    break
                params["pageToken"] = page["nextPageToken"]
        return list(files.values())

    async def download(self, file: RemoteFile) -> bytes:
        await self._sign_in()
        url = f"/drive/v3/files/{quote(file.id, safe='')}"
        if export := self.EXPORTS.get(file.kind):
            return await self._http.request("GET", f"{url}/export", params={"mimeType": export[1]})
        return await self._http.request("GET", url, params={"alt": "media", "supportsAllDrives": "true"})


class SourceAccount(BaseModel):
    client_email: str
    private_key: str


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


class Confluence:
    """The pages of a Confluence Cloud space."""

    def __init__(self, source: ConfluenceSource, client: httpx.AsyncClient, max_bytes: int) -> None:
        self._s = source
        self._http = _Http(source.base_url, client, max_bytes)

    def _auth(self) -> httpx.BasicAuth:
        return httpx.BasicAuth(self._s.email, _secret(self._s.api_token_env))

    async def list_files(self) -> list[RemoteFile]:
        found = await self._http.json(
            "/wiki/api/v2/spaces", params={"keys": self._s.space_key}, auth=self._auth()
        )
        if not found["results"]:
            raise SyncError(f"Space {self._s.space_key} not found")
        url = f"/wiki/api/v2/spaces/{found['results'][0]['id']}/pages?status=current&limit=100"
        files: list[RemoteFile] = []
        while url:
            page = await self._http.json(url, auth=self._auth())
            files += [
                RemoteFile(str(p["id"]), f"{p['title']}.html", str(p["version"]["number"]))
                for p in page["results"]
            ]
            url = page.get("_links", {}).get("next", "")
        return files

    async def download(self, file: RemoteFile) -> bytes:
        page = await self._http.json(
            f"/wiki/api/v2/pages/{quote(file.id, safe='')}", params={"body-format": "view"},
            auth=self._auth(),
        )
        body = page["body"]["view"]["value"]
        return f"<h1>{html.escape(page['title'])}</h1>\n{body}".encode()


def build_connector(source: Any, client: httpx.AsyncClient, max_bytes: int) -> Connector:
    if isinstance(source, SharePointSource):
        return SharePoint(source, client, max_bytes)
    if isinstance(source, GoogleDriveSource):
        return GoogleDrive(source, client, max_bytes)
    return Confluence(source, client, max_bytes)
