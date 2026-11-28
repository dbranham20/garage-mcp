import os
import stat
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import keys
import register
import server
import storage
from conftest import FakeRegistration


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("DATA_DIR", "RAILWAY_VOLUME_MOUNT_PATH", "RAILWAY_ENVIRONMENT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def test_serves_public_key_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    client = TestClient(server.create_app())
    response = client.get(keys.PUBLIC_KEY_PATH)
    assert response.status_code == 200
    assert response.content.startswith(b"-----BEGIN PUBLIC KEY-----")
    assert b"PRIVATE" not in response.content
    assert client.get("/health").text == "ok"
    assert client.get("/" + keys.PRIVATE_KEY_FILE).status_code == 404


def test_key_is_stable_and_private(tmp_path: Path) -> None:
    first = keys.public_pem(keys.load_or_create(tmp_path))
    assert keys.public_pem(keys.load_or_create(tmp_path)) == first
    assert stat.S_IMODE(os.stat(tmp_path / keys.PRIVATE_KEY_FILE).st_mode) == 0o600


def test_railway_requires_volume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "x")
    with pytest.raises(RuntimeError, match="volume"):
        storage.data_dir()
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(tmp_path))
    assert storage.data_dir() == tmp_path


def test_clean_domain() -> None:
    assert register.clean_domain("https://My-App.up.railway.app/path") == "my-app.up.railway.app"
    for bad in ("localhost", "example.com:8000", ""):
        with pytest.raises(register.RegistrationError):
            register.clean_domain(bad)


def test_register_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeRegistration(keys.public_pem(keys.load_or_create(tmp_path)))
    register.register("app.example.com", "id", "secret", http=fake)
    assert "Verified" in capsys.readouterr().out
    registration = fake.calls[2]
    assert registration[2]["json"] == {"domain": "app.example.com"}
    assert registration[2]["headers"] == {"Authorization": "Bearer test-token"}


def test_register_reports_rejection(tmp_path: Path) -> None:
    fake = FakeRegistration(keys.public_pem(keys.load_or_create(tmp_path)), register_status=422)
    with pytest.raises(register.RegistrationError, match="422"):
        register.register("app.example.com", "id", "secret", http=fake)


def test_bad_key_stops_before_sending_secret() -> None:
    fake = FakeRegistration(b"<html>not a key</html>")
    with pytest.raises(register.RegistrationError, match="PEM"):
        register.register("app.example.com", "id", "secret", http=fake)
    assert all(method == "GET" for method, *_ in fake.calls)


def test_register_command_line(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("TESLA_DOMAIN", "TESLA_CLIENT_ID", "TESLA_CLIENT_SECRET", "TESLA_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    assert register.main(["register.py"]) == 2 and "python register.py" in capsys.readouterr().out
    monkeypatch.setenv("TESLA_CLIENT_ID", "id")
    monkeypatch.setenv("TESLA_CLIENT_SECRET", "secret")
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(register, "register", lambda *args: sent.append(args))
    assert register.main(["register.py", "https://My-App.example.com/"]) == 0
    assert sent == [("my-app.example.com", "id", "secret", register.DEFAULT_API)]

    def refuse(*_: object) -> None:
        raise register.RegistrationError("Domain registration failed: HTTP 422")

    monkeypatch.setattr(register, "register", refuse)
    assert register.main(["register.py", "my-app.example.com"]) == 1
    assert "422" in capsys.readouterr().err
