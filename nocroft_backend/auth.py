"""Login, the session cookie, and throttling of failed logins."""

from __future__ import annotations

import hmac
import random
import time
from collections import deque

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from nocroft_backend.config import Settings
from nocroft_backend.passwords import verify_password

SESSION_COOKIE = "session"
JWT_ALGORITHM = "HS256"

GREETINGS = [
    "Nämen vad trevligt, {user}! Vi ses igen!",
    "Välkommen som in i skogen {user}. Vad ska du hitta på idag?",
    "Det var en gång en kräfta som inte hette nåt...",
    "Är du en katt idag {user} eller är du något annat?",
    "Maybe a bit international?",
    "Hola, qué tal? Qué pasa paradoxx?",
]


class LoginThrottle:
    """Blocks an address after too many failed logins in a time window."""

    max_failures: int
    window: float
    max_tracked: int
    _failures: dict[str, deque[float]]

    def __init__(
        self, max_failures: int = 5, window: float = 15 * 60, max_tracked: int = 10_000
    ) -> None:
        self.max_failures = max_failures
        self.window = window
        self.max_tracked = max_tracked
        self._failures = {}

    def retry_after(self, address: str) -> float:
        """Seconds until this address may try again, or 0 if it may now."""
        failures = self._recent(address)
        if len(failures) < self.max_failures:
            return 0.0
        return max(0.0, failures[0] + self.window - time.monotonic())

    def record_failure(self, address: str) -> None:
        if address not in self._failures and len(self._failures) >= self.max_tracked:
            self._forget_expired()
        self._recent(address).append(time.monotonic())

    def reset(self, address: str) -> None:
        self._failures.pop(address, None)

    def _recent(self, address: str) -> deque[float]:
        failures = self._failures.setdefault(address, deque(maxlen=self.max_failures))
        cutoff = time.monotonic() - self.window
        while failures and failures[0] <= cutoff:
            failures.popleft()
        return failures

    def _forget_expired(self) -> None:
        cutoff = time.monotonic() - self.window
        self._failures = {
            address: failures
            for address, failures in self._failures.items()
            if failures and failures[-1] > cutoff
        }


class Sessions:
    """Signs and reads the session token kept in the cookie."""

    settings: Settings

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def create(self, username: str) -> str:
        now = int(time.time())
        return jwt.encode(
            {"sub": username, "iat": now, "exp": now + self.settings.session_max_age},
            self.settings.jwt_secret,
            algorithm=JWT_ALGORITHM,
        )

    def read(self, token: str | None) -> str | None:
        """Return the username for a valid token of a user that still exists."""
        if not token:
            return None
        try:
            claims = jwt.decode(
                token,
                self.settings.jwt_secret,
                algorithms=[JWT_ALGORITHM],
                options={"require": ["sub", "exp"]},
            )
        except jwt.InvalidTokenError:
            return None
        username = claims["sub"]
        return username if username in self.settings.users else None


class Credentials(BaseModel):
    username: str = Field(max_length=128)
    password: str = Field(max_length=1024)


def bearer_matches(authorization: str | None, secret: str) -> bool:
    """True if an ``Authorization`` header carries this secret as a bearer token."""
    scheme, _, token = (authorization or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        token.strip().encode(), secret.encode()
    )


def require_user(request: Request) -> str:
    """Dependency for every route that needs a logged-in user."""
    sessions: Sessions = request.app.state.sessions
    username = sessions.read(request.cookies.get(SESSION_COOKIE))
    if username is None:
        raise HTTPException(status_code=401, detail="Not logged in.")
    return username


router = APIRouter(prefix="/api")


@router.post("/login")
async def login(
    credentials: Credentials, request: Request, response: Response
) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    throttle: LoginThrottle = request.app.state.login_throttle
    sessions: Sessions = request.app.state.sessions
    address = request.client.host if request.client else "unknown"

    wait = throttle.retry_after(address)
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many failed logins. Try again later.",
            headers={"Retry-After": str(int(wait) + 1)},
        )

    stored = settings.users.get(credentials.username)
    if not await run_in_threadpool(verify_password, credentials.password, stored):
        throttle.record_failure(address)
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    throttle.reset(address)
    response.set_cookie(
        SESSION_COOKIE,
        sessions.create(credentials.username),
        max_age=settings.session_max_age,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return {"username": credentials.username}


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response) -> None:
    settings: Settings = request.app.state.settings
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )


@router.get("/me")
async def me(username: str = Depends(require_user)) -> dict[str, str]:
    return {
        "username": username,
        "greeting": random.choice(GREETINGS).format(user=username),
    }
