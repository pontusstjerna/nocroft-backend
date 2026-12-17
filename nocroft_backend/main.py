"""The application: API routes plus the built frontend, in one process.

Start it with ``python nocroft_backend/main.py``. It runs as a single
process: the connected cameras live in its memory, so a second worker would
not see them.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import find_dotenv, load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

if __name__ == "__main__":
    # Run as a file, Python looks for imports next to this file. Point it at
    # this checkout instead, so the code here runs and not an installed copy.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nocroft_backend import auth, cameras, robots  # noqa: E402
from nocroft_backend.cameras import CameraHub, Timing  # noqa: E402
from nocroft_backend.config import ConfigError, Settings  # noqa: E402
from nocroft_backend.robots import RobotHub  # noqa: E402

log = logging.getLogger("nocroft")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
# The only proxy whose X-Forwarded-For is believed: Caddy on this machine.
TRUSTED_PROXY = "127.0.0.1"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "; ".join(
        [
            "default-src 'self'",
            "img-src 'self' blob: data: https:",
            "style-src 'self' 'unsafe-inline'",
            "connect-src 'self'",
            "frame-ancestors 'none'",
            "base-uri 'self'",
            "form-action 'self'",
        ]
    ),
}
HASHED_ASSETS = {"Cache-Control": "public, max-age=31536000, immutable"}
ALWAYS_REVALIDATE = {"Cache-Control": "no-cache"}


class SecurityHeaders:
    """Adds the security headers to every HTTP response.

    Written as plain ASGI middleware because Starlette's BaseHTTPMiddleware
    buffers between the app and the client, which hides a viewer's
    disconnect from a long-running camera stream.
    """

    app: ASGIApp

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for header, value in SECURITY_HEADERS.items():
                    headers.setdefault(header, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings, timing: Timing | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await app.state.cameras.close()

    # The API docs would describe a private site to anyone who asks.
    app = FastAPI(
        title="nocroft-backend",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.sessions = auth.Sessions(settings)
    app.state.login_throttle = auth.LoginThrottle()
    app.state.cameras = CameraHub(settings.stream_secret, timing)
    app.state.robots = RobotHub(settings.stream_secret)

    app.add_middleware(SecurityHeaders)
    app.include_router(auth.router)
    app.include_router(cameras.router)
    app.include_router(robots.router)
    _serve_frontend(app, settings.frontend_dist)
    return app


def _serve_frontend(app: FastAPI, dist: Path) -> None:
    """Serve the built single-page app, with index.html for client routes."""
    index = dist / "index.html"
    if not index.is_file():
        log.warning("No built frontend at %s. Serving the API only.", dist)

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found.")
        if path:
            candidate = (dist / path).resolve()
            if candidate.is_relative_to(dist) and candidate.is_file():
                hashed = path.startswith("assets/")
                return FileResponse(
                    candidate, headers=HASHED_ASSETS if hashed else ALWAYS_REVALIDATE
                )
            # A missing asset must not come back as HTML with a 200.
            if path.startswith("assets/"):
                raise HTTPException(status_code=404, detail="Not found.")
        if not index.is_file():
            raise HTTPException(status_code=404, detail="The frontend is not built.")
        return FileResponse(index, headers=ALWAYS_REVALIDATE)


def app_from_env() -> FastAPI:
    """The app configured from the environment and ``.env`` in the working directory."""
    load_dotenv(find_dotenv(usecwd=True))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return create_app(Settings.from_env())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the nocroft.se backend.")
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="address to listen on (default: %(default)s, reachable only from this machine)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="port to listen on (default: %(default)s)"
    )
    args = parser.parse_args(argv)

    try:
        app = app_from_env()
    except ConfigError as error:
        sys.exit(f"Configuration error: {error}")

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips=TRUSTED_PROXY,
        access_log=False,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
