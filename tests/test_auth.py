from __future__ import annotations

import time

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nocroft_backend.auth import LoginThrottle
from nocroft_backend.config import ConfigError, Settings, parse_users
from nocroft_backend.passwords import hash_password, verify_password

from .conftest import PASSWORD, USERNAME


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    # https, because the session cookie is Secure and would not be sent back otherwise.
    return TestClient(app, base_url="https://testserver")


def login(client: TestClient, username: str = USERNAME, password: str = PASSWORD):
    return client.post("/api/login", json={"username": username, "password": password})


def test_password_hash_roundtrip(password_hash: str) -> None:
    assert verify_password(PASSWORD, password_hash)
    assert not verify_password("wrong", password_hash)
    assert not verify_password(PASSWORD, None)
    assert not verify_password(PASSWORD, "scrypt.garbage")
    assert hash_password(PASSWORD) != password_hash  # salted


def test_login_sets_a_locked_down_cookie(client: TestClient) -> None:
    response = login(client)
    assert response.status_code == 200
    assert response.json() == {"username": USERNAME}
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "secure" in cookie
    assert "samesite=strict" in cookie
    assert PASSWORD not in response.text


def test_session_gives_access_and_logout_removes_it(client: TestClient) -> None:
    assert client.get("/api/me").status_code == 401
    login(client)
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["username"] == USERNAME
    assert me.json()["greeting"]
    assert client.get("/api/cameras").json() == []
    assert client.post("/api/logout").status_code == 204
    assert client.get("/api/me").status_code == 401


@pytest.mark.parametrize(
    ("username", "password"),
    [(USERNAME, "wrong password"), ("nobody", PASSWORD), ("", "")],
)
def test_wrong_credentials_are_rejected(client: TestClient, username: str, password: str) -> None:
    response = login(client, username, password)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


def test_login_is_throttled_after_repeated_failures(client: TestClient) -> None:
    for _ in range(5):
        assert login(client, password="wrong").status_code == 401
    blocked = login(client)  # even the right password has to wait now
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0


def test_throttle_window_expires() -> None:
    throttle = LoginThrottle(max_failures=2, window=0.05)
    throttle.record_failure("1.2.3.4")
    throttle.record_failure("1.2.3.4")
    assert throttle.retry_after("1.2.3.4") > 0
    assert throttle.retry_after("5.6.7.8") == 0
    time.sleep(0.06)
    assert throttle.retry_after("1.2.3.4") == 0


def test_forged_and_expired_tokens_are_rejected(client: TestClient, settings: Settings) -> None:
    now = int(time.time())
    forged = jwt.encode({"sub": USERNAME, "exp": now + 60}, "x" * 48, algorithm="HS256")
    expired = jwt.encode({"sub": USERNAME, "exp": now - 1}, settings.jwt_secret, algorithm="HS256")
    removed_user = jwt.encode({"sub": "ghost", "exp": now + 60}, settings.jwt_secret, algorithm="HS256")
    unsigned = jwt.encode({"sub": USERNAME, "exp": now + 60}, "", algorithm="none")
    for token in (forged, expired, removed_user, unsigned, "not-a-token"):
        client.cookies.set("session", token)
        assert client.get("/api/me").status_code == 401, token


def test_config_fails_closed(monkeypatch: pytest.MonkeyPatch, password_hash: str) -> None:
    monkeypatch.setenv("USERS", f"{USERNAME}:{password_hash}")
    monkeypatch.setenv("JWT_SECRET", "j" * 48)
    monkeypatch.setenv("STREAM_SECRET", "s" * 48)
    assert Settings.from_env().users == {USERNAME: password_hash}

    for name in ("JWT_SECRET", "STREAM_SECRET"):
        for bad in ("", "short"):
            with monkeypatch.context() as patch:
                patch.setenv(name, bad)
                with pytest.raises(ConfigError):
                    Settings.from_env()

    for bad_users in ("", "justaname", "pontus:plaintext-password"):
        with pytest.raises(ConfigError):
            parse_users(bad_users)


def test_frontend_is_served_with_spa_fallback(client: TestClient) -> None:
    index = client.get("/")
    assert index.status_code == 200 and "nocroft" in index.text
    assert index.headers["cache-control"] == "no-cache"
    assert "frame-ancestors 'none'" in index.headers["content-security-policy"]
    assert index.headers["x-content-type-options"] == "nosniff"

    assert "nocroft" in client.get("/cameras/picam1").text  # client-side route

    asset = client.get("/assets/app-abc123.js")
    assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/api/nope").status_code == 404
    assert client.get("/docs").text == index.text  # no API docs exposed


@pytest.mark.parametrize("path", ["/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"])
def test_frontend_cannot_read_outside_its_folder(client: TestClient, path: str) -> None:
    assert "outside the frontend folder" not in client.get(path).text


def test_frontend_folder_defaults_to_the_sibling_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path, password_hash: str
) -> None:
    monkeypatch.setenv("USERS", f"{USERNAME}:{password_hash}")
    monkeypatch.setenv("JWT_SECRET", "j" * 48)
    monkeypatch.setenv("STREAM_SECRET", "s" * 48)
    monkeypatch.delenv("FRONTEND_DIST", raising=False)
    backend = tmp_path / "nocroft-backend"
    backend.mkdir()
    monkeypatch.chdir(backend)
    assert Settings.from_env().frontend_dist == (tmp_path / "nocroft-se" / "dist").resolve()
