"""Encryption at rest for secrets stored in the database (Plane API keys, webhook secrets).

AES-256-GCM keyed by ``Settings.master_key`` (32 bytes, base64/base64url). Blob layout::

    0x01 || nonce(12) || ciphertext||tag

``aad`` binds a ciphertext to its row/column, so a blob copied to another space or field fails
to decrypt. Nothing here ever logs, raises or reprs plaintext or key material.
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.config import Settings

_VERSION = b"\x01"
_NONCE_LEN = 12
_KEY_LEN = 32


class CryptoError(RuntimeError):
    """Raised for key or ciphertext problems. Messages never contain secret material."""


class SecretBox:
    def __init__(self, master_key: SecretStr) -> None:
        raw = master_key.get_secret_value().strip()
        try:
            key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            raise CryptoError("master_key is not valid base64") from None
        if len(key) != _KEY_LEN:
            raise CryptoError(f"master_key must decode to {_KEY_LEN} bytes")
        self._aead = AESGCM(key)

    def __repr__(self) -> str:
        return "SecretBox(<redacted>)"

    def encrypt(self, plaintext: str | bytes, aad: bytes = b"") -> bytes:
        data = plaintext.encode("utf-8") if isinstance(plaintext, str) else plaintext
        nonce = os.urandom(_NONCE_LEN)
        return _VERSION + nonce + self._aead.encrypt(nonce, data, aad or None)

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes:
        if len(blob) < 1 + _NONCE_LEN + 16 or blob[:1] != _VERSION:
            raise CryptoError("malformed ciphertext")
        nonce = blob[1 : 1 + _NONCE_LEN]
        try:
            return self._aead.decrypt(nonce, blob[1 + _NONCE_LEN :], aad or None)
        except InvalidTag:
            raise CryptoError("decryption failed (wrong key or tampered data)") from None


def secret_box(settings: Settings) -> SecretBox:
    if settings.master_key is None:
        raise CryptoError("master_key is not configured (TEAMHUB_MASTER_KEY[_FILE])")
    return SecretBox(settings.master_key)
