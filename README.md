# nocroft-backend

The backend for nocroft.se, in Python with FastAPI. One process does four
things:

- logs you in,
- relays cameras to the browser as plain HTTP streams (MJPEG),
- passes joystick commands and status between the browser and a robot,
- serves the built frontend from [nocroft-se](../nocroft-se).

Cameras connect with [tiny-http-streamer](../tiny-http-streamer). The robot
is Microcat, from [RobotPi](../RobotPi). There is no Docker, WebRTC, TURN,
MQTT or socket.io any more.

## Run it locally

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp example.env .env          # then fill it in, see below
.venv/bin/python nocroft_backend/main.py
```

It listens on http://127.0.0.1:8080. `--port` and `--host` change that.
Python 3.11 or newer. For local use over plain http, set `COOKIE_SECURE=false`.

The frontend is served from `../nocroft-se/dist` (override with
`FRONTEND_DIST`). Build it with `npm ci && npm run build` in nocroft-se, or
run its dev server, which proxies `/api` to port 8080.

Tests: `.venv/bin/pytest`

## Configuration

Set in the environment or in `.env`. The server refuses to start if any of
the three required values is missing or too short.

| Variable | Required | |
|---|---|---|
| `USERS` | yes | `name:hash;name2:hash2`. Create an entry with `.venv/bin/nocroft-hash-password <name>`. Plaintext passwords are rejected. |
| `JWT_SECRET` | yes | Signs the session cookie. At least 32 characters. Changing it logs everyone out. |
| `STREAM_SECRET` | yes | The secret cameras and robots present. At least 32 characters. |
| `FRONTEND_DIST` | no | Folder with the built frontend. Default `../nocroft-se/dist`, relative to the working directory. |
| `SESSION_HOURS` | no | How long a login lasts. Default 168 (7 days). |
| `COOKIE_SECURE` | no | Default `true`. Set to `false` only for local http. |

Create a secret with:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Deploying without Docker

Templates are in [deploy/](deploy/). Both repos go in `/opt/nocroft`. You
own the files, so you work there as in a home folder. The service runs as
a separate user, `nocroft`, which can only read them.

1. Install Python 3.11+, Node 22.13+ or 24+ and [Caddy](https://caddyserver.com/docs/install) on the server.
2. Create the folder as yours, and the user the service runs as:

   ```sh
   sudo mkdir -p /opt/nocroft
   sudo chown $USER: /opt/nocroft
   sudo useradd --system --home /opt/nocroft --shell /usr/sbin/nologin nocroft
   ```

3. Check out `nocroft-backend` and `nocroft-se` side by side in `/opt/nocroft`.
4. In `nocroft-se`: `npm ci && npm run build`.
5. In `nocroft-backend`: `python3 -m venv .venv && .venv/bin/pip install -e .` (the `-e` makes the checkout itself the code that runs, so a `git pull` is enough to update).
6. Create `.env` from `example.env` and fill it in. It holds the secrets, so let only you and the service read it:

   ```sh
   cp example.env .env
   sudo chown $USER:nocroft .env
   chmod 640 .env
   ```

   The service does not start if it cannot read this file.

7. Install `deploy/nocroft-backend.service` (steps are in the file).
8. Stop Traefik and the old containers, then install `deploy/Caddyfile` as `/etc/caddy/Caddyfile` and `sudo systemctl reload caddy`.
9. Put the new `STREAM_SECRET` on each camera and switch them to tiny-http-streamer.

Old cameras running tiny-webrtc-streamer cannot talk to this backend, so
steps 8 and 9 belong together. Afterwards the TURN server and the MQTT
broker are no longer used by anything here.

To update later: `git pull`, rebuild the frontend if it changed, then
`sudo systemctl restart nocroft-backend`.

## API

Everything is under `/api`. Browser routes need the session cookie.

| | |
|---|---|
| `POST /api/login` | JSON `{username, password}`. Sets the session cookie. |
| `POST /api/logout` | Clears it. |
| `GET /api/me` | The logged-in user and a greeting. 401 if not logged in. |
| `GET /api/cameras` | Connected cameras: `name`, `streaming`, `viewers`, `connected_at`, `error`. |
| `GET /api/cameras/{name}/stream` | The camera as `multipart/x-mixed-replace` JPEG frames. `?fps=1` limits the rate, for previews. `?plain=1` labels the same bytes `application/octet-stream`, which the web page needs because Safari cannot `fetch` the multipart type. |
| `WS /api/devices/camera?name=…` | For cameras. Needs `Authorization: Bearer <STREAM_SECRET>`. |
| `WS /api/robots/{name}/control` | For the page that drives a robot. Needs the session cookie. |
| `WS /api/devices/robot?name=…` | For robots. Needs `Authorization: Bearer <STREAM_SECRET>`. |

A camera is told to start when the first viewer opens its stream, gets a
heartbeat every 30 seconds while someone watches, and is told to stop 5
seconds after the last viewer leaves. A stream ends if the camera sends
nothing for 15 seconds.

### Robots

The browser and the robot each hold one WebSocket to the server, and the
server passes JSON messages between them. The browser may connect before the
robot does.

| Direction | Message | |
|---|---|---|
| browser to robot | `{"type": "drive", "x": 0.0, "y": 1.0}` | The joystick position, each axis from -1 to 1. Values outside are clamped. |
| browser to robot | `{"type": "honk"}` | |
| robot to browser | `{"type": "status", ...}` | Passed on as it is. The last one is kept for a browser that connects later. |
| server to browser | `{"type": "online", "value": true}` | Whether the robot is connected. Sent first, and on every change. |
| server to robot | `{"type": "driver", "connected": true}` | Whether a browser is connected. Sent first, and on every change. |

Anything else from a browser is dropped, so a robot only ever gets these
messages with sane values. When the browser leaves, the server sends the
robot a `drive` with both axes at zero.

One browser drives at a time. A second one takes over, and the first is
closed with code 4001. A browser without a valid session is closed with 4401.

## Security notes

- Passwords are stored as scrypt hashes. Five failed logins from one address block that address for 15 minutes.
- The session is a signed token in an `HttpOnly`, `Secure`, `SameSite=Strict` cookie, so page scripts cannot read it and other sites cannot use it.
- Logging out clears the cookie in that browser. A copied token stays valid until it expires; change `JWT_SECRET` to invalidate all sessions at once.
- Every camera and robot shares `STREAM_SECRET`. Anyone who has it can register a camera or a robot under any free name, but cannot view or drive anything. If a device is lost, change the secret on the server and on the remaining devices.
- Driving a robot needs a login. The control WebSocket is authorized by the session cookie, which is `SameSite=Strict`, so a page on another site cannot open it in your name.
- The login throttle trusts the client address from the proxy. Keep the backend on 127.0.0.1 (the default) behind Caddy, and do not start it with `--host 0.0.0.0` on the server.
