from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

from nocroft_backend.cameras import Timing
from nocroft_backend.config import Settings
from nocroft_backend.main import create_app
from nocroft_backend.passwords import hash_password

USERNAME = "tester"
PASSWORD = "correct horse battery staple"
STREAM_SECRET = "s" * 48
FAST = Timing(heartbeat=0.3, stop_grace=0.2, tick=0.05, stall=1.0, fresh=0.5)


@pytest.fixture(scope="session")
def password_hash() -> str:
    return hash_password(PASSWORD)


@pytest.fixture
def settings(tmp_path: Path, password_hash: str) -> Settings:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>nocroft</title>")
    (dist / "assets" / "app-abc123.js").write_text("console.log('hi')")
    (tmp_path / "secret.txt").write_text("outside the frontend folder")
    return Settings(
        users={USERNAME: password_hash},
        jwt_secret="j" * 48,
        stream_secret=STREAM_SECRET,
        frontend_dist=dist.resolve(),
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings, FAST)


@dataclass
class LiveServer:
    app: FastAPI
    port: int

    @property
    def http(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    @property
    def cookie(self) -> dict[str, str]:
        return {"Cookie": f"session={self.app.state.sessions.create(USERNAME)}"}


@pytest.fixture
def live(app: FastAPI) -> Iterator[LiveServer]:
    """The app on a real socket, for tests that need streaming and WebSockets."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        assert time.monotonic() < deadline, "the test server did not start"
        time.sleep(0.01)
    yield LiveServer(app, port)
    server.should_exit = True
    thread.join(timeout=5)
