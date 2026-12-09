"""Post-upload inspection: image dimensions (bomb-safe) and audio duration."""

from __future__ import annotations

import io
import warnings
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from tinytag import TinyTag

from app.media.storage import MediaError

MAX_IMAGE_PIXELS = 50_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
# A 10 MiB Ogg file of tiny packets needs about half of this; a crafted file can need 10x.
MAX_AUDIO_READS = 1_000_000


class _BudgetedReader(io.BufferedReader):
    """Stops the pure-Python audio parsers from spinning on a crafted upload."""

    reads = 0

    def read(self, size: int | None = -1) -> bytes:
        self.reads += 1
        if self.reads > MAX_AUDIO_READS:
            raise OSError("audio parse budget exceeded")
        return super().read(size)


def image_size(path: Path) -> tuple[int, int]:
    """Read width/height from the header only (no pixel decode) and refuse huge canvases."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as img:
                width, height = img.size
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise MediaError(413, "payload_too_large", "image dimensions are too large") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise MediaError(415, "unsupported_media_type", "image could not be parsed") from None
    if width * height > MAX_IMAGE_PIXELS:
        raise MediaError(413, "payload_too_large", "image dimensions are too large")
    return width, height


def audio_duration(path: Path) -> float | None:
    """Duration in seconds, or None when it cannot be determined (the worker reports it)."""
    try:
        with _BudgetedReader(io.FileIO(path)) as f:
            head = f.read(2)
            # tinytag has no AAC (ADTS) parser and would read it as MP3, guessing a wrong length.
            if len(head) == 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0 and not head[1] & 6:
                return None
            f.seek(0)
            length = TinyTag.get(file_obj=f, tags=False).duration
    except Exception:  # untrusted input: TinyTagException, OSError and anything else
        return None
    if length is not None and length > 0:
        return float(length)
    return None
