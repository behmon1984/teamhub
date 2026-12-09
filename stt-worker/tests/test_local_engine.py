"""local_engine speaks the transcribe-stdin protocol; faster-whisper is replaced by a fake."""

import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from teamhub_stt import local_engine
from teamhub_stt.transcriber import MAX_TEXT, parse_reply

ENV = {
    "SSH_ORIGINAL_COMMAND": "transcribe lang=fa",
    "TEAMHUB_STT_LOCAL_MODEL_DIR": "/models/x",
    "TEAMHUB_STT_LOCAL_THREADS": "3",
}


class FakeModel:
    def __init__(self, tmp: Path | None = None, raises: Exception | None = None) -> None:
        self.tmp = tmp
        self.raises = raises
        self.calls: list[dict[str, Any]] = []
        self.seen_files: list[bytes] = []

    def transcribe(self, audio: str, **kw: Any) -> Any:
        self.calls.append({"audio": audio, **kw})
        self.seen_files.append(Path(audio).read_bytes())
        if self.raises is not None:
            raise self.raises
        segs = [SimpleNamespace(text=" سلام "), SimpleNamespace(text="دنیا")]
        return iter(segs), SimpleNamespace(language="fa", duration=3.14159)


def call(
    audio: bytes,
    tmp: Path,
    *,
    env: dict[str, str] | None = None,
    model: FakeModel | None = None,
    decode: Callable[[Exception], bool] = lambda e: False,
) -> tuple[int, dict[str, Any], FakeModel, list[tuple[str, int]]]:
    model = model or FakeModel(tmp)
    built: list[tuple[str, int]] = []

    def factory(model_dir: str, threads: int) -> FakeModel:
        built.append((model_dir, threads))
        return model

    out = io.StringIO()
    code = local_engine.run(
        stdin=io.BytesIO(audio),
        stdout=out,
        environ=env if env is not None else ENV,
        model_factory=factory,  # type: ignore[arg-type]
        is_decode_error=decode,
        tmp_dir=str(tmp),
    )
    lines = out.getvalue().splitlines()
    assert len(lines) == 1  # exactly one JSON line
    return code, json.loads(lines[0]), model, built


def test_success_reply_and_model_options(tmp_path: Path) -> None:
    code, reply, model, built = call(b"AUDIO", tmp_path)
    assert code == 0
    assert reply == {"ok": True, "language": "fa", "text": "سلام\nدنیا", "duration_s": 3.14}
    assert built == [("/models/x", 3)]
    (kw,) = model.calls
    assert (kw["language"], kw["beam_size"], kw["vad_filter"]) == ("fa", 5, True)
    assert model.seen_files == [b"AUDIO"]
    assert list(tmp_path.iterdir()) == []  # temp dir deleted


def test_auto_language_passes_none(tmp_path: Path) -> None:
    env = {**ENV, "SSH_ORIGINAL_COMMAND": "transcribe lang=auto"}
    _, _, model, _ = call(b"A", tmp_path, env=env)
    assert model.calls[0]["language"] is None


def test_reply_is_parsed_by_the_workers_parser(tmp_path: Path) -> None:
    out = io.StringIO()
    local_engine.run(
        stdin=io.BytesIO(b"A"),
        stdout=out,
        environ=ENV,
        model_factory=lambda d, t: FakeModel(),  # type: ignore[arg-type,return-value]
        tmp_dir=str(tmp_path),
    )
    r = parse_reply(out.getvalue().encode())
    assert r.text == "سلام\nدنیا" and r.duration_s == 3.14 and len(r.text) < MAX_TEXT


@pytest.mark.parametrize(
    "command", ["", "transcribe", "transcribe lang=de", "rm -rf /", "transcribe lang=fa; id"]
)
def test_bad_command(tmp_path: Path, command: str) -> None:
    code, reply, model, built = call(b"A", tmp_path, env={**ENV, "SSH_ORIGINAL_COMMAND": command})
    assert (code, reply) == (1, {"ok": False, "error": "bad_command"})
    assert built == [] and model.calls == []


def test_empty_audio_is_decode_failed(tmp_path: Path) -> None:
    code, reply, _, built = call(b"", tmp_path)
    assert (code, reply) == (1, {"ok": False, "error": "decode_failed"})
    assert built == []  # no model load for nothing


def test_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_engine, "MAX_BYTES", 10)
    code, reply, _, built = call(b"x" * 11, tmp_path)
    assert (code, reply) == (1, {"ok": False, "error": "too_large"})
    assert built == [] and list(tmp_path.iterdir()) == []
    code, _, _, _ = call(b"x" * 10, tmp_path)
    assert code == 0


def test_decoder_error_is_decode_failed_and_temp_deleted(tmp_path: Path) -> None:
    model = FakeModel(raises=ValueError("bad media"))
    code, reply, _, _ = call(b"A", tmp_path, model=model, decode=lambda e: True)
    assert (code, reply) == (1, {"ok": False, "error": "decode_failed"})
    assert list(tmp_path.iterdir()) == []


def test_other_error_is_internal_and_nothing_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = FakeModel(raises=RuntimeError("secret transcript text"))
    code, reply, _, _ = call(b"A", tmp_path, model=model)
    assert (code, reply) == (1, {"ok": False, "error": "internal"})
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "secret transcript text" not in err


def test_model_load_failure_is_internal_and_temp_deleted(tmp_path: Path) -> None:
    def boom(model_dir: str, threads: int) -> Any:
        raise OSError("no such model")

    out = io.StringIO()
    code = local_engine.run(
        stdin=io.BytesIO(b"A"),
        stdout=out,
        environ=ENV,
        model_factory=boom,
        tmp_dir=str(tmp_path),
    )
    assert code == 1 and json.loads(out.getvalue()) == {"ok": False, "error": "internal"}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("threads", ["abc", "", "0", "-4"])
def test_bad_thread_setting_falls_back_to_safe_value(tmp_path: Path, threads: str) -> None:
    _, _, _, built = call(b"A", tmp_path, env={**ENV, "TEAMHUB_STT_LOCAL_THREADS": threads})
    assert built[0][1] >= 1


def test_import_needs_no_faster_whisper() -> None:
    assert "faster_whisper" not in sys.modules


def _wav(path: Path, seconds: float, rate: int = 8000) -> None:
    import math
    import struct
    import wave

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


def test_decode_audio_gives_16k_mono_float(tmp_path: Path) -> None:
    pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    p = tmp_path / "a.wav"
    _wav(p, 1.0)
    samples = local_engine.decode_audio(str(p))
    assert isinstance(samples, np.ndarray) and samples.dtype == np.float32 and samples.ndim == 1
    assert abs(len(samples) - local_engine.SAMPLE_RATE) < 400
    assert 0.1 < float(np.abs(samples).max()) <= 1.0


def test_decode_audio_garbage_is_a_decode_error(tmp_path: Path) -> None:
    pytest.importorskip("av")
    p = tmp_path / "x.bin"
    p.write_bytes(b"not audio at all" * 64)
    with pytest.raises(Exception) as info:
        local_engine.decode_audio(str(p))
    assert local_engine._is_decode_error(info.value)


def test_decoding_model_hands_samples_to_inner(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Inner:
        def transcribe(self, audio: Any, **kw: Any) -> Any:
            seen["audio"], seen["kw"] = audio, kw
            return [], SimpleNamespace(language="fa", duration=1.0)

    monkeypatch.setattr(local_engine, "decode_audio", lambda path: ("samples", path))
    model = local_engine._DecodingModel(Inner())
    model.transcribe("/tmp/in", language="fa", beam_size=5, vad_filter=True)
    assert seen["audio"] == ("samples", "/tmp/in")
    assert seen["kw"] == {"language": "fa", "beam_size": 5, "vad_filter": True}


def test_audio_decode_error_is_a_decode_error() -> None:
    assert local_engine._is_decode_error(local_engine.AudioDecodeError("x"))
