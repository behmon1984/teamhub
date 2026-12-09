"""Worker loop: claim -> download -> transcribe over SSH -> post result."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from teamhub_stt.api import ApiClient, ApiError, AudioError, AudioTooLargeError, SttJob
from teamhub_stt.config import Settings
from teamhub_stt.engines import EngineChain, LocalEngine, local_model_ready
from teamhub_stt.transcriber import SshTranscriber, TranscribeError, Transcriber

log = logging.getLogger("teamhub_stt")

# Time reserved before the API deadline for posting the result.
DEADLINE_MARGIN_SECONDS = 10.0

_EXTRA_FIELDS = (
    "job_id",
    "attempt",
    "outcome",
    "duration_ms",
    "error",
    "retryable",
    "delay_s",
    "engine",
    "state",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "msg": record.getMessage(),
        }
        for key in _EXTRA_FIELDS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level.upper(), handlers=[handler], force=True)
    # httpx logs full request URLs at INFO; audio URLs are signed, so keep them out.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def backoff_delay(base: float, cap: float, failures: int, rng: random.Random) -> float:
    """Exponential backoff from ``base`` up to ``cap`` with 50-100% jitter."""
    ceiling = min(cap, base * (2 ** min(failures, 16)))
    return float(ceiling * rng.uniform(0.5, 1.0))


class Worker:
    def __init__(
        self,
        settings: Settings,
        api: ApiClient,
        transcriber: Transcriber,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._s = settings
        self._api = api
        self._tx = transcriber
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 - jitter only
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self) -> bool | None:
        """Handles one claim. True: a job was processed; False: idle; None: API problem."""
        try:
            job = await self._api.claim()
        except ApiError as exc:
            log.warning("claim failed", extra={"outcome": "api_error", "error": str(exc)})
            return None
        if job is None:
            return False
        await self._process(job)
        return True

    def _budget(self, job: SttJob) -> float:
        """Seconds usable for this job: the API deadline minus a margin to post the result."""
        if job.deadline_at is None:
            return self._s.ssh_timeout_seconds
        return (job.deadline_at - datetime.now(UTC)).total_seconds() - DEADLINE_MARGIN_SECONDS

    async def _process(self, job: SttJob) -> None:
        started = time.monotonic()
        outcome: dict[str, Any]
        try:
            if self._budget(job) <= 0:  # nothing left: do not even download
                raise TranscribeError("stt_timeout")
            audio = await self._api.download(job.audio_url, self._s.max_audio_bytes)
            result = await self._tx.transcribe(
                audio, budget_s=self._budget(job), duration_s=job.duration_seconds
            )
            outcome = {"status": "done", "transcript": result.text}
            if result.duration_s is not None:
                outcome["duration_seconds"] = result.duration_s
            label, retryable, code = "done", None, None
        except AudioTooLargeError:
            outcome = {"status": "failed", "error": "audio_too_large", "retryable": False}
            label, retryable, code = "failed", False, "audio_too_large"
        except AudioError as exc:
            outcome = {"status": "failed", "error": exc.code, "retryable": exc.retryable}
            label, retryable, code = "failed", exc.retryable, exc.code
        except TranscribeError as exc:
            outcome = {"status": "failed", "error": exc.code, "retryable": exc.retryable}
            label, retryable, code = "failed", exc.retryable, exc.code

        try:
            await self._api.submit(job.job_id, **outcome)
            posted = "posted"
        except ApiError as exc:
            # Lease expiry returns the job to the queue; nothing else to do here.
            posted = f"post_failed:{exc.status}"
        log.info(
            "job processed",
            extra={
                "job_id": str(job.job_id),
                "attempt": job.attempt,
                "outcome": label if posted == "posted" else f"{label}/{posted}",
                "duration_ms": int((time.monotonic() - started) * 1000),
                "error": code,
                "retryable": retryable,
            },
        )

    async def run(self) -> None:
        idle = 0
        while not self._stop.is_set():
            task = asyncio.ensure_future(self.run_once())
            stopper = asyncio.ensure_future(self._stop.wait())
            await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if not task.done():
                # SIGTERM mid-job: abandon it. Nothing is posted; lease expiry requeues it.
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                log.info("shutdown: current job abandoned", extra={"outcome": "abandoned"})
                return
            try:
                handled = task.result()
            except Exception as exc:
                log.error(
                    "unexpected error", extra={"outcome": "error", "error": type(exc).__name__}
                )
                handled = False
            if handled:
                idle = 0
                continue
            delay = backoff_delay(
                self._s.poll_interval_seconds, self._s.max_backoff_seconds, idle, self._rng
            )
            idle += 1
            log.debug("idle", extra={"delay_s": round(delay, 2)})
            sleeper = asyncio.ensure_future(self._sleep(delay))
            stopper = asyncio.ensure_future(self._stop.wait())
            await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
            sleeper.cancel()
            stopper.cancel()


def build_chain(settings: Settings) -> EngineChain:
    """Remote host over SSH, then the local engine when its model is present (else one warning)."""
    remote = SshTranscriber(
        host=settings.ssh_host,
        port=settings.ssh_port,
        user=settings.ssh_user,
        key=settings.ssh_key,
        known_hosts=settings.known_hosts,
        lang=settings.lang,
        timeout=settings.ssh_timeout_seconds,
    )
    local: LocalEngine | None = None
    if settings.local_model_dir is not None and local_model_ready(settings.local_model_dir):
        local = LocalEngine(
            model_dir=settings.local_model_dir,
            threads=settings.local_threads,
            lang=settings.lang,
            timeout=settings.ssh_timeout_seconds,
        )
        log.info("local engine enabled", extra={"engine": "local", "state": "enabled"})
    else:
        log.warning(
            "local engine disabled: no model (set TEAMHUB_STT_LOCAL_MODEL_DIR to a directory "
            "with model.bin); the remote host is the only engine",
            extra={"engine": "local", "state": "disabled"},
        )
    return EngineChain(remote, local, cooldown_seconds=settings.remote_cooldown_seconds)


async def _amain() -> int:
    settings = Settings()
    setup_logging(settings.log_level)
    api = ApiClient(
        settings.api_base_url,
        settings.worker_token,
        timeout=settings.request_timeout_seconds,
        download_timeout=settings.download_timeout_seconds,
    )
    worker = Worker(settings, api, build_chain(settings))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stop)
    log.info("worker started", extra={"outcome": "started"})
    try:
        await worker.run()
    finally:
        await api.aclose()
    log.info("worker stopped", extra={"outcome": "stopped"})
    return 0


def main() -> int:
    return asyncio.run(_amain())
