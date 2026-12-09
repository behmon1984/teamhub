"""/v1/auth/* routes."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Request

from app.api.deps import DB, AppSettings, EmailSender, Otp, client_ip
from app.auth import service
from app.auth.deps import Auth
from app.schemas.auth import (
    AuthMethods,
    OtpSendAccepted,
    OtpSendRequest,
    OtpVerifyRequest,
    RefreshRequest,
    TokenPair,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/methods")
async def auth_methods(settings: AppSettings) -> AuthMethods:
    """Public: the enabled login methods, most preferred first."""
    return AuthMethods(methods=settings.auth_methods)


@router.post("/otp/send", status_code=202)
async def otp_send(
    body: OtpSendRequest,
    request: Request,
    background: BackgroundTasks,
    db: DB,
    settings: AppSettings,
    otp: Otp,
    sender: EmailSender,
) -> OtpSendAccepted:
    await service.request_otp(
        db, settings, otp, sender, background, body.identifier, client_ip(request, settings)
    )
    # Identical for registered and unknown identifiers (anti-enumeration). The service has no
    # separate resend cooldown (only the rate limit), so the code lifetime of the method used
    # is the hint.
    return OtpSendAccepted(retry_after_seconds=service.otp_ttl_seconds(settings, body.identifier))


@router.post("/otp/verify")
async def otp_verify(
    body: OtpVerifyRequest, request: Request, db: DB, settings: AppSettings, otp: Otp
) -> TokenPair:
    return await service.verify_otp(
        db,
        otp,
        settings,
        identifier=body.identifier,
        code=body.code,
        device_name=body.device_name,
        user_agent=(request.headers.get("user-agent") or "")[:255] or None,
        ip=client_ip(request, settings),
    )


@router.post("/refresh")
async def refresh(body: RefreshRequest, db: DB, settings: AppSettings) -> TokenPair:
    return await service.refresh(db, settings, body.refresh_token)


@router.post("/logout", status_code=204)
async def logout(ctx: Auth, db: DB) -> None:
    await service.revoke_session(db, ctx.session)
