import asyncio
import json
import os
import stat
import time
from pathlib import Path

import pytest

from teamhub_stt.transcriber import (
    MAX_TEXT,
    SshTranscriber,
    TranscribeError,
    parse_reply,
    run_protocol,
)


def make(tmp_path: Path, ssh: str = "ssh", timeout: float = 5.0) -> SshTranscriber:
    return SshTranscriber(
        host="stt.example.com",
        port=2222,
        user="transcribe",
        key=tmp_path / "key",
        known_hosts=tmp_path / "known_hosts",
        lang="fa",
        ssh=ssh,
        timeout=timeout,
    )


def fake_ssh(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-ssh"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_argv_is_hardened_exactly(tmp_path: Path) -> None:
    assert make(tmp_path).argv() == [
        "ssh",
        "-F", "/dev/null",
        "-T",
        "-i", str(tmp_path / "key"),
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={tmp_path / 'known_hosts'}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=15",
        "-o", "ClearAllForwardings=yes",
        "-p", "2222",
        "-l", "transcribe",
        "--",
        "stt.example.com",
        "transcribe",
        "lang=fa",
    ]  # fmt: skip


def test_env_has_no_teamhub_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMHUB_STT_WORKER_TOKEN_FILE", "/x")
    monkeypatch.setenv("TEAMHUB_STT_SECRET", "s3cret")
    env = SshTranscriber._env()
    assert not [k for k in env if k.startswith("TEAMHUB_")]
    assert set(env) == {"PATH", "LANG"}


OK = {"ok": True, "language": "fa", "text": " سلام ", "duration_s": 1.5}


def test_parse_ok() -> None:
    r = parse_reply(json.dumps(OK, ensure_ascii=False).encode() + b"\n")
    assert (r.language, r.text, r.duration_s) == ("fa", "سلام", 1.5)


@pytest.mark.parametrize("code", ["too_large", "decode_failed", "bad_command", "busy", "internal"])
def test_parse_each_error_code(code: str) -> None:
    with pytest.raises(TranscribeError) as ei:
        parse_reply(json.dumps({"ok": False, "error": code}).encode())
    assert ei.value.code == code
    assert ei.value.retryable == (code in {"busy", "internal"})


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\n\n",
        b"not json",
        b"[1]",
        b'{"ok": "yes"}',
        b'{"ok": true}',
        b'{"ok": true, "text": 5}',
        b'{"ok": false, "error": "weird"}',
        b'{"ok": false}',
        b"\xff\xfe",
        json.dumps(OK).encode() + b"\n" + json.dumps(OK).encode(),  # multi-line
    ],
)
def test_parse_malformed_is_internal(raw: str | bytes) -> None:
    with pytest.raises(TranscribeError) as ei:
        parse_reply(raw if isinstance(raw, bytes) else raw.encode())
    assert ei.value.code == "internal"
    assert ei.value.retryable


def test_parse_caps_text_length() -> None:
    r = parse_reply(json.dumps({"ok": True, "text": "a" * (MAX_TEXT + 50)}).encode())
    assert len(r.text) == MAX_TEXT


async def test_transcribe_success_via_fake_ssh(tmp_path: Path) -> None:
    ssh = fake_ssh(tmp_path, 'cat >/dev/null; echo \'{"ok": true, "text": "hi", "duration_s": 2}\'')
    r = await make(tmp_path, ssh=ssh).transcribe(b"audio")
    assert r.text == "hi"


async def test_timeout_kills_process(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    ssh = fake_ssh(tmp_path, f"echo $$ > {pidfile}\nexec sleep 30")
    start = time.monotonic()
    with pytest.raises(TranscribeError) as ei:
        await make(tmp_path, ssh=ssh, timeout=0.5).transcribe(b"audio")
    assert ei.value.code == "timeout"
    assert ei.value.retryable
    assert time.monotonic() - start < 10
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_exit_255_is_unreachable(tmp_path: Path) -> None:
    ssh = fake_ssh(tmp_path, "cat >/dev/null; exit 255")
    with pytest.raises(TranscribeError) as ei:
        await make(tmp_path, ssh=ssh).transcribe(b"audio")
    assert ei.value.code == "unreachable"
    assert ei.value.retryable


async def test_oversized_stdout_is_internal(tmp_path: Path) -> None:
    ssh = fake_ssh(tmp_path, "cat >/dev/null; head -c 3000000 /dev/zero | tr '\\0' 'a'")
    with pytest.raises(TranscribeError) as ei:
        await make(tmp_path, ssh=ssh).transcribe(b"audio")
    assert ei.value.code == "internal"


async def test_nonzero_exit_with_ok_reply_is_internal(tmp_path: Path) -> None:
    ssh = fake_ssh(tmp_path, 'cat >/dev/null; echo \'{"ok": true, "text": "x"}\'; exit 1')
    with pytest.raises(TranscribeError) as ei:
        await make(tmp_path, ssh=ssh).transcribe(b"audio")
    assert ei.value.code == "internal"


async def test_remote_error_exit_1(tmp_path: Path) -> None:
    ssh = fake_ssh(
        tmp_path, 'cat >/dev/null; echo \'{"ok": false, "error": "decode_failed"}\'; exit 1'
    )
    with pytest.raises(TranscribeError) as ei:
        await make(tmp_path, ssh=ssh).transcribe(b"audio")
    assert ei.value.code == "decode_failed"
    assert not ei.value.retryable


async def test_timeout_kills_the_engines_child_too(tmp_path: Path) -> None:
    pid = tmp_path / "child"
    script = f"sleep 30 & echo $! > {pid}; wait"
    with pytest.raises(TranscribeError) as ei:
        await run_protocol(["/bin/sh", "-c", script], {"PATH": "/usr/bin:/bin"}, b"", 0.5)
    assert ei.value.code == "timeout"
    child = int(pid.read_text())
    for _ in range(50):
        if not _running(child):
            return
        await asyncio.sleep(0.05)
    pytest.fail("child still running")


def _running(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False
