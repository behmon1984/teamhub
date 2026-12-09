"""Email sign-in codes: generated and verified locally, delivered through the mailer."""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import Protocol

from app.auth.email import mask_email
from app.auth.otp import _hash_code
from app.config import Locale, Settings
from app.i18n import t
from app.models import OtpChallenge
from app.notifications import mailer
from app.notifications.email_template import render_otp_html

log = logging.getLogger(__name__)


def new_code() -> tuple[str, str, bytes]:
    """``(code, salt, hash)``; only the salt and the hash are ever stored."""
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(16)
    return code, salt, _hash_code(code, salt)


def check_code(challenge: OtpChallenge, code: str) -> bool:
    # The salt lives in ``trace_id``, as for the fake phone provider.
    if challenge.code_hash is None or challenge.trace_id is None:
        return False
    return hmac.compare_digest(challenge.code_hash, _hash_code(code, challenge.trace_id))


def body_for(code: str, ttl_seconds: int, locale: Locale) -> str:
    minutes = ttl_seconds // 60  # rounded down: never promise more time than there is
    key = "email.otp.body_one" if minutes == 1 else "email.otp.body_other"
    return t(key, locale, code=code, minutes=minutes)


class EmailOtpSender(Protocol):
    async def send(self, email: str, code: str) -> None:
        """Deliver ``code``. Failures are logged, never raised."""
        ...


class FakeEmailSink:
    """Dev/test sink: nothing leaves the process; the last code per address is readable."""

    def __init__(self, settings: Settings) -> None:
        if settings.is_production:
            raise RuntimeError("the fake email sink must not be used when TEAMHUB_ENV=production")
        self.codes: dict[str, str] = {}
        self.sent: list[str] = []

    async def send(self, email: str, code: str) -> None:
        self.codes[email] = code
        self.sent.append(email)


class MailerEmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send(self, email: str, code: str) -> None:
        locale = self._settings.locale
        text = body_for(code, self._settings.email_otp_ttl_seconds, locale)
        subject = t("email.otp.subject", locale)
        html_doc = render_otp_html(
            code=code,
            minutes=self._settings.email_otp_ttl_seconds // 60,
            locale=locale,
            logo_url=self._settings.email_logo_url,
        )
        result = await mailer.deliver(
            self._settings, to=email, subject=subject, text=text, html_body=html_doc
        )
        if result.status != "sent":
            log.warning(
                "sign-in email not sent",
                extra={"email": mask_email(email), "error": result.error},
            )


def build_email_sender(settings: Settings) -> EmailOtpSender:
    """Real mail in production (failing fast if it cannot work), the fake sink elsewhere."""
    if not settings.is_production:
        return FakeEmailSink(settings)
    if "email" in settings.auth_methods:
        missing = settings.missing_mail_settings()
        if missing:
            raise RuntimeError(
                "email sign-in is enabled but mail cannot be delivered; set " + ", ".join(missing)
            )
    return MailerEmailSender(settings)
