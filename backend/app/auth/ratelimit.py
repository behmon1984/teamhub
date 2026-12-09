"""Sliding-window rate limiter backed by the ``rate_events`` table (no Redis)."""

from __future__ import annotations

import hashlib
from datetime import timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import RateEvent


def key_for(value: str) -> str:
    """Hash identifiers (phones) so they are not stored in clear in rate_events."""
    return hashlib.sha256(value.encode()).hexdigest()


async def lock(session: AsyncSession, bucket: str, key: str) -> None:
    """Serialise users of one bucket/key until the transaction ends."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{bucket}:{key}"}
    )


async def count(session: AsyncSession, bucket: str, key: str, window: timedelta) -> int:
    cutoff = func.now() - window
    found = await session.scalar(
        select(func.count())
        .select_from(RateEvent)
        .where(
            RateEvent.bucket == bucket,
            RateEvent.key == key,
            RateEvent.created_at > cutoff,
        )
    )
    return found or 0


def record(session: AsyncSession, bucket: str, key: str) -> None:
    """Add one event; it is written when the caller commits."""
    session.add(RateEvent(bucket=bucket, key=key))


async def hit(session: AsyncSession, bucket: str, key: str, limit: int, window: timedelta) -> bool:
    """Record one event if fewer than ``limit`` exist in the window.

    Returns True when allowed, False when the limit is reached (nothing recorded).
    Commits the session's transaction (serialised per bucket/key by an advisory lock).
    """
    await lock(session, bucket, key)
    allowed = await count(session, bucket, key, window) < limit
    if allowed:
        record(session, bucket, key)
    await session.commit()
    return allowed
