"""``audio_duration`` on tiny hand-built containers (no audio codec needed)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from media_helpers import wav_bytes
from tinytag import TinyTag

from app.media import inspect
from app.media.inspect import audio_duration


def _ogg_page(packet: bytes, *, granule: int, seq: int, flags: int = 0) -> bytes:
    # Single-segment page; the CRC is left at zero (the parser does not check it).
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, 1, seq, 0, 1)
    return header + bytes([len(packet)]) + packet


def _ogg_opus(seconds: int) -> bytes:
    preskip = 312
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, preskip, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<II", 0, 0)
    return (
        _ogg_page(head, granule=0, seq=0, flags=0x02)
        + _ogg_page(tags, granule=0, seq=1)
        + _ogg_page(b"\x00" * 20, granule=seconds * 48000 + preskip, seq=2, flags=0x04)
    )


def _atom(name: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), name) + body


def _m4a(seconds: int) -> bytes:
    # mvhd version 0: flags, created, modified, timescale, duration, then unused fields.
    mvhd = struct.pack(">IIIII", 0, 0, 0, 1000, seconds * 1000) + b"\x00" * 80
    return _atom(b"ftyp", b"M4A \x00\x00\x00\x00M4A isom") + _atom(b"moov", _atom(b"mvhd", mvhd))


def _mp3(frames: int) -> bytes:
    # MPEG-1 layer III, 128 kbit/s, 44.1 kHz: 417 bytes and 1152 samples per frame.
    return (b"\xff\xfb\x90\x00" + b"\x00" * 413) * frames


def _write(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "upload"  # stored uploads have no file extension
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    ("data", "seconds"),
    [
        (wav_bytes(2.0), 2.0),
        (wav_bytes(301, rate=4000), 301.0),  # over the voice limit: must be measurable
        (_ogg_opus(3), 3.0),
        (_m4a(4), 4.0),
        (_mp3(100), 100 * 1152 / 44100),
    ],
    ids=["wav", "wav-long", "ogg-opus", "m4a", "mp3"],
)
def test_duration_by_content(tmp_path: Path, data: bytes, seconds: float) -> None:
    duration = audio_duration(_write(tmp_path, data))
    assert isinstance(duration, float)
    assert duration == pytest.approx(seconds, abs=0.05)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not audio at all",
        b"OggS\x00\x02" + b"\x00" * 40,
        b"\x1a\x45\xdf\xa3" + b"\x00" * 64,  # WebM: no parser
        _m4a(0),
        # AAC (ADTS) whose payload happens to contain MP3 frame headers
        b"\xff\xf1\x50\x80\x00\x1f\xfc" + _mp3(10),
    ],
    ids=["empty", "text", "broken-ogg", "webm", "zero-length", "aac-adts"],
)
def test_unknown_duration_is_none(tmp_path: Path, data: bytes) -> None:
    assert audio_duration(_write(tmp_path, data)) is None


def test_parsing_stops_at_the_read_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, _ogg_opus(3))
    monkeypatch.setattr(inspect, "MAX_AUDIO_READS", 3)
    assert audio_duration(path) is None


def test_missing_file_is_none(tmp_path: Path) -> None:
    assert audio_duration(tmp_path / "gone") is None


def test_unexpected_parser_error_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RecursionError

    monkeypatch.setattr(TinyTag, "get", boom)
    assert audio_duration(_write(tmp_path, wav_bytes())) is None
