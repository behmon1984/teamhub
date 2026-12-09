"""Each trigger notifies exactly the right people."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from media_helpers import WORKER_TOKEN, sql
from notif_helpers import A1, A2, A3, B1, notes, settle, types_of, uid
from wi_helpers import WiWorld

from app.config import Locale
from app.media import stt
from app.notifications import runtime, triggers
from app.notifications.service import Target, notify


async def _mention(ww: WiWorld, who: dict[str, str], ids: list[str], channel: str | None = None):  # type: ignore[no-untyped-def]
    r = await ww.call(
        "POST",
        f"/v1/channels/{channel or ww.ch_a}/messages",
        who,
        json={"body": "hello team", "mentions": [{"user_id": i} for i in ids]},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_mention_notifies_only_mentioned_not_actor(ww: WiWorld) -> None:
    msg = await _mention(ww, ww.w.a2, [uid(ww, A1), uid(ww, A2)])  # a2 mentions self too
    (n,) = await notes(ww, ww.w.a1)
    assert n["type"] == "mention" and n["read"] is False
    assert n["target"] == {"kind": "message", "id": msg["id"]}
    assert n["space_id"] == ww.w.space_a and "hello team" in n["body"]
    assert await notes(ww, ww.w.a2) == []  # actor excluded
    assert await notes(ww, ww.w.a3) == []  # not mentioned
    assert await notes(ww, ww.w.b1) == []  # other space
    # a message without mentions notifies nobody; a replayed client_id does not notify twice
    await ww.msg(ww.w.a2)
    assert len(await notes(ww, ww.w.a1)) == 1


async def test_assigned_and_handover(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2, assignee_id=uid(ww, A1), create_in_plane=False)
    # a1 is also the space admin, so the bug report reached them as well
    assert types_of(await notes(ww, ww.w.a1)) == ["assigned", "bug_reported"]
    (n,) = [i for i in await notes(ww, ww.w.a1) if i["type"] == "assigned"]
    assert n["target"] == {"kind": "work_item", "id": wi["id"]}
    assert wi["title"] in n["title"]
    # a1 hands over to a2 with a text note and a voice note
    voice = await ww.voice(ww.w.a1, space_id=ww.w.space_a)
    r = await ww.call(
        "PATCH",
        f"/v1/work-items/{wi['id']}",
        ww.w.a1,
        json={
            "assignee_id": uid(ww, A2),
            "handover_note": "check the crash logs first",
            "handover_voice_id": voice["id"],
        },
    )
    assert r.status_code == 200, r.text
    got = {i["type"]: i for i in await notes(ww, ww.w.a2)}
    assert set(got) == {"assigned", "handover"}
    assert "check the crash logs first" in got["handover"]["body"]
    assert "Voice note attached" in got["handover"]["body"]
    assert await types_of_user(ww, ww.w.a1) == ["assigned", "bug_reported"]  # actor: nothing new

    # handover without voice: no "Voice note attached"
    r = await ww.call(
        "PATCH",
        f"/v1/work-items/{wi['id']}",
        ww.w.a2,
        json={"assignee_id": uid(ww, A1), "handover_note": "back to you"},
    )
    assert r.status_code == 200, r.text
    latest = [i for i in await notes(ww, ww.w.a1) if i["type"] == "handover"]
    assert len(latest) == 1 and "Voice note attached" not in latest[0]["body"]
    # no handover note -> no handover notification
    r = await ww.call(
        "PATCH", f"/v1/work-items/{wi['id']}", ww.w.a1, json={"assignee_id": uid(ww, A2)}
    )
    assert r.status_code == 200
    assert types_of(await notes(ww, ww.w.a2)).count("handover") == 1


async def types_of_user(ww: WiWorld, who: dict[str, str]) -> list[str]:
    return types_of(await notes(ww, who))


async def test_status_changed_goes_to_assignee_and_creator_not_actor(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2, assignee_id=uid(ww, A1), create_in_plane=False)
    url = f"/v1/work-items/{wi['id']}"
    r = await ww.call("PATCH", url, ww.w.a1, json={"state_group": "started"})
    assert r.status_code == 200, r.text
    assert types_of(await notes(ww, ww.w.a2)) == ["status_changed"]  # creator
    assert "assigned" in types_of(await notes(ww, ww.w.a1))
    assert "status_changed" not in types_of(await notes(ww, ww.w.a1))  # actor
    r = await ww.call("PATCH", url, ww.w.a2, json={"state_group": "completed"})
    assert r.status_code == 200
    assert types_of(await notes(ww, ww.w.a1)).count("status_changed") == 1  # assignee
    assert types_of(await notes(ww, ww.w.a2)).count("status_changed") == 1
    # a non-status edit does not notify
    r = await ww.call("PATCH", url, ww.w.a2, json={"title": "renamed"})
    assert r.status_code == 200
    assert types_of(await notes(ww, ww.w.a1)).count("status_changed") == 1


async def test_comment_goes_to_assignee_creator_and_previous_commenters(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2, assignee_id=uid(ww, A1), create_in_plane=False)
    url = f"/v1/work-items/{wi['id']}/comments"
    # the superadmin comments first and becomes a "previous commenter"
    assert (await ww.call("POST", url, ww.w.admin, json={"body": "looking"})).status_code == 201
    assert types_of(await notes(ww, ww.w.a1)).count("comment") == 1  # assignee
    assert types_of(await notes(ww, ww.w.a2)).count("comment") == 1  # creator
    assert (await ww.call("POST", url, ww.w.a1, json={"body": "on it"})).status_code == 201
    assert types_of(await notes(ww, ww.w.a1)).count("comment") == 1  # actor excluded
    assert types_of(await notes(ww, ww.w.a2)).count("comment") == 2
    assert types_of(await notes(ww, ww.w.admin)).count("comment") == 1  # previous commenter
    assert await notes(ww, ww.w.a3) == [] and await notes(ww, ww.w.b1) == []


async def test_bug_reported_goes_to_space_admins_only(ww: WiWorld) -> None:
    await ww.bug_ok(ww.w.a2, create_in_plane=False)
    assert types_of(await notes(ww, ww.w.a1)) == ["bug_reported"]  # the only space admin
    assert await notes(ww, ww.w.a2) == [] and await notes(ww, ww.w.a3) == []
    await ww.bug_ok(ww.w.a1, create_in_plane=False)  # the admin reports: nobody else to tell
    assert types_of(await notes(ww, ww.w.a1)) == ["bug_reported"]
    # a task (not a bug) is not a bug report
    await ww.bug_ok(ww.w.a2, kind="task", create_in_plane=False)
    assert types_of(await notes(ww, ww.w.a1)) == ["bug_reported"]


async def test_notify_drops_users_without_access(ww: WiWorld) -> None:
    hidden = await ww.bug_ok(ww.w.a1, project=ww.w.proj_a_hidden, create_in_plane=False)
    sm = ww.pw.sessionmaker
    everyone = [uuid.UUID(uid(ww, p)) for p in (A1, A2, A3, B1)]
    async with sm() as db:
        got = await notify(
            db,
            user_ids=[*everyone, everyone[0]],  # duplicate collapses
            type="comment",
            title="t",
            space_id=uuid.UUID(ww.w.space_a),
            target=Target("work_item", uuid.UUID(hidden["id"])),
            actor_id=uuid.UUID(uid(ww, A3)),  # actor dropped
        )
    # only a1 is a member of the hidden project; a2 can't see it, b1 is another space
    assert got == [uuid.UUID(uid(ww, A1))]
    await settle()
    assert types_of(await notes(ww, ww.w.a1)) == ["comment"]  # (a1 filed the bug: no bug_reported)
    assert await notes(ww, ww.w.a2) == []

    # a removed member no longer sees a space-level target
    await ww.sql(
        "DELETE FROM space_members WHERE space_id = :s AND user_id = :u",
        s=ww.w.space_a,
        u=uid(ww, A2),
    )
    async with sm() as db:
        got = await notify(
            db,
            user_ids=[uuid.UUID(uid(ww, A2))],
            type="mention",
            title="t",
            space_id=uuid.UUID(ww.w.space_a),
            target=Target("space", uuid.UUID(ww.w.space_a)),
            actor_id=None,
        )
    assert got == []
    # inactive users are dropped as well
    await ww.sql("UPDATE users SET is_active = false WHERE id = :i", i=uid(ww, A1))
    async with sm() as db:
        got = await notify(
            db,
            user_ids=[uuid.UUID(uid(ww, A1))],
            type="mention",
            title="t",
            space_id=uuid.UUID(ww.w.space_a),
            target=Target("space", uuid.UUID(ww.w.space_a)),
            actor_id=None,
        )
    assert got == []


async def test_removed_member_gets_nothing_from_a_trigger(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2, assignee_id=uid(ww, A1), create_in_plane=False)
    await notes(ww, ww.w.a1)
    await ww.sql(
        "DELETE FROM space_members WHERE space_id = :s AND user_id = :u",
        s=ww.w.space_a,
        u=uid(ww, A1),
    )
    r = await ww.call("POST", f"/v1/work-items/{wi['id']}/comments", ww.w.a2, json={"body": "ping"})
    assert r.status_code == 201
    await settle()
    rows = await ww.sql(
        "SELECT type FROM notifications WHERE user_id = :u ORDER BY created_at", u=uid(ww, A1)
    )
    assert sorted(r[0] for r in rows) == ["assigned", "bug_reported"]  # nothing after removal


async def test_digest_type_is_accepted(ww: WiWorld) -> None:
    async with ww.pw.sessionmaker() as db:
        got = await notify(
            db,
            user_ids=[uuid.UUID(uid(ww, A1))],
            type="digest",
            title="Weekly",
            space_id=None,
            target=None,
            actor_id=None,
        )
    assert got == [uuid.UUID(uid(ww, A1))]
    assert types_of(await notes(ww, ww.w.a1)) == ["digest"]
    r = await ww.call(
        "PUT", "/v1/notifications/preferences", ww.w.a1, json={"events": ["digest", "mention"]}
    )
    assert r.status_code == 200 and r.json()["events"] == ["digest", "mention"]


# ---- voice_failed ---------------------------------------------------------------------


async def test_voice_failed_from_worker_result(ww: WiWorld) -> None:
    voice = await ww.voice(ww.w.a2, space_id=ww.w.space_a)
    worker = {"X-Worker-Token": WORKER_TOKEN}
    claim = await ww.client.post("/v1/internal/stt/jobs/claim", headers=worker)
    assert claim.status_code == 200, claim.text
    r = await ww.client.post(
        f"/v1/internal/stt/jobs/{claim.json()['job_id']}/result",
        headers=worker,
        json={"status": "failed", "error": "audio_unreadable", "retryable": False},
    )
    assert r.status_code == 204, r.text
    (n,) = await notes(ww, ww.w.a2)
    assert n["type"] == "voice_failed"
    assert n["title"] == "Voice-to-text failed"
    assert n["body"] == "The audio file could not be read. You can try again."
    assert n["space_id"] == ww.w.space_a and "target" not in n
    assert voice["id"] not in n["body"] and "transcript" not in n["body"].lower()
    assert await notes(ww, ww.w.a1) == [] and await notes(ww, ww.w.b1) == []


async def test_voice_failed_from_sweeper_also_without_space(ww: WiWorld) -> None:
    voice = await ww.voice(ww.w.a2)  # no space
    await sql(
        ww.w.db_url,
        "UPDATE voice_notes SET deadline_at = now() - interval '1 second' WHERE id = :v",
        v=voice["id"],
    )
    async with ww.pw.sessionmaker() as db:
        failed = await stt.expire_overdue(db, datetime.now(UTC))
    assert [str(v.id) for v in failed] == [voice["id"]]
    got = await notes(ww, ww.w.a2)
    assert len(got) == 1, got
    (n,) = got
    assert n["type"] == "voice_failed" and n["space_id"] is None
    assert n["body"] == "Voice-to-text took too long. You can try again."
    # a second sweep fails nothing, so no second notification
    async with ww.pw.sessionmaker() as db:
        assert await stt.expire_overdue(db, datetime.now(UTC)) == []
    assert len(await notes(ww, ww.w.a2)) == 1


# ---- language -------------------------------------------------------------------------

# (recipient, type) -> (title, body); {t} is the work item title. Ann = a1, Bo = a2.
EXPECTED: dict[Locale, dict[tuple[str, str], tuple[str, str]]] = {
    "en": {
        ("a1", "bug_reported"): ("New bug: “{t}”", "Reported by Bo"),
        ("a1", "assigned"): ("“{t}” was assigned to you", "by Bo"),
        ("a2", "assigned"): ("“{t}” was assigned to you", "by Ann"),
        ("a2", "handover"): ("Handoff note for “{t}”", "look\nVoice note attached"),
        ("a2", "status_changed"): ("Status of “{t}” changed", "by Ann — new status: started"),
        ("a2", "comment"): ("New comment on “{t}”", "Ann: on it"),
        ("a2", "mention"): ("Ann mentioned you", "hello team"),
        ("a2", "voice_failed"): (
            "Voice-to-text failed",
            "Something went wrong during voice-to-text. You can try again.",
        ),
    },
    "fa": {
        ("a1", "bug_reported"): ("باگ جدید: «{t}»", "گزارش از Bo"),
        ("a1", "assigned"): ("«{t}» به شما واگذار شد", "توسط Bo"),
        ("a2", "assigned"): ("«{t}» به شما واگذار شد", "توسط Ann"),
        ("a2", "handover"): (
            "یادداشت تحویل برای «{t}»",
            "look\nvoice note attached (یادداشت صوتی پیوست شد)",
        ),
        ("a2", "status_changed"): ("وضعیت «{t}» تغییر کرد", "توسط Ann — وضعیت جدید: started"),
        ("a2", "comment"): ("دیدگاه جدید روی «{t}»", "Ann: on it"),
        ("a2", "mention"): ("Ann شما را منشن کرد", "hello team"),
        ("a2", "voice_failed"): (
            "تبدیل صدا به متن انجام نشد",
            "تبدیل صدا به متن با خطا روبه‌رو شد. می‌توانید دوباره تلاش کنید.",
        ),
    },
}


@pytest.mark.parametrize("locale", ["en", "fa"])
async def test_trigger_texts_follow_the_server_locale(
    ww: WiWorld, monkeypatch: pytest.MonkeyPatch, locale: Locale
) -> None:
    rt = runtime.get_runtime()
    assert rt is not None and rt.settings.locale == "en"  # the default
    monkeypatch.setattr(rt.settings, "locale", locale)
    for who, name in ((ww.w.a1, "Ann"), (ww.w.a2, "Bo")):
        assert (await ww.call("PATCH", "/v1/me", who, json={"name": name})).status_code == 200
    wi = await ww.bug_ok(ww.w.a2, assignee_id=uid(ww, A1), create_in_plane=False)
    await settle()
    voice = await ww.voice(ww.w.a1, space_id=ww.w.space_a)
    assert voice["language"] == locale
    url = f"/v1/work-items/{wi['id']}"
    handover = {
        "assignee_id": uid(ww, A2),
        "handover_note": "look",
        "handover_voice_id": voice["id"],
    }
    assert (await ww.call("PATCH", url, ww.w.a1, json=handover)).status_code == 200
    r = await ww.call("PATCH", url, ww.w.a1, json={"state_group": "started"})
    assert r.status_code == 200, r.text
    r = await ww.call("POST", f"{url}/comments", ww.w.a1, json={"body": "on it"})
    assert r.status_code == 201, r.text
    await _mention(ww, ww.w.a1, [uid(ww, A2)])
    async with ww.pw.sessionmaker() as db:
        await triggers.notify_voice_failed(
            db,
            author_id=uuid.UUID(uid(ww, A2)),
            space_id=uuid.UUID(ww.w.space_a),
            error="unmapped_code",
        )
    await settle()
    got = {
        (key, n["type"]): (n["title"], n["body"])
        for key, who in (("a1", ww.w.a1), ("a2", ww.w.a2))
        for n in await notes(ww, who)
    }
    assert got == {
        key: (title.format(t=wi["title"]), body) for key, (title, body) in EXPECTED[locale].items()
    }
