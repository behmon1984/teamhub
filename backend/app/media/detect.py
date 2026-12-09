"""Content sniffing by magic bytes. The client-supplied Content-Type is never consulted."""

from __future__ import annotations

from dataclasses import dataclass

from app.models import AttachmentKind

RASTER_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
SNIFF_BYTES = 64


@dataclass(frozen=True)
class Detected:
    content_type: str
    kind: AttachmentKind


_M4A_BRANDS = (b"M4A ", b"M4B ", b"M4P ")


def detect(head: bytes, *, audio_only: bool = False) -> Detected | None:
    """Return the detected type, or None when it is not in the allow-list.

    ``audio_only`` (voice notes) reinterprets containers that can hold either, i.e. WebM and
    MP4, as audio instead of video.
    """
    audio, video, image = AttachmentKind.audio, AttachmentKind.video, AttachmentKind.image
    found: Detected | None = None
    if head[:3] == b"\xff\xd8\xff":
        found = Detected("image/jpeg", image)
    elif head[:8] == b"\x89PNG\r\n\x1a\n":
        found = Detected("image/png", image)
    elif head[:6] in (b"GIF87a", b"GIF89a"):
        found = Detected("image/gif", image)
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        found = Detected("image/webp", image)
    elif head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        found = Detected("audio/wav", audio)
    elif head[:4] == b"OggS":
        found = Detected("audio/ogg", audio)
    elif head[:4] == b"\x1a\x45\xdf\xa3":  # EBML: WebM (Matroska is rejected by the parsers)
        found = Detected(
            "audio/webm" if audio_only else "video/webm", audio if audio_only else video
        )
    elif head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _M4A_BRANDS:
            found = Detected("audio/mp4", audio)
        elif brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"avif", b"qt  "):
            found = None  # HEIC/AVIF/MOV are not on the allow-list
        elif audio_only:
            found = Detected("audio/mp4", audio)
        else:
            found = Detected("video/mp4", video)
    elif head[:3] == b"ID3":
        found = Detected("audio/mpeg", audio)
    elif len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        # ADTS AAC has layer bits 00; MPEG audio layers are 01..11.
        found = Detected("audio/aac" if (head[1] & 0x06) == 0 else "audio/mpeg", audio)
    if found is not None and audio_only and found.kind is not audio:
        return None
    return found
