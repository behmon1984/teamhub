"""Errors raised by the Plane client.

None of these ever carry the API key, request headers or the full request URL with
query string. Server error bodies are truncated and scrubbed of the key before they
are stored.
"""

from __future__ import annotations

_MAX_DETAIL = 300


def scrub(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove known secret values from ``text`` and truncate it."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    if len(text) > _MAX_DETAIL:
        text = text[:_MAX_DETAIL] + "..."
    return text


class PlaneError(Exception):
    """Base class for all Plane client errors."""


class PlaneNotConfiguredError(PlaneError):
    """No Plane base URL is configured (``TEAMHUB_PLANE_BASE_URL``)."""


class PlaneTransportError(PlaneError):
    """Network-level failure (connect/read timeout, DNS, TLS, ...)."""

    def __init__(self, method: str, path: str, reason: str) -> None:
        self.method = method
        self.path = path
        self.reason = reason
        super().__init__(f"Plane transport error on {method} {path}: {reason}")


class PlaneAPIError(PlaneError):
    """Plane answered with a non-success status."""

    def __init__(self, status_code: int, method: str, path: str, detail: str = "") -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.detail = detail
        suffix = f": {detail}" if detail else ""
        super().__init__(f"Plane API {status_code} on {method} {path}{suffix}")


class PlaneAuthError(PlaneAPIError):
    """401 (bad/expired key) or 403 (key lacks permission for the resource)."""


class PlaneNotFoundError(PlaneAPIError):
    """404 (resource missing, or endpoint not available on this Plane edition)."""


class PlaneConflictError(PlaneAPIError):
    """409 (e.g. duplicate external_id/external_source)."""


class PlaneValidationError(PlaneAPIError):
    """400 (payload rejected by Plane)."""


class PlaneRateLimitError(PlaneAPIError):
    """429 after retries were exhausted."""

    def __init__(
        self,
        method: str,
        path: str,
        retry_after: float | None,
        detail: str = "",
    ) -> None:
        self.retry_after = retry_after
        super().__init__(429, method, path, detail)


class PlaneServerError(PlaneAPIError):
    """5xx after retries were exhausted."""


class PlaneResponseError(PlaneError):
    """A 2xx response did not match the expected shape."""
