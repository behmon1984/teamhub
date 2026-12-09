from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from media_helpers import sql, upload_voice, wav_bytes
from tenancy_helpers import World

from app.media import hooks

CLAIM = "/v1/internal/stt/jobs/claim"


def result_url(job_id: str) -> str:
    return f"/v1/internal/stt/jobs/{job_id}/result"


async def new_voice(w: World, **kw: object) -> str:
    r = await upload_voice(w.client, w.a2, wav_bytes(), space_id=w.space_a)
    assert r.status_code == 202
    return str(r.json()["id"])


async def claim(w: World, worker: dict[str, str]) -> httpx.Response:
    return await w.client.post(CLAIM, headers=worker)


async def job_row(
    w: World, voice_id: str
) -> tuple[str, int, datetime | None, datetime, str | None]:
    rows = await sql(
        w.db_url,
        "SELECT status, attempt, lease_expires_at, next_attempt_at, last_error "
        "FROM stt_jobs WHERE voice_id = :v",
        v=voice_id,
    )
    return rows[0]  # type: ignore[no-any-return]


async def voice_status(w: World, voice_id: str) -> dict[str, object]:
    r = await w.client.get(f"/v1/voice/{voice_id}", headers=w.a2)
    return r.json()  # type: ignore[no-any-return]


# ---------------------------------------------------------------- authentication


async def test_worker_token_required_and_responses_identical(world: World) -> None:
    await new_voice(world)
    missing = await world.client.post(CLAIM)
    bad = await world.client.post(CLAIM, headers={"X-Worker-Token": "wrong-token"})
    empty = await world.client.post(CLAIM, headers={"X-Worker-Token": ""})
    assert missing.status_code == bad.status_code == empty.status_code == 401

    def norm(r: httpx.Response) -> object:
        return {k: v for k, v in r.json().items() if k != "request_id"}

    assert norm(missing) == norm(bad) == norm(empty)
    assert missing.headers.get("www-authenticate") == bad.headers.get("www-authenticate")


async def test_user_jwt_never_works_on_internal_api(world: World) -> None:
    await new_voice(world)
    for who in (world.a2, world.admin):
        assert (await world.client.post(CLAIM, headers=who)).status_code == 401
        bearer = who["Authorization"].removeprefix("Bearer ")
        r = await world.client.post(CLAIM, headers={"X-Worker-Token": bearer})
        assert r.status_code == 401
        r = await world.client.post(
            result_url(str(uuid.uuid4())), headers=who, json={"status": "failed"}
        )
        assert r.status_code == 401
    # a worker token is not a user credential either
    r = await world.client.get(
        "/v1/me", headers={"Authorization": "Bearer worker-token-for-tests-0123456789"}
    )
    assert r.status_code == 401


async def test_unconfigured_worker_token_rejects_everything(
    world: World, worker: dict[str, str]
) -> None:
    world.client.app.state.settings = world.client.app.state.settings.model_copy(  # type: ignore[attr-defined]
        update={"stt_worker_token": None}
    )
    assert (await claim(world, worker)).status_code == 401
    assert (await world.client.post(CLAIM, headers={"X-Worker-Token": ""})).status_code == 401


# ------------------------------------------------------------------- claim/lease


async def test_claim_empty_queue_is_204(world: World, worker: dict[str, str]) -> None:
    assert (await claim(world, worker)).status_code == 204


async def test_claim_leases_oldest_job(world: World, worker: dict[str, str]) -> None:
    first = await new_voice(world)
    second = await new_voice(world)
    r = await claim(world, worker)
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["voice_id"] == first and job["attempt"] == 1
    assert set(job) >= {"job_id", "voice_id", "audio_url", "attempt", "lease_expires_at"}
    lease = datetime.fromisoformat(job["lease_expires_at"])
    assert timedelta(seconds=290) < lease - datetime.now(UTC) <= timedelta(seconds=300)
    assert (await voice_status(world, first))["status"] == "processing"
    assert (await voice_status(world, second))["status"] == "queued"
    # the worker streams audio from the short-lived URL with no user credentials
    audio = await world.client.get(job["audio_url"])
    assert audio.status_code == 200 and audio.content == wav_bytes()
    # the leased job is not handed out again; the next claim gets the other one
    nxt = await claim(world, worker)
    assert nxt.json()["voice_id"] == second
    assert (await claim(world, worker)).status_code == 204


async def test_expired_lease_returns_job_to_queue(world: World, worker: dict[str, str]) -> None:
    vid = await new_voice(world)
    job = (await claim(world, worker)).json()
    assert (await claim(world, worker)).status_code == 204
    await sql(
        world.db_url,
        "UPDATE stt_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :i",
        i=job["job_id"],
    )
    again = await claim(world, worker)
    assert again.status_code == 200
    assert again.json()["job_id"] == job["job_id"] and again.json()["attempt"] == 2
    assert (await voice_status(world, vid))["status"] == "processing"
    # the late result from the first (expired) lease holder is refused only if the lease is gone
    assert (await job_row(world, vid))[1] == 2


async def test_lease_expiry_after_last_attempt_fails_the_job(
    world: World, worker: dict[str, str]
) -> None:
    vid = await new_voice(world)
    await sql(
        world.db_url,
        "UPDATE stt_jobs SET status='processing', attempt=3, "
        "lease_expires_at = now() - interval '1 second'",
    )
    await sql(world.db_url, "UPDATE voice_notes SET status='processing'")
    assert (await claim(world, worker)).status_code == 204
    v = await voice_status(world, vid)
    assert v["status"] == "failed" and v["error"] == "stt_timeout"
    assert (await job_row(world, vid))[0] == "failed"


# ------------------------------------------------------------------------ result


async def test_result_done_saves_transcript_and_duration(
    world: World, worker: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = await new_voice(world)
    job = (await claim(world, worker)).json()
    seen: list[str] = []
    monkeypatch.setattr(hooks, "on_voice_updated", lambda v: seen.append(v.status.value))
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "done", "transcript": "سلام دنیا", "duration_seconds": 12.5},
    )
    assert r.status_code == 204
    v = await voice_status(world, vid)
    assert v["status"] == "done" and v["transcript"] == "سلام دنیا"
    assert v["duration_seconds"] == 12.5 and v["error"] is None
    assert seen == ["done"]
    # a finished job cannot be reported twice
    again = await world.client.post(
        result_url(job["job_id"]), headers=worker, json={"status": "done", "transcript": "x"}
    )
    assert again.status_code == 409
    assert (await claim(world, worker)).status_code == 204


async def test_done_without_transcript_is_400(world: World, worker: dict[str, str]) -> None:
    await new_voice(world)
    job = (await claim(world, worker)).json()
    r = await world.client.post(result_url(job["job_id"]), headers=worker, json={"status": "done"})
    assert r.status_code == 400
    r = await world.client.post(
        result_url(job["job_id"]), headers=worker, json={"status": "done", "transcript": "  "}
    )
    assert r.status_code == 400
    r = await world.client.post(result_url(job["job_id"]), headers=worker, json={"status": "weird"})
    assert r.status_code == 422


async def test_retryable_failure_backoff_and_max_attempts(
    world: World, worker: dict[str, str]
) -> None:
    vid = await new_voice(world)
    expected_delays = [30, 120]
    for attempt, delay in enumerate(expected_delays, start=1):
        job = (await claim(world, worker)).json()
        assert job["attempt"] == attempt
        before = datetime.now(UTC)
        r = await world.client.post(
            result_url(job["job_id"]),
            headers=worker,
            json={"status": "failed", "error": "ssh timeout", "retryable": True},
        )
        assert r.status_code == 204
        status, _, lease, next_at, last_error = await job_row(world, vid)
        assert status == "queued" and lease is None and last_error == "stt_unavailable"
        assert timedelta(seconds=delay - 2) < next_at - before <= timedelta(seconds=delay + 5), (
            attempt,
            next_at - before,
        )
        assert (await voice_status(world, vid))["status"] == "queued"
        # not due yet: nothing to claim until the backoff has passed
        assert (await claim(world, worker)).status_code == 204
        await sql(world.db_url, "UPDATE stt_jobs SET next_attempt_at = now() - interval '1 second'")
    job = (await claim(world, worker)).json()
    assert job["attempt"] == 3
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "still broken", "retryable": True},
    )
    assert r.status_code == 204
    v = await voice_status(world, vid)
    assert v["status"] == "failed" and v["error"] == "stt_unavailable"
    assert (await job_row(world, vid))[0] == "failed"
    await sql(world.db_url, "UPDATE stt_jobs SET next_attempt_at = now() - interval '1 hour'")
    assert (await claim(world, worker)).status_code == 204  # failed jobs are not re-leased


async def test_third_backoff_is_ten_minutes(world: World, worker: dict[str, str]) -> None:
    from app.media.stt import BACKOFF_SECONDS

    assert BACKOFF_SECONDS == (30, 120, 600)


async def test_non_retryable_failure_fails_immediately(
    world: World, worker: dict[str, str]
) -> None:
    vid = await new_voice(world)
    job = (await claim(world, worker)).json()
    r = await world.client.post(
        result_url(job["job_id"]),
        headers=worker,
        json={"status": "failed", "error": "unreadable audio", "retryable": False},
    )
    assert r.status_code == 204
    v = await voice_status(world, vid)
    assert v["status"] == "failed" and v["error"] == "audio_unreadable"
    assert (await job_row(world, vid))[1] == 1


async def test_result_unknown_job_404_and_expired_lease_409(
    world: World, worker: dict[str, str]
) -> None:
    r = await world.client.post(
        result_url(str(uuid.uuid4())), headers=worker, json={"status": "failed"}
    )
    assert r.status_code == 404
    vid = await new_voice(world)
    # not yet claimed (still queued) -> conflict
    job_id = (await sql(world.db_url, "SELECT id FROM stt_jobs"))[0][0]
    r = await world.client.post(
        result_url(str(job_id)), headers=worker, json={"status": "done", "transcript": "x"}
    )
    assert r.status_code == 409
    job = (await claim(world, worker)).json()
    await sql(
        world.db_url,
        "UPDATE stt_jobs SET lease_expires_at = now() - interval '1 second'",
    )
    r = await world.client.post(
        result_url(job["job_id"]), headers=worker, json={"status": "done", "transcript": "late"}
    )
    assert r.status_code == 409
    v = await voice_status(world, vid)
    assert v["transcript"] is None and v["status"] == "processing"


# ------------------------------------------------------------------- concurrency


async def test_concurrent_claims_never_return_the_same_job(
    world: World, worker: dict[str, str]
) -> None:
    await new_voice(world)
    results = await asyncio.gather(*(claim(world, worker) for _ in range(6)))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 204, 204, 204, 204, 204]

    for _ in range(4):
        await new_voice(world)
    results = await asyncio.gather(*(claim(world, worker) for _ in range(8)))
    ok = [r.json()["job_id"] for r in results if r.status_code == 200]
    assert len(ok) == 4 and len(set(ok)) == 4
    assert sorted(r.status_code for r in results).count(204) == 4
