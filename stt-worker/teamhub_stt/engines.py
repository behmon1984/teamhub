"""Engine chain: the remote host over SSH first, the local faster-whisper subprocess as fallback.

Policy (ADR-0003, amended 2026-11-16): every call gets a time budget derived from the voice
note's API-side deadline. The remote engine is tried first with a duration-scaled timeout; if it is
unreachable / times out / is busy / errors, the local engine runs immediately with whatever
budget is left. A circuit breaker skips remote for a cooldown after ``unreachable``. Final errors
(the audio is bad) are never retried on another engine. Nothing here logs audio or text.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from teamhub_stt.transcriber import (
    FINAL,
    Engine,
    TranscribeError,
    TranscriptResult,
    run_protocol,
)

log = logging.getLogger("teamhub_stt")

REMOTE_BASE_TIMEOUT = 60.0
REMOTE_PER_AUDIO_SECOND = 3.0
REMOTE_UNKNOWN_DURATION_TIMEOUT = 300.0
REMOTE_FALLBACK_CODES = frozenset({"unreachable", "timeout", "busy", "internal"})


class LocalEngine:
    """Runs ``python -m teamhub_stt.local_engine`` speaking the transcribe-stdin protocol."""

    def __init__(
        self,
        *,
        model_dir: Path,
        threads: int,
        lang: str,
        timeout: float,
        python: str = sys.executable,
    ) -> None:
        self._model_dir = model_dir
        self._threads = threads
        self._lang = lang
        self._timeout = timeout
        self._python = python
        # `python -m teamhub_stt.local_engine` must find this package whatever the worker's cwd.
        self._cwd = str(Path(__file__).resolve().parent.parent)

    def argv(self) -> list[str]:
        return [self._python, "-m", "teamhub_stt.local_engine"]

    def env(self) -> dict[str, str]:
        # No worker token / API URL: only what the engine needs.
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "SSH_ORIGINAL_COMMAND": f"transcribe lang={self._lang}",
            "TEAMHUB_STT_LOCAL_MODEL_DIR": str(self._model_dir),
            "TEAMHUB_STT_LOCAL_THREADS": str(self._threads),
        }

    async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult:
        return await run_protocol(
            self.argv(),
            self.env(),
            audio,
            self._timeout if limit_s is None else limit_s,
            cwd=self._cwd,
        )


def local_model_ready(model_dir: Path | None) -> bool:
    return model_dir is not None and (model_dir / "model.bin").is_file()


class EngineChain:
    def __init__(
        self,
        remote: Engine,
        local: Engine | None,
        *,
        cooldown_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._remote = remote
        self._local = local
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._remote_blocked_until: float | None = None  # breaker open while clock() < this

    @property
    def remote_open(self) -> bool:
        """True while the breaker is open (remote is being skipped)."""
        return self._remote_blocked_until is not None and self._clock() < self._remote_blocked_until

    def _open_breaker(self) -> None:
        self._remote_blocked_until = self._clock() + self._cooldown
        log.warning(
            "remote circuit open: using local engine",
            extra={"engine": "remote", "state": "open", "delay_s": self._cooldown},
        )

    def _remote_succeeded(self) -> None:
        if self._remote_blocked_until is not None:
            self._remote_blocked_until = None
            log.info("remote circuit closed", extra={"engine": "remote", "state": "closed"})

    @staticmethod
    def remote_timeout(budget_s: float, duration_s: float | None) -> float:
        scaled = (
            REMOTE_BASE_TIMEOUT + REMOTE_PER_AUDIO_SECOND * duration_s
            if duration_s is not None and duration_s > 0
            else REMOTE_UNKNOWN_DURATION_TIMEOUT
        )
        return min(budget_s, scaled)

    async def transcribe(
        self, audio: bytes, *, budget_s: float, duration_s: float | None
    ) -> TranscriptResult:
        started = self._clock()
        if budget_s <= 0:
            raise TranscribeError("stt_timeout")

        # With the breaker open and a working fallback, skip remote; without a fallback remote is
        # still the only option, so keep trying it.
        if self._local is None or not self.remote_open:
            try:
                result = await self._remote.transcribe(
                    audio, self.remote_timeout(budget_s, duration_s)
                )
            except TranscribeError as exc:
                if exc.code in FINAL:
                    raise
                if exc.code == "unreachable":
                    self._open_breaker()
                log.warning(
                    "remote failed",
                    extra={"engine": "remote", "error": exc.code, "state": "fallback"},
                )
            else:
                self._remote_succeeded()
                return result

        if self._local is None:
            raise TranscribeError("stt_unavailable")
        remaining = budget_s - (self._clock() - started)
        if remaining <= 0:
            raise TranscribeError("stt_timeout")
        try:
            result = await self._local.transcribe(audio, remaining)
        except TranscribeError as exc:
            if exc.code in FINAL:
                raise
            log.warning("local engine failed", extra={"engine": "local", "error": exc.code})
            raise TranscribeError("stt_unavailable") from None
        log.info("transcribed by local engine", extra={"engine": "local"})
        return result
