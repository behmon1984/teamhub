"""Transcription transport: pipe audio to a forced command on a remote host over SSH.

The remote side is a ``transcribe-stdin`` program behind a ``restrict,command=`` key
(ADR-0003). Nothing here logs audio, transcript text or ssh's stderr (it can echo remote output).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

TIMEOUT_SECONDS = 20 * 60
MAX_STDOUT = 2 * 1024 * 1024
MAX_TEXT = 100_000
SSH_FAILURE = 255  # ssh's own exit code: connection, auth or host-key failure

# Errors worth another attempt; the rest are final for this audio. ``stt_unavailable`` is the
# chain's verdict "every engine failed"; ``stt_timeout`` means the deadline budget is gone.
RETRYABLE = frozenset({"busy", "internal", "timeout", "unreachable", "stt_unavailable"})
# Engine errors that say the audio itself is the problem: another engine would not help.
FINAL = frozenset({"too_large", "decode_failed", "bad_command"})
REMOTE_ERRORS = frozenset({"too_large", "decode_failed", "bad_command", "busy", "internal"})


@dataclass(frozen=True)
class TranscriptResult:
    language: str | None
    text: str
    duration_s: float | None


class TranscribeError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE


class Engine(Protocol):
    """One transcription backend. ``limit_s`` (seconds) bounds this single call."""

    async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult: ...


class Transcriber(Protocol):
    """What the worker loop talks to: an engine chain that respects the job's time budget."""

    async def transcribe(
        self, audio: bytes, *, budget_s: float, duration_s: float | None
    ) -> TranscriptResult: ...


def parse_reply(stdout: bytes) -> TranscriptResult:
    """Reads the single JSON object of the protocol. Anything malformed is ``internal``."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise TranscribeError("internal")
    try:
        reply = json.loads(lines[0])
    except (ValueError, UnicodeDecodeError):
        raise TranscribeError("internal") from None
    if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
        raise TranscribeError("internal")
    if not reply["ok"]:
        error = reply.get("error")
        raise TranscribeError(
            error if isinstance(error, str) and error in REMOTE_ERRORS else "internal"
        )
    text = reply.get("text")
    if not isinstance(text, str):
        raise TranscribeError("internal")
    language = reply.get("language")
    duration = reply.get("duration_s")
    return TranscriptResult(
        language=language if isinstance(language, str) and len(language) <= 8 else None,
        text=text.strip()[:MAX_TEXT],
        duration_s=float(duration)
        if isinstance(duration, int | float) and not isinstance(duration, bool)
        else None,
    )


class SshTranscriber:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        key: Path,
        known_hosts: Path,
        lang: str,
        ssh: str = "ssh",
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._key = key
        self._known_hosts = known_hosts
        self._lang = lang
        self._ssh = ssh
        self._timeout = timeout

    def argv(self) -> list[str]:
        return [
            self._ssh,
            "-F", "/dev/null",  # ignore any ssh config (aliases, ProxyCommand, agent)
            "-T",
            "-i", str(self._key),
            "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self._known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=15",
            "-o", "ClearAllForwardings=yes",
            "-p", str(self._port),
            "-l", self._user,
            "--",
            self._host,
            "transcribe",
            f"lang={self._lang}",
        ]  # fmt: skip

    @staticmethod
    def _env() -> dict[str, str]:
        # No TEAMHUB_* values (worker token, API URL) reach the ssh process.
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}

    async def transcribe(self, audio: bytes, limit_s: float | None = None) -> TranscriptResult:
        return await run_protocol(
            self.argv(),
            self._env(),
            audio,
            self._timeout if limit_s is None else limit_s,
            unreachable_exit=SSH_FAILURE,
        )


async def run_protocol(
    argv: list[str],
    env: dict[str, str],
    audio: bytes,
    limit_s: float,
    *,
    unreachable_exit: int | None = None,
    cwd: str | None = None,
) -> TranscriptResult:
    """Runs a transcribe-stdin-protocol process: audio on stdin, one JSON line on stdout."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(audio), limit_s)
    except TimeoutError:
        await _kill(proc)
        raise TranscribeError("timeout") from None
    except BaseException:  # cancellation (SIGTERM) or anything unexpected: never leak the process
        await _kill(proc)
        raise
    if unreachable_exit is not None and proc.returncode == unreachable_exit:
        raise TranscribeError("unreachable")
    if len(stdout) > MAX_STDOUT:
        raise TranscribeError("internal")
    result = parse_reply(stdout)
    if proc.returncode != 0:
        # The protocol pairs exit 0 with ok:true; anything else is inconsistent.
        raise TranscribeError("internal")
    return result


async def _kill(proc: asyncio.subprocess.Process) -> None:
    # The whole group (start_new_session above): the local engine has a child, tinyasr-cli.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    await asyncio.shield(proc.wait())
