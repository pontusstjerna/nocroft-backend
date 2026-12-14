"""Starting the backend the way the README says: ``python nocroft_backend/main.py``."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2

from .conftest import STREAM_SECRET

MAIN = Path(__file__).resolve().parent.parent / "nocroft_backend" / "main.py"


def run_main(tmp_path: Path, env: dict[str, str], *args: str) -> subprocess.Popen[str]:
    # Run from an empty folder so that no real .env is picked up.
    clean = {key: value for key, value in os.environ.items() if key not in SETTINGS}
    return subprocess.Popen(
        [sys.executable, str(MAIN), *args],
        cwd=tmp_path,
        env={**clean, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


SETTINGS = {"USERS", "JWT_SECRET", "STREAM_SECRET", "FRONTEND_DIST", "COOKIE_SECURE", "SESSION_HOURS"}


def test_main_py_starts_the_server(tmp_path: Path, password_hash: str) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        "USERS": f"tester:{password_hash}",
        "JWT_SECRET": "j" * 48,
        "STREAM_SECRET": STREAM_SECRET,
    }
    process = run_main(tmp_path, env, "--port", str(port))
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                response = httpx2.get(f"http://127.0.0.1:{port}/api/me")
                break
            except httpx2.TransportError:
                assert process.poll() is None, process.stdout.read() if process.stdout else ""
                assert time.monotonic() < deadline, "the server did not start"
                time.sleep(0.05)
        assert response.status_code == 401
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_main_py_explains_a_bad_configuration(tmp_path: Path) -> None:
    process = run_main(tmp_path, {"USERS": "tester:plaintext"})
    output, _ = process.communicate(timeout=10)
    assert process.returncode == 1
    assert output.startswith("Configuration error: USERS holds something other than")
    assert "Traceback" not in output
