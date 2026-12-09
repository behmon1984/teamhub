"""Login / refresh / OTP flows. Routes stay thin; all rules live here."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import BackgroundTasks
from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.auth import ratelimit
from app.auth.email_otp import EmailOtpSender, check_code, new_code
from app.auth.identifier import Identifier
from app.auth.otp import OTP_TTL_SECONDS, FakeOtpProvider, OtpProvider, OtpProviderError
from app.auth.tokens import (
    ACCESS_TTL,
    REFRESH_TTL,
    create_access_token,
    hash_refresh_token,
    new_refresh_token,
)
from app.config import Settings
from app.models import AuthSession, Invitation, OtpChallenge, RefreshToken, User
from app.notifications import service as notifications
from app.schemas.auth import Me, TokenPair

log = logging.getLogger(__name__)

WINDOW = timedelta(minutes=10)
SEND_PER_IDENTIFIER = 3
SEND_PER_IP = 10
VERIFY_PER_IP = 10
MAX_ATTEMPTS = 5
# Wrong codes per identifier across all of its challenges, so new codes buy no new guesses.
FAILURE_WINDOW = timedelta(hours=1)
MAX_FAILURES_PER_IDENTIFIER = 10


def _now() -> datetime:
    return datetime.now(UTC)


def require_method(settings: Settings, identifier: Identifier) -> None:
    if identifier.kind not in settings.auth_methods:
        raise ApiError(422, "auth_method_disabled", "this login method is not enabled")


def otp_ttl_seconds(settings: Settings, identifier: Identifier) -> int:
    return settings.email_otp_ttl_seconds if identifier.kind == "email" else OTP_TTL_SECONDS


def _invitations_of(user: User) -> ColumnElement[bool]:
    """Invitations addressed to any identifier of ``user``."""
    # Only identifiers the user has: ``column == None`` would match other people's rows.
    clauses: list[ColumnElement[bool]] = []
    if user.phone is not None:
        clauses.append(Invitation.phone == user.phone)
    if user.email is not None:
        clauses.append(func.lower(Invitation.email) == user.email.lower())
    return or_(*clauses)  # never empty: a user has a phone or an email


def _challenge_matches(identifier: Identifier) -> ColumnElement[bool]:
    # Challenge emails are always written normalised: plain equality uses the index.
    column = OtpChallenge.phone if identifier.kind == "phone" else OtpChallenge.email
    return column == identifier.value


async def request_otp(
    db: AsyncSession,
    settings: Settings,
    provider: OtpProvider,
    sender: EmailOtpSender,
    background: BackgroundTasks,
    identifier: Identifier,
    ip: str,
) -> None:
    """Rate-limit first (no enumeration), then send only to an active user.

    When nothing can be sent the challenge is a decoy (no trace id, no code hash), so verify
    answers as it does for a real one.
    """
    require_method(settings, identifier)
    if not await ratelimit.hit(
        db,
        f"otp_send_{identifier.kind}",
        ratelimit.key_for(identifier.value),
        SEND_PER_IDENTIFIER,
        WINDOW,
    ) or not await ratelimit.hit(db, "otp_send_ip", ip, SEND_PER_IP, WINDOW):
        raise ApiError(429, "otp_rate_limited", "too many requests, try again later")

    user = await db.scalar(
        select(User).where(identifier.matches(User.phone, User.email), User.is_active.is_(True))
    )
    code = ""
    code_hash: bytes | None = None
    trace_id: str | None = None
    if user is None:
        log.info("otp send for unknown identifier", extra=identifier.log_extra)
    elif identifier.kind == "email":
        code, trace_id, code_hash = new_code()
    else:
        try:
            trace_id = await provider.initiate(identifier.value)
        except OtpProviderError as exc:
            # Swallowed on purpose: surfacing it would reveal that the phone is registered.
            log.warning("otp initiate failed", extra={**identifier.log_extra, "error": str(exc)})
        if isinstance(provider, FakeOtpProvider) and trace_id is not None:
            code_hash = provider.code_hash_for(trace_id)

    now = _now()
    await db.execute(
        update(OtpChallenge)
        .where(_challenge_matches(identifier), OtpChallenge.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    db.add(
        OtpChallenge(
            **{identifier.kind: identifier.value},
            trace_id=trace_id,
            code_hash=code_hash,
            expires_at=now + timedelta(seconds=otp_ttl_seconds(settings, identifier)),
            ip=ip,
        )
    )
    await db.commit()
    if trace_id is None:
        return
    if identifier.kind == "email":
        # After the response: a slow mail server must not reveal that the address is known.
        background.add_task(sender.send, identifier.value, code)
    log.info("otp sent", extra=identifier.log_extra)


async def build_me(db: AsyncSession, user: User) -> Me:
    """The contract ``Me``; prefs come from the same code as /v1/notifications/preferences."""
    return Me(
        id=user.id,
        phone=user.phone,
        name=user.name,
        email=user.email,
        is_superadmin=user.is_superadmin,
        notification_prefs=await notifications.get_prefs(db, user.id),
        created_at=user.created_at,
    )


async def _issue_tokens(
    db: AsyncSession, settings: Settings, session: AuthSession, user: User
) -> TokenPair:
    refresh = new_refresh_token()
    refresh_expires_at = _now() + REFRESH_TTL
    db.add(
        RefreshToken(
            session_id=session.id,
            token_hash=hash_refresh_token(refresh),
            expires_at=refresh_expires_at,
        )
    )
    me = await build_me(db, user)  # before the commit: no lazy reload of expired attributes
    access = create_access_token(settings, session.user_id, session.id)
    return TokenPair(
        access_token=access,
        expires_in=int(ACCESS_TTL.total_seconds()),
        refresh_token=refresh,
        refresh_expires_at=refresh_expires_at,
        session_id=session.id,
        user=me,
    )


async def verify_otp(
    db: AsyncSession,
    provider: OtpProvider,
    settings: Settings,
    *,
    identifier: Identifier,
    code: str,
    device_name: str | None,
    user_agent: str | None,
    ip: str,
) -> TokenPair:
    require_method(settings, identifier)
    if not await ratelimit.hit(db, "otp_verify_ip", ip, VERIFY_PER_IP, WINDOW):
        raise ApiError(429, "otp_rate_limited", "too many requests, try again later")

    # The lock is held until this attempt commits, so parallel guesses cannot pass the cap.
    bucket, key = f"otp_verify_fail_{identifier.kind}", ratelimit.key_for(identifier.value)
    await ratelimit.lock(db, bucket, key)
    if await ratelimit.count(db, bucket, key, FAILURE_WINDOW) >= MAX_FAILURES_PER_IDENTIFIER:
        await db.rollback()
        raise ApiError(429, "otp_attempts_exceeded", "too many wrong codes, try again later")

    now = _now()
    challenge = await db.scalar(
        select(OtpChallenge)
        .where(
            _challenge_matches(identifier),
            OtpChallenge.consumed_at.is_(None),
            OtpChallenge.expires_at > now,
        )
        .order_by(OtpChallenge.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if challenge is None:
        await db.rollback()
        raise ApiError(400, "otp_expired", "code expired or not requested")

    if challenge.trace_id is None:
        ok = False  # decoy: no provider call, it fails exactly like a wrong code
    elif identifier.kind == "email":
        ok = check_code(challenge, code)
    else:
        try:
            ok = await provider.verify(challenge, code)
        except OtpProviderError as exc:
            await db.rollback()
            log.warning("otp verify failed", extra={**identifier.log_extra, "error": str(exc)})
            raise ApiError(
                502, "otp_provider_unavailable", "verification service unavailable"
            ) from None

    if not ok:
        challenge.attempts += 1
        ratelimit.record(db, bucket, key)
        exhausted = challenge.attempts >= MAX_ATTEMPTS
        if exhausted:
            challenge.consumed_at = now
        await db.commit()
        if exhausted:
            raise ApiError(429, "otp_attempts_exceeded", "too many wrong codes, request a new one")
        raise ApiError(400, "otp_invalid", "wrong code")

    challenge.consumed_at = now
    user = await db.scalar(
        select(User).where(identifier.matches(User.phone, User.email), User.is_active.is_(True))
    )
    if user is None:
        await db.commit()
        raise ApiError(400, "otp_expired", "code expired or not requested")
    # A successful verify accepts every pending invitation for this user's phone and email.
    await db.execute(
        update(Invitation)
        .where(
            _invitations_of(user),
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
        )
        .values(accepted_at=now)
    )
    session = AuthSession(
        user_id=user.id, device_name=device_name, user_agent=(user_agent or None), ip=ip
    )
    db.add(session)
    await db.flush()
    await db.refresh(session)
    pair = await _issue_tokens(db, settings, session, user)
    await db.commit()
    log.info("login", extra={"user_id": str(user.id), "session_id": str(session.id)})
    return pair


async def refresh(db: AsyncSession, settings: Settings, token: str) -> TokenPair:
    row = (
        await db.execute(
            select(RefreshToken, AuthSession)
            .join(AuthSession, AuthSession.id == RefreshToken.session_id)
            .where(RefreshToken.token_hash == hash_refresh_token(token))
            .with_for_update(of=RefreshToken)
        )
    ).first()
    invalid = ApiError(401, "refresh_invalid", "invalid refresh token")
    if row is None:
        raise invalid
    rt, session = row[0], row[1]
    now = _now()
    if rt.used_at is not None:
        await db.execute(
            update(AuthSession)
            .where(AuthSession.family_id == session.family_id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await db.commit()
        log.warning("refresh token reuse", extra={"session_id": str(session.id)})
        raise ApiError(401, "refresh_reused", "refresh token already used; session revoked")
    user = await db.get(User, session.user_id)
    if session.revoked_at is not None or rt.expires_at <= now or user is None or not user.is_active:
        await db.rollback()
        raise invalid
    rt.used_at = now
    session.last_used_at = now
    pair = await _issue_tokens(db, settings, session, user)
    await db.commit()
    return pair


async def revoke_session(db: AsyncSession, session: AuthSession) -> None:
    if session.revoked_at is None:
        session.revoked_at = _now()
    await db.commit()
