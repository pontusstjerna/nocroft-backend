# nocroft-backend

The backend for nocroft.se, in Python with FastAPI. One process does three
things:

- logs you in,
- relays cameras to the browser as plain HTTP streams (MJPEG),
- serves the built frontend from [nocroft-se](../nocroft-se).

Cameras connect with [tiny-http-streamer](../tiny-http-streamer). There is no
Docker, WebRTC, TURN, MQTT or socket.io any more.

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
| `STREAM_SECRET` | yes | The secret cameras present. At least 32 characters. |
| `FRONTEND_DIST` | no | Folder with the built frontend. Default `../nocroft-se/dist`, relative to the working directory. |
| `SESSION_HOURS` | no | How long a login lasts. Default 168 (7 days). |
| `COOKIE_SECURE` | no | Default `true`. Set to `false` only for local http. |

Create a secret with:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Deploying without Docker

Templates are in [deploy/](deploy/). The service file assumes both repos are
checked out under `/opt/nocroft`.

1. Install Python 3.11+, Node 20+ and [Caddy](https://caddyserver.com/docs/install) on the server.
2. Check out `nocroft-backend` and `nocroft-se` side by side.
3. In `nocroft-se`: `npm ci && npm run build`.
4. In `nocroft-backend`: `python3 -m venv .venv && .venv/bin/pip install -e .` (the `-e` makes the checkout itself the code that runs, so a `git pull` is enough to update).
5. Create `.env` from `example.env` and `chmod 600 .env`.
6. Install `deploy/nocroft-backend.service` (steps are in the file).
7. Stop Traefik and the old containers, then install `deploy/Caddyfile` as `/etc/caddy/Caddyfile` and `sudo systemctl reload caddy`.
8. Put the new `STREAM_SECRET` on each camera and switch them to tiny-http-streamer.

Old cameras running tiny-webrtc-streamer cannot talk to this backend, so
steps 7 and 8 belong together. Afterwards the TURN server and the MQTT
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
| `GET /api/cameras/{name}/stream` | The camera as `multipart/x-mixed-replace` JPEG frames. `?fps=1` limits the rate, for previews. |
| `WS /api/devices/camera?name=…` | For cameras. Needs `Authorization: Bearer <STREAM_SECRET>`. |

A camera is told to start when the first viewer opens its stream, gets a
heartbeat every 30 seconds while someone watches, and is told to stop 5
seconds after the last viewer leaves. A stream ends if the camera sends
nothing for 15 seconds.

## Security notes

- Passwords are stored as scrypt hashes. Five failed logins from one address block that address for 15 minutes.
- The session is a signed token in an `HttpOnly`, `Secure`, `SameSite=Strict` cookie, so page scripts cannot read it and other sites cannot use it.
- Logging out clears the cookie in that browser. A copied token stays valid until it expires; change `JWT_SECRET` to invalidate all sessions at once.
- Every camera shares `STREAM_SECRET`. Anyone who has it can register a camera under any free name, but cannot view anything. If a device is lost, change the secret on the server and on the remaining cameras.
- The login throttle trusts the client address from the proxy. Keep the backend on 127.0.0.1 (the default) behind Caddy, and do not start it with `--host 0.0.0.0` on the server.
