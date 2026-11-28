import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import requests

import fmt
import tesla
from conftest import CAR, DATA, VIN, Clock, FakeTesla, Reply, make_config

Setup = tuple[tesla.TeslaClient, FakeTesla, Clock, Path]


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    fake, clock = FakeTesla(), Clock()
    client = tesla.TeslaClient(make_config(), tmp_path, http=fake, clock=clock)
    client.sign_in("code", may_claim=True)
    return client, fake, clock, tmp_path


def test_not_signed_in(tmp_path: Path) -> None:
    client = tesla.TeslaClient(make_config(), tmp_path, http=FakeTesla())
    with pytest.raises(tesla.TeslaError, match="reconnect"):
        client.vehicles()


def test_refresh_rotates_and_persists_token(setup: Setup) -> None:
    client, fake, clock, directory = setup
    clock.now += 4000
    client.vehicles()
    assert fake.posts[-1] == {"grant_type": "refresh_token", "client_id": "id", "refresh_token": "refresh-1"}
    saved = json.loads((directory / "tokens.json").read_text())
    assert saved["refresh_token"] == "refresh-2"
    assert stat.S_IMODE(os.stat(directory / "tokens.json").st_mode) == 0o600
    assert fake.gets[-1][2] == {"Authorization": "Bearer access-2"}


def test_rejected_access_token_is_refreshed_once(setup: Setup) -> None:
    client, fake, _, _ = setup
    fake.reject_once = True
    assert client.vehicles() == [CAR]
    assert len(fake.gets) == 2 and fake.refreshes == 2


def test_reads_are_cached(setup: Setup) -> None:
    client, fake, clock, _ = setup
    assert client.snapshot(CAR, "status")["source"] == "live"
    assert client.snapshot(CAR, "status")["source"] == "cached"
    assert len(fake.data_calls()) == 1
    clock.now += 301
    client.snapshot(CAR, "status")
    assert len(fake.data_calls()) == 2


def test_asleep_returns_last_reading_and_is_cached(setup: Setup) -> None:
    client, fake, clock, _ = setup
    first = client.snapshot(CAR, "status")
    clock.now += 301
    fake.data_status = 408
    for _ in range(3):
        later = client.snapshot(CAR, "status")
        assert later["source"] == "last_known" and later["fetched_at"] == first["fetched_at"]
    assert len(fake.data_calls()) == 2
    assert not any("wake" in url for url, *_ in fake.gets)


def test_woken_car_is_read_after_a_minute(setup: Setup) -> None:
    client, fake, clock, _ = setup
    fake.data_status = 408
    assert client.snapshot(CAR, "status")["source"] == "unavailable"
    fake.data_status = 200
    clock.now += 59
    assert client.snapshot(CAR, "status")["source"] == "unavailable"
    assert len(fake.data_calls()) == 1
    clock.now += 2
    assert client.snapshot(CAR, "status")["source"] == "live"


def test_asleep_result_says_how_long_to_wait(setup: Setup) -> None:
    client, fake, clock, _ = setup
    fake.data_status = 408
    first = fmt.status(CAR, client.snapshot(CAR, "status"))
    assert first["retry_after_seconds"] == 60 and "up to 60 seconds" in first["note"]
    clock.now += 45.5
    again = fmt.status(CAR, client.snapshot(CAR, "status"))
    assert again["retry_after_seconds"] == 15 and "up to 15 seconds" in again["note"]
    fake.data_status = 200
    clock.now += 15
    awake = fmt.status(CAR, client.snapshot(CAR, "status"))
    assert "retry_after_seconds" not in awake and "note" not in awake


def test_asleep_without_history(setup: Setup) -> None:
    client, fake, _, _ = setup
    fake.data_status = 408
    result = fmt.status(CAR, client.snapshot(CAR, "status"))
    assert result["source"] == "unavailable" and "battery" not in result


def test_location_requested_only_by_location(setup: Setup) -> None:
    client, fake, _, _ = setup
    client.snapshot(CAR, "status")
    assert "location" not in fake.data_calls()[-1][1]["endpoints"]
    client.snapshot(CAR, "location")
    assert "location_data" in fake.data_calls()[-1][1]["endpoints"]


def test_new_sign_in_forgets_previous_readings(setup: Setup) -> None:
    client, fake, _, directory = setup
    client.snapshot(CAR, "status")
    fake.subject = "owner-2"
    assert client.sign_in("other", may_claim=True) is True
    assert not list(directory.glob("snapshot-*"))
    assert client.snapshot(CAR, "status")["source"] == "live"


def test_units() -> None:
    result = fmt.status(CAR, {"data": DATA, "fetched_at": 0.0 + 1, "source": "live"})
    assert result["odometer_miles"] == 20123.5
    assert result["tire_pressure_psi"] == {"front_left": 42.1}
    assert result["climate"]["inside_f"] == 68


def test_only_the_owner_can_sign_in_again(setup: Setup) -> None:
    client, fake, _, directory = setup
    assert client.sign_in("again") is False
    before = (directory / "tokens.json").read_text()
    fake.subject = "stranger"
    with pytest.raises(tesla.NotOwner):
        client.sign_in("theirs")
    assert (directory / "tokens.json").read_text() == before and client.owner() == "owner-1"


def test_unclaimed_server_needs_setup_code(tmp_path: Path) -> None:
    client = tesla.TeslaClient(make_config(), tmp_path, http=FakeTesla())
    with pytest.raises(tesla.NotOwner):
        client.sign_in("code")
    assert not list(tmp_path.glob("*.json"))


def test_vehicle_choice(setup: Setup) -> None:
    client, fake, _, _ = setup
    assert client.find_vehicle(None) == CAR
    assert client.find_vehicle("test car") == CAR and client.find_vehicle(VIN.lower()) == CAR
    with pytest.raises(tesla.TeslaError, match="No vehicle called"):
        client.find_vehicle("other")
    client._cache.clear()
    other = {"vin": "5YJTEST0000000002", "display_name": "Second"}
    fake.get = lambda url, **_: Reply(body={"response": [CAR, other]})  # type: ignore[method-assign]  # two cars
    with pytest.raises(tesla.TeslaError, match="Several vehicles; say which one: Test Car, Second"):
        client.find_vehicle(None)


def test_account_without_vehicles(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    client, fake, _, _ = setup
    monkeypatch.setattr(fake, "get", lambda url, **_: Reply(body={"response": []}))
    with pytest.raises(tesla.TeslaError, match="No vehicles"):
        client.find_vehicle(None)


def test_vehicle_without_usable_vin_is_refused(setup: Setup) -> None:
    client, _, _, _ = setup
    with pytest.raises(tesla.TeslaError, match="VIN"):
        client.snapshot({"vin": "../../etc"}, "status")


@pytest.mark.parametrize(
    ("status", "words"), [(402, "payment"), (403, "scope"), (421, "TESLA_API_BASE"), (429, "Retry"), (500, "error")]
)
def test_errors_are_explained(setup: Setup, status: int, words: str) -> None:
    client, fake, _, _ = setup
    fake.data_status = status
    with pytest.raises(tesla.TeslaError, match=words) as caught:
        client.snapshot(CAR, "status")
    assert f"HTTP {status}" in str(caught.value) and "access-" not in str(caught.value)


def test_network_failures_hide_details(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    client, fake, _, _ = setup

    def boom(*_: Any, **__: Any) -> Any:
        raise requests.ConnectionError("https://api.test/secret-path?token=access-1")

    monkeypatch.setattr(fake, "get", boom)
    with pytest.raises(tesla.TeslaError) as caught:
        client.snapshot(CAR, "status")
    assert str(caught.value) == "Could not reach Tesla's Fleet API."
    monkeypatch.setattr(fake, "post", boom)
    with pytest.raises(tesla.TeslaError, match="sign-in server"):
        client.sign_in("code")


def test_failed_sign_in_explains_without_echoing_the_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTesla()
    monkeypatch.setattr(fake, "post", lambda *_, **__: Reply(401, {"error": "invalid_grant", "token": "leak"}))
    client = tesla.TeslaClient(make_config(), tmp_path, http=fake)
    with pytest.raises(tesla.TeslaError) as caught:
        client.sign_in("code", may_claim=True)
    assert "HTTP 401 invalid_grant" in str(caught.value) and "leak" not in str(caught.value)


@pytest.mark.parametrize("body", [{"access_token": "a", "refresh_token": "r"}, {"access_token": "a"}])
def test_sign_in_needs_an_account_and_a_refresh_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: dict[str, str]
) -> None:
    fake = FakeTesla()
    monkeypatch.setattr(fake, "post", lambda *_, **__: Reply(body=body))
    client = tesla.TeslaClient(make_config(), tmp_path, http=fake)
    with pytest.raises(tesla.TeslaError):
        client.sign_in("code", may_claim=True)
    assert client.owner() is None
