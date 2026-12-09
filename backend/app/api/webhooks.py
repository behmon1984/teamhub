"""Inbound webhooks (outside ``/v1``): Plane."""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Header, Path, Request, Response

from app.api.deps import DB
from app.api.errors import ApiError
from app.auth.ratelimit import hit
from app.crypto import CryptoError
from app.models import PlaneLink
from app.plane.webhooks import SIGNATURE_HEADER, verify_signature
from app.plane_sync import events
from app.plane_sync import service as ps
from app.tenancy import NotFound

log = logging.getLogger("teamhub.webhooks")
router = APIRouter(tags=["webhooks"])

MAX_BODY_BYTES = 1_048_576  # 1 MB

_BODY_SCHEMA: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/PlaneWebhookPayload"}}
        },
    }
}


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large", "request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/webhooks/plane/{space_id}",
    operation_id="receivePlaneWebhook",
    status_code=200,
    openapi_extra=_BODY_SCHEMA,
)
async def receive_plane_webhook(
    request: Request,
    background: BackgroundTasks,
    db: DB,
    space_id: Annotated[str, Path(json_schema_extra={"format": "uuid"})],
    x_plane_signature: Annotated[
        str | None, Header(alias=SIGNATURE_HEADER, description="HMAC-SHA256 hex of the raw body.")
    ] = None,
) -> Response:
    body = await _read_body(request)

    # Unknown / unlinked space, rate-limited, missing or bad signature: all the SAME 404.
    try:
        sid = uuid.UUID(space_id)
    except ValueError:
        raise NotFound() from None
    link = await db.get(PlaneLink, sid)
    if link is None:
        raise NotFound()
    settings = request.app.state.settings
    try:
        secret = ps.decrypt_webhook_secret(settings, link)
    except CryptoError:
        log.error("plane webhook secret undecryptable", extra={"space_id": space_id})
        raise NotFound() from None
    if not verify_signature(secret, body, x_plane_signature or ""):
        raise NotFound()
    # Rate limit only authenticated deliveries, so unsigned floods cannot use up the budget
    # and make real Plane webhooks drop.
    if not await hit(
        db, "plane_webhook", str(sid), settings.plane_webhook_rate_per_minute, timedelta(minutes=1)
    ):
        # Answered like an unknown space on purpose (the spec has no 429 here, and a distinct
        # status would reveal that the space exists). Plane does not retry non-2xx; reconcile
        # repairs anything dropped.
        log.warning("plane webhook rate limited", extra={"space_id": space_id})
        raise NotFound()

    try:
        event_id = await events.store_event(db, sid, body)
    except events.BadWebhookBody:
        raise ApiError(400, "validation_error", "body must be a JSON object") from None
    if event_id is not None:  # a duplicate body is a no-op 200
        background.add_task(
            events.process_event_by_id,
            request.app.state.sessionmaker,
            request.app.state.plane_env,
            event_id,
        )
    return Response(status_code=200)
