"""Refuse oversized request bodies before they are read into memory.

The MCP endpoint has its own limit (4 MB, set by the MCP library). Every other route here takes a small
form or JSON document, but Starlette reads a body whole before the route sees it, so without this a
stranger could make the server hold a 50 MB upload in memory just by posting it to /connect.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES = 64 * 1024
EXEMPT_PATH = "/mcp"  # limited by the MCP library instead


class _TooLarge(Exception):
    pass


async def _refuse(send: Send, status: int, text: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(text)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": text})


class BodyLimit:
    """ASGI middleware: 413 for bodies over max_bytes, checked from Content-Length and while streaming."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path == EXEMPT_PATH or path.startswith(EXEMPT_PATH + "/"):
            await self.app(scope, receive, send)
            return
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None:
            if not declared.isdigit():
                await _refuse(send, 400, b"Invalid Content-Length")
                return
            if int(declared) > self.max_bytes:
                await _refuse(send, 413, b"Request body too large")
                return

        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:  # no Content-Length, or it understated the body
                    raise _TooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLarge:
            if started:
                raise
            await _refuse(send, 413, b"Request body too large")
