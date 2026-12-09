"""HTTP client for the STT job API (docs/openapi.yaml: claimSttJob, submitSttResult).

Never logs the token, signed audio URLs, audio or transcript.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from urllib.parse import urljoin
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

# httpx logs full request URLs at INFO; audio URLs are signed, so keep them out of the logs
# whatever the root level is.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


class ApiError(Exception):
    """API unreachable or answered unexpectedly. ``status`` is None for transport errors."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AudioError(Exception):
    """Audio could not be fetched. ``retryable`` False for 404/410 (gone for good)."""

    def __init__(self, code: str, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class AudioTooLargeError(Exception):
    pass


class SttJob(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job_id: UUID
    voice_id: UUID
    audio_url: str
    attempt: int
    duration_seconds: float | None = None
    # Absent on older APIs; the worker then falls back to its own limit.
    deadline_at: datetime | None = None


class ApiClient:
    def __init__(
        self,
        base_url: str,
        token: SecretStr,
        *,
        timeout: float = 30.0,
        download_timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/") + "/"
        self._token = token
        self._download_timeout = download_timeout
        self._client = httpx.AsyncClient(
            timeout=timeout, transport=transport, follow_redirects=False
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _auth(self) -> dict[str, str]:
        return {"X-Worker-Token": self._token.get_secret_value()}

    async def claim(self) -> SttJob | None:
        try:
            resp = await self._client.post(
                urljoin(self._base_url, "v1/internal/stt/jobs/claim"), headers=self._auth()
            )
        except httpx.HTTPError as exc:
            raise ApiError(f"claim failed ({type(exc).__name__})") from None
        if resp.status_code == 204:
            return None
        if resp.status_code != 200:
            raise ApiError(f"claim returned {resp.status_code}", resp.status_code)
        try:
            return SttJob.model_validate(resp.json())
        except ValueError:
            raise ApiError("claim returned an invalid body", 200) from None

    async def submit(
        self,
        job_id: UUID,
        *,
        status: str,
        transcript: str | None = None,
        duration_seconds: float | None = None,
        error: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        body: dict[str, Any] = {"status": status}
        if transcript is not None:
            body["transcript"] = transcript
        if duration_seconds is not None:
            body["duration_seconds"] = duration_seconds
        if error is not None:
            body["error"] = error
        if retryable is not None:
            body["retryable"] = retryable
        try:
            resp = await self._client.post(
                urljoin(self._base_url, f"v1/internal/stt/jobs/{job_id}/result"),
                headers=self._auth(),
                json=body,
            )
        except httpx.HTTPError as exc:
            raise ApiError(f"submit failed ({type(exc).__name__})") from None
        if resp.status_code != 204:
            raise ApiError(f"submit returned {resp.status_code}", resp.status_code)

    async def download(self, audio_url: str, max_bytes: int) -> bytes:
        """Streams the audio, aborting once it exceeds ``max_bytes``. No worker token is sent."""
        url = urljoin(self._base_url, audio_url)
        try:
            async with self._client.stream("GET", url, timeout=self._download_timeout) as resp:
                if resp.status_code in (404, 410):
                    raise AudioError("audio_gone", retryable=False)
                if resp.status_code != 200:
                    raise AudioError("audio_unavailable", retryable=True)
                declared = resp.headers.get("content-length")
                if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                    raise AudioTooLargeError
                chunks = bytearray()
                async for chunk in _iter(resp):
                    chunks += chunk
                    if len(chunks) > max_bytes:
                        raise AudioTooLargeError
                return bytes(chunks)
        except httpx.HTTPError:
            raise AudioError("audio_unavailable", retryable=True) from None


def _iter(resp: httpx.Response) -> AsyncIterator[bytes]:
    return resp.aiter_bytes()
