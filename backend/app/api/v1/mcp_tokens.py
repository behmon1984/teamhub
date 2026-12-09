"""/v1/me/mcp-tokens: manage the caller's own MCP access tokens (tag ``mcp-tokens``)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.api.deps import DB
from app.api.errors import ApiError
from app.api.pagination import Pagination, paginate
from app.auth.deps import CurrentUser
from app.mcp.tokens import MAX_ACTIVE_TOKENS, active_filter, generate_token
from app.models import McpToken
from app.schemas.tenancy import Page

router = APIRouter(prefix="/me/mcp-tokens", tags=["mcp-tokens"])


class McpTokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=80)
    expires_at: datetime | None = None


class McpTokenOut(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    expires_at: datetime | None = None


class McpTokenCreated(McpTokenOut):
    token: str


def _out(t: McpToken) -> McpTokenOut:
    return McpTokenOut(
        id=t.id,
        name=t.name,
        prefix=t.prefix,
        created_at=t.created_at,
        last_used_at=t.last_used_at,
        expires_at=t.expires_at,
    )


@router.get("", operation_id="listMcpTokens")
async def list_mcp_tokens(user: CurrentUser, db: DB, page: Pagination) -> Page[McpTokenOut]:
    stmt = (
        select(McpToken)
        .where(McpToken.user_id == user.id, McpToken.revoked_at.is_(None))
        .order_by(McpToken.created_at.desc(), McpToken.id.desc())
    )
    data = await paginate(db, stmt, page, lambda r: _out(r[0]))
    return Page[McpTokenOut](**data)


@router.post("", operation_id="createMcpToken", status_code=201)
async def create_mcp_token(body: McpTokenCreate, user: CurrentUser, db: DB) -> McpTokenCreated:
    if not body.name.strip():
        raise ApiError(422, "validation_error", "name must not be empty")
    if body.expires_at is not None:
        expires = body.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC):
            raise ApiError(422, "validation_error", "expires_at must be in the future")
        body = body.model_copy(update={"expires_at": expires})
    active = await db.scalar(
        select(func.count())
        .select_from(McpToken)
        .where(McpToken.user_id == user.id, active_filter())
    )
    if (active or 0) >= MAX_ACTIVE_TOKENS:
        raise ApiError(
            409, "conflict", f"at most {MAX_ACTIVE_TOKENS} active MCP tokens; revoke one first"
        )
    plaintext, prefix, digest = generate_token()
    token = McpToken(
        user_id=user.id,
        name=body.name.strip(),
        prefix=prefix,
        token_hash=digest,
        expires_at=body.expires_at,
    )
    db.add(token)
    await db.commit()
    await db.refresh(token)
    return McpTokenCreated(**_out(token).model_dump(), token=plaintext)


@router.delete("/{token_id}", operation_id="revokeMcpToken", status_code=204)
async def revoke_mcp_token(token_id: uuid.UUID, user: CurrentUser, db: DB) -> None:
    token = await db.scalar(
        select(McpToken).where(McpToken.id == token_id, McpToken.user_id == user.id)
    )
    if token is None:
        raise ApiError(404, "not_found", "Not Found")
    if token.revoked_at is None:
        token.revoked_at = datetime.now(UTC)
        await db.commit()
