"""Cursor pagination. The cursor is opaque to clients (base64 of a row offset)."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError


@dataclass(frozen=True)
class PageParams:
    cursor: int
    limit: int


def _page_params(
    cursor: Annotated[str | None, Query(description="Opaque cursor from `next_cursor`.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> PageParams:
    offset = 0
    if cursor:
        try:
            offset = int(base64.urlsafe_b64decode(cursor.encode()).decode().removeprefix("o:"))
        except (ValueError, binascii.Error):
            raise ApiError(400, "validation_error", "invalid cursor") from None
        if offset < 0:
            raise ApiError(400, "validation_error", "invalid cursor")
    return PageParams(cursor=offset, limit=limit)


Pagination = Annotated[PageParams, Depends(_page_params)]


async def paginate(
    db: AsyncSession, stmt: Any, params: PageParams, convert: Callable[[Any], Any]
) -> dict[str, Any]:
    rows = (await db.execute(stmt.offset(params.cursor).limit(params.limit + 1))).all()
    more = len(rows) > params.limit
    items = [convert(r) for r in rows[: params.limit]]
    next_cursor = (
        base64.urlsafe_b64encode(f"o:{params.cursor + params.limit}".encode()).decode()
        if more
        else None
    )
    return {"items": items, "next_cursor": next_cursor}
