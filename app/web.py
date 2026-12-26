"""The web page: static files that use the same /v1 API as every other client."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

STATIC = Path(__file__).parent / "static"
router = APIRouter(include_in_schema=False)


@router.get("/")
async def index(request: Request) -> FileResponse:
    issuer = urlsplit(request.app.state.container.settings.oidc_issuer or "")
    sign_in = f" {issuer.scheme}://{issuer.netloc}" if issuer.netloc else ""
    # Only our own files run, so text from a document or an answer can never become a script.
    policy = (
        f"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'{sign_in}; "
        "img-src 'self' data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return FileResponse(STATIC / "index.html", headers={
        "Content-Security-Policy": policy, "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache",
    })


@router.get("/ui-config")
async def ui_config(request: Request) -> dict[str, str | None]:
    """What the page needs for the sign-in button. Nothing here is secret."""
    s = request.app.state.container.settings
    ready = bool(s.oidc_issuer and s.oidc_client_id)
    return {
        "issuer": s.oidc_issuer if ready else None,
        "client_id": s.oidc_client_id if ready else None,
    }
