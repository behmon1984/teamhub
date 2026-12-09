"""Webhook intake (persist) and processing (apply to the issue cache). Everything is idempotent."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events import record_event
from app.models import IssueCache, PlaneEvent, PlaneLink, Project
from app.plane_sync import cache, mirror
from app.plane_sync.service import PlaneEnv, error_summary, get_client_for_space, now

log = logging.getLogger("teamhub.plane_sync")

_ACTIONS = {"created": "create", "updated": "update", "deleted": "delete"}


class BadWebhookBody(ValueError):
    """Signed but unusable body (not a JSON object)."""


def parse_body(body: bytes) -> tuple[dict[str, Any], str, str | None, str | None]:
    """(payload, event, action, plane object id) from a signature-verified body."""
    try:
        payload = json.loads(body)
    except ValueError:
        raise BadWebhookBody from None
    if not isinstance(payload, dict):
        raise BadWebhookBody
    event = str(payload.get("event") or "unknown")[:40]
    action = payload.get("action")
    action = _ACTIONS.get(action, action) if isinstance(action, str) else None
    data = payload.get("data")
    plane_id = cache.ref_id(data.get("id")) if isinstance(data, dict) else None
    return payload, event, action[:20] if action else None, plane_id


async def store_event(db: AsyncSession, space_id: UUID, body: bytes) -> UUID | None:
    """Persist a verified delivery. Returns the new event id, or None for a duplicate body.

    Also stamps ``plane_links.last_webhook_at``. Commits.
    """
    payload, event, action, plane_id = parse_body(body)
    row = (
        await db.execute(
            insert(PlaneEvent)
            .values(
                space_id=space_id,
                event=event,
                action=action,
                plane_id=plane_id,
                payload=payload,
                body_sha256=hashlib.sha256(body).hexdigest(),
            )
            .on_conflict_do_nothing(constraint="uq_plane_events_space_body")
            .returning(PlaneEvent.id)
        )
    ).first()
    await db.execute(
        update(PlaneLink).where(PlaneLink.space_id == space_id).values(last_webhook_at=now())
    )
    await db.commit()
    return row[0] if row else None


async def process_event(db: AsyncSession, env: PlaneEnv, event_id: UUID) -> None:
    """Apply one stored event to the cache; marks it processed. Commits."""
    ev = await db.scalar(
        select(PlaneEvent).where(PlaneEvent.id == event_id).with_for_update(skip_locked=True)
    )
    if ev is None or ev.processed_at is not None:
        await db.rollback()
        return
    summary: str | None = None
    payload: dict[str, Any] = {"event": ev.event, "action": ev.action}
    if ev.event == "issue":
        summary = await _apply_issue(db, env, ev, payload)
    # Other events (comments, cycles, ...) are stored for later consumers.
    record_event(
        db,
        ev.space_id,
        "plane_webhook",
        f"{ev.event}.{ev.action or 'event'}",
        summary or f"Plane {ev.event} {ev.action or 'event'} received",
        payload,
    )
    ev.processed_at = now()
    await db.commit()


def _kind_word(labels: list[str]) -> str:
    lowered = {x.lower() for x in labels}
    if "bug" in lowered:
        return "Bug"
    if "feature" in lowered:
        return "Feature"
    return "Task"


def _issue_summary(row: IssueCache | None, project: Project, verb: str, before: str | None) -> str:
    if row is None:
        return f"Task {verb}"
    ref = f"{project.slug.upper()}-{row.sequence_id}" if row.sequence_id else project.slug.upper()
    word = _kind_word(list(row.label_names))
    if verb == "updated" and row.state_name and row.state_name != before:
        return f"{word} {ref} moved to {row.state_name}"
    return f"{word} {ref} {verb}"


async def _apply_issue(
    db: AsyncSession, env: PlaneEnv, ev: PlaneEvent, payload: dict[str, Any]
) -> str | None:
    """Apply an issue event to the cache; returns a feed summary (never the issue title)."""
    if ev.action == "delete":
        if ev.plane_id:
            await cache.delete_issue(db, ev.space_id, ev.plane_id)
        return "Task deleted in Plane"
    data = ev.payload.get("data")
    if not isinstance(data, dict):
        return None
    plane_project = cache.ref_id(data.get("project"))
    if plane_project is None:
        return None
    project = await cache.find_project(db, ev.space_id, plane_project)
    if project is None:
        return None  # not a project TeamHub tracks in this space
    client = None
    issue_id = cache.ref_id(data.get("id"))
    before = (
        await db.get(IssueCache, (ev.space_id, issue_id), populate_existing=True)
        if issue_id
        else None
    )
    before_state = before.state_name if before is not None else None
    try:
        if cache.needs_meta(data):
            client = await get_client_for_space(db, ev.space_id, env)
        if await cache.upsert_from_dict(db, client, ev.space_id, project, data):
            await db.flush()
            await mirror.mirror_issue_data(db, ev.space_id, project, data)
    finally:
        if client is not None:
            await client.aclose()
    await db.flush()
    row = (
        await db.get(IssueCache, (ev.space_id, issue_id), populate_existing=True)
        if issue_id
        else None
    )
    payload.update(
        project_id=str(project.id),
        plane_issue_id=issue_id,
        sequence_id=row.sequence_id if row is not None else None,
        state_group=row.state_group if row is not None else None,
    )
    verb = "created" if before is None and ev.action == "create" else "updated"
    return _issue_summary(row, project, verb, before_state)


async def process_event_by_id(
    sessionmaker: async_sessionmaker[AsyncSession], env: PlaneEnv, event_id: UUID
) -> None:
    """Background entry point. Never raises; failures are recorded on the event row."""
    try:
        async with sessionmaker() as db:
            try:
                await process_event(db, env, event_id)
            except Exception as exc:
                await db.rollback()
                summary = error_summary(exc)
                await db.execute(
                    update(PlaneEvent)
                    .where(PlaneEvent.id == event_id, PlaneEvent.processed_at.is_(None))
                    .values(processed_at=now(), error=summary)
                )
                await db.commit()
                log.warning(
                    "plane event processing failed",
                    extra={"event_id": str(event_id), "error_type": type(exc).__name__},
                )
    except Exception as exc:  # DB itself unavailable: nothing more to do, reconcile repairs
        log.error("plane event bookkeeping failed", extra={"error_type": type(exc).__name__})
