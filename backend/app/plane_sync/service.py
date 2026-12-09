"""Per-space Plane link access, assignee resolution, member labels and sync health.

Nothing here logs or returns the API key / webhook secret; plaintext lives only in local
variables for the duration of a call (``SecretStr`` for the key).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.crypto import secret_box
from app.models import PlaneEvent, PlaneLink, Space, User
from app.plane.client import PlaneClient
from app.plane.errors import PlaneConflictError, PlaneError
from app.plane_sync.pacing import PacedTransport, gate_for
from app.schemas.plane import SyncHealth

LAG_AFTER = timedelta(minutes=15)
DOWN_AFTER = timedelta(hours=1)
ROLE_MEMBER = 15


class PlaneNotLinked(Exception):
    """The space has no Plane link."""


@dataclass(frozen=True)
class PlaneEnv:
    """Everything needed to talk to Plane; tests swap ``transport`` for a fake Plane."""

    settings: Settings
    transport: httpx.AsyncBaseTransport | None = None
    sleep: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep)


def now() -> datetime:
    return datetime.now(UTC)


def _aad(space_id: UUID, column: str) -> bytes:
    return f"plane_links:{column}:{space_id}".encode()


def encrypt_link_secrets(
    settings: Settings, space_id: UUID, api_key: str, webhook_secret: str
) -> tuple[bytes, bytes]:
    box = secret_box(settings)
    return (
        box.encrypt(api_key, _aad(space_id, "api_key")),
        box.encrypt(webhook_secret, _aad(space_id, "webhook_secret")),
    )


def decrypt_api_key(settings: Settings, link: PlaneLink) -> SecretStr:
    plain = secret_box(settings).decrypt(link.api_key_enc, _aad(link.space_id, "api_key"))
    return SecretStr(plain.decode("utf-8"))


def decrypt_webhook_secret(settings: Settings, link: PlaneLink) -> bytes:
    return secret_box(settings).decrypt(
        link.webhook_secret_enc, _aad(link.space_id, "webhook_secret")
    )


def make_client(
    env: PlaneEnv, space_id: UUID, workspace_slug: str, api_key: SecretStr
) -> PlaneClient:
    """Plane client for one workspace, paced to the per-key request budget."""
    inner = env.transport or httpx.AsyncHTTPTransport()
    gate = gate_for(space_id, env.settings.plane_requests_per_minute)
    return PlaneClient(
        env.settings.plane_base_url,
        workspace_slug,
        api_key,
        transport=PacedTransport(inner, gate),
        sleep=env.sleep,
    )


async def get_link(db: AsyncSession, space_id: UUID) -> PlaneLink | None:
    return await db.get(PlaneLink, space_id)


async def get_client_for_space(db: AsyncSession, space_id: UUID, env: PlaneEnv) -> PlaneClient:
    """Decrypt the space's key and build a client. Raises ``PlaneNotLinked``."""
    link = await get_link(db, space_id)
    if link is None:
        raise PlaneNotLinked
    return make_client(env, space_id, link.workspace_slug, decrypt_api_key(env.settings, link))


async def validate_credentials(client: PlaneClient) -> None:
    """One cheap authenticated call (first page of projects). Raises ``PlaneError``."""
    iterator = client.iter_projects()
    try:
        await anext(iterator, None)
    finally:
        await iterator.aclose()  # type: ignore[attr-defined]


async def is_linked(db: AsyncSession, space_id: UUID) -> bool:
    return await db.get(PlaneLink, space_id) is not None


def error_summary(exc: BaseException) -> str:
    """Short, secret-free description for ``last_error`` / ``plane_events.error``."""
    if isinstance(exc, PlaneError):
        return f"{type(exc).__name__}: {exc}"[:300]
    return type(exc).__name__


# ---- assignee ownership (ADR-0002 option A) -------------------------------------------


@dataclass(frozen=True)
class EffectiveAssignee:
    user_id: UUID | None
    # Real Plane assignee id; only set once the user is mapped to a Plane member.
    plane_member_id: str | None
    source: Literal["none", "teamhub", "plane"]


def effective_assignee(
    teamhub_user_id: UUID | None,
    plane_map: Mapping[UUID, str | None],
    *,
    plane_assignee_ids: list[str] | None = None,
) -> EffectiveAssignee:
    """The single place that decides who an item is assigned to.

    * TeamHub owns the assignee: ``teamhub_user_id`` wins. Until the user is mapped
      (``plane_map[user_id]`` is a Plane member id) the assignment is only represented in Plane
      by the per-member label (``source="teamhub"``).
    * Once mapped, the real Plane assignee is used (``source="plane"``, ``plane_member_id`` set).
    * With no TeamHub assignee, a Plane assignee that maps back to a TeamHub user is adopted
      (an item assigned directly in Plane).
    """
    if teamhub_user_id is not None:
        member = plane_map.get(teamhub_user_id)
        if member:
            return EffectiveAssignee(teamhub_user_id, member, "plane")
        return EffectiveAssignee(teamhub_user_id, None, "teamhub")
    by_plane = {m: u for u, m in plane_map.items() if m}
    for pid in plane_assignee_ids or []:
        if pid in by_plane:
            return EffectiveAssignee(by_plane[pid], pid, "plane")
    return EffectiveAssignee(None, None, "none")


def member_label_name(user: User) -> str:
    return f"\U0001f464 {user.name}"[:255]


async def ensure_member_label(client: PlaneClient, plane_project_id: UUID, user: User) -> UUID:
    """Return the id of the per-member label ``👤 <name>``, creating it in Plane if missing."""
    name = member_label_name(user)
    existing = await _find_label(client, plane_project_id, name)
    if existing is not None:
        return existing
    try:
        return (await client.create_label(plane_project_id, name)).id
    except PlaneConflictError:  # created concurrently
        found = await _find_label(client, plane_project_id, name)
        if found is None:
            raise
        return found


async def _find_label(client: PlaneClient, plane_project_id: UUID, name: str) -> UUID | None:
    async for label in client.iter_labels(plane_project_id):
        if label.name == name:
            return label.id
    return None


# ---- sync health ----------------------------------------------------------------------


async def sync_health(
    db: AsyncSession, space_id: UUID, *, at: datetime | None = None
) -> SyncHealth:
    """SyncHealth for a space (also drives ``PlaneLinkStatus.healthy``).

    ``ok``: recent webhook/reconcile signal and no error. ``lagging``: signal older than 15 min
    or the last run errored. ``down``: no link, or no signal for an hour.
    """
    link = await get_link(db, space_id)
    if link is None:
        return SyncHealth(status="down", pending_events=0)
    at = at or now()
    pending = (
        await db.scalar(
            select(func.count())
            .select_from(PlaneEvent)
            .where(PlaneEvent.space_id == space_id, PlaneEvent.processed_at.is_(None))
        )
        or 0
    )
    signals = [t for t in (link.last_webhook_at, link.last_reconcile_at) if t is not None]
    last_signal = max(signals) if signals else link.created_at
    age = at - last_signal
    status: Literal["ok", "lagging", "down"]
    if age > DOWN_AFTER:
        status = "down"
    elif age > LAG_AFTER or link.last_error:
        status = "lagging"
    else:
        status = "ok"
    return SyncHealth(
        status=status,
        last_webhook_at=link.last_webhook_at,
        last_reconcile_at=link.last_reconcile_at,
        pending_events=pending,
    )


async def active_space(db: AsyncSession, space_id: UUID) -> Space | None:
    return await db.scalar(select(Space).where(Space.id == space_id, Space.deleted_at.is_(None)))


__all__ = [
    "EffectiveAssignee",
    "PlaneEnv",
    "PlaneNotLinked",
    "active_space",
    "decrypt_api_key",
    "decrypt_webhook_secret",
    "effective_assignee",
    "encrypt_link_secrets",
    "ensure_member_label",
    "error_summary",
    "get_client_for_space",
    "get_link",
    "is_linked",
    "make_client",
    "member_label_name",
    "now",
    "sync_health",
    "validate_credentials",
]
