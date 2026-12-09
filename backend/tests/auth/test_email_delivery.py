"""Sign-in mail through the SMTP and Resend backends (no network)."""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import httpx
import pytest

from app.auth.email_otp import MailerEmailSender, body_for
from app.config import Settings
from app.i18n import t
from app.notifications import mailer

TO = "alice@example.com"
PASSWORD = "smtp-secret-pw"
SUBJECT = "Your TeamHub sign-in code"


class FakeSMTP:
    calls: list[tuple[str, Any]] = []
    fail = False

    def __init__(self, host: str, port: int, timeout: float) -> None:
        FakeSMTP.calls.append(("connect", (host, port)))

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        FakeSMTP.calls.append(("quit", None))

    def starttls(self, context: ssl.SSLContext) -> None:
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        FakeSMTP.calls.append(("starttls", None))

    def login(self, user: str, password: str) -> None:
        FakeSMTP.calls.append(("login", (user, password)))

    def send_message(self, message: EmailMessage, to_addrs: list[str]) -> None:
        if FakeSMTP.fail:
            raise smtplib.SMTPRecipientsRefused({TO: (550, b"no such user")})
        FakeSMTP.calls.append(("send", (message, to_addrs)))


@pytest.fixture(autouse=True)
def _fake_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.calls = []
    FakeSMTP.fail = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)


def _smtp_settings(**kw: object) -> Settings:
    values: dict[str, object] = {
        "email_backend": "smtp",
        "email_from": "TeamHub <noreply@example.com>",
        "smtp_host": "smtp.example.com",
        "smtp_username": "mailer",
        "smtp_password": PASSWORD,
    }
    values.update(kw)
    return Settings(**values)  # type: ignore[arg-type]


async def test_sign_in_code_over_smtp() -> None:
    # The notification switch does not turn sign-in mail off.
    await MailerEmailSender(_smtp_settings(email_enabled=False)).send(TO, "123456")
    names = [name for name, _ in FakeSMTP.calls]
    assert names == ["connect", "starttls", "login", "send", "quit"]
    assert FakeSMTP.calls[0][1] == ("smtp.example.com", 587)
    assert FakeSMTP.calls[2][1] == ("mailer", PASSWORD)
    message, to_addrs = FakeSMTP.calls[3][1]
    assert to_addrs == [TO]
    assert (message["To"], message["Subject"]) == (TO, SUBJECT)
    assert message.get_content_type() == "multipart/alternative"
    plain = message.get_body(preferencelist=("plain",))
    assert plain is not None and plain.get_content_type() == "text/plain"
    content = plain.get_content()
    html_part = message.get_body(preferencelist=("html",))
    assert html_part is not None and "123456" in html_part.get_content()
    assert "123456" in content and "10 minutes" in content and "http" not in content


@pytest.mark.parametrize(("ttl", "wording"), [(60, "1 minute."), (330, "5 minutes.")])
async def test_email_body_states_the_configured_lifetime(ttl: int, wording: str) -> None:
    await MailerEmailSender(_smtp_settings(email_otp_ttl_seconds=ttl)).send(TO, "123456")
    message, _ = next(value for name, value in FakeSMTP.calls if name == "send")
    plain = message.get_body(preferencelist=("plain",))
    assert plain is not None and f"expires in {wording}" in plain.get_content()


async def test_sign_in_mail_in_persian() -> None:
    await MailerEmailSender(_smtp_settings(locale="fa")).send(TO, "123456")
    message, _ = next(value for name, value in FakeSMTP.calls if name == "send")
    assert message["Subject"] == t("email.otp.subject", "fa") != SUBJECT
    plain = message.get_body(preferencelist=("plain",))
    assert plain is not None and plain.get_content() == body_for("123456", 600, "fa")


@pytest.mark.parametrize(("locale", "direction"), [("en", "ltr"), ("fa", "rtl")])
async def test_notification_mail_direction_follows_the_locale(locale: str, direction: str) -> None:
    await mailer.send_email(_smtp_settings(locale=locale), to=TO, title="T", body="B")
    message, _ = next(value for name, value in FakeSMTP.calls if name == "send")
    html_part = message.get_body(preferencelist=("html",))
    assert html_part is not None and f'dir="{direction}"' in html_part.get_content()


async def test_smtp_without_starttls() -> None:
    await MailerEmailSender(_smtp_settings(smtp_starttls=False)).send(TO, "123456")
    assert "starttls" not in [name for name, _ in FakeSMTP.calls]


async def test_smtp_failure_is_logged_without_address_code_or_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    FakeSMTP.fail = True
    await MailerEmailSender(_smtp_settings()).send(TO, "987654")  # does not raise
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "SMTPRecipientsRefused" in logged and "a***@example.com" in logged
    for needle in (TO, "987654", PASSWORD):
        assert needle not in logged


async def test_notifications_use_the_smtp_backend_too() -> None:
    result = await mailer.send_email(_smtp_settings(), to=TO, title="T", body="B")
    assert result.status == "sent"
    message, _ = next(value for name, value in FakeSMTP.calls if name == "send")
    assert message.get_content_type() == "multipart/alternative"
    skipped = await mailer.send_email(_smtp_settings(smtp_host=None), to=TO, title="T", body="B")
    assert (skipped.status, skipped.error) == ("skipped", "no_smtp_host")


async def test_sign_in_code_over_resend() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    settings = Settings(email_from="n@example.com", resend_api_key="re_x")  # type: ignore[arg-type]
    result = await mailer.deliver(
        settings,
        to=TO,
        subject=SUBJECT,
        text=body_for("123456", 600, "en"),
        transport=httpx.MockTransport(handler),
    )
    assert result.status == "sent"
    text = body_for("123456", 600, "en")
    assert seen == [{"from": "n@example.com", "to": [TO], "subject": SUBJECT, "text": text}]


def test_smtp_password_from_file(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "smtp_password"
    path.write_text(PASSWORD + "\n")
    monkeypatch.setenv("TEAMHUB_SMTP_PASSWORD_FILE", str(path))
    settings = Settings()
    assert settings.smtp_password is not None
    assert settings.smtp_password.get_secret_value() == PASSWORD
    assert PASSWORD not in repr(settings)
