"""Local tinyASR engine speaking the ``transcribe-stdin`` protocol.

Run as ``python -m teamhub_stt.local_engine`` by ``LocalEngine``, or as the forced command on a
remote host. The contract: the command arrives in ``SSH_ORIGINAL_COMMAND``
(``transcribe lang=fa|en|auto``), audio on stdin (<= 25 MiB), exactly one JSON object on
stdout, exit 0 ``{"ok": true, language, text, duration_s}`` or exit 1
``{"ok": false, "error": too_large|decode_failed|bad_command|busy|internal}``.
The audio lives in a temp file that is always deleted. Never logs audio or text.

The speech model runs in ``tinyasr-cli`` (tinyasr-cli/, GPL-3.0-or-later, a separate program); it
gets raw PCM and prints JSON. PyAV, which decodes the audio, is an optional dependency (group
``local``) and is imported lazily, so importing this module needs neither it nor a model.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

MAX_BYTES = 25 * 1024 * 1024
COMMAND = re.compile(r"transcribe lang=(fa|en|auto)")
DEFAULT_THREADS = 2


SAMPLE_RATE = 16000


@dataclass(frozen=True)
class Transcript:
    language: str
    text: str
    duration_s: float


# (audio file, "fa" | "en" | "auto", model directory, threads) -> Transcript
Transcribe = Callable[[Path, str, str, int], Transcript]


class AudioDecodeError(Exception):
    """The input has no decodable audio stream."""


def decode_audio(path: Path) -> bytes:
    """16 kHz mono signed 16-bit PCM decoded with PyAV."""
    import av  # type: ignore[import-not-found,unused-ignore]

    pcm = bytearray()
    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise AudioDecodeError("no audio stream")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(container.streams.audio[0]):
            for out in resampler.resample(frame):
                pcm += bytes(out.planes[0])[: out.samples * 2]
        for out in resampler.resample(None):
            pcm += bytes(out.planes[0])[: out.samples * 2]
    if not pcm:
        raise AudioDecodeError("no audio frames")
    return bytes(pcm)


def transcribe(path: Path, lang: str, model_dir: str, threads: int) -> Transcript:
    argv = ["tinyasr-cli", "--dir", model_dir, "--lang", lang, "--threads", str(threads)]
    # No timeout here: the worker kills the process group of this engine at the job's deadline.
    done = subprocess.run(argv, input=decode_audio(path), capture_output=True, check=True)  # noqa: S603
    reply = json.loads(done.stdout)
    return Transcript(
        language=reply["language"],
        text=" ".join(s["text"] for s in reply["segments"]),
        duration_s=float(reply["duration"]),
    )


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
    engine: Transcribe = transcribe,
    is_decode_error: Callable[[Exception], bool] = _is_decode_error,
    tmp_dir: str | None = None,
) -> int:
    match = COMMAND.fullmatch(environ.get("SSH_ORIGINAL_COMMAND", "").strip())
    if match is None:
        return _reply(stdout, False, error="bad_command")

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
            result = engine(path, match.group(1), model_dir, threads)
        except Exception as exc:
            # Only the exception type goes to stderr: messages can quote file content.
            print(f"local_engine: {type(exc).__name__}", file=sys.stderr)
            return _reply(
                stdout, False, error="decode_failed" if is_decode_error(exc) else "internal"
            )
        return _reply(
            stdout,
            True,
            language=result.language,
            text=result.text,
            duration_s=round(result.duration_s, 2),
        )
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
