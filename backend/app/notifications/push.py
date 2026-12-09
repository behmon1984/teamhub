"""Best-effort Web Push through ``pywebpush``. Payloads carry no message bodies."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass

from py_vapid import Vapid02
from pywebpush import WebPushException, webpush
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import PushSubscription

log = logging.getLogger(__name__)
MAX_FAILURES = 5
_warned = False


def reset_warnings() -> None:
    global _warned
    _warned = False


def endpoint_allowed(settings: Settings, endpoint: str) -> bool:
    """https only, default port, host in the push-service allow-list (exact or dot-suffix)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host or port not in (None, 443) or parts.username:
        return False
    return any(
        host == allowed or host.endswith("." + allowed)
        for allowed in (h.lower().strip(".") for h in settings.push_allowed_hosts)
    )


def configured(settings: Settings) -> bool:
    return bool(
        settings.vapid_private_key is not None
        and settings.vapid_public_key is not None
        and settings.vapid_subject
    )


@dataclass(frozen=True)
class PushResult:
    status: str  # sent | failed | skipped
    error: str | None = None


def _send_one(settings: Settings, sub: PushSubscription, payload: str) -> None:
    assert settings.vapid_private_key is not None  # noqa: S101 - checked by configured()
    if not endpoint_allowed(settings, sub.endpoint):
        raise ValueError("push endpoint host not allowed")
    webpush(
        subscription_info={
            "endpoint": sub.endpoint,
            "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
        },
        data=payload,
        vapid_private_key=Vapid02.from_pem(settings.vapid_private_key.get_secret_value().encode()),
        vapid_claims={"sub": settings.vapid_subject or ""},
        ttl=3600,
        timeout=10,
    )


def _status_of(exc: WebPushException) -> int | None:
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return code if isinstance(code, int) else None


async def send_push(
    db: AsyncSession,
    settings: Settings,
    *,
    user_id: uuid.UUID,
    ntype: str,
    title: str,
    target: tuple[str, uuid.UUID] | None,
) -> PushResult:
    global _warned
    if not configured(settings):
        if not _warned:
            _warned = True
            log.warning("web push skipped: VAPID keys/subject are not configured")
        return PushResult("skipped", "not_configured")
    subs = list(
        await db.scalars(select(PushSubscription).where(PushSubscription.user_id == user_id))
    )
    if not subs:
        return PushResult("skipped", "no_subscription")
    data: dict[str, object] = {"type": ntype, "title": title}
    if target is not None:
        data["target"] = {"kind": target[0], "id": str(target[1])}
    payload = json.dumps(data, ensure_ascii=False)
    sent = 0
    last_error: str | None = None
    for sub in subs:
        try:
            await asyncio.to_thread(_send_one, settings, sub, payload)
        except WebPushException as exc:
            code = _status_of(exc)
            if code in (404, 410):
                await db.execute(delete(PushSubscription).where(PushSubscription.id == sub.id))
                last_error = f"gone_{code}"
            else:
                last_error = f"http_{code}" if code else "push_error"
                await _record_failure(db, sub.id, last_error)
        except Exception as exc:  # network/crypto problems: never fatal
            last_error = type(exc).__name__[:60]
            await _record_failure(db, sub.id, last_error)
        else:
            sent += 1
            await db.execute(
                update(PushSubscription)
                .where(PushSubscription.id == sub.id)
                .values(failures=0, last_error=None)
            )
    await db.commit()
    if sent:
        return PushResult("sent")
    return PushResult("failed", last_error)


async def _record_failure(db: AsyncSession, sub_id: uuid.UUID, error: str) -> None:
    failures = await db.scalar(
        update(PushSubscription)
        .where(PushSubscription.id == sub_id)
        .values(failures=PushSubscription.failures + 1, last_error=error[:100])
        .returning(PushSubscription.failures)
    )
    if failures is not None and failures >= MAX_FAILURES:
        await db.execute(delete(PushSubscription).where(PushSubscription.id == sub_id))
