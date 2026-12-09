"""Email address normalisation, validation and masking (no external dependency)."""

from __future__ import annotations

MAX_EMAIL_LENGTH = 254
# Characters that would let one "address" be read as a list, a display name or a header.
_FORBIDDEN = frozenset(',;:<>()[]\\"')
_INVALID = "email must be an address like name@example.com"


def normalize_email(value: str) -> str:
    """Return the stripped, lower-cased address or raise ValueError (no value in message)."""
    s = value.strip().lower()
    if len(s) > MAX_EMAIL_LENGTH or s.count("@") != 1:
        raise ValueError(_INVALID)
    if any(ch.isspace() or not ch.isprintable() or ch in _FORBIDDEN for ch in s):
        raise ValueError(_INVALID)
    local, domain = s.split("@")
    labels = domain.split(".")
    if not local or len(labels) < 2 or not all(labels):
        raise ValueError(_INVALID)
    return s


def mask_email(email: str) -> str:
    """a***@example.com — safe for logs."""
    local, sep, domain = email.partition("@")
    if not sep or not local:
        return "***"
    return f"{local[0]}***@{domain}"
