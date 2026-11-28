"""The two browser pages in the sign-in flow: /connect (consent) and /auth/callback (back from Tesla)."""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable
from html import escape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

import oauth
import registrar
import tesla
from config import Config

APP_NAME = "Garage MCP"  # Tesla's terms keep its name out of app names
AUTHORIZE_URL = "https://auth.tesla.com/oauth2/v3/authorize"
FORM_COOKIE = "connect_form"
STATE_COOKIE = "tesla_state"
STATE_SECONDS = 600
MAX_FORM_BYTES = 4096  # far more than the consent form ever sends
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}


def page(message: str, status: int = 200, extra: str = "") -> HTMLResponse:
    body = (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{APP_NAME}</title><style>body{{font-family:system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem}}"
        "h2{font-size:1.1rem;margin-top:2rem}code{user-select:all;overflow-wrap:anywhere}.warn{color:#b00}</style>"
        f"<body><h1>{APP_NAME}</h1><p>{escape(message)}</p>{extra}"
    )
    return HTMLResponse(body, status_code=status, headers=HEADERS)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _cookie(response: Response, name: str, value: str, path: str) -> None:
    response.set_cookie(name, value, max_age=STATE_SECONDS, path=path, secure=True, httponly=True, samesite="lax")


async def _read_form(request: Request) -> str | None:
    """The posted form, or None if it is too big to be ours. Stops reading as soon as that is clear."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    return body.decode(errors="replace")


class SignIn:
    def __init__(
        self,
        config: Config,
        client: tesla.TeslaClient,
        provider: oauth.Provider,
        registration: registrar.Registrar,
        clock: Callable[[], float] = time.time,
    ):
        self.config, self.client, self.provider, self.clock = config, client, provider, clock
        self.registration = registration
        self.states: dict[str, dict[str, Any]] = {}  # sign-ins currently over at Tesla

    def _consent(self, request_id: str, waiting: dict[str, Any], status: int = 200, error: str = "") -> Response:
        target = urlsplit(str(waiting["params"].redirect_uri))
        local = target.hostname in ("localhost", "127.0.0.1")
        warning = (
            "<p><strong>This sends access to a program on this computer.</strong> Continue only if you "
            "just started connecting from Claude Code.</p>"
            if local
            else ""
        )
        fields = (
            '<p><label>Setup code <input type="password" name="setup_code" autocomplete="off" required></label></p>'
            "<p>The SETUP_SECRET from your server's variables.</p>"
        )
        if self.client.owner() is not None:
            fields += (
                '<p><label><input type="checkbox" name="switch_account" value="yes"> '
                "Switch to a different Tesla account (ends existing connections)</label></p>"
            )
        form_token = secrets.token_urlsafe(32)
        extra = (
            f"<p>Access will be sent to <strong>{escape(target.hostname or '')}</strong>. "
            "Continue only if you just added this connector yourself.</p>"
            f"{warning}<p style='color:#b00'>{escape(error)}</p>"
            '<form method="post" action="/connect">'
            f'<input type="hidden" name="request" value="{escape(request_id)}">'
            f'<input type="hidden" name="form_token" value="{form_token}">'
            f'{fields}<button type="submit">Continue to Tesla</button></form>'
        )
        if not self.registration.registered:
            self.registration.retry_if_stale()
            # Details stay in the deploy logs; this page is reachable by anyone.
            extra = (
                "<p><strong>This server isn't registered with Tesla yet</strong>, so reading your car may fail. "
                'Check the <a href="/">setup page</a> and the deploy logs, then reload this page.</p>'
            ) + extra
        response = page(f"{waiting['client_name']} wants to read your car's data.", status, extra)
        _cookie(response, FORM_COOKIE, form_token, "/connect")
        return response

    async def connect(self, request: Request) -> Response:
        problems = self.config.sign_in_problems() + self.config.setup_problems()
        if problems:
            message = "This server isn't configured yet: " + "; ".join(problems) + "."
            return page(message, 503, '<p><a href="/">See the setup steps</a></p>')
        if request.method == "GET":
            form = {"request": request.query_params.get("request", "")}
        else:
            raw = await _read_form(request)
            if raw is None:
                return page("That form is too large.", 413)
            form = {k: v[0] for k, v in parse_qs(raw).items()}
        request_id = form.get("request", "")
        waiting = self.provider.waiting(request_id)
        if not waiting:
            return page("This request has expired. Start connecting again from Claude.", 400)
        if request.method == "GET":
            return self._consent(request_id, waiting)

        # The form must come from the page we showed this browser, so another site can't skip it.
        token = form.get("form_token", "")
        if not token or not _same(token, request.cookies.get(FORM_COOKIE, "")):
            return self._consent(request_id, waiting, 400, "Please confirm again.")
        # Asked of the owner too: otherwise anyone who got the owner to click through a sign-in
        # they didn't start could be connected to the car.
        if not _same(form.get("setup_code", "").strip(), self.config.setup_secret):
            return self._consent(request_id, waiting, 403, "That setup code doesn't match.")
        # The first sign-in claims the server. After that the owner only changes when asked for,
        # so signing in to the wrong account by mistake can't take it over.
        may_claim = self.client.owner() is None or form.get("switch_account") == "yes"

        now = self.clock()
        # Keep one sign-in per waiting request and none for requests that are gone, so replaying
        # the form can't pile them up.
        self.states = {
            s: v
            for s, v in self.states.items()
            if v["expires"] > now and v["request"] != request_id and v["request"] in self.provider.pending
        }
        state = secrets.token_urlsafe(32)
        self.states[state] = {"request": request_id, "may_claim": may_claim, "expires": now + STATE_SECONDS}
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.config.client_id,
                "redirect_uri": self.config.redirect_uri,
                "scope": tesla.SCOPES,
                "state": state,
                "prompt_missing_scopes": "true",
            }
        )
        response = RedirectResponse(f"{AUTHORIZE_URL}?{query}", status_code=303, headers=HEADERS)
        _cookie(response, STATE_COOKIE, state, "/auth")
        return response

    async def callback(self, request: Request) -> Response:
        if self.config.sign_in_problems():
            return page("This server isn't configured yet.", 503)
        state = request.query_params.get("state", "")
        cookie = request.cookies.get(STATE_COOKIE, "")
        saved = self.states.pop(state, None) if state and _same(state, cookie) else None
        if not saved or saved["expires"] <= self.clock() or not self.provider.waiting(saved["request"]):
            return page("This sign-in is invalid or expired. Start connecting again from Claude.", 400)
        code = request.query_params.get("code", "")
        if not code:
            target = self.provider.deny(saved["request"])
            if not target:
                return page("This request has expired. Start connecting again from Claude.", 400)
            return RedirectResponse(target, status_code=303, headers=HEADERS)
        try:
            owner_changed = await run_in_threadpool(self.client.sign_in, code, saved["may_claim"])
        except tesla.NotOwner as exc:
            return page(f"{exc} To switch accounts, start connecting again and tick the switch box.", 403)
        except tesla.TeslaError as exc:
            return page(str(exc), 502)
        if owner_changed:
            self.provider.revoke_everything()  # connections made for the previous owner end here
        target = self.provider.approve(saved["request"])
        if not target:
            return page("This request has expired. Start connecting again from Claude.", 400)
        response = RedirectResponse(target, status_code=303, headers=HEADERS)
        response.delete_cookie(STATE_COOKIE, path="/auth")
        return response
