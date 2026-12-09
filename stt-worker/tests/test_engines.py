import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from teamhub_stt.api import ApiClient
from teamhub_stt.config import Settings
from teamhub_stt.engines import EngineChain, LocalEngine, local_model_ready
from teamhub_stt.main import Worker, build_chain
from teamhub_stt.transcriber import SshTranscriber, TranscribeError, TranscriptResult

REMOTE_OK = TranscriptResult("fa", "from-remote", 2.0)
LOCAL_OK = TranscriptResult("fa", "from-local", 2.0)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeEngine:
    def __init__(self, *outcomes: TranscriptResult | TranscribeError) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[float | None] = []

    async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult:
        self.calls.append(limit_s)
        out = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(out, TranscribeError):
            raise out
        return out


def chain(
    remote: FakeEngine, local: FakeEngine | None, clock: Clock | None = None, cooldown: float = 300
) -> EngineChain:
    return EngineChain(remote, local, cooldown_seconds=cooldown, clock=clock or Clock())


async def run(c: EngineChain, budget: float = 500, duration: float | None = 10) -> Any:
    return await c.transcribe(b"audio", budget_s=budget, duration_s=duration)


async def test_remote_ok_never_calls_local() -> None:
    remote, local = FakeEngine(REMOTE_OK), FakeEngine(LOCAL_OK)
    assert (await run(chain(remote, local))).text == "from-remote"
    assert local.calls == []


def test_remote_timeout_is_min_of_budget_and_scaled_duration() -> None:
    assert EngineChain.remote_timeout(500, 10) == 90  # 60 + 3 x 10
    assert EngineChain.remote_timeout(50, 10) == 50  # budget wins
    assert EngineChain.remote_timeout(1000, None) == 300  # unknown duration
    assert EngineChain.remote_timeout(1000, 0) == 300


async def test_remote_gets_scaled_timeout() -> None:
    remote = FakeEngine(REMOTE_OK)
    await run(chain(remote, None), budget=500, duration=10)
    assert remote.calls == [90]


async def test_unreachable_falls_back_in_same_job_and_opens_breaker() -> None:
    remote, local = FakeEngine(TranscribeError("unreachable")), FakeEngine(LOCAL_OK)
    c = chain(remote, local)
    assert (await run(c)).text == "from-local"
    assert len(remote.calls) == 1 and len(local.calls) == 1
    assert c.remote_open
    # next job: remote is skipped entirely (nothing spawned), local serves it
    assert (await run(c)).text == "from-local"
    assert len(remote.calls) == 1 and len(local.calls) == 2


async def test_breaker_closes_after_cooldown() -> None:
    clock = Clock()
    remote = FakeEngine(TranscribeError("unreachable"), REMOTE_OK)
    local = FakeEngine(LOCAL_OK)
    c = chain(remote, local, clock, cooldown=300)
    await run(c)
    clock.now += 299
    assert c.remote_open
    await run(c)
    assert len(remote.calls) == 1
    clock.now += 2  # cooldown over: remote is tried again and wins
    assert not c.remote_open
    assert (await run(c)).text == "from-remote"
    assert len(remote.calls) == 2
    assert (await run(c)).text == "from-remote"  # breaker stayed closed


async def test_breaker_reopens_if_remote_still_down_after_cooldown() -> None:
    clock = Clock()
    remote, local = FakeEngine(TranscribeError("unreachable")), FakeEngine(LOCAL_OK)
    c = chain(remote, local, clock, cooldown=300)
    await run(c)
    clock.now += 301
    await run(c)
    assert len(remote.calls) == 2 and c.remote_open


@pytest.mark.parametrize("code", ["timeout", "busy", "internal"])
async def test_other_remote_errors_fall_back_without_opening_breaker(code: str) -> None:
    remote, local = FakeEngine(TranscribeError(code)), FakeEngine(LOCAL_OK)
    c = chain(remote, local)
    assert (await run(c)).text == "from-local"
    assert not c.remote_open


@pytest.mark.parametrize("code", ["decode_failed", "too_large", "bad_command"])
async def test_final_remote_errors_skip_local(code: str) -> None:
    remote, local = FakeEngine(TranscribeError(code)), FakeEngine(LOCAL_OK)
    with pytest.raises(TranscribeError) as ei:
        await run(chain(remote, local))
    assert ei.value.code == code and not ei.value.retryable
    assert local.calls == []


async def test_final_local_error_is_final() -> None:
    remote, local = (
        FakeEngine(TranscribeError("busy")),
        FakeEngine(TranscribeError("decode_failed")),
    )
    with pytest.raises(TranscribeError) as ei:
        await run(chain(remote, local))
    assert ei.value.code == "decode_failed" and not ei.value.retryable


async def test_both_fail_is_stt_unavailable_retryable() -> None:
    remote = FakeEngine(TranscribeError("unreachable"))
    local = FakeEngine(TranscribeError("internal"))
    with pytest.raises(TranscribeError) as ei:
        await run(chain(remote, local))
    assert ei.value.code == "stt_unavailable" and ei.value.retryable


async def test_local_disabled_remote_failure_is_stt_unavailable() -> None:
    with pytest.raises(TranscribeError) as ei:
        await run(chain(FakeEngine(TranscribeError("timeout")), None))
    assert ei.value.code == "stt_unavailable" and ei.value.retryable


async def test_open_breaker_without_local_still_tries_remote() -> None:
    remote = FakeEngine(TranscribeError("unreachable"), REMOTE_OK)
    c = chain(remote, None)
    with pytest.raises(TranscribeError):
        await run(c)
    assert (await run(c)).text == "from-remote"


@pytest.mark.parametrize("budget", [0, -5])
async def test_exhausted_budget_is_stt_timeout_and_spawns_nothing(budget: float) -> None:
    remote, local = FakeEngine(REMOTE_OK), FakeEngine(LOCAL_OK)
    with pytest.raises(TranscribeError) as ei:
        await run(chain(remote, local), budget=budget)
    assert ei.value.code == "stt_timeout" and not ei.value.retryable
    assert remote.calls == [] and local.calls == []


async def test_local_gets_the_remaining_budget() -> None:
    clock = Clock()

    class SlowRemote(FakeEngine):
        async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult:
            clock.now += 40
            raise TranscribeError("timeout")

    local = FakeEngine(LOCAL_OK)
    await run(chain(SlowRemote(REMOTE_OK), local, clock), budget=100)
    assert local.calls == [60]


async def test_budget_gone_after_remote_means_stt_timeout() -> None:
    clock = Clock()

    class SlowRemote(FakeEngine):
        async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult:
            clock.now += 100
            raise TranscribeError("timeout")

    local = FakeEngine(LOCAL_OK)
    with pytest.raises(TranscribeError) as ei:
        await run(chain(SlowRemote(REMOTE_OK), local, clock), budget=100)
    assert ei.value.code == "stt_timeout"
    assert local.calls == []


async def test_breaker_state_changes_are_logged_without_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    clock = Clock()
    remote = FakeEngine(TranscribeError("unreachable"), REMOTE_OK)
    c = chain(remote, FakeEngine(LOCAL_OK), clock)
    await run(c)
    clock.now += 301
    await run(c)
    states = [getattr(r, "state", None) for r in caplog.records if hasattr(r, "state")]
    assert "open" in states and "closed" in states
    assert "from-local" not in caplog.text and "from-remote" not in caplog.text


# ---------------------------------------------------------------- worker + settings


def settings(**kw: Any) -> Settings:
    return Settings(ssh_host="stt.example.com", worker_token=SecretStr("tok"), **kw)  # type: ignore[call-arg]


def job_body(deadline_in: float | None, duration: float | None = 5.0) -> dict[str, Any]:
    body: dict[str, Any] = {
        "job_id": str(uuid4()),
        "voice_id": str(uuid4()),
        "audio_url": "/media/x?sig=y",
        "attempt": 1,
        "duration_seconds": duration,
        "lease_expires_at": "2026-11-16T10:00:00Z",
    }
    if deadline_in is not None:
        body["deadline_at"] = (datetime.now(UTC) + timedelta(seconds=deadline_in)).isoformat()
    return body


class Recorder:
    def __init__(self, claim: dict[str, Any]) -> None:
        self.claim = claim
        self.submitted: list[dict[str, Any]] = []
        self.downloads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json

        if request.url.path.endswith("/claim"):
            return httpx.Response(200, json=self.claim)
        if request.url.path.endswith("/result"):
            self.submitted.append(json.loads(request.content))
            return httpx.Response(204)
        self.downloads += 1
        return httpx.Response(200, content=b"audio")


def make_worker(rec: Recorder, tx: Any) -> Worker:
    s = settings()
    api = ApiClient(s.api_base_url, s.worker_token, transport=httpx.MockTransport(rec))
    return Worker(s, api, tx)


async def test_budget_exhausted_posts_stt_timeout_without_spawning_or_downloading() -> None:
    rec = Recorder(job_body(deadline_in=5))  # 5 s left < 10 s margin
    remote, local = FakeEngine(REMOTE_OK), FakeEngine(LOCAL_OK)
    await make_worker(rec, chain(remote, local)).run_once()
    assert rec.submitted == [{"status": "failed", "error": "stt_timeout", "retryable": False}]
    assert rec.downloads == 0
    assert remote.calls == [] and local.calls == []


async def test_worker_passes_budget_and_duration_to_chain() -> None:
    rec = Recorder(job_body(deadline_in=100, duration=10))
    remote = FakeEngine(REMOTE_OK)
    await make_worker(rec, chain(remote, None)).run_once()
    assert rec.submitted[0]["status"] == "done"
    (timeout,) = remote.calls
    assert timeout is not None and 80 < timeout <= 90  # min(~90 budget, 60 + 3 x 10)


async def test_worker_remote_down_local_ok_posts_done() -> None:
    rec = Recorder(job_body(deadline_in=300))
    remote, local = FakeEngine(TranscribeError("unreachable")), FakeEngine(LOCAL_OK)
    await make_worker(rec, chain(remote, local)).run_once()
    assert rec.submitted == [
        {"status": "done", "transcript": "from-local", "duration_seconds": 2.0}
    ]


async def test_worker_both_fail_posts_stt_unavailable_retryable() -> None:
    rec = Recorder(job_body(deadline_in=300))
    remote, local = FakeEngine(TranscribeError("unreachable")), FakeEngine(TranscribeError("busy"))
    await make_worker(rec, chain(remote, local)).run_once()
    assert rec.submitted == [{"status": "failed", "error": "stt_unavailable", "retryable": True}]


async def test_worker_remote_decode_failed_posts_final_without_local() -> None:
    rec = Recorder(job_body(deadline_in=300))
    remote, local = FakeEngine(TranscribeError("decode_failed")), FakeEngine(LOCAL_OK)
    await make_worker(rec, chain(remote, local)).run_once()
    assert rec.submitted == [{"status": "failed", "error": "decode_failed", "retryable": False}]
    assert local.calls == []


async def test_job_without_deadline_still_works() -> None:
    rec = Recorder(job_body(deadline_in=None))
    await make_worker(rec, chain(FakeEngine(REMOTE_OK), None)).run_once()
    assert rec.submitted[0]["status"] == "done"


def test_local_disabled_when_model_dir_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="teamhub_stt")
    c = build_chain(settings(local_model_dir=tmp_path / "nope"))
    assert c._local is None
    assert sum("local engine disabled" in r.getMessage() for r in caplog.records) == 1
    # a directory without model.bin is still disabled
    (tmp_path / "empty").mkdir()
    assert not local_model_ready(tmp_path / "empty")
    assert build_chain(settings(local_model_dir=tmp_path / "empty"))._local is None
    assert build_chain(settings())._local is None  # not configured at all


def test_local_enabled_when_model_bin_present(tmp_path: Path) -> None:
    (tmp_path / "model.bin").write_bytes(b"x")
    assert local_model_ready(tmp_path)
    c = build_chain(settings(local_model_dir=tmp_path, local_threads=3, remote_cooldown_seconds=7))
    assert isinstance(c._local, LocalEngine)
    assert c._cooldown == 7
    assert c._local.env()["TEAMHUB_STT_LOCAL_THREADS"] == "3"


def test_settings_defaults_for_fallback() -> None:
    s = settings()
    assert s.local_model_dir is None and s.local_threads == 2 and s.remote_cooldown_seconds == 300


def test_local_engine_subprocess_env_has_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMHUB_STT_WORKER_TOKEN", "s3cret")
    monkeypatch.setenv("TEAMHUB_STT_WORKER_TOKEN_FILE", "/x")
    e = LocalEngine(model_dir=Path("/m"), threads=2, lang="fa", timeout=5)
    env = e.env()
    assert env["SSH_ORIGINAL_COMMAND"] == "transcribe lang=fa"
    assert "s3cret" not in " ".join(env.values())
    assert set(env) == {
        "PATH",
        "LANG",
        "SSH_ORIGINAL_COMMAND",
        "TEAMHUB_STT_LOCAL_MODEL_DIR",
        "TEAMHUB_STT_LOCAL_THREADS",
    }
    assert e.argv()[1:] == ["-m", "teamhub_stt.local_engine"]


async def test_local_engine_runs_protocol_through_subprocess(tmp_path: Path) -> None:
    """End to end through run_protocol with a stand-in interpreter (no faster-whisper)."""
    fake = tmp_path / "fake-python"
    fake.write_text(
        '#!/bin/sh\ncat >/dev/null; echo \'{"ok": true, "language": "fa", "text": "hi", '
        '"duration_s": 1.0}\'\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    e = LocalEngine(model_dir=tmp_path, threads=1, lang="fa", timeout=5, python=str(fake))
    assert (await e.transcribe(b"audio")).text == "hi"
    assert os.environ.get("TEAMHUB_STT_LOCAL_MODEL_DIR") is None


async def test_ssh_transcriber_accepts_per_call_timeout(tmp_path: Path) -> None:
    sh = tmp_path / "fake-ssh"
    sh.write_text("#!/bin/sh\nexec sleep 30\n")
    sh.chmod(sh.stat().st_mode | stat.S_IXUSR)
    tx = SshTranscriber(
        host="h",
        port=1,
        user="u",
        key=tmp_path / "k",
        known_hosts=tmp_path / "kh",
        lang="fa",
        ssh=str(sh),
        timeout=60,
    )
    with pytest.raises(TranscribeError) as ei:
        await tx.transcribe(b"a", limit_s=0.3)
    assert ei.value.code == "timeout"
