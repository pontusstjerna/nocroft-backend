"""Camera devices and the viewers watching them.

A device (tiny-http-streamer) opens one outbound WebSocket and then idles
with its camera closed. The server tells it when to work:

- ``start``     when the first viewer opens a stream
- ``heartbeat`` every 30 seconds for as long as someone is watching
- ``stop``      shortly after the last viewer leaves

The device answers ``start`` by sending one JPEG per binary message. Each
viewer gets those frames as a ``multipart/x-mixed-replace`` HTTP response. A
slow viewer skips frames instead of falling behind.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from nocroft_backend.auth import require_user

log = logging.getLogger("nocroft.cameras")

NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
BOUNDARY = "frame"
MJPEG_TYPE = f"multipart/x-mixed-replace; boundary={BOUNDARY}"
PLAIN_TYPE = "application/octet-stream"
JPEG_MAGIC = b"\xff\xd8"
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_CAMERAS = 64
MAX_ERROR_LENGTH = 300

CLOSE_NAME_TAKEN = 4409
CLOSE_TOO_MANY = 4429


@dataclass(frozen=True)
class Timing:
    """Intervals in seconds. Tests shorten them."""

    heartbeat: float = 30.0
    stop_grace: float = 5.0
    tick: float = 1.0
    stall: float = 15.0
    fresh: float = 2.0


class Camera:
    """One connected device and the latest frame it sent."""

    name: str
    socket: WebSocket
    timing: Timing
    connected_at: float
    viewers: int
    streaming: bool
    error: str | None
    closed: bool
    frame: bytes | None
    frame_seq: int
    frame_at: float
    _frame_ready: asyncio.Condition
    _has_viewers: asyncio.Event

    def __init__(self, name: str, socket: WebSocket, timing: Timing) -> None:
        self.name = name
        self.socket = socket
        self.timing = timing
        self.connected_at = time.time()
        self.viewers = 0
        self.streaming = False
        self.error = None
        self.closed = False
        self.frame = None
        self.frame_seq = 0
        self.frame_at = 0.0
        self._frame_ready = asyncio.Condition()
        self._has_viewers = asyncio.Event()

    def describe(self) -> dict[str, object]:
        return {
            "name": self.name,
            "connected_at": self.connected_at,
            "streaming": self.streaming,
            "viewers": self.viewers,
            "error": self.error,
        }

    async def publish(self, frame: bytes) -> None:
        """Store a frame from the device and wake the viewers."""
        if len(frame) > MAX_FRAME_BYTES or not frame.startswith(JPEG_MAGIC):
            return
        async with self._frame_ready:
            self.frame = frame
            self.frame_seq += 1
            self.frame_at = time.monotonic()
            self.error = None
            self._frame_ready.notify_all()

    def report_error(self, message: str) -> None:
        self.error = message[:MAX_ERROR_LENGTH]
        log.warning("Camera '%s' reported: %s", self.name, self.error)

    async def close(self) -> None:
        """Mark the device as gone and end every viewer's stream."""
        self.closed = True
        self.streaming = False
        async with self._frame_ready:
            self._frame_ready.notify_all()

    async def frames(self, fps: float | None = None) -> AsyncGenerator[bytes, None]:
        """Yield frames for one viewer, at most ``fps`` per second.

        Ends when the device disconnects or sends nothing for a while. The
        viewer counts as watching for as long as this generator is open.
        """
        interval = 1.0 / fps if fps else 0.0
        self.viewers += 1
        self._has_viewers.set()
        try:
            # A camera that is already streaming has a frame to show at once.
            is_fresh = time.monotonic() - self.frame_at < self.timing.fresh
            seen = self.frame_seq - 1 if self.frame and is_fresh else self.frame_seq
            while True:
                frame = await self._wait_for_frame(seen)
                if frame is None:
                    return
                seen = self.frame_seq
                sent_at = time.monotonic()
                yield frame
                pause = interval - (time.monotonic() - sent_at)
                if pause > 0:
                    await asyncio.sleep(pause)
        finally:
            self.viewers -= 1
            if self.viewers == 0:
                self._has_viewers.clear()

    async def _wait_for_frame(self, seen: int) -> bytes | None:
        def changed() -> bool:
            return self.closed or self.frame_seq != seen

        try:
            async with asyncio.timeout(self.timing.stall):
                async with self._frame_ready:
                    await self._frame_ready.wait_for(changed)
        except TimeoutError:
            return None
        return None if self.closed else self.frame

    async def run_control(self) -> None:
        """Send start, heartbeat and stop to the device as viewers come and go."""
        timing = self.timing
        while True:
            await self._has_viewers.wait()
            await self._command("start")
            self.streaming = True
            last_beat = time.monotonic()
            idle_since: float | None = None
            while True:
                await asyncio.sleep(timing.tick)
                now = time.monotonic()
                if self.viewers > 0:
                    idle_since = None
                    if now - last_beat >= timing.heartbeat:
                        await self._command("heartbeat")
                        last_beat = now
                    continue
                if idle_since is None:
                    idle_since = now
                if now - idle_since >= timing.stop_grace:
                    break
            await self._command("stop")
            self.streaming = False

    async def _command(self, kind: str) -> None:
        await self.socket.send_text(json.dumps({"type": kind}))


class CameraHub:
    """Every connected camera, keyed by name."""

    secret: str
    timing: Timing
    cameras: dict[str, Camera]

    def __init__(self, secret: str, timing: Timing | None = None) -> None:
        self.secret = secret
        self.timing = timing or Timing()
        self.cameras = {}

    def authorized(self, authorization: str | None) -> bool:
        scheme, _, token = (authorization or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            token.strip().encode(), self.secret.encode()
        )

    def get(self, name: str) -> Camera | None:
        return self.cameras.get(name)

    def describe(self) -> list[dict[str, object]]:
        return [self.cameras[name].describe() for name in sorted(self.cameras)]

    async def serve_device(self, socket: WebSocket) -> None:
        """Run one device connection until it closes."""
        name = socket.query_params.get("name", "")
        if not self.authorized(socket.headers.get("authorization")):
            log.warning("Rejected a camera connection with a wrong or missing secret.")
            await socket.close(code=1008)
            return
        if not NAME_PATTERN.fullmatch(name):
            await socket.close(code=1008)
            return

        await socket.accept()
        if name in self.cameras:
            await socket.close(code=CLOSE_NAME_TAKEN, reason="name already connected")
            return
        if len(self.cameras) >= MAX_CAMERAS:
            await socket.close(code=CLOSE_TOO_MANY, reason="too many cameras")
            return

        camera = Camera(name, socket, self.timing)
        self.cameras[name] = camera
        log.info("Camera '%s' connected.", name)
        control = asyncio.create_task(camera.run_control())
        try:
            await self._receive(camera, control)
        finally:
            control.cancel()
            await asyncio.gather(control, return_exceptions=True)
            del self.cameras[name]
            await camera.close()
            log.info("Camera '%s' disconnected.", name)

    async def _receive(self, camera: Camera, control: asyncio.Task[None]) -> None:
        while not control.done():
            try:
                message = await camera.socket.receive()
            except (WebSocketDisconnect, RuntimeError):
                return
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("bytes")
            if data is not None:
                await camera.publish(data)
                continue
            text = message.get("text")
            if text:
                _handle_device_text(camera, text)

    async def close(self) -> None:
        for camera in list(self.cameras.values()):
            await camera.close()


def _handle_device_text(camera: Camera, text: str) -> None:
    try:
        message = json.loads(text)
    except ValueError:
        return
    if isinstance(message, dict) and message.get("type") == "error":
        camera.report_error(str(message.get("message", "unknown error")))


async def multipart(frames: AsyncGenerator[bytes, None]) -> AsyncGenerator[bytes, None]:
    """Wrap JPEG frames as parts of a multipart/x-mixed-replace body."""
    try:
        async for frame in frames:
            yield (
                b"--" + BOUNDARY.encode() + b"\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                + frame
                + b"\r\n"
            )
    finally:
        await frames.aclose()


class MjpegResponse(StreamingResponse):
    """A streaming response that closes its frame source the moment it ends.

    Without this, a viewer who disconnects is only counted as gone when the
    garbage collector finalizes the generator, and the camera keeps
    streaming to nobody until then.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                await close()


router = APIRouter(prefix="/api")


@router.get("/cameras")
async def list_cameras(
    request: Request, _user: str = Depends(require_user)
) -> list[dict[str, object]]:
    hub: CameraHub = request.app.state.cameras
    return hub.describe()


@router.get("/cameras/{name}/stream")
async def stream_camera(
    name: str,
    request: Request,
    fps: float | None = Query(default=None, gt=0, le=60),
    plain: bool = False,
    _user: str = Depends(require_user),
) -> MjpegResponse:
    """Stream a camera as MJPEG.

    ``plain`` sends the same bytes labelled as ``application/octet-stream``.
    Safari, and so every browser on an iPhone, fails a ``fetch`` of a
    multipart/x-mixed-replace response before any of it can be read. The web
    page reads the stream with ``fetch``, so it asks for the plain label.
    """
    hub: CameraHub = request.app.state.cameras
    camera = hub.get(name)
    if camera is None:
        raise HTTPException(status_code=404, detail="No such camera is connected.")
    return MjpegResponse(
        multipart(camera.frames(fps)),
        media_type=PLAIN_TYPE if plain else MJPEG_TYPE,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.websocket("/devices/camera")
async def camera_device(socket: WebSocket) -> None:
    hub: CameraHub = socket.app.state.cameras
    await hub.serve_device(socket)
