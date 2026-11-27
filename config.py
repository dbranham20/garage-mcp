"""Settings from environment variables. Missing ones disable a feature rather than crash the server,
so the public key stays reachable while you're still setting things up."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

DEFAULT_API = "https://fleet-api.prd.na.vn.cloud.tesla.com"
_SECRET = re.compile(r"[A-Za-z0-9_-]{32,}")


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    domain: str
    setup_secret: str
    mcp_secret: str
    api_base: str
    cache_seconds: int

    @property
    def redirect_uri(self) -> str:
        return f"https://{self.domain}/auth/callback"

    def sign_in_problems(self) -> list[str]:
        problems = [
            f"{name} is not set"
            for name, value in (
                ("TESLA_CLIENT_ID", self.client_id),
                ("TESLA_CLIENT_SECRET", self.client_secret),
                ("TESLA_DOMAIN or RAILWAY_PUBLIC_DOMAIN", self.domain),
            )
            if not value
        ]
        if not _SECRET.fullmatch(self.setup_secret):
            problems.append("SETUP_SECRET must be at least 32 characters of A-Z a-z 0-9 _ -")
        return problems

    def mcp_problems(self) -> list[str]:
        if not _SECRET.fullmatch(self.mcp_secret):
            return ["MCP_SECRET must be at least 32 characters of A-Z a-z 0-9 _ -"]
        if self.mcp_secret == self.setup_secret:
            return ["MCP_SECRET and SETUP_SECRET must be different"]
        return []


def load() -> Config:
    def env(name: str, default: str = "") -> str:
        return os.environ.get(name, "").strip() or default

    seconds = env("TESLA_CACHE_SECONDS", "300")
    return Config(
        client_id=env("TESLA_CLIENT_ID"),
        client_secret=env("TESLA_CLIENT_SECRET"),
        domain=env("TESLA_DOMAIN", env("RAILWAY_PUBLIC_DOMAIN")),
        setup_secret=env("SETUP_SECRET"),
        mcp_secret=env("MCP_SECRET"),
        api_base=env("TESLA_API_BASE", DEFAULT_API).rstrip("/"),
        # Every uncached read is billed, so don't allow the cache to be switched off by accident.
        cache_seconds=max(60, int(seconds) if seconds.isdigit() else 300),
    )
