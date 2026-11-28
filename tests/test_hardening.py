"""One section per finding from the security review of the sign-in and server code."""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

import auth
import config
import keys
import oauth
import register
import registrar
import server
import tesla
from conftest import (
    BASE,
    CALLBACK,
    CHALLENGE,
    SETUP,
    App,
    Reply,
    authorize,
    call,
    connect,
    consent,
    exchange,
    make_config,
    register_client,
    tesla_returns,
)


def sign_in_states(browser: TestClient) -> dict[str, Any]:
    for route in browser.app.routes:  # type: ignore[attr-defined]  # the Starlette app under test
        if getattr(route, "path", "") == "/connect":
            states: dict[str, Any] = route.endpoint.__self__.states
            return states
    raise AssertionError("no /connect route")


# ---------------------------------------------------------------- sign-ins in progress can't pile up


def test_replaying_the_form_keeps_one_sign_in(app: App) -> None:
    browser, _, _ = app
    connect(browser)
    client_id = register_client(browser).json()["client_id"]
    request_id = authorize(browser, client_id)
    first = consent(browser, request_id)
    data = {"request": request_id, "form_token": browser.cookies.get("connect_form") or "", "setup_code": SETUP}
    for _ in range(50):
        latest = browser.post("/connect", data=data)
    assert len(sign_in_states(browser)) == 1
    assert tesla_returns(browser, latest).status_code == 303  # the newest one still works
    assert first.status_code == 303


# ---------------------------------------------------------------- oversized forms


def test_oversized_form_is_refused(app: App) -> None:
    browser, _, _ = app
    reply = browser.post("/connect", content=b"a" * (auth.MAX_FORM_BYTES + 1))
    assert reply.status_code == 413


def test_reading_stops_at_the_limit() -> None:
    sent = 0

    async def receive() -> dict[str, Any]:
        nonlocal sent
        sent += 1
        return {"type": "http.request", "body": b"a" * 1024, "more_body": sent < 10_000}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    assert asyncio.run(auth._read_form(request)) is None
    assert sent == auth.MAX_FORM_BYTES // 1024 + 1


# ---------------------------------------------------------------- waiting requests


def test_one_app_cannot_push_out_another(app: App) -> None:
    browser, _, _ = app
    mine = authorize(browser, register_client(browser).json()["client_id"])
    stranger = register_client(browser).json()["client_id"]
    theirs = [authorize(browser, stranger) for _ in range(oauth.MAX_PENDING + 20)]
    assert browser.get("/connect", params={"request": mine}).status_code == 200
    assert browser.get("/connect", params={"request": theirs[-1]}).status_code == 200
    assert browser.get("/connect", params={"request": theirs[0]}).status_code == 400


def test_oversized_authorization_request_is_not_kept(app: App) -> None:
    browser, _, _ = app
    client_id = register_client(browser).json()["client_id"]
    reply = browser.post(
        "/authorize",
        data={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "state": "s" * 10_000,  # over oauth's 4 KB limit, under the 64 KB body limit that would answer first
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "scope": oauth.SCOPE,
        },
    )
    assert reply.status_code == 302 and "error=invalid_request" in reply.headers["location"]
    assert "/connect?request=" not in reply.headers["location"]


# ---------------------------------------------------------------- no domain, no MCP endpoint


def test_without_a_domain_there_is_no_mcp_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    application = server.create_app(make_config(domain=""))
    paths = {getattr(route, "path", "") for route in application.routes}
    assert paths == {keys.PUBLIC_KEY_PATH, "/health", "/", "/connect", "/auth/callback"}
    with TestClient(application) as browser:
        assert browser.get("/health").status_code == 200
        assert "Generate Domain" in browser.get("/").text
        assert browser.get("/connect", params={"request": "x"}).status_code == 503


# ---------------------------------------------------------------- host and origin


def token_for(browser: TestClient) -> str:
    client_id, code = connect(browser)
    token: str = exchange(browser, client_id, code).json()["access_token"]
    return token


def list_tools(browser: TestClient, token: str, **headers: str) -> int:
    return browser.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}", **headers},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    ).status_code


def test_other_hosts_are_refused(app: App) -> None:
    browser, _, _ = app
    token = token_for(browser)
    assert list_tools(browser, token, Host="evil.example.com") == 421
    assert list_tools(browser, token, Origin="https://evil.example.com") == 403
    assert list_tools(browser, token, Host="app.example.com:443") == 200
    for origin in (BASE, *server.CLAUDE_ORIGINS):
        assert list_tools(browser, token, Origin=origin) == 200
    assert call(browser, token).status_code == 200


def test_domain_capitals_do_not_matter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TESLA_DOMAIN", "Car.Example.COM")
    assert config.load().domain == "car.example.com"


# ---------------------------------------------------------------- Tesla's replies stay private

MARKER = "UPSTREAM text with <detail>"


@pytest.mark.parametrize("status", [400, 403, 412, 429, 500])
def test_tool_errors_carry_no_upstream_text(app: App, status: int) -> None:
    browser, fake, _ = app
    token = token_for(browser)

    def get(*_: Any, **__: Any) -> Reply:
        reply = Reply(status, {"error": MARKER, "error_description": MARKER})
        reply.headers = {"Retry-After": MARKER}
        return reply

    fake.get = get  # type: ignore[method-assign]  # every read now fails
    reply = call(browser, token, "tools/call", {"name": "list_vehicles", "arguments": {}})
    assert f"HTTP {status}" in reply.text and "UPSTREAM" not in reply.text


def test_short_error_codes_and_retry_times_are_kept() -> None:
    reply = Reply(429, {"error": "rate_limited"})
    reply.headers = {"Retry-After": "30"}
    message = tesla._explain(reply)
    assert "30 seconds" in message and "HTTP 429 rate_limited" in message
    for unsafe in ("Bad Thing", "a" * 41, "", None, ["x"]):
        assert tesla.error_code(Reply(400, {"error": unsafe})) == ""


class Failing:
    """Serves the key, then rejects one registration step while echoing sensitive-looking text."""

    def __init__(self, pem: bytes, step: str):
        self.pem, self.step = pem, step

    def _reply(self, step: str, body: dict[str, Any]) -> Any:
        reply = Reply(401, {"error": MARKER}) if step == self.step else Reply(body=body)
        reply.text = MARKER  # type: ignore[attr-defined]  # what the old code copied into logs
        return reply

    def post(self, url: str, **_: Any) -> Any:
        return self._reply("token" if url == register.AUTH_URL else "register", {"access_token": "partner"})

    def get(self, url: str, **_: Any) -> Any:
        if url.endswith(keys.PUBLIC_KEY_PATH):
            reply = Reply()
            reply.content = self.pem  # type: ignore[attr-defined]
            return reply
        return self._reply("verify", {"response": {"public_key": MARKER}})


@pytest.mark.parametrize("step", ["token", "register", "verify", "mismatch"])
def test_registration_errors_carry_no_upstream_text(
    tmp_path: Path, step: str, caplog: pytest.LogCaptureFixture
) -> None:
    pem = keys.public_pem(keys.load_or_create(tmp_path))
    registration = registrar.Registrar(make_config(), tmp_path, pem, http=Failing(pem, step))
    with caplog.at_level(logging.INFO, logger="garage-mcp"):
        assert registration.attempt() is False
    assert "failed" in caplog.text and "UPSTREAM" not in caplog.text + registration.error
