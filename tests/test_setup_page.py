from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from httpx2 import Response
from starlette.testclient import TestClient

import server
from conftest import SETUP, FakeTesla, make_config

Visit = Callable[..., Response]


@pytest.fixture
def visit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Visit:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    def get(**changes: Any) -> Response:
        fake = FakeTesla()
        app = server.create_app(make_config(**changes), http=fake)
        with TestClient(app, base_url="https://app.example.com") as browser:
            reply = browser.get("/")
        assert not fake.gets and not fake.posts  # a public page must not cost anyone an API call
        assert not (tmp_path / "registration.json").exists()
        return reply

    return get


def test_fresh_deploy_shows_the_values_to_paste(visit: Visit) -> None:
    reply = visit(client_id="", client_secret="")
    assert reply.status_code == 200
    for value in (
        "https://app.example.com</code>",
        "https://app.example.com/auth/callback",
        "https://app.example.com/mcp",
    ):
        assert value in reply.text
    assert reply.text.count("&#11036;") == 3 and "&#9989;" not in reply.text


def test_progress_is_shown(visit: Visit) -> None:
    text = visit().text
    assert text.count("&#9989;") == 2 and text.count("&#11036;") == 1  # keys added, not yet registered


def test_no_secrets_or_ids_on_the_page(visit: Visit) -> None:
    reply = visit(client_id="id-1234567890", client_secret="secret-abcdef")
    for value in ("id-1234567890", "secret-abcdef", SETUP):
        assert value not in reply.text
    assert reply.headers["cache-control"] == "no-store" and reply.headers["x-frame-options"] == "DENY"


def test_weak_setup_secret_is_flagged(visit: Visit) -> None:
    assert "SETUP_SECRET must be" in visit(setup_secret="short").text
    assert "short<" not in visit(setup_secret="short").text


def test_weak_setup_secret_is_flagged_on_a_claimed_server(visit: Visit, tmp_path: Path) -> None:
    (tmp_path / "owner.json").write_text('{"sub": "owner-1"}')
    text = visit(setup_secret="short").text
    assert "SETUP_SECRET must be" in text and "owner-1" not in text


def test_name_does_not_use_the_trademark(visit: Visit) -> None:
    text = visit().text
    assert "<title>Garage MCP</title>" in text and "<h1>Garage MCP</h1>" in text


def test_values_are_escaped(visit: Visit) -> None:
    assert "<script>" not in visit(domain="a.example.com/<script>").text
