"""Read-only MCP server for your own Tesla, using the official Fleet API."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn
from anyio import to_thread
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

import auth
import config as settings
import fmt
import keys
import limits
import oauth
import registrar
import setup_page
import storage
import tesla

log = logging.getLogger("garage-mcp")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")
Handler = Callable[[Request], Awaitable[Response]]


async def health(_: Request) -> Response:
    """For Railway's health check. Reveals nothing."""
    return PlainTextResponse("ok")


def create_app(config: settings.Config | None = None, http: Any = None) -> Starlette:
    config = config or settings.load()
    directory = storage.data_dir()
    pem = keys.public_pem(keys.load_or_create(directory))
    client = tesla.TeslaClient(config, directory, http=http)
    provider = oauth.Provider(config.domain, directory)
    registration = registrar.Registrar(config, directory, pem)
    sign_in = auth.SignIn(config, client, provider, registration)

    async def public_key(_: Request) -> Response:
        return Response(pem, media_type="application/x-pem-file")

    routes: list[tuple[str, Handler, list[str]]] = [
        (keys.PUBLIC_KEY_PATH, public_key, ["GET"]),
        ("/health", health, ["GET"]),
        ("/", setup_page.SetupPage(config, client, registration).show, ["GET"]),
        ("/connect", sign_in.connect, ["GET", "POST"]),
        ("/auth/callback", sign_in.callback, ["GET"]),
    ]
    if config.domain:
        mcp = _mcp_server(config, client, provider)
        for path, handler, methods in routes:
            mcp.custom_route(path, methods=methods)(handler)
        app = mcp.streamable_http_app()
    else:
        # Without a domain there is no sign-in to offer, so there must be no MCP endpoint at all.
        log.warning("MCP endpoint disabled: set TESLA_DOMAIN or generate a Railway domain")
        app = Starlette(routes=[Route(path, handler, methods=methods) for path, handler, methods in routes])
    app.add_middleware(limits.BodyLimit)
    app.state.registration = registration  # started by the entry point, so tests never call Tesla
    return app


def _mcp_server(config: settings.Config, client: tesla.TeslaClient, provider: oauth.Provider) -> FastMCP:
    """The MCP endpoint and its tools, behind OAuth. Only call this with a domain."""
    mcp = FastMCP(
        "garage",
        host="0.0.0.0",  # noqa: S104 - Railway routes traffic to the container; OAuth protects /mcp
        streamable_http_path="/mcp",
        stateless_http=True,
        log_level="WARNING",  # INFO logging can include request details
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=f"https://{config.domain}",  # type: ignore[arg-type]  # pydantic parses the string
            resource_server_url=f"https://{config.domain}/mcp",  # type: ignore[arg-type]  # as above
            required_scopes=[oauth.SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[oauth.SCOPE], default_scopes=[oauth.SCOPE]
            ),
            # This server only accepts tokens it issued itself, for itself.
            validate_token_resource=False,
        ),
        # Refuse requests addressed to any other host. Requests without an Origin header are still accepted.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[config.domain, f"{config.domain}:443"],
            allowed_origins=[f"https://{config.domain}", *CLAUDE_ORIGINS],
        ),
    )

    def read(kind: str, vehicle: str | None) -> dict[str, Any]:
        found = client.find_vehicle(vehicle)
        result: dict[str, Any] = getattr(fmt, kind)(found, client.snapshot(found, kind))
        return result

    @mcp.tool(annotations=READ_ONLY)
    async def list_vehicles() -> dict[str, Any]:
        """Vehicles on the connected Tesla account. Does not wake any car."""
        found = await to_thread.run_sync(client.vehicles)
        return {"vehicles": [{"name": v.get("display_name"), "vin": v.get("vin")} for v in found]}

    @mcp.tool(annotations=READ_ONLY)
    async def get_vehicle_status(vehicle: str | None = None) -> dict[str, Any]:
        """Battery, range, charging, odometer, tire pressure, lock state, software and temperatures.

        vehicle is a name or VIN, needed only with more than one car. Readings are cached for a few minutes.
        A sleeping car is not woken: the last reading is returned with its timestamp.
        If the result has retry_after_seconds, tell the user to wait that long after waking the car.
        """
        return await to_thread.run_sync(read, "status", vehicle)

    @mcp.tool(annotations=READ_ONLY)
    async def get_vehicle_location(vehicle: str | None = None) -> dict[str, Any]:
        """Where the car is (latitude, longitude, heading, speed). Only call when location is asked for.

        A sleeping car is not woken: the last known position is returned with its timestamp.
        If the result has retry_after_seconds, tell the user to wait that long after waking the car.
        """
        return await to_thread.run_sync(read, "location", vehicle)

    return mcp


if __name__ == "__main__":
    # stdout, because Railway shows everything on stderr as an error.
    logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="%(levelname)s %(message)s")
    logging.getLogger("garage-mcp").setLevel(logging.INFO)
    # No access log: request paths contain one-time sign-in codes.
    app = create_app()
    app.state.registration.start()
    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104 - see create_app
        port=int(os.environ.get("PORT", "8000")),
        log_level="warning",
        access_log=False,
    )
