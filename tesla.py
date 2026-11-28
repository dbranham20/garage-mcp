"""Fleet API client: tokens, cached reads, and no wake-ups.

This module has no call to wake_up or to any command endpoint, on purpose.
"""

from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

import storage
from config import Config

TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"  # noqa: S105 - a URL, not a password
SCOPES = "openid offline_access vehicle_device_data vehicle_location"
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")
ENDPOINTS = {
    "status": "charge_state;climate_state;vehicle_state",
    # Asking for location_data makes the car show its location-sharing icon, so only ask when needed.
    "location": "drive_state;location_data",
}
VEHICLE_LIST_SECONDS = 3600
# Short, so a read works soon after you wake the car. Failed calls are billed, so not zero.
ASLEEP_SECONDS = 60
TIMEOUT = 30
_VIN = re.compile(r"[A-Za-z0-9]{5,32}")


class TeslaError(Exception):
    pass


class VehicleAsleep(TeslaError):
    pass


class NotOwner(TeslaError):
    pass


def _subject(body: dict[str, Any]) -> str:
    """The account's stable ID. The token came straight from Tesla's token endpoint over TLS, which is
    what makes it trustworthy here; never pass this function a token received from a browser or client."""
    for name in ("id_token", "access_token"):
        try:
            payload = str(body.get(name, "")).split(".")[1]
            subject = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("sub")
        except (IndexError, ValueError, AttributeError):
            continue
        if subject:
            return str(subject)
    raise TeslaError("Tesla did not say which account signed in.")


class TeslaClient:
    def __init__(self, config: Config, directory: Path, http: Any = None, clock: Callable[[], float] = time.time):
        self.config = config
        self.directory = directory
        self.http = http or requests.Session()
        self.clock = clock
        self._lock = threading.RLock()  # one refresh at a time, and no duplicate billed reads
        self._cache: dict[str, tuple[float, Any]] = {}

    # -------------------------------------------------------------- tokens

    @property
    def _token_file(self) -> Path:
        return self.directory / "tokens.json"

    def _sign_in_hint(self) -> str:
        return "Disconnect and reconnect this connector in Claude to sign in to Tesla again."

    def owner(self) -> str | None:
        return (storage.read_json(self.directory / "owner.json") or {}).get("sub")

    def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        try:
            response = self.http.post(TOKEN_URL, data=form, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise TeslaError("Could not reach Tesla's sign-in server.") from exc
        if not response.ok:
            # Report only the status and error code; the body of a token response is never echoed.
            hint = f" {self._sign_in_hint()}" if response.status_code in (400, 401) else ""
            raise TeslaError(f"Tesla sign-in failed: {_status(response)}.{hint}")
        body: dict[str, Any] = response.json()
        return body

    def _save_tokens(self, body: dict[str, Any], previous_refresh: str = "") -> dict[str, Any]:
        tokens = {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or previous_refresh,
            "expires_at": self.clock() + int(body.get("expires_in", 0)),
        }
        storage.write_json(self._token_file, tokens)
        return tokens

    def sign_in(self, code: str, may_claim: bool = False) -> bool:
        """Finish a Tesla sign-in. Only the owner is accepted, unless may_claim (the setup code was
        given). Nothing is saved for anyone else. Returns True if ownership changed."""
        body = self._token_request(
            {
                "grant_type": "authorization_code",
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                "code": code,
                "audience": self.config.api_base,
                "redirect_uri": self.config.redirect_uri,
            }
        )
        if not body.get("refresh_token"):
            raise TeslaError("Tesla did not return a refresh token. Check that offline access was granted.")
        subject = _subject(body)
        with self._lock:
            owner = self.owner()
            changed = owner != subject
            if changed and not may_claim:
                raise NotOwner("This server belongs to a different Tesla account.")
            # Forget readings from before, which matters when the account changes.
            self._cache.clear()
            for old in self.directory.glob("snapshot-*.json"):
                old.unlink()
            self._save_tokens(body)
            storage.write_json(self.directory / "owner.json", {"sub": subject})
        return changed

    def _access_token(self, force_refresh: bool = False) -> str:
        tokens = storage.read_json(self._token_file)
        if not tokens:
            raise TeslaError(f"Not connected to Tesla yet. {self._sign_in_hint()}")
        if not force_refresh and tokens["expires_at"] - 60 > self.clock():
            return str(tokens["access_token"])
        body = self._token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self.config.client_id,
                "refresh_token": tokens["refresh_token"],
            }
        )
        # Refresh tokens are single use: persist the new one before doing anything else.
        return str(self._save_tokens(body, tokens["refresh_token"])["access_token"])

    # -------------------------------------------------------------- reads

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        token = self._access_token()
        for attempt in (1, 2):
            try:
                response = self.http.get(
                    f"{self.config.api_base}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=TIMEOUT,
                )
            except requests.RequestException as exc:
                raise TeslaError("Could not reach Tesla's Fleet API.") from exc
            if response.status_code == 401 and attempt == 1:
                token = self._access_token(force_refresh=True)
                continue
            break
        if response.status_code == 408:
            raise VehicleAsleep("The car is asleep or offline.")
        if not response.ok:
            if response.status_code == 412:  # forget our record so the next start registers again
                (self.directory / storage.REGISTRATION_FILE).unlink(missing_ok=True)
            raise TeslaError(_explain(response))
        return response.json().get("response")

    def _cached(self, key: str, seconds: int, fetch: Callable[[], Any]) -> Any:
        hit = self._cache.get(key)
        if hit and hit[0] > self.clock():
            return hit[1]
        value = fetch()
        self._cache[key] = (self.clock() + seconds, value)
        return value

    def vehicles(self) -> list[dict[str, Any]]:
        with self._lock:
            found: list[dict[str, Any]] = self._cached(
                "vehicles", VEHICLE_LIST_SECONDS, lambda: self._get("/api/1/vehicles") or []
            )
            return found

    def find_vehicle(self, wanted: str | None) -> dict[str, Any]:
        found = self.vehicles()
        if not found:
            raise TeslaError("No vehicles on this Tesla account.")
        if not wanted:
            if len(found) == 1:
                return found[0]
            names = ", ".join(str(v.get("display_name") or v.get("vin")) for v in found)
            raise TeslaError(f"Several vehicles; say which one: {names}")
        for vehicle in found:
            if wanted.lower() in (str(vehicle.get("vin", "")).lower(), str(vehicle.get("display_name", "")).lower()):
                return vehicle
        raise TeslaError(f"No vehicle called {wanted!r}.")

    def snapshot(self, vehicle: dict[str, Any], kind: str) -> dict[str, Any]:
        """Return {"data", "fetched_at", "source"}. source is live, cached, last_known or unavailable.

        Asleep results also carry "retry_after_seconds": how long until Tesla will be asked again.

        A sleeping car is never woken. The "asleep" answer is cached briefly, because failed calls are billed.
        """
        vin = str(vehicle.get("vin", ""))
        if not _VIN.fullmatch(vin):
            raise TeslaError("Tesla returned a vehicle without a usable VIN.")
        key = f"{kind}:{vin}"
        stored = self.directory / f"snapshot-{vin}-{kind}.json"
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > self.clock():
                if hit[1]["source"] == "live":
                    return {**hit[1], "source": "cached"}
                return {**hit[1], "retry_after_seconds": math.ceil(hit[0] - self.clock())}
            seconds = self.config.cache_seconds
            try:
                data = self._get(f"/api/1/vehicles/{vin}/vehicle_data", {"endpoints": ENDPOINTS[kind]})
                result = {"data": data, "fetched_at": self.clock(), "source": "live"}
                storage.write_json(stored, {"data": data, "fetched_at": result["fetched_at"]})
            except VehicleAsleep:
                seconds = ASLEEP_SECONDS
                last = storage.read_json(stored)
                result = (
                    {**last, "source": "last_known"}
                    if last
                    else {"data": None, "fetched_at": None, "source": "unavailable"}
                )
            self._cache[key] = (self.clock() + seconds, result)
            if result["source"] == "live":
                return result
            return {**result, "retry_after_seconds": seconds}


def error_code(response: Any) -> str:
    """Tesla's short error code, such as invalid_grant. Anything else in the reply is dropped."""
    try:
        code = response.json().get("error")
    except (ValueError, AttributeError):
        return ""
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""


def _status(response: Any) -> str:
    return f"HTTP {response.status_code} {error_code(response)}".rstrip()


def _retry_after(response: Any) -> str:
    seconds = str(response.headers.get("Retry-After", ""))
    return f"{seconds} seconds" if re.fullmatch(r"[0-9]{1,6}", seconds) else "unknown"


def _explain(response: Any) -> str:
    status = response.status_code
    reason = {
        401: "Tesla rejected the sign-in. Connect your account again, and check remote access is on in the car.",
        402: "Tesla requires payment. Check billing on developer.tesla.com.",
        403: "Not permitted. Check that the required scope was granted.",
        412: (
            "This app isn't registered with Tesla in this region. "
            "Redeploy to register again, then check the deploy logs."
        ),
        421: "Wrong region. Set TESLA_API_BASE to your region's Fleet API URL.",
        429: f"Rate or billing limit reached. Retry after: {_retry_after(response)}.",
    }.get(status, "Tesla returned an error.")
    return f"{reason} ({_status(response)})"
