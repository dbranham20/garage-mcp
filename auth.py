"""Browser sign-in. Only someone with SETUP_SECRET can start it, and the callback must come back to
the same browser with a fresh, single-use state value."""

from __future__ import annotations

import hmac
import secrets
import time
from html import escape
from urllib.parse import parse_qs, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

import tesla
from config import Config

AUTHORIZE_URL = "https://auth.tesla.com/oauth2/v3/authorize"
COOKIE = "tesla_state"
STATE_SECONDS = 600
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}
FORM = """<form method="post" action="/auth/login">
<label>Setup secret <input type="password" name="setup_secret" required autocomplete="off"></label>
<button type="submit">Continue to Tesla</button></form>"""


def page(message: str, status: int = 200, extra: str = "") -> HTMLResponse:
    body = (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<title>Connect Tesla</title><body style="font-family:system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem">'
        f"<h1>Connect Tesla</h1><p>{escape(message)}</p>{extra}"
    )
    return HTMLResponse(body, status_code=status, headers=HEADERS)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class SignIn:
    def __init__(self, config: Config, client: tesla.TeslaClient, clock=time.time):
        self.config, self.client, self.clock = config, client, clock
        self.pending: dict[str, float] = {}

    async def login(self, request: Request) -> Response:
        problems = self.config.sign_in_problems()
        if problems:
            return page("Sign-in isn't configured yet: " + "; ".join(problems) + ".", 503)
        if request.method == "GET":
            return page("Enter the SETUP_SECRET from your server's variables.", extra=FORM)
        supplied = parse_qs((await request.body())[:4096].decode(errors="replace")).get("setup_secret", [""])[0]
        if not _same(supplied, self.config.setup_secret):
            return page("That secret doesn't match.", 403, FORM)

        now = self.clock()
        self.pending = {s: expiry for s, expiry in self.pending.items() if expiry > now}
        state = secrets.token_urlsafe(32)
        self.pending[state] = now + STATE_SECONDS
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
        response.set_cookie(
            COOKIE, state, max_age=STATE_SECONDS, path="/auth", secure=True, httponly=True, samesite="lax"
        )
        return response

    async def callback(self, request: Request) -> Response:
        if self.config.sign_in_problems():
            return page("Sign-in isn't configured yet.", 503)
        state = request.query_params.get("state", "")
        cookie = request.cookies.get(COOKIE, "")
        if not state or not _same(state, cookie) or self.pending.pop(state, 0) <= self.clock():
            return page("This sign-in link is invalid or expired. Start again.", 400, FORM)
        code = request.query_params.get("code", "")
        if not code:
            return page("Tesla did not authorize the app. Start again.", 400, FORM)
        try:
            await run_in_threadpool(self.client.sign_in, code)
        except tesla.TeslaError as exc:
            return page(str(exc), 502)
        response = page("Connected. You can close this tab and ask Claude about your car.")
        response.delete_cookie(COOKIE, path="/auth")
        return response
