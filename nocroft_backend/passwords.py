"""Password hashing with scrypt from the standard library.

Stored format: ``scrypt.<log2 n>.<r>.<p>.<salt>.<hash>`` with the salt and
hash in URL-safe base64. It contains no ``:`` or ``;`` so it fits in USERS,
and no ``$`` so env files do not try to expand it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

LOG2_N = 15
R = 8
P = 1
KEY_LENGTH = 32
MAX_MEMORY = 128 * 1024 * 1024



def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt, LOG2_N, R, P, KEY_LENGTH)
    return ".".join(
        ["scrypt", str(LOG2_N), str(R), str(P), _encode(salt), _encode(digest)]
    )


def verify_password(password: str, stored: str | None) -> bool:
    """Check a password. ``stored=None`` means the user does not exist."""
    known_user = stored is not None
    try:
        scheme, log2_n, r, p, salt, expected = (stored or _DUMMY_HASH).split(".")
        if scheme != "scrypt":
            return False
        expected_digest = _decode(expected)
        digest = _derive(
            password, _decode(salt), int(log2_n), int(r), int(p), len(expected_digest)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected_digest) and known_user


def _derive(
    password: str, salt: bytes, log2_n: int, r: int, p: int, length: int
) -> bytes:
    return hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=2**log2_n,
        r=r,
        p=p,
        dklen=length,
        maxmem=MAX_MEMORY,
    )


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode()


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode())


# Verified when the username is unknown, so that a wrong username takes as
# long to reject as a wrong password.
_DUMMY_HASH = ".".join(
    ["scrypt", str(LOG2_N), str(R), str(P), _encode(bytes(16)), _encode(bytes(KEY_LENGTH))]
)
