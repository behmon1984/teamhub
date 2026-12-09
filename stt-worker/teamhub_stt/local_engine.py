"""Local faster-whisper engine speaking the ``transcribe-stdin`` protocol.

Run as ``python -m teamhub_stt.local_engine`` by ``LocalEngine``, or as the forced command on a
remote host. The contract: the command arrives in ``SSH_ORIGINAL_COMMAND``
(``transcribe lang=fa|en|auto``), audio on stdin (<= 25 MiB), exactly one JSON object on
stdout, exit 0 ``{"ok": true, language, text, duration_s}`` or exit 1
``{"ok": false, "error": too_large|decode_failed|bad_command|busy|internal}``.
The audio lives in a temp file that is always deleted. Never logs audio or text.

``faster_whisper`` is an optional dependency (group ``local``) and is imported lazily, so
importing this module needs neither it nor a model.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import IO, Protocol

MAX_BYTES = 25 * 1024 * 1024
COMMAND = re.compile(r"transcribe lang=(fa|en|auto)")
DEFAULT_THREADS = 2


class Segment(Protocol):
    text: str


class Info(Protocol):
    language: str
    duration: float


class Model(Protocol):
    def transcribe(
        self, audio: str, *, language: str | None, beam_size: int, vad_filter: bool
    ) -> tuple[Iterable[Segment], Info]: ...


ModelFactory = Callable[[str, int], Model]


SAMPLE_RATE = 16000


class AudioDecodeError(Exception):
    """The input has no decodable audio stream."""


def decode_audio(path: str) -> object:
    """16 kHz mono float32 samples (numpy array) decoded with PyAV.

    faster-whisper's own ``decode_audio`` passes ``metadata_errors`` to ``av.open``, which
    PyAV >= 15 rejects (TypeError), so the file is decoded here and the array is handed to
    ``transcribe``.
    """
    import av  # type: ignore[import-not-found,unused-ignore]
    import numpy as np  # type: ignore[import-not-found,unused-ignore]

    chunks = []
    with av.open(path) as container:
        if not container.streams.audio:
            raise AudioDecodeError("no audio stream")
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        raise AudioDecodeError("no audio frames")
    return np.concatenate(chunks).astype(np.float32) / 32768.0


class _DecodingModel:
    """Wraps WhisperModel so ``transcribe(path)`` decodes the file with :func:`decode_audio`."""

    def __init__(self, inner: object) -> None:
        self._inner = inner

    def transcribe(
        self, audio: str, *, language: str | None, beam_size: int, vad_filter: bool
    ) -> tuple[Iterable[Segment], Info]:
        result: tuple[Iterable[Segment], Info] = self._inner.transcribe(  # type: ignore[attr-defined]
            decode_audio(audio), language=language, beam_size=beam_size, vad_filter=vad_filter
        )
        return result


def _load_model(model_dir: str, threads: int) -> Model:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found,import-untyped,unused-ignore]

    inner = WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=threads)
    return _DecodingModel(inner)


def _is_decode_error(exc: Exception) -> bool:
    if isinstance(exc, AudioDecodeError):
        return True
    try:
        import av  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return False
    return isinstance(exc, av.error.FFmpegError)


def _reply(out: IO[str], ok: bool, **fields: object) -> int:
    out.write(json.dumps({"ok": ok, **fields}, ensure_ascii=False) + "\n")
    out.flush()
    return 0 if ok else 1


def run(
    *,
    stdin: IO[bytes],
    stdout: IO[str],
    environ: Mapping[str, str],
    model_factory: ModelFactory = _load_model,
    is_decode_error: Callable[[Exception], bool] = _is_decode_error,
    tmp_dir: str | None = None,
) -> int:
    match = COMMAND.fullmatch(environ.get("SSH_ORIGINAL_COMMAND", "").strip())
    if match is None:
        return _reply(stdout, False, error="bad_command")
    language = None if match.group(1) == "auto" else match.group(1)

    audio = stdin.read(MAX_BYTES + 1)
    if len(audio) > MAX_BYTES:
        return _reply(stdout, False, error="too_large")
    if not audio:
        return _reply(stdout, False, error="decode_failed")

    model_dir = environ.get("TEAMHUB_STT_LOCAL_MODEL_DIR", "")
    try:
        threads = max(1, int(environ.get("TEAMHUB_STT_LOCAL_THREADS", DEFAULT_THREADS)))
    except ValueError:
        threads = DEFAULT_THREADS

    workdir = Path(tempfile.mkdtemp(prefix="tx-", dir=tmp_dir or "/tmp"))  # noqa: S108
    try:
        os.chmod(workdir, 0o700)
        path = workdir / "audio"
        path.write_bytes(audio)
        del audio
        try:
            model = model_factory(model_dir, threads)
            segments, info = model.transcribe(
                str(path), language=language, beam_size=5, vad_filter=True
            )
            text = "\n".join(s.text.strip() for s in segments)
            language_out = info.language
            duration = round(info.duration, 2)
        except Exception as exc:
            # Only the exception type goes to stderr: messages can quote file content.
            print(f"local_engine: {type(exc).__name__}", file=sys.stderr)
            return _reply(
                stdout, False, error="decode_failed" if is_decode_error(exc) else "internal"
            )
        return _reply(stdout, True, language=language_out, text=text, duration_s=duration)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main() -> int:
    os.nice(10)  # keep the API and the worker loop responsive while transcribing
    return run(
        stdin=sys.stdin.buffer,
        stdout=sys.stdout,
        environ=os.environ,
    )


if __name__ == "__main__":
    sys.exit(main())
