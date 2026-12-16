"""End-to-end: a fake camera device and a viewer against a live server."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx2
import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from .conftest import STREAM_SECRET, LiveServer

JPEG = b"\xff\xd8" + b"frame" * 50 + b"\xff\xd9"


def device(live: LiveServer, name: str = "cam1", secret: str = STREAM_SECRET) -> ClientConnection:
    return connect(
        f"{live.ws}/api/devices/camera?name={name}",
        additional_headers={"Authorization": f"Bearer {secret}"},
    )


def command(socket: ClientConnection, timeout: float = 2.0) -> str:
    return json.loads(socket.recv(timeout=timeout))["type"]


def parts(response: httpx2.Response) -> Iterator[bytes]:
    """Split a multipart/x-mixed-replace body into its JPEG payloads."""
    buffer = b""
    for chunk in response.iter_raw():
        buffer += chunk
        while True:
            header_end = buffer.find(b"\r\n\r\n")
            if header_end < 0:
                break
            header = buffer[:header_end].decode()
            assert header.startswith("--frame\r\nContent-Type: image/jpeg")
            length = int(header.rsplit("Content-Length: ", 1)[1])
            start = header_end + 4
            if len(buffer) < start + length + 2:
                break
            yield buffer[start : start + length]
            buffer = buffer[start + length + 2 :]


@contextmanager
def watching(live: LiveServer, name: str = "cam1", query: str = "") -> Iterator[httpx2.Response]:
    with httpx2.stream(
        "GET", f"{live.http}/api/cameras/{name}/stream{query}", headers=live.cookie, timeout=5
    ) as response:
        yield response


def test_devices_need_the_secret_and_a_valid_name(live: LiveServer) -> None:
    for name, secret in [("cam1", "wrong" * 10), ("cam1", ""), ("bad name!", STREAM_SECRET), ("", STREAM_SECRET)]:
        with pytest.raises(InvalidStatus) as rejected:
            device(live, name.replace(" ", "%20"), secret)
        assert rejected.value.response.status_code == 403
    assert live.app.state.cameras.describe() == []


def test_a_second_device_with_the_same_name_is_turned_away(live: LiveServer) -> None:
    with device(live), device(live) as second:
        with pytest.raises(ConnectionClosed) as closed:
            second.recv(timeout=2)
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 4409
        assert [camera["name"] for camera in live.app.state.cameras.describe()] == ["cam1"]


def test_viewers_need_a_session_and_an_existing_camera(live: LiveServer) -> None:
    with device(live):
        assert httpx2.get(f"{live.http}/api/cameras/cam1/stream").status_code == 401
        assert httpx2.get(f"{live.http}/api/cameras").status_code == 401
        assert httpx2.get(f"{live.http}/api/cameras/nope/stream", headers=live.cookie).status_code == 404
        listed = httpx2.get(f"{live.http}/api/cameras", headers=live.cookie).json()
        assert [(camera["name"], camera["streaming"]) for camera in listed] == [("cam1", False)]


def test_camera_runs_only_while_someone_watches(live: LiveServer) -> None:
    with device(live) as cam:
        with pytest.raises(TimeoutError):
            cam.recv(timeout=0.3)  # idle until a viewer shows up

        with watching(live) as response:
            assert response.headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
            assert command(cam) == "start"
            frames = parts(response)
            for number in range(3):
                cam.send(JPEG + bytes([number]))
                assert next(frames) == JPEG + bytes([number])
            assert command(cam) == "heartbeat"  # still watching after 0.3 s

        seen = [command(cam)]
        while seen[-1] == "heartbeat":
            seen.append(command(cam))
        assert seen[-1] == "stop"
        with pytest.raises(TimeoutError):
            cam.recv(timeout=0.5)  # and nothing more once stopped


def test_a_browser_can_ask_for_the_same_stream_under_a_plain_label(live: LiveServer) -> None:
    # Safari fails a fetch of multipart/x-mixed-replace, so the site asks for this.
    with device(live) as cam:
        with watching(live, query="?plain=1&fps=30") as response:
            assert response.headers["content-type"] == "application/octet-stream"
            assert command(cam) == "start"
            frames = parts(response)
            for number in range(2):
                cam.send(JPEG + bytes([number]))
                assert next(frames) == JPEG + bytes([number])


def test_switching_viewers_quickly_does_not_restart_the_camera(live: LiveServer) -> None:
    with device(live) as cam:
        with watching(live, query="?fps=1"):
            assert command(cam) == "start"
        with watching(live) as response:  # reopened inside the grace period
            frames = parts(response)  # kept: closing it would close the connection
            cam.send(JPEG)
            assert next(frames) == JPEG
            time.sleep(0.25)
            assert command(cam) == "heartbeat"


def test_preview_rate_skips_frames(live: LiveServer) -> None:
    with device(live) as cam, watching(live, query="?fps=5") as response:
        assert command(cam) == "start"
        frames = parts(response)
        received = []
        deadline = time.monotonic() + 0.9
        number = 0
        cam.send(JPEG + bytes([number]))
        received.append(next(frames))
        while time.monotonic() < deadline:
            number += 1
            cam.send(JPEG + bytes([number]))
            time.sleep(0.01)
        received.append(next(frames))
        assert received[-1] != JPEG + bytes([1])  # jumped ahead to a recent frame
        assert number > 20


def test_junk_from_a_device_is_not_forwarded(live: LiveServer) -> None:
    with device(live) as cam, watching(live) as response:
        assert command(cam) == "start"
        cam.send(b"<html>not a jpeg</html>")
        cam.send("not json")
        cam.send(JPEG)
        assert next(parts(response)) == JPEG


def test_device_errors_show_up_in_the_camera_list(live: LiveServer) -> None:
    with device(live) as cam:
        cam.send(json.dumps({"type": "error", "message": "camera is busy"}))
        time.sleep(0.1)
        listed = httpx2.get(f"{live.http}/api/cameras", headers=live.cookie).json()
        assert listed[0]["error"] == "camera is busy"


def test_stream_ends_when_the_camera_goes_quiet_or_away(live: LiveServer) -> None:
    with device(live) as cam:
        started = time.monotonic()
        with watching(live) as response:
            assert command(cam) == "start"
            assert list(parts(response)) == []  # no frames: ends after the stall timeout
        assert 0.8 < time.monotonic() - started < 3

    with device(live, "cam2") as cam:
        with watching(live, "cam2") as response:
            assert command(cam) == "start"
            cam.send(JPEG)
            frames = parts(response)
            assert next(frames) == JPEG
            cam.close()
            assert list(frames) == []
    time.sleep(0.1)
    assert live.app.state.cameras.describe() == []
