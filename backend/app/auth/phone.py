"""Iranian mobile number normalisation and masking."""

from __future__ import annotations

import re

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PHONE_RE = re.compile(r"09[0-9]{9}")


def normalize_digits(value: str) -> str:
    """Map Persian / Arabic-Indic digits to ASCII."""
    return value.translate(_DIGITS)


def normalize_phone(value: str) -> str:
    """Return the canonical ``09xxxxxxxxx`` form or raise ValueError (no value in message)."""
    s = normalize_digits(value).strip()
    for ch in (" ", "-", "(", ")"):
        s = s.replace(ch, "")
    if s.startswith("+98"):
        s = "0" + s[3:]
    elif s.startswith("0098"):
        s = "0" + s[4:]
    if not _PHONE_RE.fullmatch(s):
        raise ValueError("phone must be an Iranian mobile number like 09123456789")
    return s


def mask_phone(phone: str) -> str:
    """0912***6789 — safe for logs."""
    if len(phone) < 8:
        return "***"
    return f"{phone[:4]}***{phone[-4:]}"
