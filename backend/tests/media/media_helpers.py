"""Helpers shared by the media tests."""

from __future__ import annotations

import io
import wave
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

JWT_KEY = "test-signing-key-0123456789-abcdefghijklmnop"  # gitleaks:allow (fake test value)
WORKER_TOKEN = "worker-token-for-tests-0123456789"
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64


async def sql(db_url: str, query: str, **params: Any) -> list[Any]:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(query), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


def png_bytes(size: tuple[int, int] = (3, 2)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 10, 10)).save(buf, "PNG")
    return buf.getvalue()


def jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (0, 200, 0)).save(buf, "JPEG")
    return buf.getvalue()


def wav_bytes(seconds: float = 1.0, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(rate)
        w.writeframes(b"\x80" * int(seconds * rate))
    return buf.getvalue()


async def upload(
    client: httpx.AsyncClient,
    who: dict[str, str],
    data: bytes,
    *,
    filename: str = "pic.png",
    content_type: str = "application/octet-stream",
    space_id: str | None = None,
    path: str = "/v1/uploads",
) -> httpx.Response:
    form = {"space_id": space_id} if space_id else None
    return await client.post(
        path, headers=who, files={"file": (filename, data, content_type)}, data=form
    )


async def upload_voice(
    client: httpx.AsyncClient, who: dict[str, str], data: bytes, **kw: Any
) -> httpx.Response:
    return await upload(client, who, data, filename="v.wav", path="/v1/voice", **kw)


def stored_files(media_dir: Path) -> list[Path]:
    return [p for p in media_dir.rglob("*") if p.is_file()] if media_dir.exists() else []
