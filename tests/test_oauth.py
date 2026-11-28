import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import keys
import oauth
import server
from conftest import (
    BASE,
    CALLBACK,
    SETUP,
    App,
    authorize,
    call,
    connect,
    consent,
    exchange,
    make_config,
    query,
    refresh,
    register_client,
    tesla_returns,
)


def test_discovery(app: App) -> None:
    browser, _, _ = app
    refused = call(browser, None)
    assert refused.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in refused.headers["www-authenticate"]
    assert browser.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == f"{BASE}/mcp"
    metadata = browser.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"] == f"{BASE}/register"
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert call(browser, "made-up").status_code == 401


def test_full_flow_and_stored_tokens_are_hashed(app: App) -> None:
    browser, _, directory = app
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    result = call(browser, tokens["access_token"], "tools/call", {"name": "get_vehicle_status", "arguments": {}})
    assert result.status_code == 200 and "20123.5" in result.text
    stored = (directory / "oauth.json").read_text()
    assert tokens["access_token"] not in stored and tokens["refresh_token"] not in stored
    assert exchange(browser, client_id, code).status_code == 400  # codes are single use


def test_wrong_pkce_verifier_is_refused(app: App) -> None:
    browser, _, _ = app
    client_id, code = connect(browser)
    assert exchange(browser, client_id, code, "w" * 64).status_code == 400


def test_refresh_rotates(app: App) -> None:
    browser, _, _ = app
    client_id, code = connect(browser)
    first = exchange(browser, client_id, code).json()
    second = refresh(browser, client_id, first["refresh_token"]).json()
    assert call(browser, second["access_token"]).status_code == 200
    assert call(browser, first["access_token"]).status_code == 401
    reused = refresh(browser, client_id, first["refresh_token"])
    assert reused.status_code == 400 and reused.json()["error"] == "invalid_grant"


def test_refresh_token_is_bound_to_its_client(app: App) -> None:
    browser, _, _ = app
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    other = register_client(browser).json()["client_id"]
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
def test_other_redirects_cannot_register(app: App, redirect: str) -> None:
    assert register_client(app[0], redirect).status_code == 400


def test_oversized_registration_is_refused(app: App) -> None:
    reply = app[0].post("/register", json={"client_name": "x" * 10_000, "redirect_uris": [CALLBACK]})
    assert reply.status_code == 400


def test_claude_code_loopback_can_register(app: App) -> None:
    assert register_client(app[0], "http://localhost:3118/callback").status_code == 201


@pytest.mark.parametrize("code", [None, "", "wrong" * 10])
def test_first_connection_needs_setup_code(app: App, code: str | None) -> None:
    browser, fake, _ = app
    client_id = register_client(browser).json()["client_id"]
    assert consent(browser, authorize(browser, client_id), code).status_code == 403
    assert not fake.posts


@pytest.mark.parametrize("code", [None, "", "wrong" * 10])
def test_every_new_connection_needs_setup_code(app: App, code: str | None) -> None:
    browser, fake, _ = app
    first_client, first_code = connect(browser)
    first = exchange(browser, first_client, first_code).json()
    client_id = register_client(browser).json()["client_id"]
    for switch in (False, True):
        refused = consent(browser, authorize(browser, client_id), code, switch=switch)
        assert refused.status_code == 403 and "location" not in refused.headers
    assert len(fake.posts) == 1  # only the first connection ever reached Tesla
    assert call(browser, first["access_token"]).status_code == 200


def test_owner_reconnects_with_code(app: App) -> None:
    browser, _, _ = app
    first_client, code = connect(browser)
    first = exchange(browser, first_client, code).json()
    second_client, code = connect(browser)
    assert exchange(browser, second_client, code).status_code == 200
    assert call(browser, first["access_token"]).status_code == 200


def test_stranger_is_refused_after_claim(app: App) -> None:
    browser, fake, directory = app
    client_id, code = connect(browser)
    owner = exchange(browser, client_id, code).json()
    saved = (directory / "owner.json").read_text(), (directory / "tokens.json").read_text()
    fake.subject = "stranger"
    other = register_client(browser).json()["client_id"]
    refused = tesla_returns(browser, consent(browser, authorize(browser, other)))  # right code, no switch
    assert refused.status_code == 403 and "location" not in refused.headers
    assert "switch box" in refused.text
    assert ((directory / "owner.json").read_text(), (directory / "tokens.json").read_text()) == saved
    assert call(browser, owner["access_token"]).status_code == 200


def test_switching_owner_ends_old_connections(app: App) -> None:
    browser, fake, _ = app
    client_id, code = connect(browser)
    old = exchange(browser, client_id, code).json()
    fake.subject = "owner-2"
    connect(browser, switch=True)
    assert call(browser, old["access_token"]).status_code == 401
    assert refresh(browser, client_id, old["refresh_token"]).status_code == 400


def test_consent_page_cannot_be_skipped_cross_site(app: App) -> None:
    browser, fake, _ = app
    client_id = register_client(browser).json()["client_id"]
    request_id = authorize(browser, client_id)
    forged = browser.post("/connect", data={"request": request_id, "setup_code": SETUP, "form_token": "guess"})
    assert forged.status_code == 400 and "location" not in forged.headers
    assert not fake.posts


def test_callback_rejects_another_browser_and_replay(app: App) -> None:
    browser, fake, _ = app
    client_id = register_client(browser).json()["client_id"]
    reply = consent(browser, authorize(browser, client_id))
    state, cookie = query(reply.headers["location"])["state"], browser.cookies.get("tesla_state") or ""
    browser.cookies.clear()
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 400
    browser.cookies.set("tesla_state", cookie, domain="app.example.com", path="/auth")
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 303
    browser.cookies.set("tesla_state", cookie, domain="app.example.com", path="/auth")
    assert browser.get("/auth/callback", params={"code": "c", "state": state}).status_code == 400
    assert len(fake.posts) == 1


def test_denied_at_tesla_returns_to_claude(app: App) -> None:
    browser, _, _ = app
    client_id = register_client(browser).json()["client_id"]
    reply = consent(browser, authorize(browser, client_id))
    back = browser.get(
        "/auth/callback", params={"error": "login_cancelled", "state": query(reply.headers["location"])["state"]}
    )
    assert query(back.headers["location"]) == {"error": "access_denied", "state": "claude-state"}


def test_client_name_is_escaped(app: App) -> None:
    browser, _, _ = app
    client_id = browser.post(
        "/register", json={"client_name": "<script>x</script>", "redirect_uris": [CALLBACK]}
    ).json()["client_id"]
    page = browser.get("/connect", params={"request": authorize(browser, client_id)})
    assert "<script>" not in page.text and "claude.ai" in page.text


def test_registration_is_capped_but_keeps_connected_clients(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    browser, _, _ = app
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    for _ in range(6):
        assert register_client(browser).status_code == 201
    assert refresh(browser, client_id, tokens["refresh_token"]).status_code == 200


def test_without_domain_only_the_key_is_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with TestClient(server.create_app(make_config(domain="", client_id=""))) as browser:
        assert browser.get(keys.PUBLIC_KEY_PATH).status_code == 200
        assert call(browser, None).status_code == 404


def test_without_setup_secret_an_unclaimed_server_stays_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with TestClient(server.create_app(make_config(setup_secret="")), base_url=BASE) as browser:
        assert browser.get("/connect", params={"request": "x"}).status_code == 503


@pytest.mark.parametrize("secret", ["", "short"])
def test_without_setup_secret_a_claimed_server_takes_no_new_connections(app: App, secret: str) -> None:
    browser, fake, directory = app
    client_id, code = connect(browser)
    tokens = exchange(browser, client_id, code).json()
    changed = server.create_app(make_config(setup_secret=secret), http=fake)
    with TestClient(changed, base_url=BASE, follow_redirects=False) as later:
        assert later.get("/connect", params={"request": "x"}).status_code == 503
        assert later.post("/connect", data={"request": "x", "setup_code": secret}).status_code == 503
        assert call(later, tokens["access_token"]).status_code == 200  # existing connections carry on
    assert (directory / "owner.json").exists()


def test_switch_box_is_offered_only_once_claimed(app: App) -> None:
    browser, _, _ = app
    client_id = register_client(browser).json()["client_id"]
    before = browser.get("/connect", params={"request": authorize(browser, client_id)}).text
    assert 'name="setup_code" autocomplete="off" required' in before and "switch_account" not in before
    connect(browser)
    after = browser.get("/connect", params={"request": authorize(browser, client_id)}).text
    assert 'name="setup_code" autocomplete="off" required' in after
    assert 'name="switch_account"' in after and "checked" not in after


def test_connect_page_warns_until_registered(app: App) -> None:
    browser, _, _ = app
    client_id = register_client(browser).json()["client_id"]
    page = browser.get("/connect", params={"request": authorize(browser, client_id)})
    assert "registered with Tesla yet" in page.text and "client-secret" not in page.text


def test_revoking_one_token_ends_its_whole_grant(tmp_path: Path) -> None:
    provider = oauth.Provider("app.example.com", tmp_path)
    issued = provider._issue(provider._load(), "client-1", [oauth.SCOPE])
    access = asyncio.run(provider.load_access_token(issued.access_token))
    assert access is not None
    asyncio.run(provider.revoke_token(access))
    assert asyncio.run(provider.load_access_token(issued.access_token)) is None
    assert provider._find("refresh", str(issued.refresh_token)) is None
