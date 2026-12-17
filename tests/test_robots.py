"""End-to-end: a fake robot and a browser against a live server."""

from __future__ import annotations

import json

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from .conftest import STREAM_SECRET, LiveServer

STATUS = {"type": "status", "battery": {"voltage": 3.9, "percent": 60, "charging": False}}
STOP = {"type": "drive", "x": 0.0, "y": 0.0}


def robot(live: LiveServer, name: str = "microcat", secret: str = STREAM_SECRET) -> ClientConnection:
    return connect(
        f"{live.ws}/api/devices/robot?name={name}",
        additional_headers={"Authorization": f"Bearer {secret}"},
    )


def driver(live: LiveServer, name: str = "microcat", logged_in: bool = True) -> ClientConnection:
    return connect(
        f"{live.ws}/api/robots/{name}/control",
        additional_headers=live.cookie if logged_in else {},
    )


def receive(socket: ClientConnection, timeout: float = 2.0) -> dict[str, object]:
    return json.loads(socket.recv(timeout=timeout))


def send(socket: ClientConnection, message: object) -> None:
    socket.send(message if isinstance(message, str) else json.dumps(message))


def close_code(socket: ClientConnection) -> int:
    with pytest.raises(ConnectionClosed) as closed:
        socket.recv(timeout=2)
    assert closed.value.rcvd is not None
    return closed.value.rcvd.code


def test_robots_need_the_secret_and_a_valid_name(live: LiveServer) -> None:
    for name, secret in [("microcat", "wrong" * 10), ("microcat", ""), ("bad%20name!", STREAM_SECRET)]:
        with pytest.raises(InvalidStatus) as rejected:
            robot(live, name, secret)
        assert rejected.value.response.status_code == 403
    assert live.app.state.robots.robots == {}


def test_a_second_robot_with_the_same_name_is_turned_away(live: LiveServer) -> None:
    with robot(live) as first, robot(live) as second:
        assert receive(first) == {"type": "driver", "connected": False}
        assert close_code(second) == 4409


def test_drivers_need_a_session(live: LiveServer) -> None:
    with robot(live) as device, driver(live, logged_in=False) as stranger:
        assert receive(device) == {"type": "driver", "connected": False}
        assert close_code(stranger) == 4401
        with pytest.raises(TimeoutError):
            device.recv(timeout=0.3)  # the robot never hears of the attempt


def test_the_driver_is_told_when_the_robot_comes_and_goes(live: LiveServer) -> None:
    with driver(live) as browser:
        assert receive(browser) == {"type": "online", "value": False}
        with robot(live) as device:
            assert receive(device) == {"type": "driver", "connected": True}
            assert receive(browser) == {"type": "online", "value": True}
            send(device, STATUS)
            assert receive(browser) == STATUS
        assert receive(browser) == {"type": "online", "value": False}
    assert live.app.state.robots.robots == {}


def test_a_driver_who_arrives_later_gets_the_last_status_at_once(live: LiveServer) -> None:
    with robot(live) as device:
        assert receive(device) == {"type": "driver", "connected": False}
        send(device, STATUS)
        send(device, {**STATUS, "uptime_s": 7})
        send(device, {"type": "something else"})
        with driver(live) as browser:
            assert receive(device) == {"type": "driver", "connected": True}
            assert receive(browser) == {"type": "online", "value": True}
            assert receive(browser) == {**STATUS, "uptime_s": 7}


def test_commands_reach_the_robot_cleaned_up(live: LiveServer) -> None:
    with robot(live) as device, driver(live) as browser:
        assert receive(device) == {"type": "driver", "connected": False}
        assert receive(device) == {"type": "driver", "connected": True}

        send(browser, {"type": "drive", "x": -0.5, "y": 1, "extra": "dropped"})
        assert receive(device) == {"type": "drive", "x": -0.5, "y": 1.0}
        send(browser, {"type": "drive", "x": 7, "y": -7})
        assert receive(device) == {"type": "drive", "x": 1.0, "y": -1.0}
        send(browser, {"type": "honk", "loud": True})
        assert receive(device) == {"type": "honk"}

        for junk in [
            "not json",
            "[1, 2]",
            {"type": "shutdown"},
            {"type": "drive", "x": "1", "y": 0},
            {"type": "drive", "x": True, "y": 0},
            {"type": "drive", "x": 1},
            '{"type": "drive", "x": NaN, "y": 0}',
            {"type": "honk", "padding": "x" * 300},
        ]:
            send(browser, junk)
        send(browser, {"type": "honk"})
        assert receive(device) == {"type": "honk"}  # and none of the junk before it


def test_the_robot_is_stopped_when_its_driver_leaves(live: LiveServer) -> None:
    with robot(live) as device:
        assert receive(device) == {"type": "driver", "connected": False}
        with driver(live) as browser:
            assert receive(device) == {"type": "driver", "connected": True}
            send(browser, {"type": "drive", "x": 0, "y": 1})
            assert receive(device) == {"type": "drive", "x": 0.0, "y": 1.0}
        assert receive(device) == STOP
        assert receive(device) == {"type": "driver", "connected": False}


def test_a_newer_driver_takes_over(live: LiveServer) -> None:
    with robot(live) as device, driver(live) as first:
        assert receive(device) == {"type": "driver", "connected": False}
        assert receive(device) == {"type": "driver", "connected": True}
        assert receive(first) == {"type": "online", "value": True}
        send(first, {"type": "drive", "x": 0, "y": 1})
        assert receive(device) == {"type": "drive", "x": 0.0, "y": 1.0}

        with driver(live) as second:
            assert receive(device) == STOP
            assert close_code(first) == 4001
            assert receive(second) == {"type": "online", "value": True}
            send(second, {"type": "honk"})
            # Still driven: the first driver leaving did not count as nobody driving.
            assert receive(device) == {"type": "honk"}
        assert receive(device) == STOP
        assert receive(device) == {"type": "driver", "connected": False}
