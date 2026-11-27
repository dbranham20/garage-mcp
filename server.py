"""Read-only MCP server for your own Tesla, using the official Fleet API."""

from __future__ import annotations

import logging
import os
import secrets

import uvicorn
from anyio import to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

import auth
import config as settings
import fmt
import keys
import tesla

log = logging.getLogger("tesla-mcp")
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def create_app(config: settings.Config | None = None, http=None) -> Starlette:
    config = config or settings.load()
    directory = keys.data_dir()
    pem = keys.public_pem(keys.load_or_create(directory))
    client = tesla.TeslaClient(config, directory, http=http)
    sign_in = auth.SignIn(config, client)

    problems = config.mcp_problems()
    if problems:
        log.warning("MCP endpoint disabled: %s", "; ".join(problems))
    # The secret path segment is what protects your car's data. If it isn't configured properly,
    # mount the endpoint at a random path nobody knows.
    segment = secrets.token_urlsafe(32) if problems else config.mcp_secret
    mcp = FastMCP(
        "tesla",
        host="0.0.0.0",
        streamable_http_path=f"/{segment}/mcp",
        stateless_http=True,
        log_level="WARNING",  # INFO logging can include request details
    )

    @mcp.custom_route(keys.PUBLIC_KEY_PATH, methods=["GET"])
    async def public_key(_: Request) -> Response:
        return Response(pem, media_type="application/x-pem-file")

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return PlainTextResponse("ok")

    mcp.custom_route("/auth/login", methods=["GET", "POST"])(sign_in.login)
    mcp.custom_route("/auth/callback", methods=["GET"])(sign_in.callback)

    def read(kind: str, vehicle: str | None) -> dict:
        found = client.find_vehicle(vehicle)
        return getattr(fmt, kind)(found, client.snapshot(found, kind))

    @mcp.tool(annotations=READ_ONLY)
    async def list_vehicles() -> dict:
        """Vehicles on the connected Tesla account. Does not wake any car."""
        found = await to_thread.run_sync(client.vehicles)
        return {"vehicles": [{"name": v.get("display_name"), "vin": v.get("vin")} for v in found]}

    @mcp.tool(annotations=READ_ONLY)
    async def get_vehicle_status(vehicle: str | None = None) -> dict:
        """Battery, range, charging, odometer, tire pressure, lock state, software and temperatures.

        vehicle is a name or VIN, needed only with more than one car. Readings are cached for a few minutes.
        A sleeping car is not woken: the last reading is returned with its timestamp.
        If the result has retry_after_seconds, tell the user to wait that long after waking the car.
        """
        return await to_thread.run_sync(read, "status", vehicle)

    @mcp.tool(annotations=READ_ONLY)
    async def get_vehicle_location(vehicle: str | None = None) -> dict:
        """Where the car is (latitude, longitude, heading, speed). Only call when location is asked for.

        A sleeping car is not woken: the last known position is returned with its timestamp.
        If the result has retry_after_seconds, tell the user to wait that long after waking the car.
        """
        return await to_thread.run_sync(read, "location", vehicle)

    return mcp.streamable_http_app()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    # No access log: request paths contain the MCP secret and one-time sign-in codes.
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        log_level="warning",
        access_log=False,
    )
