"""Rules every tool must follow, plus end-to-end calls through the MCP endpoint."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest
from httpx2 import Response
from mcp.server.fastmcp import FastMCP

import server
from conftest import DATA, App, call, connect, exchange, make_config


def registered_tools(app: App) -> list[Any]:
    """The tools as the MCP endpoint lists them to Claude."""
    browser, _, _ = app
    client_id, code = connect(browser)
    token = exchange(browser, client_id, code).json()["access_token"]
    listed: list[Any] = result(call(browser, token))["tools"]
    return listed


def result(reply: Response) -> dict[str, Any]:
    assert reply.status_code == 200, reply.text
    if reply.headers["content-type"].startswith("application/json"):
        body = reply.json()
    else:
        body = json.loads(reply.text.split("data: ", 1)[1])
    out: dict[str, Any] = body["result"]
    return out


def use_tool(app: App, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    browser, _, _ = app
    client_id, code = connect(browser)
    token = exchange(browser, client_id, code).json()["access_token"]
    return result(call(browser, token, "tools/call", {"name": name, "arguments": arguments}))


def test_every_tool_is_marked_read_only(app: App) -> None:
    for tool in registered_tools(app):
        hints = tool["annotations"]
        assert hints["readOnlyHint"] is True and hints["destructiveHint"] is False, tool["name"]


def test_every_tool_has_a_description(app: App) -> None:
    for tool in registered_tools(app):
        assert len(tool.get("description") or "") >= 20, f"{tool['name']} needs a docstring for the model"


def test_every_tool_is_async(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync tools run on the event loop and stall every other request, including /health."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    created: list[Any] = []
    original = FastMCP.tool

    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        decorator = original(self, *args, **kwargs)

        def wrap(fn: Any) -> Any:
            created.append(fn)
            return decorator(fn)

        return wrap

    monkeypatch.setattr(FastMCP, "tool", spy)
    server.create_app(make_config())
    assert created and all(inspect.iscoroutinefunction(fn) for fn in created)


def test_the_only_tools_are_reads(app: App) -> None:
    assert {t["name"] for t in registered_tools(app)} == {"list_vehicles", "get_vehicle_status", "get_vehicle_location"}


def test_list_vehicles(app: App) -> None:
    out = use_tool(app, "list_vehicles", {})
    assert out["structuredContent"] == {"vehicles": [{"name": "Test Car", "vin": "5YJTEST0000000001"}]}


def test_location_tool_says_when_location_was_not_shared(app: App) -> None:
    content = use_tool(app, "get_vehicle_location", {})["structuredContent"]
    assert content["source"] == "live" and "location scope" in content["note"]
    assert "latitude" not in content


def test_location_tool_returns_coordinates(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(DATA, "drive_state", {"latitude": 35.2, "longitude": -80.8, "heading": 90})
    content = use_tool(app, "get_vehicle_location", {})["structuredContent"]
    assert content["latitude"] == 35.2 and content["longitude"] == -80.8 and "note" not in content


def test_tool_errors_do_not_leak_secrets(app: App) -> None:
    _, fake, _ = app
    fake.data_status = 500
    out = use_tool(app, "get_vehicle_status", {})
    text = json.dumps(out)
    assert out["isError"] is True and "HTTP 500" in text
    for secret in ("client-secret", "access-", "refresh-"):
        assert secret not in text
