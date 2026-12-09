"""MCP server (ADR-0004): 10 tools over the existing service layer, Streamable HTTP at /mcp.

Every call: rate limit per token -> validate -> run through the same access helpers as REST ->
audit_log row + ``events`` row (source ``mcp``; no argument values, no bodies).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal

import mcp_types as types
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.server import Server, ServerRequestContext
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.errors import ApiError
from app.api.pagination import PageParams
from app.auth.ratelimit import hit
from app.events import record_event
from app.mcp.tokens import authenticate
from app.messaging import hooks
from app.messaging import service as msg_service
from app.messaging.access import channel_access_for
from app.messaging.schemas import MessageCreate, MessageOut
from app.models import (
    AuditLog,
    Message,
    MessageKind,
    Project,
    Space,
    SpaceMember,
    SpaceRole,
    User,
    WorkItem,
    WorkItemKind,
    WorkPriority,
)
from app.progress import service as progress_service
from app.tenancy import NotFound, project_access_for, space_access_for, visible_projects_clause
from app.work_items import service as wi_service
from app.work_items.schemas import WorkItemFromMessage, WorkItemOut, WorkItemPatch

log = logging.getLogger(__name__)

RATE_LIMIT_PER_MINUTE = 60
VIA = "mcp"
SCOPE_KEY = "teamhub_mcp"

# ---- inputs ---------------------------------------------------------------------------


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListProjectsIn(_In):
    pass


class GetProgressIn(_In):
    project_id: uuid.UUID | None = Field(default=None, description="Progress of one project.")
    space_id: uuid.UUID | None = Field(default=None, description="Progress of a whole space.")


class ListMessagesIn(_In):
    channel_id: uuid.UUID
    limit: int = Field(default=30, ge=1, le=100)
    before: uuid.UUID | None = Field(
        default=None, description="Return messages older than this message id."
    )
    since: datetime | None = Field(
        default=None, description="Return messages changed after this time (oldest first)."
    )


class PostMessageIn(_In):
    channel_id: uuid.UUID
    body: str = Field(min_length=1, max_length=10000)
    kind: MessageKind = MessageKind.chat


class ReplyIn(_In):
    message_id: uuid.UUID
    body: str = Field(min_length=1, max_length=10000)


class ListBugReportsIn(_In):
    project_id: uuid.UUID
    state_group: Literal["backlog", "unstarted", "started", "completed", "cancelled"] | None = None
    limit: int = Field(default=30, ge=1, le=100)


class CreateTaskIn(_In):
    message_id: uuid.UUID
    kind: WorkItemKind
    title: str | None = Field(default=None, min_length=1, max_length=200)
    assignee_id: uuid.UUID | None = None
    priority: WorkPriority = WorkPriority.medium


class AssignTaskIn(_In):
    work_item_id: uuid.UUID
    assignee_id: uuid.UUID
    handover_note: str | None = Field(default=None, max_length=5000)


class UpdateStatusIn(_In):
    work_item_id: uuid.UUID
    state_group: Literal["backlog", "unstarted", "started", "completed", "cancelled"]


class WeeklyDigestIn(_In):
    space_id: uuid.UUID
    week_of: date | None = Field(default=None, description="Monday of the week.")


# ---- call context & helpers -----------------------------------------------------------


@dataclass
class Call:
    db: AsyncSession
    user: User
    app: FastAPI
    space_id: uuid.UUID | None = None
    extra: dict[str, Any] = field(default_factory=dict)


async def _guard[T, R](
    call: Call,
    load: Callable[[SpaceRole | None], Awaitable[T]],
    space_of: Callable[[T], uuid.UUID],
    min_role: SpaceRole | None,
) -> T:
    """Run an access loader; remember the space (also when only the role is insufficient)."""
    try:
        result = await load(min_role)
    except ApiError as exc:
        if exc.code == "forbidden_role":
            visible = await load(None)  # the caller can see it: the space is theirs to know
            call.space_id = space_of(visible)
        raise
    call.space_id = space_of(result)
    return result


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=True)


def _message_json(out: MessageOut) -> dict[str, Any]:
    data = out.model_dump(mode="json")
    for key in ("attachments", "voice"):  # signed media URLs never leave through MCP
        data.pop(key, None)
    return data


def _item_json(out: WorkItemOut) -> dict[str, Any]:
    return {
        "id": str(out.id),
        "project_id": str(out.project_id),
        "kind": out.kind.value,
        "title": out.title,
        "description": out.description,
        "state_group": out.state_group,
        "state_name": out.state_name,
        "priority": out.priority,
        "assignee": None
        if out.assignee is None
        else {"id": str(out.assignee.id), "name": out.assignee.name},
        "due_date": None if out.due_date is None else out.due_date.isoformat(),
        "source_message_id": None if out.source_message_id is None else str(out.source_message_id),
        "plane_url": out.plane_url,
        "created_at": out.created_at.isoformat(),
        "updated_at": out.updated_at.isoformat(),
        "live_status": out.live_status,
    }


async def _items_json(call: Call, items: list[WorkItem]) -> list[dict[str, Any]]:
    settings = call.app.state.settings
    outs = await wi_service.serialize_items(call.db, call.user, items, settings, None)
    return [_item_json(o) for o in outs]


# ---- handlers -------------------------------------------------------------------------


async def list_projects(call: Call, args: ListProjectsIn) -> Any:
    stmt = (
        select(Project, Space.name)
        .join(Space, Space.id == Project.space_id)
        .where(Space.deleted_at.is_(None), visible_projects_clause(call.user))
        .order_by(Space.name, Project.created_at, Project.id)
    )
    if not call.user.is_superadmin:
        stmt = stmt.join(
            SpaceMember,
            (SpaceMember.space_id == Space.id) & (SpaceMember.user_id == call.user.id),
        )
    rows = (await call.db.execute(stmt)).all()
    return {
        "items": [
            {
                "id": str(p.id),
                "space_id": str(p.space_id),
                "space_name": space_name,
                "name": p.name,
                "description": p.description,
                "archived": p.is_archived,
            }
            for p, space_name in rows
        ]
    }


async def get_progress(call: Call, args: GetProgressIn) -> Any:
    if (args.project_id is None) == (args.space_id is None):
        raise ApiError(422, "validation_error", "give exactly one of project_id or space_id")
    db, user = call.db, call.user
    if args.project_id is not None:
        pid = args.project_id
        pa = await _guard(
            call, lambda r: project_access_for(db, user, pid, r), lambda a: a.project.space_id, None
        )
        return _dump(await progress_service.project_progress(db, pa.project))
    sid: uuid.UUID = args.space_id  # type: ignore[assignment]  # exactly-one checked above
    sa = await _guard(
        call, lambda r: space_access_for(db, user, sid, r), lambda a: a.space.id, None
    )
    projects = list(
        await db.scalars(
            select(Project)
            .where(Project.space_id == sa.space.id, visible_projects_clause(user))
            .order_by(Project.created_at, Project.id)
        )
    )
    return _dump(await progress_service.space_progress(db, sa.space.id, projects))


async def list_messages(call: Call, args: ListMessagesIn) -> Any:
    db, user = call.db, call.user
    cid = args.channel_id
    access = await _guard(
        call, lambda r: channel_access_for(db, user, cid, r), lambda a: a.channel.space_id, None
    )
    cursor: str | None = None
    if args.before is not None:
        ref = await msg_service.get_message_in_channel(db, access.channel.id, args.before)
        if ref is None:
            raise NotFound()
        cursor = msg_service._encode_cursor(ref.created_at, ref.id)
    page = await msg_service.list_messages(
        db,
        access.channel,
        cursor=None if args.since is not None else cursor,
        limit=args.limit,
        since=args.since,
        parent_id=None,
        urls=None,
    )
    return {
        "items": [_message_json(m) for m in page.items],
        "next_cursor": page.next_cursor,
    }


async def _post(
    call: Call, channel_id: uuid.UUID, body: MessageCreate, *, parent_ok: bool = False
) -> Any:
    db, user = call.db, call.user
    access = await _guard(
        call,
        lambda r: channel_access_for(db, user, channel_id, r),
        lambda a: a.channel.space_id,
        SpaceRole.member,
    )
    msg_service.require_writable(access)
    message, created = await msg_service.post_message(db, access, user, body, via=VIA)
    (out,) = await msg_service.serialize_messages(db, [message], None)
    if created:
        await msg_service.publish_message_event(
            db, call.app.state.broker, "message.created", access.channel, out
        )
        hooks.on_message_created(message, [m.user_id for m in out.mentions])
    return _message_json(out)


async def post_message(call: Call, args: PostMessageIn) -> Any:
    return await _post(call, args.channel_id, MessageCreate(kind=args.kind, body=args.body))


async def reply(call: Call, args: ReplyIn) -> Any:
    parent = await call.db.get(Message, args.message_id)
    if parent is None or parent.deleted_at is not None:
        raise NotFound()
    return await _post(
        call, parent.channel_id, MessageCreate(body=args.body, parent_id=parent.id), parent_ok=True
    )


async def list_bug_reports(call: Call, args: ListBugReportsIn) -> Any:
    db, user = call.db, call.user
    pid = args.project_id
    pa = await _guard(
        call, lambda r: project_access_for(db, user, pid, r), lambda a: a.project.space_id, None
    )
    rows, more = await wi_service.list_items(
        db,
        user,
        pa.project,
        PageParams(cursor=0, limit=args.limit),
        kind=WorkItemKind.bug,
        state_group=args.state_group,
        mine=False,
    )
    return {"items": await _items_json(call, rows), "more": more}


async def create_task_from_message(call: Call, args: CreateTaskIn) -> Any:
    db, user = call.db, call.user
    message = await db.get(Message, args.message_id)
    if message is None or message.deleted_at is not None:
        raise NotFound()
    access = await _guard(
        call,
        lambda r: channel_access_for(db, user, message.channel_id, r),
        lambda a: a.channel.space_id,
        SpaceRole.member,
    )
    if access.channel.project_id is None:
        raise ApiError(
            422, "validation_error", "only messages of a project channel can become work items"
        )
    ppid = access.channel.project_id
    pa = await project_access_for(db, user, ppid, SpaceRole.member)
    body = WorkItemFromMessage(
        kind=args.kind, title=args.title, priority=args.priority, assignee_id=args.assignee_id
    )
    item = await wi_service.convert_message(
        db, user=user, message=message, pa=pa, body=body, env=call.app.state.plane_env
    )
    await wi_service.publish_work_item_updated(db, call.app.state.broker, item)
    (out,) = await _items_json(call, [item])
    return out


async def _patch(call: Call, work_item_id: uuid.UUID, patch: WorkItemPatch) -> Any:
    db, user = call.db, call.user
    item, pa = await _guard(
        call,
        lambda r: wi_service.load_item(db, user, work_item_id, r),
        lambda t: t[0].space_id,
        SpaceRole.member,
    )
    item = await wi_service.update_item(
        db,
        user=user,
        item=item,
        pa=pa,
        patch=patch,
        env=call.app.state.plane_env,
        settings=call.app.state.settings,
    )
    await wi_service.publish_work_item_updated(db, call.app.state.broker, item)
    (out,) = await _items_json(call, [item])
    return out


async def assign_task(call: Call, args: AssignTaskIn) -> Any:
    patch = WorkItemPatch(assignee_id=args.assignee_id, handover_note=args.handover_note)
    return await _patch(call, args.work_item_id, patch)


async def update_status(call: Call, args: UpdateStatusIn) -> Any:
    return await _patch(call, args.work_item_id, WorkItemPatch(state_group=args.state_group))


async def weekly_digest(call: Call, args: WeeklyDigestIn) -> Any:
    db, user = call.db, call.user
    sid = args.space_id
    sa = await _guard(
        call,
        lambda r: space_access_for(db, user, sid, r),
        lambda a: a.space.id,
        SpaceRole.member,
    )
    if args.week_of is not None and args.week_of.weekday() != 0:
        raise ApiError(400, "validation_error", "week_of must be a Monday")
    projects = list(
        await db.scalars(
            select(Project)
            .where(Project.space_id == sa.space.id, visible_projects_clause(user))
            .order_by(Project.created_at, Project.id)
        )
    )
    digest = await progress_service.digest(
        db, sa.space.id, projects, args.week_of, superadmin=user.is_superadmin
    )
    return _dump(digest)


# ---- registry -------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    model: type[_In]
    handler: Callable[[Call, Any], Awaitable[Any]]
    read_only: bool
    idempotent: bool = True

    def to_tool(self) -> types.Tool:
        return types.Tool(
            name=self.name,
            description=self.description,
            input_schema=self.model.model_json_schema(),
            annotations=types.ToolAnnotations(
                read_only_hint=self.read_only,
                destructive_hint=False,
                idempotent_hint=self.idempotent,
                open_world_hint=False,
            ),
        )


TOOLS: dict[str, ToolDef] = {
    t.name: t
    for t in (
        ToolDef(
            "list_projects",
            "List the projects you can see, across your spaces.",
            ListProjectsIn,
            list_projects,
            True,
        ),
        ToolDef(
            "get_progress",
            "Progress dashboard for one project (project_id) or a space (space_id).",
            GetProgressIn,
            get_progress,
            True,
        ),
        ToolDef(
            "list_messages",
            "List messages of a channel (newest first), optionally older "
            "than a message (before) or changed since a time.",
            ListMessagesIn,
            list_messages,
            True,
        ),
        ToolDef(
            "post_message",
            "Post a message to a channel (marked as sent via MCP).",
            PostMessageIn,
            post_message,
            False,
            False,
        ),
        ToolDef(
            "reply",
            "Reply in the thread of a message (marked as sent via MCP).",
            ReplyIn,
            reply,
            False,
            False,
        ),
        ToolDef(
            "list_bug_reports",
            "List the bug reports of a project, optionally by state group.",
            ListBugReportsIn,
            list_bug_reports,
            True,
        ),
        ToolDef(
            "create_task_from_message",
            "Turn a project-channel message into a task or bug work item.",
            CreateTaskIn,
            create_task_from_message,
            False,
            False,
        ),
        ToolDef(
            "assign_task",
            "Assign a work item to a project member, with an optional handover note.",
            AssignTaskIn,
            assign_task,
            False,
            True,
        ),
        ToolDef(
            "update_status",
            "Move a work item to a state group.",
            UpdateStatusIn,
            update_status,
            False,
            True,
        ),
        ToolDef(
            "weekly_digest",
            "Weekly digest data of a space (default: last complete week).",
            WeeklyDigestIn,
            weekly_digest,
            True,
        ),
    )
}


# ---- dispatch -------------------------------------------------------------------------


def _digest(arguments: dict[str, Any] | None) -> str:
    canonical = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _result(payload: Any, *, error: bool = False) -> types.CallToolResult:
    text = json.dumps(payload, separators=(",", ":"), default=str, ensure_ascii=False)
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error=error)


def _error_result(code: str, message: str) -> types.CallToolResult:
    return _result({"error": {"code": code, "message": message}}, error=True)


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg', 'invalid')}" if loc else str(err.get("msg")))
    return "; ".join(parts) or "invalid arguments"


async def _record(
    sessions: Any,
    *,
    user_id: uuid.UUID,
    token_id: uuid.UUID,
    tool: str,
    digest: str,
    outcome: str,
    code: str | None,
    space_id: uuid.UUID | None,
) -> None:
    try:
        async with sessions() as db:
            db.add(
                AuditLog(
                    user_id=user_id,
                    token_id=token_id,
                    tool=tool,
                    args_digest=digest,
                    outcome=outcome,
                    error_code=code,
                )
            )
            if space_id is not None:
                record_event(
                    db,
                    space_id,
                    "mcp",
                    tool,
                    f"MCP {tool}: {outcome}" + (f" ({code})" if code else ""),
                    {"tool": tool, "outcome": outcome, "error_code": code},
                )
            await db.commit()
    except Exception as exc:  # auditing must never turn a result into a crash
        log.error("mcp audit write failed", extra={"error_type": type(exc).__name__})


def build_server(app: FastAPI) -> Server[Any]:
    async def on_list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[t.to_tool() for t in TOOLS.values()])

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        tool = TOOLS.get(params.name)
        if tool is None:
            return _error_result("not_found", "unknown tool")
        request = ctx.request
        ident = request.scope.get(SCOPE_KEY) if request is not None else None
        sessions = app.state.sessionmaker
        if ident is None or sessions is None:
            return _error_result("not_authenticated", "authentication required")
        user_id: uuid.UUID = ident["user_id"]
        token_id: uuid.UUID = ident["token_id"]
        digest = _digest(params.arguments)
        space_id: uuid.UUID | None = None
        outcome, code = "ok", None
        result: types.CallToolResult
        try:
            async with sessions() as db:
                allowed = await hit(
                    db, "mcp", str(token_id), RATE_LIMIT_PER_MINUTE, timedelta(minutes=1)
                )
                if not allowed:
                    raise ApiError(429, "rate_limited", "too many MCP calls, slow down")
                user = await db.get(User, user_id)
                if user is None or not user.is_active:
                    raise ApiError(401, "invalid_token", "token is no longer valid")
                # The token acts with the user's memberships, never as a superadmin bypass.
                db.expunge(user)
                user.is_superadmin = False
                call = Call(db=db, user=user, app=app)
                try:
                    args = tool.model.model_validate(params.arguments or {})
                except ValidationError as exc:
                    raise ApiError(422, "validation_error", _validation_message(exc)) from None
                try:
                    payload = await tool.handler(call, args)
                finally:
                    space_id = call.space_id
                result = _result(payload)
        except ApiError as exc:
            outcome, code = "error", exc.code
            result = _error_result(exc.code, exc.detail)
        except Exception as exc:
            log.error(
                "mcp tool failed", extra={"tool": tool.name, "error_type": type(exc).__name__}
            )
            outcome, code = "error", "internal_error"
            result = _error_result("internal_error", "internal server error")
        await _record(
            sessions,
            user_id=user_id,
            token_id=token_id,
            tool=tool.name,
            digest=digest,
            outcome=outcome,
            code=code,
            space_id=space_id,
        )
        return result

    return Server(
        "teamhub",
        version="0.1.0",
        instructions="TeamHub tools. Ids are UUIDs; write tools act as the token's user.",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


# ---- ASGI mount -----------------------------------------------------------------------


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {
            "type": "urn:teamhub:error:invalid_token",
            "title": "Unauthorized",
            "status": 401,
            "detail": "invalid token",
            "code": "invalid_token",
        },
        status_code=401,
        media_type="application/problem+json",
        headers={"WWW-Authenticate": "Bearer"},
    )


class McpAsgi:
    """Bearer-MCP-token gate in front of the SDK's Streamable HTTP app."""

    def __init__(self, app: FastAPI, inner: ASGIApp) -> None:
        self._app = app
        self._inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._inner(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        scheme, _, token = headers.get("authorization", "").partition(" ")
        sessions = self._app.state.sessionmaker
        found = None
        if scheme.lower() == "bearer" and token and sessions is not None:
            async with sessions() as db:
                found = await authenticate(db, token.strip())
        if found is None:
            await _unauthorized()(scope, receive, send)
            return
        mcp_token, user = found
        scope = dict(scope)
        scope[SCOPE_KEY] = {"user_id": user.id, "token_id": mcp_token.id}
        if scope["path"].rstrip("/") == "/mcp":  # same handler for "/mcp" and "/mcp/"
            scope["root_path"] = "/mcp"
            scope["path"] = "/mcp/"
        await self._inner(scope, receive, send)


def install(app: FastAPI) -> Server[Any]:
    """Mount ``/mcp``; ``app.state.mcp_manager`` must be run by the app lifespan."""
    from starlette.routing import Mount, Route

    server = build_server(app)
    inner = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    gate = McpAsgi(app, inner)
    app.router.routes.append(Route("/mcp", gate))
    app.router.routes.append(Mount("/mcp", app=gate))
    app.state.mcp_manager = server.session_manager
    return server
