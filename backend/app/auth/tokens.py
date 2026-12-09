"""Access JWTs (HS256) and opaque refresh tokens."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from app.config import Settings

ISSUER = "teamhub"
ACCESS_TTL = timedelta(minutes=15)
REFRESH_TTL = timedelta(days=30)
_ALG = "HS256"


class TokenError(Exception):
    """Invalid, expired or malformed access token (no token content in the message)."""


@dataclass(frozen=True)
class AccessClaims:
    user_id: uuid.UUID
    session_id: uuid.UUID
    expires_at: datetime


def _key(settings: Settings) -> str:
    if settings.jwt_signing_key is None:
        raise RuntimeError("jwt_signing_key is not configured")
    return settings.jwt_signing_key.get_secret_value()


def create_access_token(
    settings: Settings, user_id: uuid.UUID, session_id: uuid.UUID, now: datetime | None = None
) -> str:
    issued = now or datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "sid": str(session_id),
        "iat": issued,
        "exp": issued + ACCESS_TTL,
        "iss": ISSUER,
        "typ": "access",
    }
    return jwt.encode(payload, _key(settings), algorithm=_ALG)


def decode_access_token(settings: Settings, token: str) -> AccessClaims:
    try:
        claims = jwt.decode(
            token,
            _key(settings),
            algorithms=[_ALG],
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "sid", "iss"]},
        )
        if claims.get("typ") != "access":
            raise TokenError("wrong token type")
        return AccessClaims(
            uuid.UUID(claims["sub"]),
            uuid.UUID(claims["sid"]),
            datetime.fromtimestamp(int(claims["exp"]), UTC),
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise TokenError("invalid access token") from None


def new_refresh_token() -> str:
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
