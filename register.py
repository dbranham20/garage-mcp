"""Register your domain with Tesla's Fleet API.

The server does this by itself on startup (see registrar.py). Run it by hand only to troubleshoot:

    export TESLA_CLIENT_ID=...  TESLA_CLIENT_SECRET=...
    python register.py your-app.up.railway.app

The client secret is only sent to Tesla's token endpoint. Run by hand, nothing is written to disk.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from typing import Any

import requests

import keys
import tesla

AUTH_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
DEFAULT_API = "https://fleet-api.prd.na.vn.cloud.tesla.com"
SCOPES = "openid vehicle_device_data"  # registering needs no more than this
TIMEOUT = 30


class RegistrationError(Exception):
    pass


def clean_domain(value: str) -> str:
    """Accept a pasted URL, return the bare lowercase host."""
    host = value.strip().lower().split("://", 1)[-1].split("/", 1)[0]
    if "." not in host or ":" in host or " " in host:
        raise RegistrationError(f"Not a public domain name: {value!r}")
    return host


def _check(response: Any, step: str, hint: str) -> dict[str, Any]:
    if not response.ok:
        # Never include the reply itself: this text ends up in the deploy logs.
        status = f"HTTP {response.status_code} {tesla.error_code(response)}".rstrip()
        raise RegistrationError(f"{step} failed: {status}. {hint}")
    body: dict[str, Any] = response.json()
    return body


def register(
    domain: str,
    client_id: str,
    client_secret: str,
    api: str = DEFAULT_API,
    http: Any = requests,
    expected_pem: bytes | None = None,
    report: Callable[[str], None] = print,
) -> None:
    """Raises RegistrationError unless Tesla ends up holding the key served on the domain."""
    url = f"https://{domain}{keys.PUBLIC_KEY_PATH}"
    served = http.get(url, timeout=TIMEOUT, allow_redirects=False)
    if served.status_code != 200:
        raise RegistrationError(f"Public key not reachable: HTTP {served.status_code} from {url}")
    try:
        expected = keys.public_point_hex(served.content)
    except ValueError as exc:
        raise RegistrationError(f"{url} did not return a PEM public key") from exc
    if expected_pem and expected != keys.public_point_hex(expected_pem):
        raise RegistrationError(f"{url} serves a different key. Does the domain point at this server?")
    report(f"1/3 Public key is reachable at {url}")

    token = _check(
        http.post(
            AUTH_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "audience": api,
                "scope": SCOPES,
            },
            timeout=TIMEOUT,
        ),
        "Partner token request",
        "Check the client ID, client secret and region.",
    )["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    report("2/3 Got a partner token")

    _check(
        http.post(f"{api}/api/1/partner_accounts", json={"domain": domain}, headers=headers, timeout=TIMEOUT),
        "Domain registration",
        f"Check that your Tesla app's allowed origin is https://{domain}",
    )
    report(f"3/3 Tesla accepted the registration for {domain}")

    body = _check(
        http.get(
            f"{api}/api/1/partner_accounts/public_key",
            params={"domain": domain},
            headers=headers,
            timeout=TIMEOUT,
        ),
        "Verification",
        "Redeploy to try again.",
    )
    reported = str((body.get("response") or {}).get("public_key", "")).lower()
    if reported != expected:
        raise RegistrationError("Registered, but the key Tesla reports does not match the one this server serves.")
    report("Verified: Tesla holds the same public key your server is serving.")


def main(argv: list[str]) -> int:
    domain = argv[1] if len(argv) > 1 else os.environ.get("TESLA_DOMAIN", "")
    client_id = os.environ.get("TESLA_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TESLA_CLIENT_SECRET", "").strip()
    if not (domain and client_id and client_secret):
        print(__doc__)  # noqa: T201 - command-line script
        return 2
    try:
        register(
            clean_domain(domain),
            client_id,
            client_secret,
            os.environ.get("TESLA_API_BASE", DEFAULT_API).rstrip("/"),
        )
    except RegistrationError as exc:
        print(exc, file=sys.stderr)  # noqa: T201 - command-line script
        return 1
    except requests.RequestException as exc:
        print(f"Network error ({type(exc).__name__}).", file=sys.stderr)  # noqa: T201 - command-line script
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
