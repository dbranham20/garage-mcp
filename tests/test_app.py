import os
import stat

import pytest
from starlette.testclient import TestClient

import keys
import register
import server


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in ("DATA_DIR", "RAILWAY_VOLUME_MOUNT_PATH", "RAILWAY_ENVIRONMENT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def test_serves_public_key_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    client = TestClient(server.create_app())
    response = client.get(keys.PUBLIC_KEY_PATH)
    assert response.status_code == 200
    assert response.content.startswith(b"-----BEGIN PUBLIC KEY-----")
    assert b"PRIVATE" not in response.content
    assert client.get("/health").text == "ok"
    assert client.get("/" + keys.PRIVATE_KEY_FILE).status_code == 404


def test_key_is_stable_and_private(tmp_path):
    first = keys.public_pem(keys.load_or_create(tmp_path))
    assert keys.public_pem(keys.load_or_create(tmp_path)) == first
    assert stat.S_IMODE(os.stat(tmp_path / keys.PRIVATE_KEY_FILE).st_mode) == 0o600


def test_railway_requires_volume(monkeypatch, tmp_path):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "x")
    with pytest.raises(RuntimeError, match="volume"):
        keys.data_dir()
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(tmp_path))
    assert keys.data_dir() == tmp_path


def test_clean_domain():
    assert register.clean_domain("https://My-App.up.railway.app/path") == "my-app.up.railway.app"
    for bad in ("localhost", "example.com:8000", ""):
        with pytest.raises(register.RegistrationError):
            register.clean_domain(bad)


class Reply:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self.ok, self.content = status, status < 400, content
        self._body, self.text = body, str(body)

    def json(self):
        return self._body


class FakeTesla:
    def __init__(self, pem, register_status=200):
        self.pem, self.register_status, self.calls = pem, register_status, []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith(keys.PUBLIC_KEY_PATH):
            return Reply(content=self.pem)
        return Reply(body={"response": {"public_key": keys.public_point_hex(self.pem)}})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url == register.AUTH_URL:
            return Reply(body={"access_token": "test-token"})
        return Reply(self.register_status, {"response": {}})


def test_register_flow(tmp_path, capsys):
    fake = FakeTesla(keys.public_pem(keys.load_or_create(tmp_path)))
    register.register("app.example.com", "id", "secret", http=fake)
    assert "Verified" in capsys.readouterr().out
    registration = fake.calls[2]
    assert registration[2]["json"] == {"domain": "app.example.com"}
    assert registration[2]["headers"] == {"Authorization": "Bearer test-token"}


def test_register_reports_rejection(tmp_path):
    fake = FakeTesla(keys.public_pem(keys.load_or_create(tmp_path)), register_status=422)
    with pytest.raises(register.RegistrationError, match="422"):
        register.register("app.example.com", "id", "secret", http=fake)


def test_bad_key_stops_before_sending_secret():
    fake = FakeTesla(b"<html>not a key</html>")
    with pytest.raises(register.RegistrationError, match="PEM"):
        register.register("app.example.com", "id", "secret", http=fake)
    assert all(method == "GET" for method, *_ in fake.calls)
