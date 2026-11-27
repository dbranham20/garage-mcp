"""Step 1 of the Tesla MCP server: serve the public key Tesla needs to register your domain."""

from __future__ import annotations

import os

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

import keys


def create_app() -> Starlette:
    pem = keys.public_pem(keys.load_or_create(keys.data_dir()))

    async def public_key(_: Request) -> Response:
        return Response(pem, media_type="application/x-pem-file")

    async def health(_: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(
        routes=[
            Route(keys.PUBLIC_KEY_PATH, public_key, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
        ]
    )


if __name__ == "__main__":
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
