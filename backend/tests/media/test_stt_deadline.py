"""Deadline sweeper, deadline-aware claim/backoff, stable error codes and retryVoice (T10b)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from media_helpers import sql, upload_voice, wav_bytes
from tenancy_helpers import World

from app.media import hooks, stt
from app.media.stt import map_error

CLAIM = "/v1/internal/stt/jobs/claim"


def result_url(job_id: str) -> str:
    return f"/v1/internal/stt/jobs/{job_id}/result"


async def new_voice(w: World) -> str:
    r = await upload_voice(w.client, w.a2, wav_bytes(), space_id=w.space_a)
    assert r.status_code == 202
    return str(r.json()["id"])


async def get_voice(w: World, vid: str, who: dict[str, str] | None = None) -> dict[str, Any]:
    r = await w.client.get(f"/v1/voice/{vid}", headers=who or w.a2)
    assert r.status_code == 200
    return r.json()  # type: ignore[no-any-return]


async def make_overdue(w: World, vid: str, seconds: int = 1) -> None:
    await sql(
        w.db_url,
        "UPDATE voice_notes SET deadline_at = now() - make_interval(secs => :s) WHERE id = :v",
        s=seconds,
        v=vid,
    )


@pytest.fixture
def failed_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(hooks, "on_voice_failed", lambda v: seen.append(str(v.id)))
    return seen


async def test_new_voice_gets_deadline(world: World) -> None:
    vid = await new_voice(world)
    (row,) = await sql(
        world.db_url,
        "SELECT deadline_at - created_at, retry_count FROM voice_notes WHERE id = :v",
        v=vid,
    )
    assert timedelta(seconds=595) < row[0] <= timedelta(seconds=601)
    assert row[1] == 0


# ------------------------------------------------------------------------ sweeper


async def test_sweeper_fails_overdue_queued_and_processing(
    world: World, worker: dict[str, str], failed_calls: list[str], db_url: str
) -> None:
    queued = await new_voice(world)
    processing = await new_voice(world)
    fresh = await new_voice(world)
    # claim() leases the oldest job first -> `queued` then `processing`; take two leases
    # and release the first back so only `processing` stays leased.
    first = (await world.client.post(CLAIM, headers=worker)).json()
    second = (await world.client.post(CLAIM, headers=worker)).json()
    assert {first["voice_id"], second["voice_id"]} == {queued, processing}
    await sql(
        db_url,
        "UPDATE stt_jobs SET status='queued', lease_expires_at=NULL WHERE voice_id = :v",
        v=queued,
    )
    await sql(db_url, "UPDATE voice_notes SET status='queued' WHERE id = :v", v=queued)
    await make_overdue(world, queued)
    await make_overdue(world, processing)

    from app.db import make_engine, make_sessionmaker

    settings = world.client.app.state.settings  # type: ignore[attr-defined]
    engine = make_engine(settings)
    assert engine is not None
    try:
        async with make_sessionmaker(engine)() as db:
            failed = await stt.expire_overdue(db, datetime.now(UTC))
            again = await stt.expire_overdue(db, datetime.now(UTC))
    finally:
        await engine.dispose()
    assert {str(v.id) for v in failed} == {queued, processing}
    assert again == []
    assert sorted(failed_calls) == sorted([queued, processing])  # exactly once each
    for vid in (queued, processing):
        v = await get_voice(world, vid)
        assert v["status"] == "failed" and v["error"] == "stt_timeout"
    assert (await get_voice(world, fresh))["status"] == "queued"
    rows = await sql(
        db_url, "SELECT status, lease_expires_at FROM stt_jobs WHERE voice_id = :v", v=queued
    )
    assert rows[0][0] == "failed" and rows[0][1] is None


async def test_get_voice_expires_that_voice_once(world: World, failed_calls: list[str]) -> None:
    vid = await new_voice(world)
    other = await new_voice(world)
    await make_overdue(world, vid)
    await make_overdue(world, other)
    v = await get_voice(world, vid)
    assert v["status"] == "failed" and v["error"] == "stt_timeout"
    await get_voice(world, vid)  # second read: still failed, no second hook
    assert failed_calls == [vid]  # the other overdue voice was not touched by this read


async def test_claim_skips_overdue_and_fails_it(
    world: World, worker: dict[str, str], failed_calls: list[str]
) -> None:
    late = await new_voice(world)
    ok = await new_voice(world)
    await make_overdue(world, late)
    r = await world.client.post(CLAIM, headers=worker)
    assert r.status_code == 200 and r.json()["voice_id"] == ok
    assert (await world.client.post(CLAIM, headers=worker)).status_code == 204
    assert failed_calls == [late]
    assert (await get_voice(world, late))["error"] == "stt_timeout"


async def test_lease_is_capped_at_deadline(world: World, worker: dict[str, str]) -> None:
    vid = await new_voice(world)
    await sql(
        world.db_url,
        "UPDATE voice_notes SET deadline_at = now() + interval '40 seconds' WHERE id = :v",
        v=vid,
    )
    job = (await world.client.post(CLAIM, headers=worker)).json()
    lease = datetime.fromisoformat(job["lease_expires_at"])
    deadline = datetime.fromisoformat(job["deadline_at"])
    assert lease <= deadline
    assert deadline - datetime.now(UTC) <= timedelta(seconds=40)
    assert timedelta(seconds=35) < lease - datetime.now(UTC)  # not the default 300 s


async def test_claim_exposes_deadline(world: World, worker: dict[str, str]) -> None:
    await new_voice(world)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    deadline = datetime.fromisoformat(job["deadline_at"])
    assert timedelta(seconds=590) < deadline - datetime.now(UTC) <= timedelta(seconds=600)


async def test_backoff_is_capped_at_deadline(world: World, worker: dict[str, str]) -> None:
    vid = await new_voice(world)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    await sql(
        world.db_url,
        "UPDATE voice_notes SET deadline_at = now() + interval '10 seconds' WHERE id = :v",
        v=vid,
    )
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "stt_unavailable", "retryable": True},
    )
    assert r.status_code == 204
    (row,) = await sql(
        world.db_url,
        "SELECT j.status, j.next_attempt_at <= v.deadline_at FROM stt_jobs j "
        "JOIN voice_notes v ON v.id = j.voice_id WHERE v.id = :v",
        v=vid,
    )
    assert row[0] == "queued" and row[1] is True  # 30 s backoff clipped to the deadline


async def test_no_time_left_fails_instead_of_requeue(
    world: World, worker: dict[str, str], failed_calls: list[str]
) -> None:
    vid = await new_voice(world)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    await make_overdue(world, vid)  # deadline passed while the lease is still valid
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "stt_unavailable", "retryable": True},
    )
    assert r.status_code == 204
    v = await get_voice(world, vid)
    assert v["status"] == "failed" and v["error"] == "stt_timeout"
    assert failed_calls == [vid]


async def test_result_failure_fires_failed_hook_once(
    world: World, worker: dict[str, str], failed_calls: list[str]
) -> None:
    vid = await new_voice(world)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "decode_failed", "retryable": False},
    )
    assert r.status_code == 204
    assert failed_calls == [vid]
    assert (await get_voice(world, vid))["error"] == "audio_unreadable"


async def test_lease_expiry_with_attempts_used_fires_failed_hook(
    world: World, worker: dict[str, str], failed_calls: list[str]
) -> None:
    vid = await new_voice(world)
    await sql(
        world.db_url,
        "UPDATE stt_jobs SET status='processing', attempt=3, "
        "lease_expires_at = now() - interval '1 second'",
    )
    await sql(world.db_url, "UPDATE voice_notes SET status='processing'")
    assert (await world.client.post(CLAIM, headers=worker)).status_code == 204
    assert failed_calls == [vid]


# ----------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("error", "retryable", "expected"),
    [
        ("stt_unavailable", True, "stt_unavailable"),
        ("stt_timeout", False, "stt_timeout"),
        ("decode_failed", False, "audio_unreadable"),
        ("bad_command", False, "audio_unreadable"),
        ("audio_unreadable", False, "audio_unreadable"),
        ("too_large", False, "audio_too_large"),
        ("audio_too_large", False, "audio_too_large"),
        ("audio_gone", False, "audio_gone"),
        ("unreachable", True, "stt_unavailable"),
        ("audio_unavailable", True, "stt_unavailable"),
        ("some free text from an engine", True, "stt_unavailable"),
        ("some free text from an engine", False, "audio_unreadable"),
        (None, True, "stt_unavailable"),
        (None, False, "audio_unreadable"),
    ],
)
def test_error_code_mapping(error: str | None, retryable: bool, expected: str) -> None:
    assert map_error(error, retryable) == expected
    assert expected in stt.VOICE_ERRORS


async def test_free_text_never_reaches_voice_error(world: World, worker: dict[str, str]) -> None:
    vid = await new_voice(world)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "Traceback: /secret/path boom", "retryable": False},
    )
    assert r.status_code == 204
    assert (await get_voice(world, vid))["error"] == "audio_unreadable"


# ------------------------------------------------------------------- retryVoice


async def fail_voice(w: World, vid: str, code: str = "stt_timeout") -> None:
    await sql(
        w.db_url,
        "UPDATE voice_notes SET status='failed', error=:c WHERE id = :v",
        c=code,
        v=vid,
    )
    await sql(
        w.db_url,
        "UPDATE stt_jobs SET status='failed', attempt=3, last_error=:c WHERE voice_id = :v",
        c=code,
        v=vid,
    )


async def test_author_can_retry_failed_voice(world: World, worker: dict[str, str]) -> None:
    vid = await new_voice(world)
    await fail_voice(world, vid)
    await make_overdue(world, vid, 3600)
    r = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a2)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "queued" and body["error"] is None
    (row,) = await sql(
        world.db_url,
        "SELECT v.deadline_at - now(), v.retry_count, j.status, j.attempt, j.last_error "
        "FROM voice_notes v JOIN stt_jobs j ON j.voice_id = v.id WHERE v.id = :v",
        v=vid,
    )
    assert timedelta(seconds=590) < row[0] <= timedelta(seconds=600)
    assert row[1:] == (1, "queued", 0, None)
    job = (await world.client.post(CLAIM, headers=worker)).json()
    assert job["voice_id"] == vid and job["attempt"] == 1


async def test_retry_calls_updated_hook(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    vid = await new_voice(world)
    await fail_voice(world, vid)
    seen: list[str] = []
    monkeypatch.setattr(hooks, "on_voice_updated", lambda v: seen.append(v.status.value))
    assert (await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a2)).status_code == 202
    assert seen == ["queued"]


async def test_retry_non_author_and_other_space_get_identical_404(world: World) -> None:
    vid = await new_voice(world)
    await fail_voice(world, vid)
    unknown = await world.client.post(f"/v1/voice/{uuid.uuid4()}/retry", headers=world.a2)
    same_space = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a1)
    other_space = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.b1)
    assert unknown.status_code == same_space.status_code == other_space.status_code == 404

    def norm(r: Any) -> object:
        return {k: v for k, v in r.json().items() if k not in ("request_id", "detail")}

    assert norm(unknown) == norm(same_space) == norm(other_space)
    assert (await get_voice(world, vid))["status"] == "failed"  # untouched


async def test_retry_requires_auth(world: World) -> None:
    vid = await new_voice(world)
    assert (await world.client.post(f"/v1/voice/{vid}/retry")).status_code == 401


@pytest.mark.parametrize("status", ["queued", "processing", "done"])
async def test_retry_non_failed_is_409(world: World, status: str) -> None:
    vid = await new_voice(world)
    await sql(world.db_url, "UPDATE voice_notes SET status = :s WHERE id = :v", s=status, v=vid)
    r = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a2)
    assert r.status_code == 409 and r.json()["code"] == "conflict"


async def test_sixth_retry_is_rejected(world: World) -> None:
    vid = await new_voice(world)
    for n in range(1, 6):
        await fail_voice(world, vid)
        r = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a2)
        assert r.status_code == 202, (n, r.text)
    await fail_voice(world, vid)
    r = await world.client.post(f"/v1/voice/{vid}/retry", headers=world.a2)
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert (await get_voice(world, vid))["status"] == "failed"
