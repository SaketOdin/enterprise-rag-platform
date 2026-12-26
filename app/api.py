"""HTTP API (FastAPI). Versioned under /v1."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi import status as http
from fastapi.responses import JSONResponse, StreamingResponse

from app.access import AccessMismatchError, Principal, normalize_groups
from app.activity import BudgetExceeded
from app.auth import AuthError
from app.container import Container
from app.domain import (
    AccessUpdate,
    AuditEvent,
    Document,
    DocumentText,
    Feedback,
    Me,
    QueryRecord,
    QueryRequest,
    QueryResponse,
    UsageReport,
)
from app.guardrails import GuardrailViolation
from app.ingestion.parsers import PARSERS, file_suffix
from app.observability import RATE_LIMITED
from app.versioning import AmbiguousFilenameError

router = APIRouter(prefix="/v1")


def get_container(request: Request) -> Container:
    return request.app.state.container


ContainerDep = Annotated[Container, Depends(get_container)]


async def get_principal(
    container: ContainerDep,
    x_api_key: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """Who is calling, from an API key or a sign-in token."""
    try:
        principal = await container.auth.authenticate(x_api_key, authorization)
    except AuthError as exc:
        raise HTTPException(
            http.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}
        ) from exc
    allowed, retry_after = await container.limiter.allow(principal.tenant_id)
    if not allowed:
        RATE_LIMITED.inc()
        raise HTTPException(
            http.HTTP_429_TOO_MANY_REQUESTS,
            "Rate limit exceeded",
            headers={"Retry-After": str(max(1, round(retry_after)))},
        )
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def get_editor(who: PrincipalDep) -> Principal:
    if not who.can_edit:
        raise HTTPException(http.HTTP_403_FORBIDDEN, "You can read documents but not change them")
    return who


def get_admin(who: PrincipalDep) -> Principal:
    if not who.is_admin:
        raise HTTPException(http.HTTP_403_FORBIDDEN, "Only admins can do this")
    return who


EditorDep = Annotated[Principal, Depends(get_editor)]
AdminDep = Annotated[Principal, Depends(get_admin)]
LimitQuery = Annotated[int, Query(ge=1, le=500)]


@router.get("/me")
async def me(who: PrincipalDep) -> Me:
    return Me(
        tenant_id=who.tenant_id, user_id=who.user_id, groups=sorted(who.groups),
        is_admin=who.is_admin, can_edit=who.can_edit,
    )


# ---------------------------------------------------------------- documents


@router.post("/documents", status_code=http.HTTP_202_ACCEPTED)
async def upload_document(
    container: ContainerDep,
    who: EditorDep,
    file: Annotated[UploadFile, File()],
    replaces: Annotated[
        str | None,
        Form(description="Id of the document this file updates, when its filename has changed"),
    ] = None,
    new_document: Annotated[
        bool, Form(description="Keep it separate from an existing document with the same filename")
    ] = False,
    allowed_groups: Annotated[
        str | None,
        Form(description="Comma-separated groups that may read it. Default: everyone in the company"),
    ] = None,
) -> JSONResponse:
    if replaces and new_document:
        raise HTTPException(422, "Use either 'replaces' or 'new_document', not both")
    groups = None
    if allowed_groups is not None:
        groups = normalize_groups(allowed_groups.split(","))
        if not groups:
            raise HTTPException(422, "'allowed_groups' is empty")
        if not who.may_share_with(groups):
            raise HTTPException(http.HTTP_403_FORBIDDEN, "You can only share with your own groups")
    filename = file.filename or "upload.txt"
    if file_suffix(filename) not in PARSERS:
        raise HTTPException(
            http.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Supported types: {', '.join(sorted(PARSERS))}"
        )
    max_bytes = container.settings.max_upload_mb * 1024 * 1024
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(413, "File too large")
    if not data:
        raise HTTPException(http.HTTP_400_BAD_REQUEST, "Empty file")

    try:
        doc, duplicate = await container.ingestion.submit(
            who.tenant_id, filename, data, replaces=replaces, new_document=new_document,
            access=who.access, allowed_groups=groups,
        )
    except LookupError as exc:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Document to replace not found") from exc
    except (AmbiguousFilenameError, AccessMismatchError) as exc:
        raise HTTPException(http.HTTP_409_CONFLICT, str(exc)) from exc
    if not duplicate:
        await container.activity.audit(
            who, "upload", doc.id, filename=filename, version=doc.version, groups=doc.allowed_groups
        )
    return JSONResponse(
        status_code=http.HTTP_200_OK if duplicate else http.HTTP_202_ACCEPTED,
        content={"document": doc.model_dump(mode="json"), "duplicate": duplicate},
    )


@router.get("/documents")
async def list_documents(
    container: ContainerDep, who: PrincipalDep, limit: LimitQuery = 100
) -> list[Document]:
    return await container.store.list_documents(who.tenant_id, who.access, limit)


@router.get("/documents/{document_id}")
async def get_document(container: ContainerDep, who: PrincipalDep, document_id: str) -> Document:
    # Not allowed looks the same as not there, so nobody can probe for confidential documents.
    doc = await container.store.get_document(who.tenant_id, document_id, who.access)
    if doc is None:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Document not found")
    return doc


@router.get("/documents/{document_id}/versions")
async def list_versions(
    container: ContainerDep, who: PrincipalDep, document_id: str
) -> list[Document]:
    """The document's history, newest version first."""
    await get_document(container, who, document_id)
    return await container.store.list_versions(who.tenant_id, document_id)


@router.get("/documents/{document_id}/text")
async def get_document_text(
    container: ContainerDep, who: PrincipalDep, document_id: str
) -> DocumentText:
    """What this version says. Also works for versions that search no longer uses."""
    doc = await get_document(container, who, document_id)
    chunks = await container.store.get_chunks(who.tenant_id, document_id)
    await container.activity.audit(who, "read", doc.id, filename=doc.filename, version=doc.version)
    return DocumentText(document=doc, chunks=[c.text for c in chunks])


@router.put("/documents/{document_id}/access")
async def set_document_access(
    container: ContainerDep, who: AdminDep, document_id: str, body: AccessUpdate
) -> Document:
    """Change who can read a document, including its older versions."""
    groups = normalize_groups(body.allowed_groups)
    if not groups:
        raise HTTPException(422, "'allowed_groups' is empty")
    before = await get_document(container, who, document_id)
    doc = await container.ingestion.set_access(who.tenant_id, document_id, groups)
    if doc is None:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Document not found")
    await container.activity.audit(
        who, "access_changed", doc.id, filename=doc.filename, before=before.allowed_groups, after=groups
    )
    return doc


@router.delete("/documents/{document_id}", status_code=http.HTTP_204_NO_CONTENT)
async def delete_document(container: ContainerDep, who: EditorDep, document_id: str) -> None:
    """Deleting the current version deletes the document and its whole history."""
    doc = await get_document(container, who, document_id)
    if not await container.ingestion.delete(who.tenant_id, document_id):
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Document not found")
    await container.activity.audit(
        who, "delete", doc.id, filename=doc.filename, version=doc.version, was_current=doc.is_current
    )


# ---------------------------------------------------------------- questions


@router.post("/query", response_model=QueryResponse)
async def query(container: ContainerDep, who: PrincipalDep, body: QueryRequest):
    try:
        prepared = await container.query.prepare(who, body)
    except GuardrailViolation as exc:
        raise HTTPException(422, str(exc)) from exc
    except BudgetExceeded as exc:
        raise HTTPException(http.HTTP_429_TOO_MANY_REQUESTS, str(exc)) from exc
    if body.stream:
        return StreamingResponse(
            container.query.stream(prepared),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return await container.query.finish(prepared)


@router.post("/queries/{query_id}/feedback", status_code=http.HTTP_204_NO_CONTENT)
async def send_feedback(
    container: ContainerDep, who: PrincipalDep, query_id: str, body: Feedback
) -> None:
    """Rate an answer you received. Sending it again replaces your earlier rating."""
    if not await container.activity.rate(who, query_id, body.helpful, body.comment):
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Question not found")


# ---------------------------------------------------------------- admin


@router.get("/queries")
async def list_queries(
    container: ContainerDep, who: AdminDep, helpful: bool | None = None, limit: LimitQuery = 100
) -> list[QueryRecord]:
    """Recent questions and answers. ``helpful=false`` shows the ones users marked as bad."""
    return await container.activity.store.list_queries(who.tenant_id, limit, helpful)


@router.get("/usage")
async def usage(container: ContainerDep, who: AdminDep) -> UsageReport:
    """What this month's questions cost, per user."""
    return await container.activity.usage_report(who.tenant_id)


@router.get("/audit")
async def audit(
    container: ContainerDep,
    who: AdminDep,
    limit: LimitQuery = 100,
    before: Annotated[int | None, Query(description="Only events with a lower id (next page)")] = None,
    action: str | None = None,
    user_id: str | None = None,
) -> list[AuditEvent]:
    """Who did what, newest first."""
    return await container.activity.store.list_events(who.tenant_id, limit, before, action, user_id)
