"""Endpoint behaviour: centre, read state, push subscriptions, vapid key, tenancy of ids."""

from __future__ import annotations

import uuid
from typing import Any

from notif_helpers import A1, A2, notes, uid
from tenancy_helpers import strip_volatile
from wi_helpers import WiWorld

from app.notifications import runtime


async def _make(ww: WiWorld, n: int = 3) -> None:
    for i in range(n):
        r = await ww.call(
            "POST",
            f"/v1/channels/{ww.ch_a}/messages",
            ww.w.a2,
            json={"body": f"m{i}", "mentions": [{"user_id": uid(ww, A1)}]},
        )
        assert r.status_code == 201
    await runtime.drain()


async def test_list_paginates_and_filters_unread(ww: WiWorld) -> None:
    await _make(ww, 3)
    r = await ww.call("GET", "/v1/notifications", ww.w.a1, params={"limit": 2})
    page = r.json()
    assert r.status_code == 200 and len(page["items"]) == 2 and page["next_cursor"]
    assert page["items"][0]["body"] == "m2"  # newest first
    r2 = await ww.call(
        "GET", "/v1/notifications", ww.w.a1, params={"limit": 2, "cursor": page["next_cursor"]}
    )
    assert [i["body"] for i in r2.json()["items"]] == ["m0"] and r2.json()["next_cursor"] is None
    bad = await ww.call("GET", "/v1/notifications", ww.w.a1, params={"cursor": "###"})
    assert bad.status_code == 400
    first = page["items"][0]["id"]
    assert (await ww.call("POST", f"/v1/notifications/{first}/read", ww.w.a1)).status_code == 204
    unread = await notes(ww, ww.w.a1, unread_only="true")
    assert len(unread) == 2 and first not in {i["id"] for i in unread}
    all_ = await notes(ww, ww.w.a1)
    assert next(i for i in all_ if i["id"] == first)["read"] is True


async def test_unread_count_mark_read_and_read_all(ww: WiWorld) -> None:
    await _make(ww, 3)

    async def count(who: dict[str, str]) -> int:
        r = await ww.call("GET", "/v1/notifications/unread-count", who)
        assert r.status_code == 200
        return int(r.json()["count"])

    assert await count(ww.w.a1) == 3 and await count(ww.w.a2) == 0
    nid = (await notes(ww, ww.w.a1))[0]["id"]
    assert (await ww.call("POST", f"/v1/notifications/{nid}/read", ww.w.a1)).status_code == 204
    assert (await ww.call("POST", f"/v1/notifications/{nid}/read", ww.w.a1)).status_code == 204
    assert await count(ww.w.a1) == 2
    assert (await ww.call("POST", "/v1/notifications/read-all", ww.w.a1)).status_code == 204
    assert await count(ww.w.a1) == 0
    # read-all only touches the caller's rows
    await _make(ww, 1)
    assert (await ww.call("POST", "/v1/notifications/read-all", ww.w.a2)).status_code == 204
    assert await count(ww.w.a1) == 1


async def test_other_users_notification_is_404_same_as_unknown(ww: WiWorld) -> None:
    await _make(ww, 1)
    mine = (await notes(ww, ww.w.a1))[0]["id"]
    foreign = await ww.call("POST", f"/v1/notifications/{mine}/read", ww.w.a2)
    random = await ww.call("POST", f"/v1/notifications/{uuid.uuid4()}/read", ww.w.a2)
    assert foreign.status_code == random.status_code == 404
    assert strip_volatile(foreign.json()) == strip_volatile(random.json())
    assert (await notes(ww, ww.w.a1))[0]["read"] is False  # untouched


async def test_auth_required(ww: WiWorld) -> None:
    for method, url in (
        ("GET", "/v1/notifications"),
        ("GET", "/v1/notifications/unread-count"),
        ("GET", "/v1/notifications/preferences"),
        ("PUT", "/v1/notifications/preferences"),
        ("POST", "/v1/notifications/read-all"),
        ("POST", f"/v1/notifications/{uuid.uuid4()}/read"),
        ("POST", "/v1/push/subscriptions"),
        ("DELETE", f"/v1/push/subscriptions/{uuid.uuid4()}"),
        ("GET", "/v1/push/vapid-key"),
    ):
        r = await ww.call(method, url, None, json={} if method in ("POST", "PUT") else None)
        assert r.status_code == 401, (method, url)


# ---- push subscriptions ---------------------------------------------------------------

KEYS = {"p256dh": "pk", "auth": "ak"}


async def _sub(ww: WiWorld, who: dict[str, str], endpoint: str) -> Any:
    return await ww.call(
        "POST", "/v1/push/subscriptions", who, json={"endpoint": endpoint, "keys": KEYS}
    )


async def test_subscription_validation(ww: WiWorld) -> None:
    ok = await _sub(ww, ww.w.a1, "https://fcm.googleapis.com/fcm/send/x")
    assert ok.status_code == 201
    out = ok.json()
    assert (
        out["endpoint"] == "https://fcm.googleapis.com/fcm/send/x"
        and out["id"]
        and out["created_at"]
    )
    assert (await _sub(ww, ww.w.a1, "http://push.example/x")).status_code == 422
    assert (await _sub(ww, ww.w.a1, "ftp://push.example/x")).status_code == 422
    assert (await _sub(ww, ww.w.a1, "not a url")).status_code == 422
    # SSRF guard: only known push-service hosts, https, default port, no userinfo.
    for bad in (
        "https://push.example/x",
        "https://127.0.0.1/x",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evilfcm.googleapis.com.example/x",
        "https://fcm.googleapis.com:8443/x",
        "https://user@fcm.googleapis.com/x",
    ):
        assert (await _sub(ww, ww.w.a1, bad)).status_code == 422, bad
    for good in (
        "https://updates.push.services.mozilla.com/wpush/v2/x",
        "https://web.push.apple.com/x",
        "https://wns2-par02p.notify.windows.com/w/?token=x",
    ):
        assert (await _sub(ww, ww.w.a1, good)).status_code == 201, good
    assert (
        await _sub(ww, ww.w.a1, "https://fcm.googleapis.com/fcm/send/" + "a" * 1100)
    ).status_code == 422
    r = await ww.call(
        "POST",
        "/v1/push/subscriptions",
        ww.w.a1,
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/y", "keys": {"p256dh": "x"}},
    )
    assert r.status_code == 422
    assert (await ww.sql("SELECT count(*) FROM push_subscriptions"))[0][0] == 4


async def test_resubscribe_same_endpoint_moves_it_to_the_caller(ww: WiWorld) -> None:
    first = (await _sub(ww, ww.w.a1, "https://fcm.googleapis.com/fcm/send/shared")).json()
    again = (await _sub(ww, ww.w.a1, "https://fcm.googleapis.com/fcm/send/shared")).json()
    assert again["id"] == first["id"]
    moved = (await _sub(ww, ww.w.a2, "https://fcm.googleapis.com/fcm/send/shared")).json()
    assert moved["id"] == first["id"]
    rows = await ww.sql("SELECT user_id FROM push_subscriptions")
    assert [str(r[0]) for r in rows] == [uid(ww, A2)]
    # the previous owner can no longer delete it
    assert (
        await ww.call("DELETE", f"/v1/push/subscriptions/{first['id']}", ww.w.a1)
    ).status_code == 404
    assert (
        await ww.call("DELETE", f"/v1/push/subscriptions/{first['id']}", ww.w.a2)
    ).status_code == 204


async def test_delete_other_users_subscription_is_404_same_as_unknown(ww: WiWorld) -> None:
    sub = (await _sub(ww, ww.w.a1, "https://fcm.googleapis.com/fcm/send/mine")).json()
    foreign = await ww.call("DELETE", f"/v1/push/subscriptions/{sub['id']}", ww.w.a2)
    random = await ww.call("DELETE", f"/v1/push/subscriptions/{uuid.uuid4()}", ww.w.a2)
    assert foreign.status_code == random.status_code == 404
    assert strip_volatile(foreign.json()) == strip_volatile(random.json())
    assert (await ww.sql("SELECT count(*) FROM push_subscriptions"))[0][0] == 1
    assert (
        await ww.call("DELETE", f"/v1/push/subscriptions/{sub['id']}", ww.w.a1)
    ).status_code == 204
    assert (
        await ww.call("DELETE", f"/v1/push/subscriptions/{sub['id']}", ww.w.a1)
    ).status_code == 404


async def test_vapid_key(ww: WiWorld) -> None:
    r = await ww.call("GET", "/v1/push/vapid-key", ww.w.a1)
    assert r.status_code == 200 and r.json() == {"public_key": "BFakePublicKeyForTests"}
    settings = ww.client.app.state.settings  # type: ignore[attr-defined]
    settings.vapid_public_key = None
    r = await ww.call("GET", "/v1/push/vapid-key", ww.w.a1)
    assert r.status_code == 404 and r.json()["code"] == "not_found"
