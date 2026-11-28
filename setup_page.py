"""The page at /: what to do next, with the exact values to paste into Tesla and Claude.

Anyone who finds the domain can open it, so it shows no secrets, vehicle data or error details,
never says whether an account is connected, and never calls Tesla.
"""

from __future__ import annotations

from html import escape

from starlette.requests import Request
from starlette.responses import Response

import auth
import registrar
import tesla
from config import Config

DONE, TODO = "&#9989;", "&#11036;"  # check mark, empty box


def _value(text: str) -> str:
    return f"<code>{escape(text)}</code>"


def _step(title: str, body: str, done: bool | None = None) -> str:
    mark = "" if done is None else f"{DONE if done else TODO} "
    return f"<h2>{mark}{title}</h2>{body}"


class SetupPage:
    def __init__(self, config: Config, client: tesla.TeslaClient, registration: registrar.Registrar):
        self.config, self.client, self.registration = config, client, registration

    def _steps(self) -> str:
        domain = self.config.domain
        if not domain:
            return (
                "<p>First give this service a domain: "
                "Railway &rarr; Settings &rarr; Networking &rarr; Generate Domain.</p>"
            )
        has_credentials = bool(self.config.client_id and self.config.client_secret)
        registered = has_credentials and self.registration.registered
        warning = ""
        if self.client.owner() is None and self.config.setup_problems():
            warning = (
                f"<p class=warn>Fix this in your Railway variables: {escape(self.config.setup_problems()[0])}.</p>"
            )
        return warning + "".join(
            (
                _step(
                    "1. Create a developer app",
                    '<p>At <a href="https://developer.tesla.com">developer.tesla.com</a>. You need a verified email, '
                    "multi-factor authentication and a payment method.</p><ul>"
                    "<li>Name: anything <strong>without</strong> the word &ldquo;Tesla&rdquo; or a model name</li>"
                    "<li>Grant type: Authorization Code and Machine-to-Machine</li>"
                    f"<li>Allowed origin: {_value(f'https://{domain}')}</li>"
                    f"<li>Redirect URI: {_value(self.config.redirect_uri)}</li>"
                    "<li>Scopes: Vehicle Information, plus Vehicle Location if you want location</li></ul>",
                    has_credentials,
                ),
                _step(
                    "2. Add your app&rsquo;s keys in Railway",
                    f"<p>Open this service&rsquo;s <strong>Variables</strong> and set {_value('TESLA_CLIENT_ID')} and "
                    f"{_value('TESLA_CLIENT_SECRET')}, then deploy the change.</p>",
                    has_credentials,
                ),
                _step(
                    "3. Register your domain",
                    "<p>The server does this with Tesla by itself, usually within a minute of step 2. "
                    "Reload this page to check. If it stays unchecked, the deploy logs say why.</p>",
                    registered,
                ),
                _step(
                    "4. Connect Claude",
                    f"<p>In Claude, add a custom connector with this URL: {_value(f'https://{domain}/mcp')}</p>"
                    f"<p>Click Connect. The first time, enter {_value('SETUP_SECRET')} from your Railway variables, "
                    "then sign in to Tesla.</p>",
                ),
            )
        )

    async def show(self, _: Request) -> Response:
        intro = (
            "A read-only connector that works with Tesla vehicles. It is an independent project, "
            "not affiliated with or endorsed by Tesla."
        )
        return auth.page(intro, extra=self._steps())
