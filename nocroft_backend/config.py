"""Settings read from the environment.

Everything that guards access is required, and startup fails if it is
missing or weak. There is no insecure default to fall back to.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MIN_SECRET_LENGTH = 32
DEFAULT_SESSION_HOURS = 24 * 7
# Relative to the working directory: the two repos checked out side by side.
DEFAULT_FRONTEND_DIST = Path("..") / "nocroft-se" / "dist"


class ConfigError(RuntimeError):
    """The environment does not describe a safe configuration."""


@dataclass(frozen=True)
class Settings:
    users: dict[str, str]
    jwt_secret: str
    stream_secret: str
    frontend_dist: Path
    cookie_secure: bool = True
    session_max_age: int = DEFAULT_SESSION_HOURS * 3600

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            users=parse_users(os.environ.get("USERS", "")),
            jwt_secret=_long_secret("JWT_SECRET"),
            stream_secret=_long_secret("STREAM_SECRET"),
            frontend_dist=Path(
                os.environ.get("FRONTEND_DIST") or DEFAULT_FRONTEND_DIST
            ).resolve(),
            cookie_secure=_flag("COOKIE_SECURE", default=True),
            session_max_age=_positive_int("SESSION_HOURS", DEFAULT_SESSION_HOURS)
            * 3600,
        )


def parse_users(raw: str) -> dict[str, str]:
    """Parse ``name:hash;name2:hash2`` into a mapping.

    The hash comes from ``nocroft-hash-password``. A plaintext password, as
    the old Node backend used, is rejected here.
    """
    users: dict[str, str] = {}
    for entry in filter(None, (part.strip() for part in raw.split(";"))):
        name, separator, password_hash = entry.partition(":")
        if not separator or not name or not password_hash:
            raise ConfigError("USERS must look like 'name:hash;name2:hash2'.")
        if not password_hash.startswith("scrypt."):
            raise ConfigError(
                f"USERS holds something other than a password hash for '{name}'. "
                "Generate one with: nocroft-hash-password " + name
            )
        users[name] = password_hash
    if not users:
        raise ConfigError(
            "USERS is empty. Generate an entry with: nocroft-hash-password <name>"
        )
    return users


def _long_secret(name: str) -> str:
    value = os.environ.get(name, "")
    if len(value) < MIN_SECRET_LENGTH:
        raise ConfigError(
            f"{name} must be at least {MIN_SECRET_LENGTH} characters. Generate one "
            'with: python3 -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return value


def _flag(name: str, *, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _positive_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number.") from None
    if number <= 0:
        raise ConfigError(f"{name} must be greater than zero.")
    return number
