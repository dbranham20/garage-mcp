from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

import keys
import registrar
import server
import tesla
from conftest import FakeRegistration, FakeTesla, Reply, make_config

Parts = tuple[bytes, Path]


@pytest.fixture
def parts(tmp_path: Path) -> Parts:
    pem = keys.public_pem(keys.load_or_create(tmp_path))
    return pem, tmp_path


def make(parts: Parts, fake: Any = None, **config: Any) -> tuple[registrar.Registrar, Any]:
    pem, directory = parts
    fake = fake or FakeRegistration(pem)
    return registrar.Registrar(make_config(**config), directory, pem, http=fake), fake


def test_registers_once_and_remembers(parts: Parts) -> None:
    first, fake = make(parts)
    first.run(sleep=lambda _: None)
    assert first.registered and len(fake.calls) == 4
    again, fake = make(parts)  # a redeploy
    again.run(sleep=lambda _: None)
    assert again.registered and not fake.calls


@pytest.mark.parametrize(
    "change", [{"domain": "new.example.com"}, {"client_id": "other"}, {"api_base": "https://eu.test"}]
)
def test_registers_again_when_something_changes(parts: Parts, change: dict[str, str]) -> None:
    make(parts)[0].attempt()
    assert not make(parts, **change)[0].registered


def test_retries_until_the_domain_is_reachable(parts: Parts) -> None:
    pem, _ = parts

    class SlowDomain(FakeRegistration):
        misses = 2

        def get(self, url: str, **kwargs: Any) -> Any:
            if url.endswith(keys.PUBLIC_KEY_PATH) and self.misses:
                self.misses -= 1
                return type("R", (), {"status_code": 502, "content": b""})()
            return super().get(url, **kwargs)

    subject, _ = make(parts, SlowDomain(pem))
    waits: list[float] = []
    subject.run(sleep=waits.append)
    assert subject.registered and waits == [5, 15, 30] and not subject.error


def test_gives_up_after_the_last_delay(parts: Parts) -> None:
    pem, _ = parts
    subject, _ = make(parts, FakeRegistration(pem, register_status=422))
    waits: list[float] = []
    subject.run(sleep=waits.append)
    assert not subject.registered and waits == list(registrar.RETRY_DELAYS) and "422" in subject.error


def test_other_servers_key_is_not_registered(parts: Parts, tmp_path: Path) -> None:
    other = keys.public_pem(keys.load_or_create(tmp_path / "other"))
    subject, fake = make(parts, FakeRegistration(other))
    assert not subject.attempt() and "different key" in subject.error
    assert all(method == "GET" for method, *_ in fake.calls)  # the client secret was never sent


def test_mismatch_reported_by_tesla_is_a_failure(parts: Parts) -> None:
    pem, _ = parts

    class WrongKey(FakeRegistration):
        def get(self, url: str, **kwargs: Any) -> Any:
            reply = super().get(url, **kwargs)
            if url.endswith("public_key"):
                reply._body = {"response": {"public_key": "04dead"}}
            return reply

    subject, _ = make(parts, WrongKey(pem))
    assert not subject.attempt() and not subject.registered


def test_not_configured_does_nothing(parts: Parts) -> None:
    subject, fake = make(parts, client_secret="")
    subject.run(sleep=lambda _: pytest.fail("should not wait"))
    assert not fake.calls


def test_manual_retry_is_throttled(parts: Parts, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[Any] = []
    monkeypatch.setattr(
        "registrar.threading.Thread", lambda **kw: type("T", (), {"start": lambda _: started.append(kw)})()
    )
    subject, _ = make(parts)
    for _ in range(5):
        subject.retry_if_stale()
    assert len(started) == 1


def test_creating_the_app_does_not_call_tesla(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = server.create_app(make_config())
    with TestClient(app):
        assert not app.state.registration.registered
        assert not (tmp_path / "registration.json").exists()


def test_tesla_saying_unregistered_forces_a_new_registration(parts: Parts, monkeypatch: pytest.MonkeyPatch) -> None:
    _, directory = parts
    make(parts)[0].attempt()
    fake = FakeTesla()
    client = tesla.TeslaClient(make_config(), directory, http=fake)
    client.sign_in("code", may_claim=True)
    assert make(parts)[0].registered
    monkeypatch.setattr(fake, "get", lambda *args, **kwargs: Reply(412))
    with pytest.raises(tesla.TeslaError, match="Redeploy"):
        client.vehicles()
    assert not make(parts)[0].registered
