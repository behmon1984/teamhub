"""Everything that talks to Plane for work items: payload building, labels, states, errors.

User text is always HTML-escaped before it goes into ``description_html`` / ``comment_html``.
Attachments are NOT uploaded to Plane (see docs/adr/0004-work-items.md): Plane gets a plain line
"N attachment(s) in TeamHub" (signed TeamHub URLs expire, so they never go into Plane).
"""

from __future__ import annotations

import html
import time
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.events import record_event
from app.models import Project, WorkItemKind
from app.plane.client import PlaneClient
from app.plane.errors import PlaneAPIError, PlaneConflictError, PlaneError, PlaneRateLimitError
from app.plane.models import State
from app.plane_sync.service import PlaneEnv, PlaneNotLinked, get_client_for_space

KIND_LABELS = {WorkItemKind.bug: "Bug", WorkItemKind.task: "Task"}
MEMBER_LABEL_PREFIX = "\U0001f464 "
STATES_TTL = 300.0
_STATES: dict[tuple[UUID, UUID], tuple[float, list[State]]] = {}


def plane_error(exc: PlaneError) -> ApiError:
    """502 for every Plane failure; ``plane_rejected`` for Plane 4xx (except 429)."""
    if (
        isinstance(exc, PlaneAPIError)
        and not isinstance(exc, PlaneRateLimitError)
        and 400 <= exc.status_code < 500
    ):
        return ApiError(502, "plane_rejected", "Plane rejected the request")
    return ApiError(502, "plane_unavailable", "Plane is unavailable, nothing was saved")


async def plane_failure(
    db: AsyncSession, space_id: UUID, project_id: UUID, op: str, exc: PlaneError | None = None
) -> ApiError:
    """Roll back, record a ``system`` event for the Plane write failure and return the 502.

    The event is committed on its own so it survives the rolled-back request. It carries the
    operation and the stable error code only (no Plane response text).
    """
    err = (
        plane_error(exc)
        if exc is not None
        else ApiError(502, "plane_unavailable", "Plane link is not available")
    )
    await db.rollback()
    record_event(
        db,
        space_id,
        "system",
        "plane.write_failed",
        f"Plane write failed ({op}): {err.code}",
        {
            "op": op,
            "code": err.code,
            "project_id": project_id,
            "error_type": type(exc).__name__ if exc is not None else "PlaneNotLinked",
        },
    )
    await db.commit()
    return err


@dataclass
class PlaneCtx:
    client: PlaneClient
    space_id: UUID
    plane_project_id: UUID

    async def aclose(self) -> None:
        await self.client.aclose()


async def plane_context(db: AsyncSession, env: PlaneEnv, project: Project) -> PlaneCtx | None:
    """None when the space has no Plane link or the project is not mapped to a Plane project."""
    if not project.plane_project_id:
        return None
    try:
        ppid = UUID(project.plane_project_id)
    except ValueError:
        return None
    try:
        client = await get_client_for_space(db, project.space_id, env)
    except PlaneNotLinked:
        return None
    return PlaneCtx(client, project.space_id, ppid)


# ---- HTML -----------------------------------------------------------------------------


def text_to_html(text: str) -> str:
    """Escape and wrap plain text: blank line = new paragraph, newline = ``<br>``."""
    out = []
    for para in text.replace("\r\n", "\n").split("\n\n"):
        if para.strip():
            out.append("<p>" + html.escape(para.strip(), quote=True).replace("\n", "<br>") + "</p>")
    return "".join(out)


def build_description_html(
    *,
    description: str,
    repro_steps: str | None,
    creator_name: str,
    work_item_id: UUID,
    attachment_count: int,
    has_voice: bool,
    base_url: str | None,
) -> str:
    parts = [text_to_html(description)]
    if repro_steps and repro_steps.strip():
        parts.append("<h3>Steps to reproduce</h3>" + text_to_html(repro_steps))
    if attachment_count:
        parts.append(f"<p>{attachment_count} attachment(s) in TeamHub</p>")
    if has_voice:
        parts.append("<p>Voice note in TeamHub</p>")
    ref = html.escape(str(work_item_id))
    link = f" · {html.escape(base_url.rstrip('/'))}/v1/work-items/{ref}" if base_url else ""
    parts.append(
        f"<p>Reported by {html.escape(creator_name)} · TeamHub work item <code>{ref}</code>"
        f"{link}</p>"
    )
    return "".join(parts)


def build_comment_html(
    *, author_name: str, body: str, attachment_count: int, has_voice: bool
) -> str:
    parts = [f"<p><strong>{html.escape(author_name)}</strong></p>", text_to_html(body)]
    if attachment_count:
        parts.append(f"<p>{attachment_count} attachment(s) in TeamHub</p>")
    if has_voice:
        parts.append("<p>Voice note in TeamHub</p>")
    return "".join(parts)


# ---- labels / states ------------------------------------------------------------------


async def ensure_named_label(client: PlaneClient, plane_project_id: UUID, name: str) -> UUID:
    async for label in client.iter_labels(plane_project_id):
        if label.name == name:
            return label.id
    try:
        return (await client.create_label(plane_project_id, name)).id
    except PlaneConflictError:
        async for label in client.iter_labels(plane_project_id):
            if label.name == name:
                return label.id
        raise


async def project_states(ctx: PlaneCtx, *, force: bool = False) -> list[State]:
    key = (ctx.space_id, ctx.plane_project_id)
    hit = _STATES.get(key)
    if hit is not None and not force and time.monotonic() - hit[0] < STATES_TTL:
        return hit[1]
    states = [s async for s in ctx.client.iter_states(ctx.plane_project_id)]
    _STATES[key] = (time.monotonic(), states)
    return states


def state_for_group(states: list[State], group: str) -> State | None:
    in_group = [s for s in states if s.group == group]
    if not in_group:
        return None
    defaults = [s for s in in_group if s.default]
    pool = defaults or sorted(in_group, key=lambda s: (s.sequence is None, s.sequence or 0))
    return pool[0]


def find_state(states: list[State], state_id: str) -> State | None:
    wanted = state_id.lower()
    return next((s for s in states if str(s.id) == wanted), None)
