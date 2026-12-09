"""Shared FastAPI dependencies."""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.auth.email_otp import EmailOtpSender
from app.auth.otp import OtpProvider
from app.config import Settings


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_otp(request: Request) -> OtpProvider:
    provider: OtpProvider = request.app.state.otp_provider
    return provider


def get_email_sender(request: Request) -> EmailOtpSender:
    sender: EmailOtpSender = request.app.state.email_sender
    return sender


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    sessionmaker = getattr(request.app.state, "sessionmaker", None)
    if sessionmaker is None:
        raise ApiError(503, "database_unavailable", "database not configured")
    async with sessionmaker() as session:
        yield session


def client_ip(request: Request, settings: Settings) -> str:
    """Client address.

    With ``TEAMHUB_TRUSTED_PROXY_HOPS=N`` (N trusted proxies, each appending the address it
    received the request from), the client is the N-th X-Forwarded-For entry from the right.
    Entries left of it are client-controlled and ignored. Fewer than N entries, or a malformed
    entry, falls back to the TCP peer.
    """
    hops = settings.trusted_proxy_hops
    if hops > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",")]
        parts = [p for p in parts if p]
        if len(parts) >= hops:
            try:
                return str(ipaddress.ip_address(parts[-hops]))
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"


DB = Annotated[AsyncSession, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Otp = Annotated[OtpProvider, Depends(get_otp)]
EmailSender = Annotated[EmailOtpSender, Depends(get_email_sender)]
