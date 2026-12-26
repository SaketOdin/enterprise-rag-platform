"""Authentication: API keys for scripts, and company sign-in (OpenID Connect) for people.

Sign-in works with any provider that issues signed JWTs, such as Microsoft Entra ID or Okta. The
company is looked up from a claim in ``RAG_OIDC_TENANTS``; an unknown company is refused.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import jwt

from app.access import EVERYONE, Principal
from app.config import Settings

ALGORITHMS = ["RS256", "ES256"]
KEY_REFRESH_SECONDS = 60  # an unknown key id can trigger at most one download per minute


class AuthError(Exception):
    pass


class Authenticator:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._s = settings
        self._admins = settings.csv(settings.admin_groups)
        self._editors = settings.csv(settings.editor_groups)
        self._keys = dict(self._parse_key(e) for e in settings.csv(settings.api_keys))
        self._tenants = settings.pairs(settings.oidc_tenants)
        self._audiences = sorted(settings.csv(settings.oidc_audience))
        self._client = client or (httpx.AsyncClient(timeout=10) if settings.oidc_issuer else None)
        self._jwks: dict[str, Any] = {}
        self._fetched_at = float("-inf")
        self._lock = asyncio.Lock()
        if settings.oidc_issuer and not (self._audiences and self._tenants):
            raise ValueError("RAG_OIDC_ISSUER also needs RAG_OIDC_AUDIENCE and RAG_OIDC_TENANTS")

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()

    def _parse_key(self, entry: str) -> tuple[str, Principal]:
        """``key:tenant`` has full access; ``key:tenant:user:group1|group2`` acts as that user."""
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) == 2 and all(parts):
            return parts[0], Principal(parts[1], "api-key", is_admin=True, is_editor=True)
        if len(parts) == 4 and all(parts[:3]):
            return parts[0], self._principal(parts[1], parts[2], parts[3].split("|"))
        raise ValueError("RAG_API_KEYS entries must be key:tenant or key:tenant:user:group1|group2")

    def _principal(self, tenant: str, user: str, groups: list[str]) -> Principal:
        names = frozenset(g.strip() for g in groups if g.strip()) - {EVERYONE}
        return Principal(
            tenant, user, names,
            is_admin=bool(names & self._admins), is_editor=bool(names & self._editors),
        )

    async def authenticate(self, api_key: str | None, authorization: str | None) -> Principal:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() == "bearer" and token and self._s.oidc_issuer:
            return await self._verify(token.strip())
        principal = self._keys.get(api_key or "")
        if principal is None:
            raise AuthError("Invalid or missing credentials")
        return principal

    async def _verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
            key = await self._signing_key(str(header.get("kid", "")))
            claims = jwt.decode(
                token, key=key, algorithms=ALGORITHMS, audience=self._audiences,
                issuer=self._s.oidc_issuer, leeway=30,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(f"Invalid sign-in token: {type(exc).__name__}") from exc
        tenant = self._tenants.get(str(claims.get(self._s.oidc_tenant_claim, "")))
        if tenant is None:
            raise AuthError("Your company is not set up here")
        groups = claims.get(self._s.oidc_groups_claim) or []
        if not isinstance(groups, list):
            groups = [groups]
        user = claims.get(self._s.oidc_user_claim) or claims["sub"]
        return self._principal(tenant, str(user), [str(g) for g in groups])

    async def _signing_key(self, kid: str) -> Any:
        if kid not in self._jwks:
            async with self._lock:
                if kid not in self._jwks and time.monotonic() - self._fetched_at > KEY_REFRESH_SECONDS:
                    await self._download_keys()
        if kid not in self._jwks:
            raise jwt.InvalidKeyError("unknown signing key")
        return self._jwks[kid]

    async def _download_keys(self) -> None:
        assert self._client is not None
        try:
            url = self._s.oidc_jwks_url
            if not url:
                issuer = (self._s.oidc_issuer or "").rstrip("/")
                found = await self._client.get(f"{issuer}/.well-known/openid-configuration")
                url = found.raise_for_status().json()["jwks_uri"]
            data = (await self._client.get(url)).raise_for_status().json()
            self._jwks = {k.key_id: k.key for k in jwt.PyJWKSet.from_dict(data).keys if k.key_id}
            self._fetched_at = time.monotonic()
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise jwt.InvalidKeyError("could not load the sign-in provider's keys") from exc
