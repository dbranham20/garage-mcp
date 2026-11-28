import base64
import json
import os
import stat

import pytest

import config
import fmt
import tesla

SETUP = "s" * 40
VIN = "5YJTEST0000000001"
CAR = {"vin": VIN, "display_name": "Test Car"}
DATA = {
    "charge_state": {"battery_level": 62, "battery_range": 188.4, "charging_state": "Disconnected"},
    "vehicle_state": {"odometer": 20123.456, "tpms_pressure_fl": 2.9, "locked": True},
    "climate_state": {"inside_temp": 20.0},
}


def make_config(**changes):
    values = dict(
        client_id="id", client_secret="client-secret", domain="app.example.com", setup_secret=SETUP,
        api_base="https://api.test", cache_seconds=300,
    )
    return config.Config(**{**values, **changes})


class Reply:
    def __init__(self, status=200, body=None):
        self.status_code, self.ok, self.headers, self._body = status, status < 400, {}, body or {}

    def json(self):
        return self._body


def jwt(subject):
    body = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


class FakeTesla:
    def __init__(self):
        self.subject = "owner-1"
        self.posts, self.gets, self.data_status, self.refreshes, self.reject_once = [], [], 200, 0, False

    def post(self, url, data, timeout):
        self.posts.append(data)
        self.refreshes += 1
        return Reply(
            body={
                "access_token": f"access-{self.refreshes}",
                "refresh_token": f"refresh-{self.refreshes}",
                "id_token": jwt(self.subject),
                "expires_in": 3600,
            }
        )

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append((url, params, headers))
        if self.reject_once:
            self.reject_once = False
            return Reply(401)
        if url.endswith("/api/1/vehicles"):
            return Reply(body={"response": [CAR]})
        if self.data_status != 200:
            return Reply(self.data_status, {"error": "vehicle unavailable"})
        return Reply(body={"response": DATA})

    def data_calls(self):
        return [g for g in self.gets if g[0].endswith("vehicle_data")]


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def setup(tmp_path):
    fake, clock = FakeTesla(), Clock()
    client = tesla.TeslaClient(make_config(), tmp_path, http=fake, clock=clock)
    client.sign_in("code", may_claim=True)
    return client, fake, clock, tmp_path


def test_not_signed_in(tmp_path):
    client = tesla.TeslaClient(make_config(), tmp_path, http=FakeTesla())
    with pytest.raises(tesla.TeslaError, match="reconnect"):
        client.vehicles()


def test_refresh_rotates_and_persists_token(setup):
    client, fake, clock, directory = setup
    clock.now += 4000
    client.vehicles()
    assert fake.posts[-1] == {"grant_type": "refresh_token", "client_id": "id", "refresh_token": "refresh-1"}
    saved = json.loads((directory / "tokens.json").read_text())
    assert saved["refresh_token"] == "refresh-2"
    assert stat.S_IMODE(os.stat(directory / "tokens.json").st_mode) == 0o600
    assert fake.gets[-1][2] == {"Authorization": "Bearer access-2"}


def test_rejected_access_token_is_refreshed_once(setup):
    client, fake, _, _ = setup
    fake.reject_once = True
    assert client.vehicles() == [CAR]
    assert len(fake.gets) == 2 and fake.refreshes == 2


def test_reads_are_cached(setup):
    client, fake, clock, _ = setup
    assert client.snapshot(CAR, "status")["source"] == "live"
    assert client.snapshot(CAR, "status")["source"] == "cached"
    assert len(fake.data_calls()) == 1
    clock.now += 301
    client.snapshot(CAR, "status")
    assert len(fake.data_calls()) == 2


def test_asleep_returns_last_reading_and_is_cached(setup):
    client, fake, clock, _ = setup
    first = client.snapshot(CAR, "status")
    clock.now += 301
    fake.data_status = 408
    for _ in range(3):
        later = client.snapshot(CAR, "status")
        assert later["source"] == "last_known" and later["fetched_at"] == first["fetched_at"]
    assert len(fake.data_calls()) == 2
    assert not any("wake" in url for url, *_ in fake.gets)


def test_woken_car_is_read_after_a_minute(setup):
    client, fake, clock, _ = setup
    fake.data_status = 408
    assert client.snapshot(CAR, "status")["source"] == "unavailable"
    fake.data_status = 200
    clock.now += 59
    assert client.snapshot(CAR, "status")["source"] == "unavailable"
    assert len(fake.data_calls()) == 1
    clock.now += 2
    assert client.snapshot(CAR, "status")["source"] == "live"


def test_asleep_result_says_how_long_to_wait(setup):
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


def test_asleep_without_history(setup):
    client, fake, _, _ = setup
    fake.data_status = 408
    result = fmt.status(CAR, client.snapshot(CAR, "status"))
    assert result["source"] == "unavailable" and "battery" not in result


def test_location_requested_only_by_location(setup):
    client, fake, _, _ = setup
    client.snapshot(CAR, "status")
    assert "location" not in fake.data_calls()[-1][1]["endpoints"]
    client.snapshot(CAR, "location")
    assert "location_data" in fake.data_calls()[-1][1]["endpoints"]


def test_new_sign_in_forgets_previous_readings(setup):
    client, fake, _, directory = setup
    client.snapshot(CAR, "status")
    fake.subject = "owner-2"
    assert client.sign_in("other", may_claim=True) is True
    assert not list(directory.glob("snapshot-*"))
    assert client.snapshot(CAR, "status")["source"] == "live"


def test_units():
    result = fmt.status(CAR, {"data": DATA, "fetched_at": 0.0 + 1, "source": "live"})
    assert result["odometer_miles"] == 20123.5
    assert result["tire_pressure_psi"] == {"front_left": 42.1}
    assert result["climate"]["inside_f"] == 68


def test_only_the_owner_can_sign_in_again(setup):
    client, fake, _, directory = setup
    assert client.sign_in("again") is False
    before = (directory / "tokens.json").read_text()
    fake.subject = "stranger"
    with pytest.raises(tesla.NotOwner):
        client.sign_in("theirs")
    assert (directory / "tokens.json").read_text() == before and client.owner() == "owner-1"


def test_unclaimed_server_needs_setup_code(tmp_path):
    client = tesla.TeslaClient(make_config(), tmp_path, http=FakeTesla())
    with pytest.raises(tesla.NotOwner):
        client.sign_in("code")
    assert not list(tmp_path.glob("*.json"))
