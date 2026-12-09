"""Local-filesystem media storage: random keys, 0640 files / 0750 dirs, capped streaming write."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.media.detect import SNIFF_BYTES, Detected, detect

CHUNK = 64 * 1024
FILE_MODE = 0o640
DIR_MODE = 0o750
FILENAME_MAX = 100


class MediaError(Exception):
    """A rejected upload; the route turns it into Problem JSON."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class StoredFile:
    storage_key: str
    size_bytes: int
    sha256: str
    detected: Detected


def sanitize_filename(raw: str | None, fallback: str = "file") -> str:
    """Display name only: no path parts, no control characters, length-capped."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", name)
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > FILENAME_MAX:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            name = stem[: FILENAME_MAX - len(ext) - 1] + "." + ext
        else:
            name = name[:FILENAME_MAX]
    return name or fallback


def new_storage_key() -> str:
    token = uuid.uuid4().hex + uuid.uuid4().hex[:16]
    return f"{token[:2]}/{token[2:4]}/{token}"


def media_root(media_dir: str) -> Path:
    return Path(media_dir)


def path_for(media_dir: str, storage_key: str) -> Path:
    root = media_root(media_dir).resolve()
    path = (root / storage_key).resolve()
    if root not in path.parents:
        raise ValueError("storage key escapes the media directory")
    return path


def _ensure_dir(path: Path, root: Path) -> None:
    """Create ``path`` (and parents below ``root``) with mode 0750 regardless of umask."""
    missing: list[Path] = []
    cur = path
    while not cur.exists() and cur != root.parent:
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        with contextlib.suppress(FileExistsError):
            d.mkdir(mode=DIR_MODE)
        d.chmod(DIR_MODE)


def delete_file(media_dir: str, storage_key: str) -> None:
    with contextlib.suppress(FileNotFoundError, ValueError):
        path_for(media_dir, storage_key).unlink()


def store_stream(
    media_dir: str, src: BinaryIO, *, max_bytes: int, audio_only: bool = False
) -> StoredFile:
    """Stream ``src`` into a new file. Blocking: call from a worker thread.

    The type is decided from the first bytes before anything touches the disk (415). If the
    stream exceeds ``max_bytes`` the partial file is removed and 413 is raised.
    """
    first = src.read(CHUNK)
    if not first:
        raise MediaError(400, "empty_file", "the uploaded file is empty")
    detected = detect(first[:SNIFF_BYTES], audio_only=audio_only)
    if detected is None:
        raise MediaError(415, "unsupported_media_type", "file type is not allowed")

    root = media_root(media_dir)
    key = new_storage_key()
    path = root / key
    _ensure_dir(path.parent, root)
    digest = hashlib.sha256()
    size = 0
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as out:
            chunk = first
            while chunk:
                size += len(chunk)
                if size > max_bytes:
                    raise MediaError(413, "payload_too_large", "file exceeds the size limit")
                digest.update(chunk)
                out.write(chunk)
                chunk = src.read(CHUNK)
        path.chmod(FILE_MODE)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        raise
    return StoredFile(key, size, digest.hexdigest(), detected)
