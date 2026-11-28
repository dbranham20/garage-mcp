"""Register the domain with Tesla automatically, so nobody has to run register.py by hand.

It runs in the background because Tesla must be able to fetch the public key from this server, which
only works once the server is up and the domain routes to it.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import requests

import register
import storage
from config import Config

log = logging.getLogger("garage-mcp.register")
RETRY_DELAYS = (5, 15, 30, 60, 120, 300)  # then stop; failed calls to Tesla can be billed
MANUAL_RETRY_SECONDS = 60


class Registrar:
    def __init__(
        self, config: Config, directory: Path, pem: bytes, http: Any = requests, clock: Callable[[], float] = time.time
    ):
        self.config, self.pem, self.http, self.clock = config, pem, http, clock
        self.file = directory / storage.REGISTRATION_FILE
        self.error = ""
        self._last_attempt = 0.0
        self._running = threading.Lock()  # one attempt at a time
        self._retrying = False

    @property
    def configured(self) -> bool:
        return bool(self.config.domain and self.config.client_id and self.config.client_secret)

    def _fingerprint(self) -> str:
        """Changes whenever a new registration is needed: new domain, region, app or key."""
        parts = (self.config.domain, self.config.api_base, self.config.client_id, self.pem.decode())
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    @property
    def registered(self) -> bool:
        return (storage.read_json(self.file) or {}).get("fingerprint") == self._fingerprint()

    def attempt(self) -> bool:
        if not self._running.acquire(blocking=False):
            return False
        try:
            if self.registered:
                return True
            self._last_attempt = self.clock()
            register.register(
                register.clean_domain(self.config.domain),
                self.config.client_id,
                self.config.client_secret,
                self.config.api_base,
                http=self.http,
                expected_pem=self.pem,
                report=log.info,
            )
            storage.write_json(self.file, {"fingerprint": self._fingerprint()})
            self.error = ""
            return True
        except register.RegistrationError as exc:
            return self._failed(str(exc))
        except (KeyError, ValueError) as exc:
            return self._failed(f"Unexpected reply from Tesla ({type(exc).__name__}).")
        except requests.RequestException as exc:
            return self._failed(f"Network error ({type(exc).__name__}).")
        finally:
            self._running.release()

    def _failed(self, reason: str) -> bool:
        self.error = reason
        log.warning("Tesla domain registration failed: %s", reason)
        return False

    def run(self, delays: Iterable[float] = RETRY_DELAYS, sleep: Callable[[float], None] = time.sleep) -> None:
        if self.config.domain:
            log.info("Setup steps: https://%s/", self.config.domain)
        if not self.configured:
            log.warning("Domain not registered yet: set TESLA_CLIENT_ID, TESLA_CLIENT_SECRET and a domain")
            return
        if self.registered:
            log.info("Domain is already registered with Tesla")
            return
        self._retrying = True
        try:
            for delay in delays:
                sleep(delay)
                if self.attempt():
                    return
            log.warning("Giving up on registration. Fix the problem above, then redeploy or reconnect.")
        finally:
            self._retrying = False

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True, name="tesla-register").start()

    def retry_if_stale(self) -> None:
        """Called when someone is trying to connect and registration hasn't worked yet."""
        if (
            self.configured
            and not self.registered
            and not self._retrying
            and self.clock() - self._last_attempt >= MANUAL_RETRY_SECONDS
        ):
            self._last_attempt = self.clock()
            threading.Thread(target=self.attempt, daemon=True).start()
