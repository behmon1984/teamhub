"""Create/remove the per-space Plane link (used by the server CLI; never by the HTTP API)."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PlaneLink, Space
from app.plane.errors import PlaneError
from app.plane_sync.service import (
    PlaneEnv,
    encrypt_link_secrets,
    make_client,
    now,
    validate_credentials,
)


class LinkError(Exception):
    """Operator-facing failure. The message never contains a secret value."""


async def space_by_slug(db: AsyncSession, slug: str) -> Space:
    space = await db.scalar(select(Space).where(Space.slug == slug, Space.deleted_at.is_(None)))
    if space is None:
        raise LinkError(f"unknown space '{slug}'")
    return space


async def link_space(
    db: AsyncSession,
    env: PlaneEnv,
    space: Space,
    workspace_slug: str,
    api_key: str,
    webhook_secret: str,
) -> None:
    """Validate the key with one Plane call, then store both secrets encrypted."""
    if not api_key or not webhook_secret:
        raise LinkError("API key and webhook secret must both be non-empty")
    if not env.settings.plane_base_url:
        raise LinkError("TEAMHUB_PLANE_BASE_URL is not set")
    client = make_client(env, space.id, workspace_slug, SecretStr(api_key))
    try:
        await validate_credentials(client)
    except PlaneError as exc:
        raise LinkError(f"Plane rejected the link ({type(exc).__name__})") from None
    finally:
        await client.aclose()
    key_enc, secret_enc = encrypt_link_secrets(env.settings, space.id, api_key, webhook_secret)
    values = {
        "workspace_slug": workspace_slug,
        "api_key_enc": key_enc,
        "webhook_secret_enc": secret_enc,
        "last_error": None,
        "updated_at": now(),
    }
    await db.execute(
        insert(PlaneLink)
        .values(space_id=space.id, **values)
        .on_conflict_do_update(index_elements=[PlaneLink.space_id], set_=values)
    )
    await db.commit()


async def unlink_space(db: AsyncSession, space_id: UUID) -> bool:
    result = cast(
        "CursorResult[Any]",
        await db.execute(delete(PlaneLink).where(PlaneLink.space_id == space_id)),
    )
    await db.commit()
    return bool(result.rowcount)
