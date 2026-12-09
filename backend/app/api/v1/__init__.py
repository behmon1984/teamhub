"""Version 1 of the public API. All business routers mount here under /v1."""

from fastapi import APIRouter

from app.api.v1 import (
    admin,
    admin_plane,
    auth,
    internal,
    mcp_tokens,
    me,
    media,
    messaging,
    notes,
    notifications,
    progress,
    spaces,
    work_items,
)

router = APIRouter(prefix="/v1")
router.include_router(work_items.router)
router.include_router(progress.router)
router.include_router(media.router)
router.include_router(notes.router)
router.include_router(internal.router)
router.include_router(messaging.router)
router.include_router(auth.router)
router.include_router(notifications.router)
router.include_router(mcp_tokens.router)
router.include_router(me.router)
router.include_router(spaces.router)
router.include_router(admin.router)
router.include_router(admin_plane.router)
