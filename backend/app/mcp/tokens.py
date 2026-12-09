"""MCP access tokens: generation, hashing, lookup. The plaintext is never stored or logged."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import McpToken, User

TOKEN_PREFIX = "thub_mcp_"  # noqa: S105 - public format marker, not a secret
MAX_ACTIVE_TOKENS = 10
# Shown to the user for recognition: the marker plus 8 random characters.
DISPLAY_PREFIX_LEN = len(TOKEN_PREFIX) + 8
# last_used_at is written at most this often per token.
TOUCH_INTERVAL_SECONDS = 60


def generate_token() -> tuple[str, str, bytes]:
    """``(plaintext, display_prefix, sha256_hash)``; prefix = marker + 8 chars."""
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return plaintext, plaintext[:DISPLAY_PREFIX_LEN], hash_token(plaintext)


def hash_token(plaintext: str) -> bytes:
    return hashlib.sha256(plaintext.encode()).digest()


@dataclass(frozen=True)
class McpIdentity:
    token_id: object
    user_id: object


def active_filter() -> ColumnElement[bool]:
    return (McpToken.revoked_at.is_(None)) & or_(
        McpToken.expires_at.is_(None), McpToken.expires_at > func.now()
    )


async def authenticate(db: AsyncSession, plaintext: str) -> tuple[McpToken, User] | None:
    """The live token and its active user, or None (unknown, revoked, expired, wrong format)."""
    if not plaintext.startswith(TOKEN_PREFIX):
        return None
    row = (
        await db.execute(
            select(McpToken, User)
            .join(User, User.id == McpToken.user_id)
            .where(
                McpToken.token_hash == hash_token(plaintext),
                active_filter(),
                User.is_active.is_(True),
            )
        )
    ).first()
    if row is None:
        return None
    token, user = row[0], row[1]
    await db.execute(
        update(McpToken)
        .where(
            McpToken.id == token.id,
            or_(
                McpToken.last_used_at.is_(None),
                McpToken.last_used_at
                < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, TOUCH_INTERVAL_SECONDS),
            ),
        )
        .values(last_used_at=func.now())
    )
    await db.commit()
    return token, user
