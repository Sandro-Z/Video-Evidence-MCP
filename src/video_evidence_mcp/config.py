from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _https_url(value: str | None, name: str, *, origin: bool = False) -> str:
    try:
        url = urlsplit(value or "")
        port = url.port
    except ValueError:
        url, port = urlsplit(""), None
    if (
        not value
        or not value.isascii()
        or any(char.isspace() or ord(char) < 32 for char in value)
        or url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or any(char in value for char in "?#\\")
        or port == 0
        or (origin and url.path not in {"", "/"})
    ):
        suffix = " origin without a path" if origin else " URL"
        raise ValueError(f"{name} must be an HTTPS{suffix}")
    if not origin:
        return value
    authority = url.netloc.lower()
    if port == 443:
        authority = authority.rsplit(":", 1)[0]
    return f"https://{authority}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    auth_mode: Literal["none", "oidc", "oauth"] = "none"
    require_auth: bool = False
    host: str = "0.0.0.0"
    trusted_loopback_proxy: bool = False
    trusted_dns_proxy_cidr: str | None = None
    port: int = Field(8787, ge=1, le=65535)
    public_base_url: str | None = None
    data_dir: Path = Path("/data/video-evidence-mcp/app")
    redis_url: str = "redis://redis:6379/0"
    log_level: str = "INFO"
    analysis_concurrency: int = Field(1, ge=1, le=8)
    max_video_seconds: int = Field(7200, ge=30)
    max_temp_bytes: int = Field(4 * 1024**3, ge=64 * 1024**2)
    max_cache_bytes: int = Field(10 * 1024**3, ge=128 * 1024**2)
    cache_ttl_days: int = Field(14, ge=1, le=365)
    job_timeout_seconds: int = Field(3600, ge=60)
    default_max_frames: int = Field(24, ge=4, le=48)
    deep_max_frames: int = Field(48, ge=8, le=96)
    window_max_seconds: int = Field(300, ge=10, le=900)
    asr_model: str = "small"
    asr_device: Literal["cpu", "cuda", "auto"] = "cpu"
    asr_compute_type: str = "int8"
    ocr_enabled: bool = True
    playwright_enabled: bool = True
    youtube_cookies_file: Path | None = None
    openai_vision_enabled: bool = False
    openai_api_key: SecretStr | None = None
    domain: str | None = None
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_required_scopes: str = "video:read"
    oidc_jwks_url: str | None = None
    oauth_config_url: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: SecretStr | None = None
    oauth_upstream_audience: str | None = None
    oauth_scopes: str = "openid"
    rate_limit_per_minute: int = Field(30, ge=1, le=10000)
    max_http_concurrency: int = Field(8, ge=1, le=128)

    @field_validator("youtube_cookies_file", mode="before")
    @classmethod
    def empty_cookie_path_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_network_auth(self) -> Settings:
        if self.require_auth and self.auth_mode == "none":
            raise ValueError("Public MCP requires AUTH_MODE=oidc or AUTH_MODE=oauth")
        if self.auth_mode != "none":
            self.public_base_url = _https_url(self.public_base_url, "PUBLIC_BASE_URL", origin=True)
            scopes = self.required_scopes
            if not scopes or any(
                not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", scope) for scope in scopes
            ):
                raise ValueError("OAuth scopes must be space-delimited OAuth scope tokens")
        if self.auth_mode == "oidc":
            self.oidc_issuer = _https_url(self.oidc_issuer, "OIDC_ISSUER")
            if not self.oidc_audience or not self.oidc_audience.strip():
                raise ValueError("OIDC mode requires OIDC_AUDIENCE for this MCP resource")
            if self.oidc_jwks_url:
                self.oidc_jwks_url = _https_url(self.oidc_jwks_url, "OIDC_JWKS_URL")
        if self.auth_mode == "oauth":
            self.oauth_config_url = _https_url(self.oauth_config_url, "OAUTH_CONFIG_URL")
            if (
                not self.oauth_client_id
                or not self.oauth_client_id.strip()
                or not self.oauth_client_secret
            ):
                raise ValueError("OAuth mode requires OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET")
            if "openid" not in scopes:
                raise ValueError("OAuth mode requires the openid scope in OAUTH_SCOPES")
        if self.openai_vision_enabled and self.openai_api_key is None:
            raise ValueError("OPENAI_API_KEY is required when OPENAI_VISION_ENABLED=true")
        if self.youtube_cookies_file is not None:
            if not self.youtube_cookies_file.is_absolute():
                raise ValueError("YOUTUBE_COOKIES_FILE must be an absolute container path")
            if not self.youtube_cookies_file.is_file():
                raise ValueError("YOUTUBE_COOKIES_FILE must point to a readable file")
            if self.youtube_cookies_file.stat().st_size > 2 * 1024**2:
                raise ValueError("YOUTUBE_COOKIES_FILE must not exceed 2 MiB")
        if self.trusted_dns_proxy_cidr:
            try:
                trusted_network = ipaddress.ip_network(self.trusted_dns_proxy_cidr, strict=False)
            except ValueError as exc:
                raise ValueError("TRUSTED_DNS_PROXY_CIDR must be a valid CIDR") from exc
            benchmark_network = ipaddress.IPv4Network("198.18.0.0/15")
            if not isinstance(
                trusted_network, ipaddress.IPv4Network
            ) or not trusted_network.subnet_of(benchmark_network):
                raise ValueError("TRUSTED_DNS_PROXY_CIDR may only select a subnet of 198.18.0.0/15")
        return self

    @property
    def required_scopes(self) -> list[str]:
        scopes = self.oauth_scopes if self.auth_mode == "oauth" else self.oidc_required_scopes
        return scopes.split()

    @property
    def database_path(self) -> Path:
        return self.data_dir / "video-evidence.sqlite3"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def temp_dir(self) -> Path:
        return self.data_dir / "tmp"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
