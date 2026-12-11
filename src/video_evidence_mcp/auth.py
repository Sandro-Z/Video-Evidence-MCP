from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import OrderedDict, deque
from typing import Any, cast

import httpx
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from joserfc import jwt
from joserfc.jwk import KeySet
from joserfc.jwt import JWTClaimsRegistry
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from video_evidence_mcp.config import Settings

MCP_PATH = "/mcp"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


def create_oauth_proxy(settings: Settings) -> OIDCProxy:
    assert settings.public_base_url is not None
    assert settings.oauth_config_url is not None
    assert settings.oauth_client_id is not None
    assert settings.oauth_client_secret is not None
    return OIDCProxy(
        base_url=settings.public_base_url,
        config_url=settings.oauth_config_url,
        client_id=settings.oauth_client_id,
        client_secret=settings.oauth_client_secret.get_secret_value(),
        audience=settings.oauth_upstream_audience or None,
        required_scopes=settings.required_scopes,
        verify_id_token=True,
        forward_resource=False,
    )


def _is_loopback(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


class PublicSecurityMiddleware:
    """Apply HTTP access controls and limits before running MCP or OAuth handlers."""

    def __init__(
        self, app: ASGIApp, settings: Settings, oauth_proxy: OIDCProxy | None = None
    ) -> None:
        self.app = app
        self.settings = settings
        self.oauth_proxy = oauth_proxy
        self.semaphore = asyncio.Semaphore(settings.max_http_concurrency)
        self.hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._jwks: dict[str, Any] | None = None
        self._jwks_at = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_key = str(client[0]) if client else ""
        auth_mode = self.settings.auth_mode
        if (
            auth_mode == "none"
            and not self.settings.trusted_loopback_proxy
            and not _is_loopback(client_key)
        ):
            await JSONResponse({"error": "loopback_required"}, status_code=403)(
                scope, receive, send
            )
            return

        path = scope["path"]
        if path in {"/healthz", "/readyz"} or path.startswith("/.well-known/"):
            await self.app(scope, receive, send)
            return
        if not self._within_rate(client_key):
            await JSONResponse(
                {"error": "rate_limit_exceeded"}, status_code=429, headers={"Retry-After": "60"}
            )(scope, receive, send)
            return

        async with self.semaphore:
            if auth_mode != "none" and path.rstrip("/") == MCP_PATH:
                response = await self._authenticate(Headers(scope=scope))
                if response is not None:
                    await response(scope, receive, send)
                    return
            await self.app(scope, receive, send)

    def _within_rate(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - 60
        while self.hits:
            oldest = next(iter(self.hits))
            if self.hits[oldest][-1] >= cutoff:
                break
            self.hits.popitem(last=False)

        if key not in self.hits and len(self.hits) >= 4096:
            self.hits.popitem(last=False)
        bucket = self.hits.setdefault(key, deque())
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.settings.rate_limit_per_minute:
            return False
        bucket.append(now)
        self.hits.move_to_end(key)
        return True

    async def _authenticate(self, headers: Headers) -> JSONResponse | None:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        token = token.strip()
        required = self.settings.required_scopes
        status, error = 401, "invalid_token"
        if scheme.lower() == "bearer" and token:
            scopes = await self._token_scopes(token)
            if scopes is not None:
                if set(required) <= scopes:
                    return None
                status, error = 403, "insufficient_scope"

        metadata = f"{self.settings.public_base_url}{RESOURCE_METADATA_PATH}{MCP_PATH}"
        challenge = [f'resource_metadata="{metadata}"', f'scope="{" ".join(required)}"']
        if token:
            challenge.insert(0, f'error="{error}"')
        return JSONResponse(
            {"error": error},
            status_code=status,
            headers={"WWW-Authenticate": "Bearer " + ", ".join(challenge)},
        )

    async def _load_jwks(self) -> dict[str, Any]:
        if self._jwks is not None and time.monotonic() - self._jwks_at < 300:
            return self._jwks
        url = self.settings.oidc_jwks_url
        async with httpx.AsyncClient(timeout=10) as client:
            if not url:
                issuer = self.settings.oidc_issuer
                assert issuer is not None
                discovery = await client.get(
                    f"{issuer.rstrip('/')}/.well-known/openid-configuration"
                )
                discovery.raise_for_status()
                metadata = discovery.json()
                if metadata["issuer"] != issuer:
                    raise ValueError("OIDC discovery issuer does not match OIDC_ISSUER")
                url = httpx.URL(metadata["jwks_uri"])
                if url.scheme != "https" or not url.host or url.userinfo:
                    raise ValueError("OIDC discovery requires an HTTPS JWKS URL")
            response = await client.get(url)
            response.raise_for_status()
            self._jwks = response.json()
        self._jwks_at = time.monotonic()
        return self._jwks

    async def _token_scopes(self, token: str) -> set[str] | None:
        try:
            if self.oauth_proxy is not None:
                access = await self.oauth_proxy.verify_token(token)
                return set(access.scopes) if access is not None else None

            issuer = self.settings.oidc_issuer
            audience = self.settings.oidc_audience
            if issuer is None or audience is None:
                return None
            decoded = jwt.decode(
                token,
                KeySet.import_key_set(cast(Any, await self._load_jwks())),
                algorithms=["RS256", "ES256", "EdDSA"],
            )
            claims = decoded.claims
            JWTClaimsRegistry(
                iss={"essential": True, "value": issuer},
                aud={"essential": True, "value": audience},
                exp={"essential": True},
            ).validate(claims)
            scope = claims.get("scope", claims.get("scp", ""))
            return set(scope.split()) if isinstance(scope, str) else None
        except Exception:
            return None
