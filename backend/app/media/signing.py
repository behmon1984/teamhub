"""Short-lived HMAC-signed download URLs for media."""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass

from app.config import Settings


@dataclass(frozen=True)
class SignedUrl:
    url: str
    expires_at: int  # unix seconds


def _key(settings: Settings) -> bytes:
    if settings.media_url_key is not None:
        return settings.media_url_key.get_secret_value().encode()
    if settings.jwt_signing_key is None:
        raise RuntimeError(
            "media URL signing needs TEAMHUB_MEDIA_URL_KEY or TEAMHUB_JWT_SIGNING_KEY"
        )
    # Domain-separated derivation so a media signature can never be a JWT signature.
    base = settings.jwt_signing_key.get_secret_value().encode()
    return hmac.new(base, b"teamhub-media-url-v1", hashlib.sha256).digest()


def _sig(settings: Settings, attachment_id: uuid.UUID, exp: int) -> str:
    msg = f"{attachment_id}.{exp}".encode()
    return hmac.new(_key(settings), msg, hashlib.sha256).hexdigest()


def sign_media_url(
    settings: Settings, base_url: str, attachment_id: uuid.UUID, *, now: float | None = None
) -> SignedUrl:
    exp = int((time.time() if now is None else now) + settings.media_url_ttl_seconds)
    sig = _sig(settings, attachment_id, exp)
    base = base_url.rstrip("/")
    return SignedUrl(f"{base}/v1/media/{attachment_id}?exp={exp}&sig={sig}", exp)


def verify_media_signature(
    settings: Settings, attachment_id: uuid.UUID, exp: int, sig: str, *, now: float | None = None
) -> bool:
    if (time.time() if now is None else now) > exp:
        return False
    return hmac.compare_digest(_sig(settings, attachment_id, exp), sig)
