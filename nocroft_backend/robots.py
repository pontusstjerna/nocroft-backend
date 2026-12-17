"""Robots and the browser driving them.

A robot (microcat, from the RobotPi repo) opens one outbound WebSocket and
keeps it open. A logged-in browser opens another, and the server passes
messages between the two:

- browser to robot: ``drive`` (the joystick position) and ``honk``
- robot to browser: ``status`` (battery and so on)

The server also tells each side about the other: the browser gets ``online``
when the robot comes and goes, and the robot gets ``driver`` when a browser
does, so it can report often only while someone is looking.

One browser drives at a time. A newer one takes over from the older one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import AsyncGenerator

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from nocroft_backend.auth import SESSION_COOKIE, Sessions, bearer_matches
from nocroft_backend.cameras import NAME_PATTERN

log = logging.getLogger("nocroft.robots")

MAX_ROBOTS = 16
MAX_STATUS_BYTES = 4096
MAX_COMMAND_BYTES = 256

CLOSE_TAKEN_OVER = 4001
CLOSE_NOT_LOGGED_IN = 4401
CLOSE_NAME_TAKEN = 4409
CLOSE_TOO_MANY = 4429

STOP = {"type": "drive", "x": 0.0, "y": 0.0}


class Peer:
    """One WebSocket, safe to send to from several tasks."""

    socket: WebSocket
    _sending: asyncio.Lock

    def __init__(self, socket: WebSocket) -> None:
        self.socket = socket
        self._sending = asyncio.Lock()

    async def send(self, message: dict[str, object]) -> None:
        """Send a message. One that cannot be delivered is dropped."""
        try:
            async with self._sending:
                await self.socket.send_text(json.dumps(message))
        except (WebSocketDisconnect, RuntimeError):
            pass  # The peer is gone. Its own handler cleans up.

    async def close(self, code: int, reason: str) -> None:
        try:
            await self.socket.close(code=code, reason=reason)
        except (WebSocketDisconnect, RuntimeError):
            pass


class Robot:
    """One robot name: the device, its driver, and the last status it sent."""

    name: str
    device: Peer | None
    driver: Peer | None
    status: dict[str, object] | None

    def __init__(self, name: str) -> None:
        self.name = name
        self.device = None
        self.driver = None
        self.status = None

    async def to_device(self, message: dict[str, object]) -> None:
        if self.device is not None:
            await self.device.send(message)

    async def to_driver(self, message: dict[str, object]) -> None:
        if self.driver is not None:
            await self.driver.send(message)


class RobotHub:
    """Every robot that has a device or a driver connected, keyed by name."""

    secret: str
    robots: dict[str, Robot]

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.robots = {}

    def _robot(self, name: str) -> Robot | None:
        """The robot with this name, created if there is room for one more."""
        robot = self.robots.get(name)
        if robot is None and len(self.robots) < MAX_ROBOTS:
            robot = self.robots[name] = Robot(name)
        return robot

    def _forget_if_unused(self, robot: Robot) -> None:
        if robot.device is None and robot.driver is None:
            self.robots.pop(robot.name, None)

    async def serve_device(self, socket: WebSocket) -> None:
        """Run one robot's connection until it closes."""
        name = socket.query_params.get("name", "")
        if not bearer_matches(socket.headers.get("authorization"), self.secret):
            log.warning("Rejected a robot connection with a wrong or missing secret.")
            await socket.close(code=1008)
            return
        if not NAME_PATTERN.fullmatch(name):
            await socket.close(code=1008)
            return

        await socket.accept()
        robot = self._robot(name)
        if robot is None:
            await socket.close(code=CLOSE_TOO_MANY, reason="too many robots")
            return
        if robot.device is not None:
            await socket.close(code=CLOSE_NAME_TAKEN, reason="name already connected")
            return

        device = robot.device = Peer(socket)
        log.info("Robot '%s' connected.", name)
        try:
            await device.send({"type": "driver", "connected": robot.driver is not None})
            await robot.to_driver({"type": "online", "value": True})
            async for text in _texts(socket, MAX_STATUS_BYTES):
                message = _parse(text)
                if message is not None and message.get("type") == "status":
                    robot.status = message
                    await robot.to_driver(message)
        finally:
            robot.device = None
            robot.status = None
            self._forget_if_unused(robot)
            await robot.to_driver({"type": "online", "value": False})
            log.info("Robot '%s' disconnected.", name)

    async def serve_driver(self, socket: WebSocket, name: str, sessions: Sessions) -> None:
        """Run one browser's connection until it closes."""
        # Accepted first, so that the page can tell the reason from the close code.
        await socket.accept()
        if sessions.read(socket.cookies.get(SESSION_COOKIE)) is None:
            await socket.close(code=CLOSE_NOT_LOGGED_IN, reason="not logged in")
            return
        robot = self._robot(name) if NAME_PATTERN.fullmatch(name) else None
        if robot is None:
            await socket.close(code=1008, reason="no such robot")
            return

        driver = Peer(socket)
        previous, robot.driver = robot.driver, driver
        if previous is not None:
            # Whatever the old driver last asked for must not carry on.
            await robot.to_device(STOP)
            await previous.close(CLOSE_TAKEN_OVER, "someone else took over")
        else:
            await robot.to_device({"type": "driver", "connected": True})
        try:
            await driver.send({"type": "online", "value": robot.device is not None})
            if robot.status is not None:
                await driver.send(robot.status)
            async for text in _texts(socket, MAX_COMMAND_BYTES):
                command = _command(_parse(text))
                if command is not None:
                    await robot.to_device(command)
        finally:
            if robot.driver is driver:  # not when taken over
                robot.driver = None
                self._forget_if_unused(robot)
                await robot.to_device(STOP)
                await robot.to_device({"type": "driver", "connected": False})


async def _texts(socket: WebSocket, max_bytes: int) -> AsyncGenerator[str, None]:
    """Yield the text messages of a socket until it closes. Oversized ones are skipped."""
    while True:
        try:
            message = await socket.receive()
        except (WebSocketDisconnect, RuntimeError):
            return
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        if text and len(text) <= max_bytes:
            yield text


def _parse(text: str) -> dict[str, object] | None:
    try:
        message = json.loads(text)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _command(message: dict[str, object] | None) -> dict[str, object] | None:
    """The command a browser may send on to the robot, rebuilt from its message.

    Only known commands with sane values get through, so a robot never has to
    deal with whatever a browser sends.
    """
    if message is None:
        return None
    kind = message.get("type")
    if kind == "honk":
        return {"type": "honk"}
    if kind == "drive":
        x, y = _axis(message.get("x")), _axis(message.get("y"))
        if x is not None and y is not None:
            return {"type": "drive", "x": x, "y": y}
    return None


def _axis(value: object) -> float | None:
    """A joystick axis as a number from -1 to 1, or None if it is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return max(-1.0, min(1.0, float(value)))


router = APIRouter(prefix="/api")


@router.websocket("/devices/robot")
async def robot_device(socket: WebSocket) -> None:
    hub: RobotHub = socket.app.state.robots
    await hub.serve_device(socket)


@router.websocket("/robots/{name}/control")
async def robot_control(socket: WebSocket, name: str) -> None:
    hub: RobotHub = socket.app.state.robots
    await hub.serve_driver(socket, name, socket.app.state.sessions)
