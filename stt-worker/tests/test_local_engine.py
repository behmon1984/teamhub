"""local_engine speaks the transcribe-stdin protocol; tinyASR is replaced by a fake."""

import io
import json
import math
import struct
import sys
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from teamhub_stt import local_engine
from teamhub_stt.local_engine import Transcript
from teamhub_stt.transcriber import MAX_TEXT, parse_reply

ENV = {
    "SSH_ORIGINAL_COMMAND": "transcribe lang=fa",
    "TEAMHUB_STT_LOCAL_MODEL_DIR": "/models/x",
    "TEAMHUB_STT_LOCAL_THREADS": "3",
}


class FakeEngine:
    def __init__(self, raises: Exception | None = None) -> None:
        self.raises = raises
        self.calls: list[tuple[bytes, str, str, int]] = []

    def __call__(self, path: Path, lang: str, model_dir: str, threads: int) -> Transcript:
        self.calls.append((path.read_bytes(), lang, model_dir, threads))
        if self.raises is not None:
            raise self.raises
        return Transcript("fa", "سلام\nدنیا", 3.14159)


def call(
    audio: bytes,
    tmp: Path,
    *,
    env: dict[str, str] | None = None,
    engine: FakeEngine | None = None,
    decode: Callable[[Exception], bool] = lambda e: False,
) -> tuple[int, dict[str, Any], FakeEngine]:
    engine = engine or FakeEngine()
    out = io.StringIO()
    code = local_engine.run(
        stdin=io.BytesIO(audio),
        stdout=out,
        environ=env if env is not None else ENV,
        engine=engine,
        is_decode_error=decode,
        tmp_dir=str(tmp),
    )
    lines = out.getvalue().splitlines()
    assert len(lines) == 1  # exactly one JSON line
    return code, json.loads(lines[0]), engine


def test_success_reply_and_engine_options(tmp_path: Path) -> None:
    code, reply, engine = call(b"AUDIO", tmp_path)
    assert code == 0
    assert reply == {"ok": True, "language": "fa", "text": "سلام\nدنیا", "duration_s": 3.14}
    assert engine.calls == [(b"AUDIO", "fa", "/models/x", 3)]
    assert list(tmp_path.iterdir()) == []  # temp dir deleted


def test_auto_language_is_passed_on(tmp_path: Path) -> None:
    env = {**ENV, "SSH_ORIGINAL_COMMAND": "transcribe lang=auto"}
    _, _, engine = call(b"A", tmp_path, env=env)
    assert engine.calls[0][1] == "auto"


def test_reply_is_parsed_by_the_workers_parser(tmp_path: Path) -> None:
    _, reply, _ = call(b"A", tmp_path)
    r = parse_reply(json.dumps(reply).encode())
    assert r.text == "سلام\nدنیا" and r.duration_s == 3.14 and len(r.text) < MAX_TEXT


@pytest.mark.parametrize(
    "command", ["", "transcribe", "transcribe lang=de", "rm -rf /", "transcribe lang=fa; id"]
)
def test_bad_command(tmp_path: Path, command: str) -> None:
    code, reply, engine = call(b"A", tmp_path, env={**ENV, "SSH_ORIGINAL_COMMAND": command})
    assert (code, reply) == (1, {"ok": False, "error": "bad_command"})
    assert engine.calls == []


def test_empty_audio_is_decode_failed(tmp_path: Path) -> None:
    code, reply, engine = call(b"", tmp_path)
    assert (code, reply) == (1, {"ok": False, "error": "decode_failed"})
    assert engine.calls == []  # no engine start for nothing


def test_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_engine, "MAX_BYTES", 10)
    code, reply, engine = call(b"x" * 11, tmp_path)
    assert (code, reply) == (1, {"ok": False, "error": "too_large"})
    assert engine.calls == [] and list(tmp_path.iterdir()) == []
    code, _, _ = call(b"x" * 10, tmp_path)
    assert code == 0


def test_decoder_error_is_decode_failed_and_temp_deleted(tmp_path: Path) -> None:
    engine = FakeEngine(raises=ValueError("bad media"))
    code, reply, _ = call(b"A", tmp_path, engine=engine, decode=lambda e: True)
    assert (code, reply) == (1, {"ok": False, "error": "decode_failed"})
    assert list(tmp_path.iterdir()) == []


def test_other_error_is_internal_and_nothing_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = FakeEngine(raises=RuntimeError("secret transcript text"))
    code, reply, _ = call(b"A", tmp_path, engine=engine)
    assert (code, reply) == (1, {"ok": False, "error": "internal"})
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "secret transcript text" not in err


@pytest.mark.parametrize("threads", ["abc", "", "0", "-4"])
def test_bad_thread_setting_falls_back_to_safe_value(tmp_path: Path, threads: str) -> None:
    _, _, engine = call(b"A", tmp_path, env={**ENV, "TEAMHUB_STT_LOCAL_THREADS": threads})
    assert engine.calls[0][3] >= 1


def test_import_needs_no_pyav() -> None:
    assert "av" not in sys.modules


def _wav(path: Path, seconds: float, rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        n = int(seconds * rate)
        frames = b"".join(
            struct.pack("<hh", v, v)
            for v in (int(8000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n))
        )
        w.writeframes(frames)


def test_decode_audio_gives_16k_mono_pcm(tmp_path: Path) -> None:
    pytest.importorskip("av")
    p = tmp_path / "a.wav"
    _wav(p, 1.0)
    pcm = local_engine.decode_audio(p)
    assert abs(len(pcm) // 2 - local_engine.SAMPLE_RATE) < 400
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert max(abs(s) for s in samples) > 3000


def test_decode_audio_garbage_is_a_decode_error(tmp_path: Path) -> None:
    pytest.importorskip("av")
    p = tmp_path / "x.bin"
    p.write_bytes(b"not audio at all" * 64)
    with pytest.raises(Exception) as info:
        local_engine.decode_audio(p)
    assert local_engine._is_decode_error(info.value)


def test_transcribe_pipes_pcm_to_the_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "tinyasr-cli"
    cli.write_text(
        f"#!{sys.executable}\nimport json, sys\nn = len(sys.stdin.buffer.read())\n"
        "segs = [{'start': 0, 'end': 1, 'text': t} for t in (' '.join(sys.argv[1:]), 'b')]\n"
        "print(json.dumps({'language': 'fa', 'duration': n / 32000, 'segments': segs}))\n"
    )
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(local_engine, "decode_audio", lambda path: b"\0" * 64000)
    r = local_engine.transcribe(tmp_path / "in", "auto", "/m", 2)
    assert r == Transcript("fa", "--dir /m --lang auto --threads 2 b", 2.0)


def test_audio_decode_error_is_a_decode_error() -> None:
    assert local_engine._is_decode_error(local_engine.AudioDecodeError("x"))
