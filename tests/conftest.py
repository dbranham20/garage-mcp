"""Shared test helpers. No test touches the network: Tesla is always a fake."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx2 import Response
from starlette.testclient import TestClient

import config
import keys
import oauth
import register
import registrar
import server

SETUP = "s" * 40
VIN = "5YJTEST0000000001"
CAR = {"vin": VIN, "display_name": "Test Car"}
DATA = {
    "charge_state": {"battery_level": 62, "battery_range": 188.4, "charging_state": "Disconnected"},
    "vehicle_state": {"odometer": 20123.456, "tpms_pressure_fl": 2.9, "locked": True},
    "climate_state": {"inside_temp": 20.0},
}
BASE = "https://app.example.com"
CALLBACK = oauth.CLAUDE_CALLBACK
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


def make_config(**changes: Any) -> config.Config:
    values: dict[str, Any] = {
        "client_id": "id",
        "client_secret": "client-secret",
        "domain": "app.example.com",
        "setup_secret": SETUP,
        "api_base": "https://api.test",
        "cache_seconds": 300,
    }
    return config.Config(**{**values, **changes})


# ---------------------------------------------------------------- Fleet API fake


class Reply:
    def __init__(self, status: int = 200, body: Any = None):
        self.status_code, self.ok, self._body = status, status < 400, body or {}
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


def jwt(subject: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


class FakeTesla:
    """Stands in for requests.Session against Tesla's token endpoint and Fleet API."""

    def __init__(self) -> None:
        self.subject = "owner-1"
        self.posts: list[dict[str, str]] = []
        self.gets: list[tuple[str, Any, Any]] = []
        self.data_status, self.refreshes, self.reject_once = 200, 0, False

    def post(self, url: str, data: dict[str, str], timeout: float) -> Reply:
        self.posts.append(data)
        self.refreshes += 1
        return Reply(
            body={
                "access_token": f"access-{self.refreshes}",
                "refresh_token": f"refresh-{self.refreshes}",
                "id_token": jwt(self.subject),
                "expires_in": 3600,
            }
        )

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: float | None = None) -> Reply:
        self.gets.append((url, params, headers))
        if self.reject_once:
            self.reject_once = False
            return Reply(401)
        if url.endswith("/api/1/vehicles"):
            return Reply(body={"response": [CAR]})
        if self.data_status != 200:
            return Reply(self.data_status, {"error": "vehicle unavailable"})
        return Reply(body={"response": DATA})

    def data_calls(self) -> list[tuple[str, Any, Any]]:
        return [g for g in self.gets if g[0].endswith("vehicle_data")]


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------- domain registration fake


class RegistrationReply:
    def __init__(self, status: int = 200, body: Any = None, content: bytes = b""):
        self.status_code, self.ok, self.content = status, status < 400, content
        self._body, self.text = body, str(body)

    def json(self) -> Any:
        return self._body


class FakeRegistration:
    """Stands in for requests against this server's public key URL and Tesla's partner endpoints."""

    def __init__(self, pem: bytes, register_status: int = 200):
        self.pem, self.register_status = pem, register_status
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> RegistrationReply:
        self.calls.append(("GET", url, kwargs))
        if url.endswith(keys.PUBLIC_KEY_PATH):
            return RegistrationReply(content=self.pem)
        return RegistrationReply(body={"response": {"public_key": keys.public_point_hex(self.pem)}})

    def post(self, url: str, **kwargs: Any) -> RegistrationReply:
        self.calls.append(("POST", url, kwargs))
        if url == register.AUTH_URL:
            return RegistrationReply(body={"access_token": "test-token"})
        return RegistrationReply(self.register_status, {"response": {}})


# ---------------------------------------------------------------- the app, and the OAuth flow as Claude runs it

App = tuple[TestClient, FakeTesla, Path]


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(registrar.Registrar, "retry_if_stale", lambda self: None)
    fake = FakeTesla()
    with TestClient(server.create_app(make_config(), http=fake), base_url=BASE, follow_redirects=False) as browser:
        yield browser, fake, tmp_path


def query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def register_client(browser: TestClient, redirect: str = CALLBACK) -> Response:
    return browser.post(
        "/register",
        json={"client_name": "Claude", "redirect_uris": [redirect], "token_endpoint_auth_method": "none"},
    )


def authorize(browser: TestClient, client_id: str, redirect: str = CALLBACK) -> str:
    reply = browser.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "state": "claude-state",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "scope": oauth.SCOPE,
        },
    )
    assert reply.status_code == 302, reply.text
    return query(reply.headers["location"])["request"]


def consent(browser: TestClient, request_id: str, code: str | None = SETUP, switch: bool = False) -> Response:
    page = browser.get("/connect", params={"request": request_id})
    assert page.status_code == 200
    data = {"request": request_id, "form_token": browser.cookies.get("connect_form") or ""}
    if code is not None:
        data["setup_code"] = code
    if switch:
        data["switch_account"] = "yes"
    return browser.post("/connect", data=data)


def tesla_returns(browser: TestClient, reply: Response) -> Response:
    assert reply.status_code == 303, reply.text
    state = query(reply.headers["location"])["state"]
    return browser.get("/auth/callback", params={"code": "tesla-code", "state": state})


def exchange(browser: TestClient, client_id: str, code: str, verifier: str = VERIFIER) -> Response:
    return browser.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
        },
    )


def refresh(browser: TestClient, client_id: str, token: str) -> Response:
    return browser.post("/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


def connect(browser: TestClient, switch: bool = False) -> tuple[str, str]:
    """Run the whole connection as Claude would. Returns (client_id, authorization code)."""
    client_id = register_client(browser).json()["client_id"]
    back = tesla_returns(browser, consent(browser, authorize(browser, client_id), switch=switch))
    assert back.status_code == 303, back.text
    returned = query(back.headers["location"])
    assert back.headers["location"].startswith(CALLBACK) and returned["state"] == "claude-state"
    return client_id, returned["code"]


def call(browser: TestClient, token: str | None, method: str = "tools/list", params: Any = None) -> Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return browser.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    )
