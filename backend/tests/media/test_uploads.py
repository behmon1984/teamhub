from __future__ import annotations

import io
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from media_helpers import (
    MP4_BYTES,
    jpeg_bytes,
    png_bytes,
    sql,
    stored_files,
    upload,
    wav_bytes,
)
from PIL import Image
from tenancy_helpers import World

from app.media.detect import detect
from app.media.gc import collect_unlinked
from app.media.storage import sanitize_filename


async def test_png_upload_ok_and_storage_layout(world: World, media_dir: Path) -> None:
    r = await upload(world.client, world.a2, png_bytes((5, 7)), space_id=world.space_a)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "image" and body["content_type"] == "image/png"
    assert (body["width"], body["height"]) == (5, 7)
    assert body["filename"] == "pic.png"
    files = stored_files(media_dir)
    assert len(files) == 1
    assert "pic" not in str(files[0].relative_to(media_dir))  # never the client filename
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o640
    assert stat.S_IMODE(files[0].parent.stat().st_mode) == 0o750
    assert stat.S_IMODE(files[0].parent.parent.stat().st_mode) == 0o750


async def test_png_renamed_mp4_is_detected_as_image(world: World) -> None:
    r = await upload(
        world.client,
        world.a2,
        png_bytes(),
        filename="clip.mp4",
        content_type="video/mp4",
        space_id=world.space_a,
    )
    assert r.status_code == 201
    assert r.json()["kind"] == "image" and r.json()["content_type"] == "image/png"


async def test_video_and_audio_kinds(world: World) -> None:
    v = await upload(world.client, world.a2, MP4_BYTES, filename="a.mov", space_id=world.space_a)
    assert v.status_code == 201 and v.json()["kind"] == "video"
    assert v.json()["content_type"] == "video/mp4"
    a = await upload(world.client, world.a2, wav_bytes(), filename="a.wav", space_id=world.space_a)
    assert a.status_code == 201 and a.json()["kind"] == "audio"


@pytest.mark.parametrize(
    ("name", "ctype", "data"),
    [
        ("x.png", "image/png", b"<html><script>alert(1)</script></html>"),
        ("x.svg", "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
        ("x.png", "image/png", b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>'),
        ("x.exe", "application/octet-stream", b"MZ\x90\x00" + b"\x00" * 100),
        ("x.heic", "image/heic", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64),
        ("x.mov", "video/quicktime", b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64),
    ],
)
async def test_unsupported_types_are_415(
    world: World, media_dir: Path, name: str, ctype: str, data: bytes
) -> None:
    r = await upload(
        world.client, world.a2, data, filename=name, content_type=ctype, space_id=world.space_a
    )
    assert r.status_code == 415, r.text
    assert r.json()["code"] == "unsupported_media_type"
    assert stored_files(media_dir) == []


async def test_empty_file_400(world: World) -> None:
    r = await upload(world.client, world.a2, b"", space_id=world.space_a)
    assert r.status_code == 400


async def test_path_traversal_filename_is_neutralised(world: World, media_dir: Path) -> None:
    r = await upload(
        world.client,
        world.a2,
        png_bytes(),
        filename="../../../etc/passwd\x00.png",
        space_id=world.space_a,
    )
    assert r.status_code == 201
    assert "/" not in r.json()["filename"] and ".." not in r.json()["filename"]
    root = media_dir.resolve()  # noqa: ASYNC240
    for f in stored_files(media_dir):
        assert root in f.resolve().parents  # noqa: ASYNC240
    assert not (media_dir.parent / "etc").exists()  # noqa: ASYNC240


def test_sanitize_filename() -> None:
    assert sanitize_filename("../../a/b\\c.png") == "c.png"
    assert sanitize_filename("") == "file"
    assert sanitize_filename(None, "voice") == "voice"
    assert sanitize_filename("a\nb\x00.png") == "ab.png"
    long = sanitize_filename("x" * 300 + ".jpeg")
    assert len(long) <= 100 and long.endswith(".jpeg")
    assert sanitize_filename("..") == "file"


async def test_huge_body_rejected_by_content_length_and_by_stream(
    world: World, media_dir: Path
) -> None:
    limit = world.client.app.state.settings.media_max_bytes  # type: ignore[attr-defined]
    huge = png_bytes() + b"\x00" * (limit + 600_000)
    r = await upload(world.client, world.a2, huge, space_id=world.space_a)
    assert r.status_code == 413

    # Chunked body (no Content-Length): the counting wrapper must trip mid-stream.
    boundary = "xBOUNDARYx"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()

    async def body():  # type: ignore[no-untyped-def]
        yield head + png_bytes()
        for _ in range((limit + 600_000) // 65536 + 1):
            yield b"\x00" * 65536
        yield f"\r\n--{boundary}--\r\n".encode()

    r = await world.client.post(
        "/v1/uploads",
        headers={**world.a2, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        content=body(),
    )
    assert r.status_code == 413, r.text
    assert stored_files(media_dir) == []


async def test_image_decompression_bomb_rejected(world: World, media_dir: Path) -> None:
    buf = io.BytesIO()
    Image.new("1", (10_000, 10_000)).save(buf, "PNG")  # 100 MP, a few KB on the wire
    assert len(buf.getvalue()) < 1_000_000
    r = await upload(world.client, world.a2, buf.getvalue(), space_id=world.space_a)
    assert r.status_code == 413
    assert stored_files(media_dir) == []
    assert await sql(world.db_url, "SELECT 1 FROM attachments") == []


async def test_upload_roles(world: World, media_dir: Path) -> None:
    viewer = await upload(world.client, world.a3, png_bytes(), space_id=world.space_a)
    assert viewer.status_code == 403 and viewer.json()["code"] == "forbidden_role"
    outsider = await upload(world.client, world.b1, png_bytes(), space_id=world.space_a)
    assert outsider.status_code == 404
    missing = await upload(world.client, world.a2, png_bytes(), space_id="not-a-uuid")
    assert missing.status_code == 422
    anon = await upload(world.client, {}, png_bytes(), space_id=world.space_a)
    assert anon.status_code == 401
    assert stored_files(media_dir) == []
    # non-member and unknown-space responses are indistinguishable
    unknown = await upload(
        world.client, world.b1, png_bytes(), space_id="00000000-0000-4000-8000-000000000000"
    )
    assert unknown.status_code == outsider.status_code
    assert {k: v for k, v in unknown.json().items() if k != "request_id"} == {
        k: v for k, v in outsider.json().items() if k != "request_id"
    }


@pytest.mark.parametrize(
    ("data", "audio_only", "expected"),
    [
        (jpeg_bytes(), False, "image/jpeg"),
        (b"GIF89a" + b"\x00" * 20, False, "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", False, "image/webp"),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", True, "audio/wav"),
        (b"OggS\x00\x02" + b"\x00" * 20, True, "audio/ogg"),
        (b"\x1a\x45\xdf\xa3" + b"\x00" * 20, False, "video/webm"),
        (b"\x1a\x45\xdf\xa3" + b"\x00" * 20, True, "audio/webm"),
        (b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00", False, "audio/mp4"),
        (b"\x00\x00\x00\x20ftypisom\x00\x00\x00\x00", True, "audio/mp4"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", True, "audio/mpeg"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 10, True, "audio/mpeg"),
        (b"\xff\xf1\x50\x80" + b"\x00" * 10, True, "audio/aac"),
    ],
)
def test_detect_allow_list(data: bytes, audio_only: bool, expected: str) -> None:
    found = detect(data, audio_only=audio_only)
    assert found is not None and found.content_type == expected


def test_detect_rejects_non_audio_for_voice_and_garbage() -> None:
    assert detect(png_bytes(), audio_only=True) is None
    assert detect(MP4_BYTES[:12].replace(b"isom", b"avif")) is None
    assert detect(b"") is None and detect(b"GIF") is None


async def test_media_gc_dry_run_then_apply(world: World, media_dir: Path, db_url: str) -> None:
    old = await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)
    fresh = await upload(world.client, world.a2, png_bytes((9, 9)), space_id=world.space_a)
    linked = await upload(world.client, world.a2, jpeg_bytes(), space_id=world.space_a)
    long_ago = datetime.now(UTC) - timedelta(hours=30)
    await sql(
        db_url,
        "UPDATE attachments SET created_at = :t WHERE id = :i",
        t=long_ago,
        i=old.json()["id"],
    )
    await sql(
        db_url,
        "UPDATE attachments SET created_at = :t, linked_at = now() WHERE id = :i",
        t=long_ago,
        i=linked.json()["id"],
    )
    sessionmaker = world.client.app.state.sessionmaker  # type: ignore[attr-defined]
    async with sessionmaker() as db:
        dry = await collect_unlinked(db, str(media_dir))
        assert (dry.count, dry.applied) == (1, False)
        assert len(stored_files(media_dir)) == 3
        done = await collect_unlinked(db, str(media_dir), apply=True)
        assert (done.count, done.applied) == (1, True)
    assert len(stored_files(media_dir)) == 2
    rows = await sql(db_url, "SELECT id FROM attachments")
    assert {str(r[0]) for r in rows} == {fresh.json()["id"], linked.json()["id"]}
