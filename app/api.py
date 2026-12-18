"""HTTP API (FastAPI). Versioned under /v1."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.container import Container
from app.domain import Document, QueryRequest, QueryResponse
from app.guardrails import GuardrailViolation, check_prompt_injection
from app.ingestion.parsers import PARSERS
from app.observability import RATE_LIMITED

router = APIRouter(prefix="/v1")


def get_container(request: Request) -> Container:
    return request.app.state.container


ContainerDep = Annotated[Container, Depends(get_container)]


async def get_tenant(
    container: ContainerDep, x_api_key: Annotated[str | None, Header()] = None
) -> str:
    """Authenticate the caller and resolve their tenant. Swap for OIDC/JWT in prod."""
    tenant = container.settings.api_key_map().get(x_api_key or "")
    if tenant is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-API-Key")
    allowed, retry_after = await container.limiter.allow(tenant)
    if not allowed:
        RATE_LIMITED.inc()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Rate limit exceeded",
            headers={"Retry-After": str(max(1, round(retry_after)))},
        )
    return tenant


TenantDep = Annotated[str, Depends(get_tenant)]


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED)
async def upload_document(
    container: ContainerDep, tenant: TenantDep, file: Annotated[UploadFile, File()]
) -> JSONResponse:
    filename = file.filename or "upload.txt"
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix not in PARSERS:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Supported types: {sorted(PARSERS)}"
        )
    max_bytes = container.settings.max_upload_mb * 1024 * 1024
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File too large")
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Empty file")

    doc, duplicate = await container.ingestion.submit(tenant, filename, data)
    return JSONResponse(
        status_code=status.HTTP_200_OK if duplicate else status.HTTP_202_ACCEPTED,
        content={"document": doc.model_dump(mode="json"), "duplicate": duplicate},
    )


@router.get("/documents")
async def list_documents(container: ContainerDep, tenant: TenantDep) -> list[Document]:
    return await container.store.list_documents(tenant)


@router.get("/documents/{document_id}")
async def get_document(container: ContainerDep, tenant: TenantDep, document_id: str) -> Document:
    doc = await container.store.get_document(tenant, document_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return doc


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(container: ContainerDep, tenant: TenantDep, document_id: str) -> None:
    if not await container.ingestion.delete(tenant, document_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")


@router.post("/query", response_model=QueryResponse)
async def query(container: ContainerDep, tenant: TenantDep, body: QueryRequest):
    try:
        if body.stream:
            # Run guardrails before committing to a 200 streaming response.
            check_prompt_injection(body.question)
            return StreamingResponse(
                container.query.answer_stream(tenant, body.question, body.top_k),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return await container.query.answer(tenant, body.question, body.top_k)
    except GuardrailViolation as exc:
        raise HTTPException(422, str(exc)) from exc
