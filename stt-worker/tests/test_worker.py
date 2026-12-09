import asyncio
import json
import logging
import random
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from teamhub_stt.api import ApiClient
from teamhub_stt.config import SecretFileError, Settings
from teamhub_stt.main import JsonFormatter, Worker, backoff_delay
from teamhub_stt.transcriber import TranscribeError, TranscriptResult

TOKEN = "tok-very-secret-123"  # gitleaks:allow (fake test value)
JOB_ID = str(uuid4())
AUDIO_URL = "/media/signed/abc?sig=SIGNATURE123"


def settings(**kw: Any) -> Settings:
    return Settings(ssh_host="stt.example.com", worker_token=SecretStr(TOKEN), **kw)  # type: ignore[call-arg]


def job_body(attempt: int = 1) -> dict[str, Any]:
    return {
        "job_id": JOB_ID,
        "voice_id": str(uuid4()),
        "audio_url": AUDIO_URL,
        "attempt": attempt,
        "lease_expires_at": "2026-11-16T10:00:00Z",
    }


class FakeApi:
    """MockTransport handler recording calls."""

    def __init__(
        self,
        *,
        claims: list[httpx.Response] | None = None,
        audio: httpx.Response | None = None,
        submit_status: int = 204,
    ) -> None:
        self.claims = list(claims or [])
        self.audio = audio or httpx.Response(200, content=b"audio-bytes")
        self.submit_status = submit_status
        self.submitted: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/claim"):
            assert request.headers["X-Worker-Token"] == TOKEN
            return self.claims.pop(0) if self.claims else httpx.Response(204)
        if path.endswith("/result"):
            assert request.headers["X-Worker-Token"] == TOKEN
            self.submitted.append(json.loads(request.content))
            return httpx.Response(self.submit_status)
        assert "X-Worker-Token" not in request.headers  # token never goes to the audio URL
        return self.audio


class FakeTx:
    def __init__(self, result: TranscriptResult | TranscribeError | None = None) -> None:
        self.result = result or TranscriptResult("fa", "متن", 3.2)
        self.calls = 0

    async def transcribe(
        self, audio: bytes, *, budget_s: float = 0, duration_s: float | None = None
    ) -> TranscriptResult:
        self.calls += 1
        self.budget = budget_s
        if isinstance(self.result, TranscribeError):
            raise self.result
        return self.result


def worker(fake: FakeApi, tx: Any, **kw: Any) -> Worker:
    s = settings(**kw)
    api = ApiClient(s.api_base_url, s.worker_token, transport=httpx.MockTransport(fake))
    return Worker(s, api, tx, rng=random.Random(1))


async def test_idle_204_returns_false() -> None:
    fake = FakeApi()
    assert await worker(fake, FakeTx()).run_once() is False


async def test_api_down_returns_none() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    s = settings()
    api = ApiClient(s.api_base_url, s.worker_token, transport=httpx.MockTransport(boom))
    assert await Worker(s, api, FakeTx()).run_once() is None


async def test_done_path() -> None:
    fake = FakeApi(claims=[httpx.Response(200, json=job_body())])
    tx = FakeTx()
    assert await worker(fake, tx).run_once() is True
    assert fake.submitted == [{"status": "done", "transcript": "متن", "duration_seconds": 3.2}]
    assert tx.calls == 1


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("too_large", False),
        ("decode_failed", False),
        ("bad_command", False),
        ("unreachable", True),
        ("timeout", True),
        ("busy", True),
        ("internal", True),
    ],
)
async def test_error_mapping(code: str, retryable: bool) -> None:
    fake = FakeApi(claims=[httpx.Response(200, json=job_body())])
    await worker(fake, FakeTx(TranscribeError(code))).run_once()
    assert fake.submitted == [{"status": "failed", "error": code, "retryable": retryable}]


@pytest.mark.parametrize(("status", "retryable"), [(404, False), (410, False), (503, True)])
async def test_download_errors(status: int, retryable: bool) -> None:
    fake = FakeApi(claims=[httpx.Response(200, json=job_body())], audio=httpx.Response(status))
    tx = FakeTx()
    await worker(fake, tx).run_once()
    assert tx.calls == 0
    assert len(fake.submitted) == 1
    assert fake.submitted[0]["status"] == "failed"
    assert fake.submitted[0]["retryable"] is retryable


async def test_oversized_audio_never_calls_ssh() -> None:
    fake = FakeApi(
        claims=[httpx.Response(200, json=job_body())],
        audio=httpx.Response(200, content=b"x" * 100),
    )
    tx = FakeTx()
    await worker(fake, tx, max_audio_bytes=50).run_once()
    assert tx.calls == 0
    assert fake.submitted == [{"status": "failed", "error": "audio_too_large", "retryable": False}]


async def test_oversized_by_content_length_never_calls_ssh() -> None:
    fake = FakeApi(
        claims=[httpx.Response(200, json=job_body())],
        audio=httpx.Response(200, content=b"x" * 10, headers={"content-length": "999999999"}),
    )
    tx = FakeTx()
    await worker(fake, tx, max_audio_bytes=50).run_once()
    assert tx.calls == 0
    assert fake.submitted[0]["error"] == "audio_too_large"


async def test_submit_failure_does_not_crash() -> None:
    fake = FakeApi(claims=[httpx.Response(200, json=job_body())], submit_status=409)
    assert await worker(fake, FakeTx()).run_once() is True


def test_backoff_grows_to_cap_with_jitter() -> None:
    rng = random.Random(0)
    delays = [backoff_delay(5, 60, n, rng) for n in range(10)]
    assert all(2.5 <= d <= 5 for d in delays[:1])
    assert all(d <= 60 for d in delays)
    assert max(delays[6:]) > 30  # reached the cap region
    assert min(delays[6:]) >= 30


async def test_loop_idle_backoff_then_stop() -> None:
    fake = FakeApi()
    sleeps: list[float] = []
    w: Worker

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 4:
            w.stop()
        await asyncio.sleep(0)

    s = settings()
    api = ApiClient(s.api_base_url, s.worker_token, transport=httpx.MockTransport(fake))
    w = Worker(s, api, FakeTx(), sleep=fake_sleep, rng=random.Random(1))
    await asyncio.wait_for(w.run(), 5)
    assert len(sleeps) == 4
    assert sleeps[0] <= 5
    assert sleeps[3] > sleeps[0]  # backing off
    assert all(d <= 60 for d in sleeps)


async def test_loop_resets_backoff_after_job() -> None:
    fake = FakeApi(claims=[httpx.Response(204), httpx.Response(200, json=job_body())])
    sleeps: list[float] = []
    w: Worker

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 2:
            w.stop()
        await asyncio.sleep(0)

    s = settings()
    api = ApiClient(s.api_base_url, s.worker_token, transport=httpx.MockTransport(fake))
    w = Worker(s, api, FakeTx(), sleep=fake_sleep, rng=random.Random(1))
    await asyncio.wait_for(w.run(), 5)
    assert len(fake.submitted) == 1
    assert len(sleeps) == 2
    assert sleeps[1] <= 5  # idle counter reset by the processed job


async def test_sigterm_mid_job_posts_nothing() -> None:
    fake = FakeApi(claims=[httpx.Response(200, json=job_body())])
    started = asyncio.Event()

    class SlowTx:
        async def transcribe(
            self, audio: bytes, *, budget_s: float, duration_s: float | None
        ) -> TranscriptResult:
            started.set()
            await asyncio.sleep(60)
            raise AssertionError("not reached")

    w = worker(fake, SlowTx())
    task = asyncio.create_task(w.run())
    await asyncio.wait_for(started.wait(), 5)
    w.stop()
    await asyncio.wait_for(task, 5)
    assert fake.submitted == []


async def test_token_and_secrets_never_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeApi(
        claims=[httpx.Response(200, json=job_body()), httpx.Response(200, json=job_body())]
    )
    w = worker(fake, FakeTx())
    await w.run_once()
    w2 = worker(
        FakeApi(claims=[httpx.Response(200, json=job_body())]), FakeTx(TranscribeError("busy"))
    )
    await w2.run_once()
    fmt = JsonFormatter()
    text = "\n".join(fmt.format(r) for r in caplog.records)
    assert JOB_ID in text
    for forbidden in (TOKEN, "SIGNATURE123", "audio-bytes", "متن"):  # gitleaks:allow
        assert forbidden not in text
    assert "duration_ms" in text


def test_settings_reads_token_file_and_hides_it(tmp_path: Path) -> None:
    f = tmp_path / "tok"
    f.write_text(f"{TOKEN}\n")
    s = Settings(ssh_host="h", worker_token_file=f)  # type: ignore[call-arg]
    assert s.worker_token.get_secret_value() == TOKEN
    assert TOKEN not in repr(s)
    assert s.ssh_port == 22
    assert s.ssh_user == "transcribe"
    assert s.max_audio_bytes == 10 * 1024 * 1024


def test_settings_missing_token_file_error_has_no_value(tmp_path: Path) -> None:
    with pytest.raises(SecretFileError) as ei:
        Settings(ssh_host="h", worker_token_file=tmp_path / "nope")  # type: ignore[call-arg]
    assert "nope" not in str(ei.value)
