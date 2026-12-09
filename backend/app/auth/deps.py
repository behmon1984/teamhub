"""Authentication dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.auth.tokens import AccessClaims, TokenError, decode_access_token
from app.models import AuthSession, User

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthContext:
    user: User
    session: AuthSession


def _unauthorized(code: str, detail: str) -> ApiError:
    return ApiError(401, code, detail, headers={"WWW-Authenticate": "Bearer"})


async def load_auth_context(db: AsyncSession, claims: AccessClaims) -> AuthContext | None:
    """The live session and active user behind valid claims, or None."""
    row = (
        await db.execute(
            select(AuthSession, User)
            .join(User, User.id == AuthSession.user_id)
            .where(
                AuthSession.id == claims.session_id,
                AuthSession.user_id == claims.user_id,
                AuthSession.revoked_at.is_(None),
                User.is_active.is_(True),
            )
        )
    ).first()
    return None if row is None else AuthContext(user=row[1], session=row[0])


async def get_auth_context(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: DB,
    settings: AppSettings,
) -> AuthContext:
    if creds is None:
        raise _unauthorized("not_authenticated", "authentication required")
    try:
        claims = decode_access_token(settings, creds.credentials)
    except TokenError:
        raise _unauthorized("invalid_token", "invalid or expired access token") from None
    ctx = await load_auth_context(db, claims)
    if ctx is None:
        raise _unauthorized("invalid_token", "session is no longer valid")
    return ctx


Auth = Annotated[AuthContext, Depends(get_auth_context)]


async def get_current_user(ctx: Auth) -> User:
    return ctx.user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_superadmin(user: CurrentUser) -> User:
    if not user.is_superadmin:
        # 404, not 403: do not reveal that the admin surface exists.
        raise ApiError(404, "not_found", "Not Found")
    return user


Superadmin = Annotated[User, Depends(require_superadmin)]
