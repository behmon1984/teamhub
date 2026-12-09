from __future__ import annotations

import time
import uuid
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from media_helpers import MP4_BYTES, jpeg_bytes, png_bytes, upload, wav_bytes
from tenancy_helpers import World

from app.config import Settings
from app.media.signing import sign_media_url, verify_media_signature


def _strip(body: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in body.items() if k != "request_id"}


async def _signed(w: World, who: dict[str, str], att_id: str) -> str:
    r = await w.client.get(f"/v1/attachments/{att_id}", headers=who, params={"redirect": "false"})
    assert r.status_code == 200, r.text
    return str(r.json()["url"])


async def test_get_attachment_url_and_download_headers(world: World) -> None:
    img = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    url = await _signed(world, world.a2, img["id"])
    # the signed route needs no bearer token
    r = await world.client.get(url)
    assert r.status_code == 200
    assert r.content == png_bytes()
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]

    vid = (
        await upload(world.client, world.a2, MP4_BYTES, filename="v.mp4", space_id=world.space_a)
    ).json()
    r = await world.client.get(await _signed(world, world.a2, vid["id"]))
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["content-type"] == "video/mp4"
    aud = (
        await upload(world.client, world.a2, wav_bytes(), filename="a.wav", space_id=world.space_a)
    ).json()
    r = await world.client.get(await _signed(world, world.a2, aud["id"]))
    assert r.headers["content-disposition"].startswith("attachment")


async def test_get_attachment_expiry_field_and_redirect_default(world: World) -> None:
    img = (await upload(world.client, world.a2, jpeg_bytes(), space_id=world.space_a)).json()
    r = await world.client.get(
        f"/v1/attachments/{img['id']}", headers=world.a2, params={"redirect": "false"}
    )
    assert set(r.json()) == {"url", "expires_at"}
    r = await world.client.get(f"/v1/attachments/{img['id']}", headers=world.a2)
    assert r.status_code == 302
    assert "/v1/media/" in r.headers["location"]
    assert (await world.client.get(r.headers["location"])).status_code == 200


async def test_any_space_member_including_viewer_can_read(world: World) -> None:
    img = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    for who in (world.a1, world.a3, world.admin):
        r = await world.client.get(
            f"/v1/attachments/{img['id']}", headers=who, params={"redirect": "false"}
        )
        assert r.status_code == 200


async def test_cross_space_idor_get_attachment(world: World) -> None:
    img = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    other = await world.client.get(
        f"/v1/attachments/{img['id']}", headers=world.b1, params={"redirect": "false"}
    )
    unknown = await world.client.get(
        f"/v1/attachments/{uuid.uuid4()}", headers=world.b1, params={"redirect": "false"}
    )
    assert other.status_code == 404
    assert _strip(other.json()) == _strip(unknown.json())
    assert (await world.client.get(f"/v1/attachments/{img['id']}")).status_code == 401


async def test_private_upload_is_uploader_only(world: World) -> None:
    img = (await upload(world.client, world.a2, png_bytes())).json()  # no space
    mine = await world.client.get(
        f"/v1/attachments/{img['id']}", headers=world.a2, params={"redirect": "false"}
    )
    assert mine.status_code == 200
    for who in (world.a1, world.a3, world.b1):
        r = await world.client.get(
            f"/v1/attachments/{img['id']}", headers=who, params={"redirect": "false"}
        )
        assert r.status_code == 404


async def test_signed_url_replay_for_another_attachment_fails(world: World) -> None:
    a = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    b = (await upload(world.client, world.b1, jpeg_bytes(), space_id=world.space_b)).json()
    url_a = urlparse(await _signed(world, world.a2, a["id"]))
    qs = parse_qs(url_a.query)
    replay = await world.client.get(
        f"/v1/media/{b['id']}", params={"exp": qs["exp"][0], "sig": qs["sig"][0]}
    )
    assert replay.status_code == 404
    assert (await world.client.get(url_a.geturl())).status_code == 200


async def test_expired_tampered_and_garbage_signed_urls_rejected(world: World) -> None:
    a = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    settings: Settings = world.client.app.state.settings  # type: ignore[attr-defined]
    att = uuid.UUID(a["id"])
    expired = sign_media_url(settings, "http://test", att, now=time.time() - 3600)
    assert (await world.client.get(expired.url)).status_code == 404
    fresh = sign_media_url(settings, "http://test", att)
    assert (await world.client.get(fresh.url)).status_code == 200
    assert (await world.client.get(fresh.url[:-3] + "000")).status_code == 404
    assert (await world.client.get(f"/v1/media/{att}?exp=9999999999&sig=zz")).status_code == 404
    assert (await world.client.get(f"/v1/media/{att}?exp=notanint&sig=zz")).status_code == 422
    unknown = sign_media_url(settings, "http://test", uuid.uuid4())
    assert (await world.client.get(unknown.url)).status_code == 404


def test_signing_keys_are_separate(make_settings) -> None:  # type: ignore[no-untyped-def]
    att = uuid.uuid4()
    s1 = make_settings()
    s2 = make_settings(media_url_key="another-media-key")
    url = sign_media_url(s1, "http://t", att)
    q = parse_qs(urlparse(url.url).query)
    assert verify_media_signature(s1, att, int(q["exp"][0]), q["sig"][0])
    assert not verify_media_signature(s2, att, int(q["exp"][0]), q["sig"][0])
    assert url.expires_at - time.time() <= 300


async def test_ttl_is_five_minutes(world: World) -> None:
    a = (await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)).json()
    r = await world.client.get(
        f"/v1/attachments/{a['id']}", headers=world.a2, params={"redirect": "false"}
    )
    exp = datetime.fromisoformat(r.json()["expires_at"]).timestamp()
    assert 250 < exp - time.time() <= 300
