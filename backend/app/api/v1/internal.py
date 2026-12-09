"""Internal STT worker API (``x-internal``). Authenticated only by ``X-Worker-Token``."""

from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import UTC
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from fastapi.security import APIKeyHeader

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.api.v1.media import base_url_for
from app.media import hooks, stt
from app.media.signing import sign_media_url
from app.schemas.media import SttJob, SttResult
from app.tenancy import NotFound

_worker_header = APIKeyHeader(name="X-Worker-Token", auto_error=False)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def require_worker(
    token: Annotated[str | None, Depends(_worker_header)], settings: AppSettings
) -> None:
    """Missing, wrong, or unconfigured token all yield the same 401. User JWTs (sent as
    ``Authorization: Bearer``) are never looked at here."""
    expected = settings.stt_worker_token
    ok = expected is not None and token is not None
    # Compare fixed-length digests in constant time; always do the comparison.
    reference = expected.get_secret_value() if expected is not None else ""
    match = hmac.compare_digest(_digest(token or ""), _digest(reference))
    if not (ok and match):
        raise ApiError(401, "invalid_worker_token", "invalid worker credentials")


router = APIRouter(
    prefix="/internal/stt", tags=["stt-worker"], dependencies=[Depends(require_worker)]
)


@router.post(
    "/jobs/claim",
    operation_id="claimSttJob",
    response_model=SttJob,
    responses={204: {"description": "No job available"}},
    openapi_extra={"x-internal": True},
)
async def claim_stt_job(request: Request, db: DB, settings: AppSettings) -> Response:
    claimed = await stt.claim_next(db, settings)
    if claimed is None:
        return Response(status_code=204)
    hooks.on_voice_updated(claimed.voice)
    signed = sign_media_url(settings, base_url_for(request, settings), claimed.voice.attachment_id)
    if claimed.job.lease_expires_at is None:
        raise ApiError(500, "internal_error", "internal server error")
    body = SttJob(
        job_id=claimed.job.id,
        voice_id=claimed.voice.id,
        audio_url=signed.url,
        duration_seconds=claimed.voice.duration_seconds,
        attempt=claimed.job.attempt,
        lease_expires_at=claimed.job.lease_expires_at.astimezone(UTC),
        deadline_at=claimed.voice.deadline_at.astimezone(UTC),
    )
    return Response(body.model_dump_json(), media_type="application/json")


@router.post(
    "/jobs/{job_id}/result",
    operation_id="submitSttResult",
    status_code=204,
    openapi_extra={"x-internal": True},
)
async def submit_stt_result(
    job_id: uuid.UUID, body: SttResult, db: DB, settings: AppSettings
) -> Response:
    if body.status == "done" and not (body.transcript or "").strip():
        raise ApiError(400, "bad_request", "transcript is required when status is done")
    try:
        voice = await stt.record_result(
            db,
            settings,
            job_id,
            status=body.status,
            transcript=body.transcript,
            duration_seconds=body.duration_seconds,
            error=body.error,
            retryable=body.retryable,
        )
    except stt.JobNotFound:
        raise NotFound() from None
    except stt.JobConflict:
        raise ApiError(409, "conflict", "job is not leased (expired or already finished)") from None
    hooks.on_voice_updated(voice)
    return Response(status_code=204)
