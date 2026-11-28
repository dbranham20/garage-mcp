import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

import keys
import oauth
import registrar
import server
from test_tesla import SETUP, FakeTesla, make_config

BASE = "https://app.example.com"
CALLBACK = oauth.CLAUDE_CALLBACK
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(registrar.Registrar, "retry_if_stale", lambda self: None)
    fake = FakeTesla()
    with TestClient(server.create_app(make_config(), http=fake), base_url=BASE, follow_redirects=False) as browser:
        yield browser, fake, tmp_path


def query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def register(browser, redirect=CALLBACK):
    return browser.post(
        "/register",
        json={"client_name": "Claude", "redirect_uris": [redirect], "token_endpoint_auth_method": "none"},
    )


def authorize(browser, client_id, redirect=CALLBACK):
    reply = browser.get(
        "/authorize",
        params={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "claude-state",
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "scope": oauth.SCOPE,
        },
    )
    assert reply.status_code == 302, reply.text
    return query(reply.headers["location"])["request"]


def consent(browser, request_id, code=SETUP):
    page = browser.get("/connect", params={"request": request_id})
    assert page.status_code == 200
    data = {"request": request_id, "form_token": browser.cookies.get("connect_form")}
    if code is not None:
        data["setup_code"] = code
    return browser.post("/connect", data=data)


def tesla_returns(browser, reply):
    assert reply.status_code == 303, reply.text
    state = query(reply.headers["location"])["state"]
    return browser.get("/auth/callback", params={"code": "tesla-code", "state": state})


def exchange(browser, client_id, code, verifier=VERIFIER):
    return browser.post(
        "/token",
        data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "redirect_uri": CALLBACK, "code_verifier": verifier,
        },
    )


def refresh(browser, client_id, token):
    return browser.post("/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


def connect(browser, code=SETUP):
    client_id = register(browser).json()["client_id"]
    back = tesla_returns(browser, consent(browser, authorize(browser, client_id), code))
    assert back.status_code == 303, back.text
    returned = query(back.headers["location"])
    assert back.headers["location"].startswith(CALLBACK) and returned["state"] == "claude-state"
    return client_id, returned["code"]


def call(browser, token, method="tools/list", params=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return browser.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_discovery(app):
    browser, _, _ = app
    refused = call(browser, None)
    assert refused.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in refused.headers["www-authenticate"]
    assert browser.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == f"{BASE}/mcp"
    metadata = browser.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"] == f"{BASE}/register"
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert call(browser, "made-up").status_code == 401


def test_full_flow_and_stored_tokens_are_hashed(app):
    browser, _, directory = app
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    result = call(browser, tokens["access_token"], "tools/call", {"name": "get_vehicle_status", "arguments": {}})
    assert result.status_code == 200 and "20123.5" in result.text
    stored = (directory / "oauth.json").read_text()
    assert tokens["access_token"] not in stored and tokens["refresh_token"] not in stored
    assert exchange(browser, client_id, code).status_code == 400  # codes are single use


def test_wrong_pkce_verifier_is_refused(app):
    browser, _, _ = app
    client_id, code = connect(browser)
    assert exchange(browser, client_id, code, "w" * 64).status_code == 400


def test_refresh_rotates(app):
    browser, _, _ = app
    client_id, code = connect(browser)
    first = exchange(browser, client_id, code).json()
    second = refresh(browser, client_id, first["refresh_token"]).json()
    assert call(browser, second["access_token"]).status_code == 200
    assert call(browser, first["access_token"]).status_code == 401
    reused = refresh(browser, client_id, first["refresh_token"])
    assert reused.status_code == 400 and reused.json()["error"] == "invalid_grant"


def test_refresh_token_is_bound_to_its_client(app):
    browser, _, _ = app
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    other = register(browser).json()["client_id"]
    assert refresh(browser, other, tokens["refresh_token"]).status_code == 400


@pytest.mark.parametrize(
    "redirect",
    [
        "https://evil.example.com/callback",
        "https://claude.ai.evil.example.com/api/mcp/auth_callback",
        "http://localhost.evil.example.com/callback",
        "http://localhost@evil.example.com/callback",
        "https://claude.ai/api/mcp/auth_callback?next=x",
        "http://192.168.1.5/callback",
    ],
)
def test_other_redirects_cannot_register(app, redirect):
    assert register(app[0], redirect).status_code == 400


def test_oversized_registration_is_refused(app):
    reply = app[0].post("/register", json={"client_name": "x" * 10_000, "redirect_uris": [CALLBACK]})
    assert reply.status_code == 400


def test_claude_code_loopback_can_register(app):
    assert register(app[0], "http://localhost:3118/callback").status_code == 201


@pytest.mark.parametrize("code", [None, "", "wrong" * 10])
def test_first_connection_needs_setup_code(app, code):
    browser, fake, _ = app
    client_id = register(browser).json()["client_id"]
    assert consent(browser, authorize(browser, client_id), code).status_code == 403
    assert not fake.posts


def test_owner_reconnects_without_code(app):
    browser, _, _ = app
    first_client, code = connect(browser)
    first = exchange(browser, first_client, code).json()
    second_client, code = connect(browser, code=None)
    assert exchange(browser, second_client, code).status_code == 200
    assert call(browser, first["access_token"]).status_code == 200


def test_stranger_is_refused_after_claim(app):
    browser, fake, _ = app
    connect(browser)
    fake.subject = "stranger"
    client_id = register(browser).json()["client_id"]
    refused = tesla_returns(browser, consent(browser, authorize(browser, client_id), None))
    assert refused.status_code == 403 and "location" not in refused.headers


def test_switching_owner_ends_old_connections(app):
    browser, fake, _ = app
    client_id, code = connect(browser)
    old = exchange(browser, client_id, code).json()
    fake.subject = "owner-2"
    connect(browser, code=SETUP)
    assert call(browser, old["access_token"]).status_code == 401
    assert refresh(browser, client_id, old["refresh_token"]).status_code == 400


def test_consent_page_cannot_be_skipped_cross_site(app):
    browser, fake, _ = app
    client_id = register(browser).json()["client_id"]
    request_id = authorize(browser, client_id)
    forged = browser.post("/connect", data={"request": request_id, "setup_code": SETUP, "form_token": "guess"})
    assert forged.status_code == 400 and "location" not in forged.headers
    assert not fake.posts


def test_callback_rejects_another_browser_and_replay(app):
    browser, fake, _ = app
    client_id = register(browser).json()["client_id"]
    reply = consent(browser, authorize(browser, client_id))
    state, cookie = query(reply.headers["location"])["state"], browser.cookies.get("tesla_state")
    browser.cookies.clear()
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 400
    browser.cookies.set("tesla_state", cookie, domain="app.example.com", path="/auth")
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 303
    browser.cookies.set("tesla_state", cookie, domain="app.example.com", path="/auth")
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 400
    assert len(fake.posts) == 1


def test_denied_at_tesla_returns_to_claude(app):
    browser, _, _ = app
    client_id = register(browser).json()["client_id"]
    reply = consent(browser, authorize(browser, client_id))
    back = browser.get("/auth/callback", params={"error": "login_cancelled", "state": query(reply.headers["location"])["state"]})
    assert query(back.headers["location"]) == {"error": "access_denied", "state": "claude-state"}


def test_client_name_is_escaped(app):
    browser, _, _ = app
    client_id = browser.post(
        "/register", json={"client_name": "<script>x</script>", "redirect_uris": [CALLBACK]}
    ).json()["client_id"]
    page = browser.get("/connect", params={"request": authorize(browser, client_id)})
    assert "<script>" not in page.text and "claude.ai" in page.text


def test_registration_is_capped_but_keeps_connected_clients(app, monkeypatch):
    browser, _, _ = app
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    for _ in range(6):
        assert register(browser).status_code == 201
    assert refresh(browser, client_id, tokens["refresh_token"]).status_code == 200


def test_without_domain_only_the_key_is_served(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with TestClient(server.create_app(make_config(domain="", client_id=""))) as browser:
        assert browser.get(keys.PUBLIC_KEY_PATH).status_code == 200
        assert call(browser, None).status_code == 404


def test_without_setup_secret_an_unclaimed_server_stays_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with TestClient(server.create_app(make_config(setup_secret="")), base_url=BASE) as browser:
        assert browser.get("/connect", params={"request": "x"}).status_code == 503


def test_connect_page_warns_until_registered(app):
    browser, _, _ = app
    client_id = register(browser).json()["client_id"]
    page = browser.get("/connect", params={"request": authorize(browser, client_id)})
    assert "registered with Tesla yet" in page.text and "client-secret" not in page.text
