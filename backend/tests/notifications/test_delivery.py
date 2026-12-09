"""/ws, email (mocked Resend) and Web Push (mocked pywebpush) delivery, and preferences."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from notif_helpers import A1, A2, Resend, notes, set_email, settle, uid
from pywebpush import WebPushException
from wi_helpers import WiWorld
from ws_client import WsClient

from app.api.ws import WsTiming
from app.notifications import push


def _token(headers: dict[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


async def _connect(ww: WiWorld, who: dict[str, str]) -> WsClient:
    app = ww.client.app  # type: ignore[attr-defined]
    app.state.ws_timing = WsTiming(auth_timeout=0.5, ping_interval=25, pong_timeout=60)
    ws = await WsClient(app).__aenter__()
    await ws.send({"type": "auth", "token": _token(who)})
    await ws.recv_type("auth.ok")
    return ws


async def _mention(ww: WiWorld, who: dict[str, str], target_phone: str = A1) -> dict[str, Any]:
    r = await ww.call(
        "POST",
        f"/v1/channels/{ww.ch_a}/messages",
        who,
        json={"body": "ping <b>you</b>", "mentions": [{"user_id": uid(ww, target_phone)}]},
    )
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def _prefs(ww: WiWorld, who: dict[str, str], **body: Any) -> None:
    r = await ww.call("PUT", "/v1/notifications/preferences", who, json=body)
    assert r.status_code == 200, r.text


# ---- /ws ------------------------------------------------------------------------------


async def test_ws_event_only_to_the_recipient(ww: WiWorld) -> None:
    ws1, ws2 = await _connect(ww, ww.w.a1), await _connect(ww, ww.w.a2)
    try:
        await _mention(ww, ww.w.a2)
        event = await ws1.recv_type("notification.created")
        assert event["data"]["type"] == "mention" and event["data"]["read"] is False
        assert event["data"]["target"]["kind"] == "message"
        (stored,) = await notes(ww, ww.w.a1)
        assert event["data"]["id"] == stored["id"]
        # the actor gets message.created but never notification.created
        await ws2.recv_type("message.created")
        await ws2.expect_silence(ignore=("presence", "ping", "message.created", "read.updated"))
    finally:
        await ws1.__aexit__(None, None, None)
        await ws2.__aexit__(None, None, None)


async def test_in_app_off_means_no_row_and_no_ws_event(ww: WiWorld) -> None:
    await _prefs(ww, ww.w.a1, in_app=False)
    ws1 = await _connect(ww, ww.w.a1)
    try:
        await _mention(ww, ww.w.a2)
        await settle()
        await ws1.recv_type("message.created")
        await ws1.expect_silence(ignore=("presence", "ping", "message.created"))
    finally:
        await ws1.__aexit__(None, None, None)
    assert await notes(ww, ww.w.a1) == []
    assert (await ww.sql("SELECT count(*) FROM notifications"))[0][0] == 0


# ---- preferences ----------------------------------------------------------------------


async def test_prefs_defaults_and_partial_update(ww: WiWorld) -> None:
    r = await ww.call("GET", "/v1/notifications/preferences", ww.w.a1)
    assert r.status_code == 200
    body = r.json()
    assert body["in_app"] is body["email"] is body["web_push"] is True
    assert set(body["events"]) == {
        "mention",
        "assigned",
        "status_changed",
        "comment",
        "bug_reported",
        "handover",
        "digest",
        "voice_failed",
    }
    await _prefs(ww, ww.w.a1, email=False)
    after = (await ww.call("GET", "/v1/notifications/preferences", ww.w.a1)).json()
    assert after["email"] is False and after["in_app"] is True and after["events"] == body["events"]
    bad = await ww.call("PUT", "/v1/notifications/preferences", ww.w.a1, json={"events": ["nope"]})
    assert bad.status_code == 422
    # prefs are per user
    assert (await ww.call("GET", "/v1/notifications/preferences", ww.w.a2)).json()["email"] is True


async def test_event_not_subscribed_creates_nothing(ww: WiWorld, resend: Resend) -> None:
    await set_email(ww, A1, "a1@example.com")
    await _prefs(ww, ww.w.a1, events=["comment"])
    await _mention(ww, ww.w.a2)
    await settle()
    assert await notes(ww, ww.w.a1) == []
    assert resend.requests == []
    assert (await ww.sql("SELECT count(*) FROM notification_deliveries"))[0][0] == 0


# ---- email ----------------------------------------------------------------------------


async def test_email_sent_through_resend(ww: WiWorld, resend: Resend) -> None:
    await set_email(ww, A1, "a1@example.com")
    await ww.call("PATCH", "/v1/me", ww.w.a2, json={"name": "<script>x</script>"})
    await _mention(ww, ww.w.a2)
    await settle()
    (req,) = resend.requests
    assert req.url.path == "/emails" and req.headers["authorization"] == "Bearer re_test_key"
    (body,) = resend.bodies()
    assert body["to"] == ["a1@example.com"] and body["from"] == "TeamHub <noreply@teamhub.test>"
    assert 'dir="ltr"' in body["html"] and "https://app.teamhub.test" in body["html"]
    assert "<script>" not in body["html"] and "&lt;script&gt;" in body["html"]
    assert "&lt;b&gt;you&lt;/b&gt;" in body["html"]  # message text is escaped
    assert "https://app.teamhub.test" in body["text"]
    rows = await ww.sql("SELECT channel, status, notification_id FROM notification_deliveries")
    assert [(r[0], r[1]) for r in rows if r[0] == "email"] == [("email", "sent")]
    assert rows[0][2] is not None


async def test_email_off_or_no_address_or_failure(
    ww: WiWorld, resend: Resend, caplog: pytest.LogCaptureFixture
) -> None:
    # user without an email address: skipped, no HTTP call
    await _mention(ww, ww.w.a2)
    await settle()
    assert resend.requests == []
    rows = await ww.sql("SELECT channel, status, error FROM notification_deliveries")
    assert ("email", "skipped", "no_email") in [tuple(r) for r in rows]
    # email flag off: no attempt recorded at all
    await set_email(ww, A1, "a1@example.com")
    await _prefs(ww, ww.w.a1, email=False)
    await ww.sql("DELETE FROM notification_deliveries")
    await _mention(ww, ww.w.a2)
    await settle()
    assert resend.requests == []
    assert await ww.sql("SELECT 1 FROM notification_deliveries WHERE channel = 'email'") == []
    # Resend answers 500: recorded as failed without the address in logs
    await _prefs(ww, ww.w.a1, email=True)
    resend.status = 500
    with caplog.at_level(logging.DEBUG):
        await _mention(ww, ww.w.a2)
        await settle()
    rows = await ww.sql("SELECT status, error FROM notification_deliveries WHERE channel='email'")
    assert [tuple(r) for r in rows] == [("failed", "http_500")]
    assert "a1@example.com" not in caplog.text and "ping" not in caplog.text
    assert "re_test_key" not in caplog.text


async def test_unset_email_from_skips_email_with_one_warning(
    ww: WiWorld, resend: Resend, caplog: pytest.LogCaptureFixture
) -> None:
    ww.client.app.state.settings.email_from = None  # type: ignore[attr-defined]
    await set_email(ww, A1, "a1@example.com")
    with caplog.at_level(logging.WARNING):
        await _mention(ww, ww.w.a2)
        await _mention(ww, ww.w.a2)
        await settle()
    assert resend.requests == []
    assert caplog.text.count("TEAMHUB_EMAIL_FROM") == 1
    rows = await ww.sql("SELECT status, error FROM notification_deliveries WHERE channel='email'")
    assert [tuple(r) for r in rows] == [("skipped", "email_from_unset")] * 2
    assert len(await notes(ww, ww.w.a1)) == 2  # the in-app row is unaffected


async def test_email_assignee_toggle_controls_email_on_create(ww: WiWorld, resend: Resend) -> None:
    # a1 (the only space admin) files the bugs, so no bug_reported mail muddies the count
    await set_email(ww, A2, "a2@example.com")
    await ww.bug_ok(ww.w.a1, assignee_id=uid(ww, A2), create_in_plane=False)
    await settle()
    assert resend.requests == []  # email_assignee defaults to false
    await ww.bug_ok(ww.w.a1, assignee_id=uid(ww, A2), create_in_plane=False, email_assignee=True)
    await settle()
    assert len(resend.requests) == 1
    assert len(await notes(ww, ww.w.a2)) == 2  # both assignments are in the centre


# ---- Web Push -------------------------------------------------------------------------


class FakePush:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.status: int | None = None  # None = success

    def __call__(self, **kw: Any) -> str:
        self.calls.append(kw)
        if self.status is not None:
            resp = type("R", (), {"status_code": self.status})()
            raise WebPushException("push failed", response=resp)  # type: ignore[no-untyped-call]
        return "ok"


@pytest.fixture
def fake_push(monkeypatch: pytest.MonkeyPatch) -> FakePush:
    fp = FakePush()
    monkeypatch.setattr(push, "webpush", fp)
    return fp


async def _subscribe(
    ww: WiWorld, who: dict[str, str], endpoint: str = "https://fcm.googleapis.com/fcm/send/abc"
) -> dict[str, Any]:
    r = await ww.call(
        "POST",
        "/v1/push/subscriptions",
        who,
        json={"endpoint": endpoint, "keys": {"p256dh": "pk", "auth": "ak"}, "user_agent": "UA"},
    )
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def test_push_sent_with_minimal_payload(ww: WiWorld, fake_push: FakePush) -> None:
    await _subscribe(ww, ww.w.a1)
    msg = await _mention(ww, ww.w.a2)
    await settle()
    (call,) = fake_push.calls
    assert call["subscription_info"]["endpoint"] == "https://fcm.googleapis.com/fcm/send/abc"
    assert call["vapid_claims"] == {"sub": "mailto:ops@teamhub.test"}
    payload = json.loads(call["data"])
    assert set(payload) == {"type", "title", "target"}
    assert payload["type"] == "mention" and payload["target"] == {
        "kind": "message",
        "id": msg["id"],
    }
    assert "ping" not in call["data"]  # no message text
    rows = await ww.sql("SELECT status FROM notification_deliveries WHERE channel='push'")
    assert [r[0] for r in rows] == ["sent"]


async def test_push_gone_deletes_subscription(ww: WiWorld, fake_push: FakePush) -> None:
    for status in (404, 410):
        sub = await _subscribe(ww, ww.w.a1, f"https://fcm.googleapis.com/fcm/send/{status}")
        fake_push.status = status
        await _mention(ww, ww.w.a2)
        await settle()
        assert await ww.sql("SELECT 1 FROM push_subscriptions WHERE id = :i", i=sub["id"]) == []
    rows = await ww.sql("SELECT status, error FROM notification_deliveries WHERE channel='push'")
    assert {tuple(r) for r in rows} == {("failed", "gone_404"), ("failed", "gone_410")}


async def test_push_errors_count_failures_and_drop_after_five(
    ww: WiWorld, fake_push: FakePush
) -> None:
    sub = await _subscribe(ww, ww.w.a1)
    fake_push.status = 500
    for expected in (1, 2, 3, 4):
        await _mention(ww, ww.w.a2)
        await settle()
        rows = await ww.sql(
            "SELECT failures, last_error FROM push_subscriptions WHERE id = :i", i=sub["id"]
        )
        assert tuple(rows[0]) == (expected, "http_500")
    # a success resets the counter
    fake_push.status = None
    await _mention(ww, ww.w.a2)
    await settle()
    assert (await ww.sql("SELECT failures FROM push_subscriptions"))[0][0] == 0
    fake_push.status = 500
    for _ in range(5):
        await _mention(ww, ww.w.a2)
        await settle()
    assert await ww.sql("SELECT 1 FROM push_subscriptions") == []


async def test_push_off_unconfigured_or_unsubscribed(ww: WiWorld, fake_push: FakePush) -> None:
    await _mention(ww, ww.w.a2)  # no subscription
    await settle()
    await _subscribe(ww, ww.w.a1)
    await _prefs(ww, ww.w.a1, web_push=False)
    await _mention(ww, ww.w.a2)
    await settle()
    assert fake_push.calls == []
    await _prefs(ww, ww.w.a1, web_push=True)
    ww.client.app.state.settings.vapid_subject = None  # type: ignore[attr-defined]
    await _mention(ww, ww.w.a2)
    await settle()
    assert fake_push.calls == []
    rows = await ww.sql("SELECT error FROM notification_deliveries WHERE channel='push'")
    assert sorted(r[0] for r in rows) == ["no_subscription", "not_configured"]
