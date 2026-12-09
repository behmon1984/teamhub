"""Email through the Resend HTTP API or SMTP. Never logs the address, subject or body."""

from __future__ import annotations

import asyncio
import html
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage

import httpx

from app.config import Locale, Settings
from app.i18n import is_rtl

log = logging.getLogger(__name__)
_warned: set[str] = set()
_TIMEOUT = 10.0


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message)


def reset_warnings() -> None:
    _warned.clear()


@dataclass(frozen=True)
class EmailResult:
    status: str  # sent | failed | skipped
    error: str | None = None


def render(title: str, body: str, link: str | None, locale: Locale) -> tuple[str, str]:
    """``(text, html)``; the HTML is minimal, escaped and follows the locale's direction."""
    text_parts = [title]
    if body:
        text_parts.append(body)
    if link:
        text_parts.append(link)
    text = "\n\n".join(text_parts)
    parts = [f"<h3>{html.escape(title)}</h3>"]
    if body:
        parts.append(f"<p>{html.escape(body).replace(chr(10), '<br>')}</p>")
    if link:
        safe = html.escape(link, quote=True)
        parts.append(f'<p><a href="{safe}">{safe}</a></p>')
    direction, align = ("rtl", "right") if is_rtl(locale) else ("ltr", "left")
    return text, f'<div dir="{direction}" style="text-align:{align}">' + "".join(parts) + "</div>"


def _smtp_send(settings: Settings, host: str, message: EmailMessage, to: str) -> None:
    """Blocking SMTP exchange; run it in a worker thread."""
    with smtplib.SMTP(host, settings.smtp_port, timeout=_TIMEOUT) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username and settings.smtp_password is not None:
            smtp.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        # Explicit envelope recipient: never derived from parsing the header.
        smtp.send_message(message, to_addrs=[to])


async def deliver(
    settings: Settings,
    *,
    to: str | None,
    subject: str,
    text: str,
    html_body: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> EmailResult:
    """Send one message through the configured backend. Never raises for delivery errors."""
    if not settings.email_from:
        _warn_once("email_from", "email delivery skipped: TEAMHUB_EMAIL_FROM is not set")
        return EmailResult("skipped", "email_from_unset")
    if settings.email_backend == "smtp":
        if not settings.smtp_host:
            _warn_once("smtp_host", "email delivery skipped: TEAMHUB_SMTP_HOST is not set")
            return EmailResult("skipped", "no_smtp_host")
        if not to:
            return EmailResult("skipped", "no_email")
        try:
            message = EmailMessage()
            message["From"] = settings.email_from
            message["To"] = to
            message["Subject"] = subject[:200]
            message.set_content(text)
            if html_body is not None:
                message.add_alternative(html_body, subtype="html")
            await asyncio.to_thread(_smtp_send, settings, settings.smtp_host, message, to)
        except Exception as exc:  # report only the type: SMTP errors can quote the address
            return EmailResult("failed", type(exc).__name__)
        return EmailResult("sent")
    if settings.resend_api_key is None:
        _warn_once("resend_key", "email delivery skipped: Resend API key is not configured")
        return EmailResult("skipped", "no_api_key")
    if not to:
        return EmailResult("skipped", "no_email")
    payload: dict[str, object] = {
        "from": settings.email_from,
        "to": [to],
        "subject": subject[:200],
        "text": text,
    }
    if html_body is not None:
        payload["html"] = html_body
    headers = {"Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}"}
    try:
        async with httpx.AsyncClient(
            base_url=settings.resend_base_url, transport=transport, timeout=_TIMEOUT
        ) as client:
            resp = await client.post("/emails", json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return EmailResult("failed", type(exc).__name__)
    if resp.status_code >= 300:
        return EmailResult("failed", f"http_{resp.status_code}")
    return EmailResult("sent")


async def send_email(
    settings: Settings,
    *,
    to: str | None,
    title: str,
    body: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> EmailResult:
    """A notification email. Honours ``email_enabled``; sign-in codes call ``deliver``."""
    if not settings.email_enabled:
        return EmailResult("skipped", "disabled")
    text, html_body = render(title, body, settings.public_base_url or None, settings.locale)
    return await deliver(
        settings, to=to, subject=title, text=text, html_body=html_body, transport=transport
    )
