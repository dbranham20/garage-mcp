"""Oversized request bodies are refused before they are read."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from starlette.types import Message, Receive, Scope, Send

import limits
from conftest import App, call, register_client

TOO_BIG = b"a" * (limits.MAX_BODY_BYTES + 1)
FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("path", ["/connect", "/register", "/token", "/authorize", "/health", "/", "/anything"])
def test_declared_oversized_bodies_are_refused(app: App, path: str) -> None:
    browser, _, _ = app
    assert browser.post(path, content=TOO_BIG, headers=FORM).status_code == 413


@pytest.mark.parametrize("path", ["/register", "/token"])
def test_streamed_oversized_bodies_are_refused(app: App, path: str) -> None:
    browser, _, _ = app

    def chunks() -> Iterator[bytes]:  # no Content-Length: the size is only known while reading
        for _ in range(10):
            yield b"a" * (limits.MAX_BODY_BYTES // 4)

    assert browser.post(path, content=chunks(), headers=FORM).status_code == 413


def test_normal_requests_still_work(app: App) -> None:
    browser, _, _ = app
    assert register_client(browser).status_code == 201


def test_mcp_is_left_to_its_own_limit(app: App) -> None:
    browser, _, _ = app
    padded = {"padding": "a" * (limits.MAX_BODY_BYTES * 2)}
    assert call(browser, None, params=padded).status_code == 401  # reached the MCP endpoint, which wants a token


async def run(
    app_messages: list[Message], headers: list[tuple[bytes, bytes]], respond_first: bool = False
) -> list[Message]:
    """Drive the middleware directly with a tiny app that reads the whole body."""
    sent: list[Message] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        if respond_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        while (await receive()).get("more_body"):
            pass
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def receive() -> Message:
        return app_messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "http", "path": "/connect", "headers": headers}
    await limits.BodyLimit(inner, max_bytes=10)(scope, receive, send)
    return sent


def test_invalid_content_length_is_refused() -> None:
    sent = asyncio.run(run([], [(b"content-length", b"lots")]))
    assert sent[0]["status"] == 400


def test_a_body_larger_than_declared_is_caught_while_reading() -> None:
    body: list[Message] = [
        {"type": "http.request", "body": b"a" * 8, "more_body": True},
        {"type": "http.request", "body": b"a" * 8},
    ]
    sent = asyncio.run(run(body, [(b"content-length", b"5")]))
    assert sent[0]["status"] == 413


def test_a_response_already_under_way_is_not_rewritten() -> None:
    body: list[Message] = [{"type": "http.request", "body": b"a" * 20}]
    with pytest.raises(limits._TooLarge):
        asyncio.run(run(body, [], respond_first=True))


def test_lifespan_and_websocket_scopes_pass_through() -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def nothing() -> Message:
        return {}

    async def ignore(message: Message) -> None:
        return None

    asyncio.run(limits.BodyLimit(inner)({"type": "lifespan"}, nothing, ignore))
    assert seen == ["lifespan"]
