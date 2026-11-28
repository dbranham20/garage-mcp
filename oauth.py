"""OAuth for the Claude connection, with Tesla as the proof of identity.

Claude registers itself and sends the user to /connect, where every new connection takes SETUP_SECRET
and a Tesla sign-in. The first Tesla account to connect owns the server; after that only that account is
accepted, unless the user explicitly switches accounts.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

import storage

SCOPE = "tesla:read"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 86400
CODE_SECONDS = 300
PENDING_SECONDS = 600
MAX_CLIENTS = 100
MAX_CLIENT_BYTES = 4096
MAX_PENDING_PER_CLIENT = 5  # one app can't crowd out another's
MAX_PENDING = MAX_CLIENTS * MAX_PENDING_PER_CLIENT
MAX_REQUEST_BYTES = 4096  # per waiting request; Claude's are a few hundred


def redirect_allowed(uri: str) -> bool:
    """Claude's hosted callback, or Claude Code's loopback callback on any port. Nothing else."""
    if uri == CLAUDE_CALLBACK:
        return True
    parts = urlsplit(uri)
    return (
        parts.scheme == "http"
        and parts.hostname in ("localhost", "127.0.0.1")
        and parts.username is None
        and parts.path == "/callback"
        and not parts.query
        and not parts.fragment
    )


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, domain: str, directory: Path, clock: Callable[[], float] = time.time):
        self.domain = domain
        self.file = directory / "oauth.json"
        self.clock = clock
        self._lock = threading.RLock()
        self.pending: dict[str, dict[str, Any]] = {}  # authorization requests waiting for the user
        self.codes: dict[str, AuthorizationCode] = {}

    def _load(self) -> dict[str, Any]:
        data: dict[str, Any] = storage.read_json(self.file) or {"clients": {}, "access": {}, "refresh": {}}
        return data

    # -------------------------------------------------------------- clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        saved = self._load()["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(saved) if saved else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(redirect_allowed(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "Only Claude can connect to this server.")
        if len(client_info.model_dump_json(exclude_none=True)) > MAX_CLIENT_BYTES:
            raise RegistrationError("invalid_client_metadata", "Client metadata is too large.")
        with self._lock:
            data = self._load()
            clients = data["clients"]
            # Registration is open by design, so cap it. Clients holding tokens are never evicted.
            in_use = {entry["client_id"] for entry in data["refresh"].values()}
            idle = [c for c in clients if c not in in_use]
            while len(clients) >= MAX_CLIENTS and idle:
                clients.pop(idle.pop(0))
            clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            storage.write_json(self.file, data)

    # -------------------------------------------------------------- authorization

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not redirect_allowed(str(params.redirect_uri)):
            raise AuthorizeError("invalid_request", "Redirect address not allowed.")
        if len(params.model_dump_json()) > MAX_REQUEST_BYTES:
            raise AuthorizeError("invalid_request", "Request is too large.")
        self._prune()
        same_client = [k for k, v in self.pending.items() if v["client_id"] == client.client_id]
        for oldest in same_client[: max(0, len(same_client) - MAX_PENDING_PER_CLIENT + 1)]:
            del self.pending[oldest]
        while len(self.pending) >= MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))
        request_id = secrets.token_urlsafe(32)
        self.pending[request_id] = {
            "client_id": client.client_id,
            "client_name": client.client_name or "An unnamed app",
            "params": params,
            "expires": self.clock() + PENDING_SECONDS,
        }
        return f"https://{self.domain}/connect?request={request_id}"

    def _prune(self) -> None:
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
        self.codes = {k: v for k, v in self.codes.items() if v.expires_at > now}

    def waiting(self, request_id: str) -> dict[str, Any] | None:
        self._prune()
        return self.pending.get(request_id)

    def approve(self, request_id: str) -> str | None:
        """The owner signed in: issue a one-time code and return the address to send the browser to."""
        request = self.waiting(request_id)
        if not request:
            return None
        del self.pending[request_id]
        params: AuthorizationParams = request["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=self.clock() + CODE_SECONDS,
            client_id=request["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def deny(self, request_id: str) -> str | None:
        request = self.pending.pop(request_id, None)
        if not request:
            return None
        params = request["params"]
        return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)

    # -------------------------------------------------------------- tokens

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._prune()
        code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if not self.codes.pop(authorization_code.code, None):
            raise TokenError("invalid_grant", "Code already used.")
        with self._lock:
            return self._issue(self._load(), str(client.client_id), authorization_code.scopes)

    def _issue(self, data: dict[str, Any], client_id: str, scopes: list[str]) -> OAuthToken:
        now = int(self.clock())
        grant = secrets.token_urlsafe(16)
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        for kind in ("access", "refresh"):
            data[kind] = {k: v for k, v in data[kind].items() if v["expires_at"] > now}
        common = {"client_id": client_id, "scopes": scopes, "grant": grant}
        data["access"][_digest(access)] = {**common, "expires_at": now + ACCESS_SECONDS}
        data["refresh"][_digest(refresh)] = {**common, "expires_at": now + REFRESH_SECONDS}
        storage.write_json(self.file, data)  # only hashes of tokens are stored
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # noqa: S106 - the OAuth token type, not a password
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    def _find(self, kind: str, token: str) -> dict[str, Any] | None:
        entry: dict[str, Any] | None = self._load()[kind].get(_digest(token))
        return entry if entry and entry["expires_at"] > self.clock() else None

    async def load_access_token(self, token: str) -> AccessToken | None:
        entry = self._find("access", token)
        if not entry:
            return None
        return AccessToken(token=token, **{k: entry[k] for k in ("client_id", "scopes", "expires_at")})

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        entry = self._find("refresh", refresh_token)
        if not entry or entry["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, **{k: entry[k] for k in ("client_id", "scopes", "expires_at")})

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._lock:
            data = self._load()
            old = data["refresh"].get(_digest(refresh_token.token))
            if not old:
                raise TokenError("invalid_grant", "Refresh token already used.")
            self._drop_grant(data, old["grant"])  # rotate: the old pair stops working now
            return self._issue(data, str(client.client_id), scopes or old["scopes"])

    @staticmethod
    def _drop_grant(data: dict[str, Any], grant: str) -> None:
        for kind in ("access", "refresh"):
            data[kind] = {k: v for k, v in data[kind].items() if v["grant"] != grant}

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            data = self._load()
            for kind in ("access", "refresh"):
                entry = data[kind].get(_digest(token.token))
                if entry:
                    self._drop_grant(data, entry["grant"])
            storage.write_json(self.file, data)

    def revoke_everything(self) -> None:
        with self._lock:
            data = self._load()
            data["access"], data["refresh"] = {}, {}
            self.codes.clear()
            storage.write_json(self.file, data)
