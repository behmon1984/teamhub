"""The shared HTML email layout and its use by sign-in and notification mail."""

from __future__ import annotations

import json
from html.parser import HTMLParser
from typing import Any

import httpx
import pytest

from app.auth.email_otp import MailerEmailSender, body_for
from app.cli import main
from app.config import Settings
from app.i18n import EN, FA
from app.notifications import mailer
from app.notifications.email_template import (
    BRAND,
    CARD_BG,
    PAGE_BG,
    render_notification_html,
    render_otp_html,
)

VOID = {"meta", "br", "img", "link", "input", "hr"}


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unbalanced </{tag}>")
        else:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def parse(doc: str) -> _Collector:
    c = _Collector()
    c.feed(doc)
    c.close()
    assert c.errors == [] and c.stack == []
    return c


def _attrs(c: _Collector, tag: str) -> list[dict[str, str | None]]:
    return [a for t, a in c.tags if t == tag]


def test_otp_html_is_well_formed_themed_and_has_the_code_in_one_piece() -> None:
    doc = render_otp_html(code="123456", minutes=10, locale="en")
    c = parse(doc)
    assert doc.startswith("<!DOCTYPE html>")
    assert {"name": "color-scheme", "content": "dark"} in _attrs(c, "meta")
    assert any(a.get("bgcolor") == PAGE_BG for a in _attrs(c, "body"))
    assert any(a.get("bgcolor") == CARD_BG for a in _attrs(c, "td"))
    assert BRAND in doc and "max-width:480px" in doc
    assert "123456" in c.text  # one text node: selectable as a single string
    assert "10 minutes" in " ".join(c.text)
    assert "<style" not in doc and "<script" not in doc and "<link" not in doc


def test_otp_html_expiry_singular() -> None:
    assert "1 minute." in render_otp_html(code="1", minutes=1, locale="en")


@pytest.mark.parametrize(("locale", "direction"), [("fa", "rtl"), ("en", "ltr")])
def test_direction_lang_and_font(locale: str, direction: str) -> None:
    doc = render_otp_html(code="123456", minutes=5, locale=locale)  # type: ignore[arg-type]
    c = parse(doc)
    html_attrs = _attrs(c, "html")[0]
    assert html_attrs["dir"] == direction and html_attrs["lang"] == locale
    if locale == "fa":
        assert "Tahoma,Vazirmatn" in doc and "text-align:right" in doc
        assert "123456" in c.text  # still ASCII digits
    else:
        assert "text-align:left" in doc and "Tahoma" not in doc


def test_logo_only_when_configured() -> None:
    assert "<img" not in render_otp_html(code="1", minutes=5, locale="en")
    doc = render_otp_html(code="1", minutes=5, locale="en", logo_url="https://example.com/logo.png")
    imgs = _attrs(parse(doc), "img")
    assert [i["src"] for i in imgs] == ["https://example.com/logo.png"]
    assert "TeamHub" in doc


def test_logo_url_with_a_bad_scheme_is_dropped() -> None:
    doc = render_otp_html(code="1", minutes=5, locale="en", logo_url="javascript:alert(1)")
    assert "<img" not in doc and "javascript" not in doc


def test_hostile_values_are_escaped() -> None:
    hostile = '<script>alert(1)</script>"><img src=x onerror=y>'
    doc = render_notification_html(
        title=hostile,
        body=hostile,
        link='https://example.com/?a="><b>',
        locale="en",
        logo_url='https://example.com/l.png"onerror="x',
    )
    c = parse(doc)
    assert "<script" not in doc
    assert not any("onerror" in a for _, attrs in c.tags for a in attrs)
    assert "&lt;script&gt;" in doc
    otp = render_otp_html(code="<b>1</b>", minutes=5, locale="en")
    assert "<b>1</b>" not in otp and "&lt;b&gt;1" in otp


def test_notification_html_has_link_and_layout() -> None:
    _, doc = mailer.render("Hello", "Line 1\nLine 2", "https://example.com/app", "en")
    c = parse(doc)
    assert [a["href"] for a in _attrs(c, "a")] == ["https://example.com/app"]
    assert "Line 1<br>Line 2" in doc and "Sent by TeamHub" in doc


def test_notification_text_part_is_unchanged() -> None:
    text, _ = mailer.render(
        "Title", "Body", "https://example.com", "en", "https://example.com/l.png"
    )
    assert text == "Title\n\nBody\n\nhttps://example.com"


def test_catalogue_has_the_new_keys_in_both_locales() -> None:
    for key in ("email.footer", "email.otp.title", "email.otp.intro", "email.otp.ignore"):
        assert key in EN and key in FA


async def test_resend_payload_has_text_and_html() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    settings = Settings(email_from="n@example.com", resend_api_key="re_x")  # type: ignore[arg-type]
    html_doc = render_otp_html(code="123456", minutes=10, locale="en")
    result = await mailer.deliver(
        settings,
        to="a@example.com",
        subject="S",
        text=body_for("123456", 600, "en"),
        html_body=html_doc,
        transport=httpx.MockTransport(handler),
    )
    assert result.status == "sent"
    assert seen[0]["html"] == html_doc and seen[0]["text"] == body_for("123456", 600, "en")


async def test_otp_sender_sends_unchanged_text_plus_html(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_deliver(settings: Settings, **kwargs: Any) -> mailer.EmailResult:
        calls.append(kwargs)
        return mailer.EmailResult("sent")

    monkeypatch.setattr(mailer, "deliver", fake_deliver)
    settings = Settings(
        email_from="n@example.com",
        locale="fa",
        email_logo_url="https://example.com/logo.png",
    )
    await MailerEmailSender(settings).send("a@example.com", "654321")
    (call,) = calls
    assert call["text"] == body_for("654321", settings.email_otp_ttl_seconds, "fa")
    parsed = parse(call["html_body"])
    assert _attrs(parsed, "html")[0]["dir"] == "rtl"
    assert "654321" in parsed.text and len(_attrs(parsed, "img")) == 1


def test_email_preview_cli(capsys: pytest.CaptureFixture[str]) -> None:
    for kind in ("otp", "notification"):
        assert main(["email-preview", "--kind", kind, "--locale", "fa"]) == 0
        out = capsys.readouterr().out
        assert 'dir="rtl"' in out and parse(out)
