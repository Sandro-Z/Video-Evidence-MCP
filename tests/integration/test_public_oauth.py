from __future__ import annotations

import base64
import hashlib
import secrets
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import settings as fastmcp_settings
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration, OIDCProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier
from joserfc import jwt
from joserfc.jwk import RSAKey
from pydantic import ValidationError
from starlette.applications import Starlette

from video_evidence_mcp.auth import PublicSecurityMiddleware
from video_evidence_mcp.config import Settings
from video_evidence_mcp.server import create_app

PUBLIC_ORIGIN = "https://mcp.example.test"
PROVIDER = "https://login.example.test"
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_default_listener_requires_loopback_without_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOST", raising=False)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert settings.host == "0.0.0.0"
    app = create_app(settings)
    async with httpx.AsyncClient(
        base_url="http://localhost",
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
    async with httpx.AsyncClient(
        base_url="http://localhost",
        transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 12345)),
    ) as client:
        assert (await client.get("/mcp")).status_code == 403

    with pytest.raises(ValidationError, match="Public MCP requires"):
        Settings(_env_file=None, require_auth=True)
    with pytest.raises(ValidationError, match="PUBLIC_BASE_URL"):
        Settings(_env_file=None, auth_mode="oauth", public_base_url="http://mcp.example.test")


async def test_oidc_protects_the_configured_public_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,
        auth_mode="oidc",
        data_dir=tmp_path,
        public_base_url=f"{PUBLIC_ORIGIN}/",
        oidc_issuer=PROVIDER,
        oidc_audience=f"{PUBLIC_ORIGIN}/mcp",
    )
    signing_key = RSAKey.generate_key(2048, private=True)

    async def jwks(_self: PublicSecurityMiddleware) -> dict:
        return {"keys": [signing_key.as_dict(private=False)]}

    monkeypatch.setattr(PublicSecurityMiddleware, "_load_jwks", jwks)
    common_claims = {"iss": PROVIDER, "exp": int(time.time()) + 60}

    app = cast(PublicSecurityMiddleware, create_app(settings))
    inner = cast(Starlette, app.app)
    transport = httpx.ASGITransport(app=app)
    async with (
        inner.router.lifespan_context(inner),
        httpx.AsyncClient(transport=transport, base_url=PUBLIC_ORIGIN) as client,
    ):
        challenge = await client.post("/mcp")
        assert challenge.status_code == 401
        assert 'scope="video:read"' in challenge.headers["www-authenticate"]
        metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert metadata["resource"] == settings.oidc_audience
        assert metadata["authorization_servers"] == [PROVIDER]

        for aud, scope, expected in (
            ("https://other.example.test/mcp", "video:read", 401),
            (settings.oidc_audience, "other:read", 403),
            (settings.oidc_audience, "video:read", 200),
        ):
            token = jwt.encode(
                {"alg": "RS256"}, {**common_claims, "aud": aud, "scp": scope}, signing_key
            )
            response = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"bearer {token}",
                    "Origin": PUBLIC_ORIGIN,
                },
            )
            assert response.status_code == expected
        assert len(response.json()["result"]["tools"]) == 4


class ConsentForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "input" and fields.get("type") == "hidden":
            name, value = fields.get("name"), fields.get("value")
            if name and value is not None:
                self.fields[name] = value


async def test_oauth_proxy_authorizes_a_registered_client_with_pkce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = OIDCConfiguration(
        issuer=PROVIDER,
        authorization_endpoint=f"{PROVIDER}/authorize",
        token_endpoint=f"{PROVIDER}/token",
        jwks_uri=f"{PROVIDER}/jwks",
        response_types_supported=["code"],
        subject_types_supported=["public"],
        id_token_signing_alg_values_supported=["RS256"],
    )
    monkeypatch.setattr(OIDCProxy, "get_oidc_configuration", lambda *_args: config)
    monkeypatch.setattr(fastmcp_settings, "home", tmp_path)
    signing_key = RSAKey.generate_key(2048, private=True)
    client_id = "local-test-client"

    def verifier(_proxy: OIDCProxy, **_kwargs: object) -> JWTVerifier:
        return JWTVerifier(
            public_key=signing_key.as_pem(private=False).decode(),
            issuer=PROVIDER,
            audience=client_id,
        )

    async def upstream_token(_client: AsyncOAuth2Client, **params: object) -> dict:
        assert params["url"] == f"{PROVIDER}/token"
        assert params["redirect_uri"] == f"{PUBLIC_ORIGIN}/auth/callback"
        assert params.get("code_verifier")
        now = int(time.time())
        return {
            "access_token": secrets.token_urlsafe(32),
            "id_token": jwt.encode(
                {"alg": "RS256"},
                {"iss": PROVIDER, "aud": client_id, "sub": "operator", "iat": now, "exp": now + 60},
                signing_key,
            ),
            "token_type": "Bearer",
            "scope": "openid",
            "expires_in": 60,
        }

    monkeypatch.setattr(OIDCProxy, "get_token_verifier", verifier)
    monkeypatch.setattr(AsyncOAuth2Client, "fetch_token", upstream_token)
    settings = Settings(
        _env_file=None,
        auth_mode="oauth",
        require_auth=True,
        data_dir=tmp_path,
        public_base_url=PUBLIC_ORIGIN,
        oauth_config_url=f"{PROVIDER}/.well-known/openid-configuration",
        oauth_client_id=client_id,
        oauth_client_secret=secrets.token_urlsafe(32),
    )
    app = cast(PublicSecurityMiddleware, create_app(settings))
    inner = cast(Starlette, app.app)
    async with (
        inner.router.lifespan_context(inner),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=PUBLIC_ORIGIN) as client,
    ):
        rejected = await client.post("/mcp", headers={"Authorization": "Bearer invalid"})
        assert rejected.status_code == 401
        metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert metadata["resource"] == f"{PUBLIC_ORIGIN}/mcp"
        assert metadata["scopes_supported"] == ["openid"]

        authorization = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert authorization["issuer"] == metadata["authorization_servers"][0]
        assert authorization["client_id_metadata_document_supported"] is True
        assert "S256" in authorization["code_challenge_methods_supported"]
        redirect_uri = "https://ai.example.test/callback"
        registration = await client.post(
            authorization["registration_endpoint"],
            json={
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
                "scope": "openid",
            },
        )
        assert registration.status_code == 201
        code_verifier = secrets.token_urlsafe(32)
        digest = hashlib.sha256(code_verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        consent = await client.get(
            authorization["authorization_endpoint"],
            params={
                "response_type": "code",
                "client_id": registration.json()["client_id"],
                "redirect_uri": redirect_uri,
                "scope": "openid",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": metadata["resource"],
            },
            follow_redirects=True,
        )
        assert consent.status_code == 200
        form = ConsentForm()
        form.feed(consent.text)
        approval = await client.post(
            "/consent",
            data={**form.fields, "action": "approve"},
            headers={"Origin": PUBLIC_ORIGIN},
        )
        assert approval.is_redirect
        authorize_at_provider = urlsplit(approval.headers["location"])
        assert authorize_at_provider.netloc == urlsplit(PROVIDER).netloc
        state = parse_qs(authorize_at_provider.query)["state"][0]
        callback = await client.get("/auth/callback", params={"code": "test-code", "state": state})
        assert callback.is_redirect
        redirect_to_client = urlsplit(callback.headers["location"])
        assert redirect_to_client.netloc == urlsplit(redirect_uri).netloc
        code = parse_qs(redirect_to_client.query)["code"][0]
        exchange = await client.post(
            authorization["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "client_id": registration.json()["client_id"],
                "redirect_uri": redirect_uri,
                "code": code,
                "code_verifier": code_verifier,
                "resource": metadata["resource"],
            },
        )
        assert exchange.status_code == 200
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {exchange.json()['access_token']}",
            },
        )
        assert response.status_code == 200
        assert len(response.json()["result"]["tools"]) == 4
