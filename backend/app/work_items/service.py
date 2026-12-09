"""Work item business logic. Routes resolve access, then call these.

Writes are Plane-first (ADR-0002): when the item is linked, the Plane call happens before
anything is persisted, and any Plane failure rolls the whole transaction back (502).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.api.pagination import PageParams
from app.config import Settings
from app.events import record_event
from app.media.linking import claim_media
from app.messaging.access import channel_audience
from app.messaging.broker import Broker, make_event
from app.messaging.media_link import (
    MediaUrls,
    attachment_payload,
    load_media,
    voice_payload,
)
from app.models import (
    Attachment,
    Channel,
    HandoverNote,
    IssueCache,
    Message,
    MessageKind,
    Note,
    PlaneLink,
    Project,
    ProjectMember,
    SpaceMember,
    SyncState,
    User,
    UserPlaneMap,
    VoiceNote,
    WorkItem,
    WorkItemAttachment,
    WorkItemComment,
    WorkItemCommentAttachment,
    WorkItemKind,
    WorkItemRelation,
    WorkPriority,
)
from app.models import RelationType as RelType
from app.plane.errors import PlaneError
from app.plane.models import WorkItemCreate, WorkItemUpdate
from app.plane_sync.cache import load_meta, refresh_issue, upsert_from_dict
from app.plane_sync.service import (
    LAG_AFTER,
    PlaneEnv,
    effective_assignee,
    ensure_member_label,
    error_summary,
)
from app.tenancy import NotFound, ProjectAccess, project_access_for, visible_projects_clause
from app.work_items import hooks
from app.work_items.badge import (
    badge_for,
    cache_for,
    mirror_priority,
    mirror_state,
)
from app.work_items.plane_bridge import (
    KIND_LABELS,
    MEMBER_LABEL_PREFIX,
    PlaneCtx,
    build_comment_html,
    build_description_html,
    ensure_named_label,
    find_state,
    plane_context,
    plane_failure,
    project_states,
    state_for_group,
)
from app.work_items.schemas import (
    BugReportCreate,
    CommentCreate,
    CommentOut,
    UserRef,
    WorkItemFromMessage,
    WorkItemOut,
    WorkItemPatch,
    WorkItemRefOut,
)

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _validation(detail: str) -> ApiError:
    return ApiError(422, "validation_error", detail)


def _require_writable(pa: ProjectAccess) -> None:
    if pa.project.is_archived:
        raise ApiError(409, "conflict", "this project is archived (read-only)")


# ---- access ---------------------------------------------------------------------------


async def load_item(
    db: AsyncSession, user: User, work_item_id: UUID, min_role: Any = None
) -> tuple[WorkItem, ProjectAccess]:
    """404 unless the caller can see the item's project; 403 only for an insufficient role."""
    item = await db.get(WorkItem, work_item_id)
    if item is None:
        raise NotFound()
    pa = await project_access_for(db, user, item.project_id, min_role)
    return item, pa


async def check_assignable(db: AsyncSession, project: Project, user_id: UUID) -> User:
    """Assignee must be an active member of the space who can see the project."""
    stmt = (
        select(User)
        .join(SpaceMember, SpaceMember.user_id == User.id)
        .where(
            User.id == user_id, User.is_active.is_(True), SpaceMember.space_id == project.space_id
        )
    )
    if project.hidden:
        stmt = stmt.where(
            exists().where(ProjectMember.project_id == project.id, ProjectMember.user_id == User.id)
        )
    found = await db.scalar(stmt)
    if found is None:
        raise _validation("assignee_id must be a member who can see this project")
    return found


async def resolve_related(
    db: AsyncSession, user: User, space_id: UUID, ids: Sequence[UUID]
) -> list[WorkItem]:
    """Work items of the same space whose project the caller can see; else 404 (no oracle)."""
    out: list[WorkItem] = []
    for rid in dict.fromkeys(ids):
        other = await db.get(WorkItem, rid)
        if other is None or other.space_id != space_id:
            raise NotFound()
        await project_access_for(db, user, other.project_id)
        out.append(other)
    return out


# ---- serialization --------------------------------------------------------------------


async def _plane_maps(
    db: AsyncSession, space_ids: set[UUID]
) -> tuple[dict[UUID, dict[UUID, str | None]], dict[UUID, str]]:
    pmap: dict[UUID, dict[UUID, str | None]] = {s: {} for s in space_ids}
    for row in await db.scalars(select(UserPlaneMap).where(UserPlaneMap.space_id.in_(space_ids))):
        pmap[row.space_id][row.user_id] = row.plane_member_id
    slugs = {
        link.space_id: link.workspace_slug
        for link in await db.scalars(select(PlaneLink).where(PlaneLink.space_id.in_(space_ids)))
    }
    return pmap, slugs


def live_status(item: WorkItem, cache: IssueCache | None, now: datetime) -> str:
    if item.plane_issue_id is None or item.sync_state is SyncState.local_only:
        return "local_only"
    if item.sync_state is SyncState.error:
        return "error"
    if item.sync_state is SyncState.syncing:
        return "syncing"
    fresh = cache.synced_at if cache is not None else item.synced_at
    if fresh is None or now - fresh > LAG_AFTER:
        return "stale"
    return "synced"


async def serialize_items(
    db: AsyncSession,
    user: User,
    items: Sequence[WorkItem],
    settings: Settings,
    urls: MediaUrls | None,
) -> list[WorkItemOut]:
    if not items:
        return []
    ids = [i.id for i in items]
    now = _now()
    caches = await cache_for(db, items)
    space_ids = {i.space_id for i in items}
    pmap, slugs = await _plane_maps(db, space_ids)
    projects = {
        p.id: p
        for p in await db.scalars(
            select(Project).where(Project.id.in_({i.project_id for i in items}))
        )
    }

    # relations -> refs (only to items whose project the caller can see)
    rels = list(
        await db.scalars(
            select(WorkItemRelation).where(
                or_(WorkItemRelation.work_item_id.in_(ids), WorkItemRelation.related_id.in_(ids))
            )
        )
    )
    blocked_by: dict[UUID, list[UUID]] = {i: [] for i in ids}
    blocks: dict[UUID, list[UUID]] = {i: [] for i in ids}
    for r in rels:
        blocker, blocked = (
            (r.related_id, r.work_item_id)
            if r.type is RelType.blocked_by
            else (r.work_item_id, r.related_id)
        )
        if blocked in blocked_by and blocker not in blocked_by[blocked]:
            blocked_by[blocked].append(blocker)
        if blocker in blocks and blocked not in blocks[blocker]:
            blocks[blocker].append(blocked)
    ref_ids = {x for v in (*blocked_by.values(), *blocks.values()) for x in v}
    refs: dict[UUID, WorkItemRefOut] = {}
    if ref_ids:
        visible = visible_projects_clause(user)
        stmt = (
            select(WorkItem)
            .join(Project, Project.id == WorkItem.project_id)
            .where(WorkItem.id.in_(ref_ids), visible)
        )
        ref_items = list(await db.scalars(stmt))
        ref_caches = await cache_for(db, ref_items)
        for ri in ref_items:
            rc = ref_caches.get(ri.id)
            refs[ri.id] = WorkItemRefOut(
                id=ri.id,
                title=rc.name if rc is not None else ri.title,
                state_group=mirror_state(ri, rc)[0],
            )

    # media: own attachments + (for converted messages) the source message's media
    own_att: dict[UUID, list[dict[str, Any]]] = {i: [] for i in ids}
    for wid, att in (
        await db.execute(
            select(WorkItemAttachment.work_item_id, Attachment)
            .join(Attachment, Attachment.id == WorkItemAttachment.attachment_id)
            .where(WorkItemAttachment.work_item_id.in_(ids))
            .order_by(Attachment.created_at, Attachment.id)
        )
    ).all():
        own_att[wid].append(attachment_payload(att))
    msg_media = await load_media(
        db, [i.source_message_id for i in items if i.source_message_id], urls
    )
    voices = {
        v.id: v
        for v in await db.scalars(
            select(VoiceNote).where(VoiceNote.id.in_({i.voice_id for i in items if i.voice_id}))
        )
    }

    cache_assignees: dict[UUID, UUID | None] = {}
    for it in items:
        c = caches.get(it.id)
        cache_assignees[it.id] = effective_assignee(
            it.assignee_id,
            pmap[it.space_id],
            plane_assignee_ids=list(c.plane_assignee_ids) if c is not None else None,
        ).user_id
    user_ids = {u for u in cache_assignees.values() if u} | {
        i.created_by for i in items if i.created_by is not None
    }
    users = {u.id: u for u in await db.scalars(select(User).where(User.id.in_(user_ids)))}

    def ref(uid: UUID) -> UserRef:
        u = users[uid]
        return UserRef(id=u.id, name=u.name)

    out: list[WorkItemOut] = []
    for it in items:
        c = caches.get(it.id)
        group, state_name = mirror_state(it, c)
        attachments = own_att[it.id]
        voice: dict[str, Any] | None = None
        if it.voice_id and it.voice_id in voices:
            voice = voice_payload(voices[it.voice_id], urls)
        if it.source_message_id and it.source_message_id in msg_media:
            m_att, m_voice = msg_media[it.source_message_id]
            attachments = [*m_att, *attachments]
            voice = voice or m_voice
        plane_url = None
        project = projects.get(it.project_id)
        slug = slugs.get(it.space_id)
        if (
            settings.plane_base_url
            and it.plane_issue_id
            and slug
            and project is not None
            and project.plane_project_id
        ):
            plane_url = (
                f"{settings.plane_base_url.rstrip('/')}/{slug}/projects/"
                f"{project.plane_project_id}/issues/{it.plane_issue_id}"
            )
        a_id = cache_assignees[it.id]
        out.append(
            WorkItemOut(
                id=it.id,
                project_id=it.project_id,
                kind=it.kind,
                title=c.name if c is not None else it.title,
                description=it.description,
                repro_steps=it.repro_steps,
                state_group=group,
                state_name=state_name,
                priority=mirror_priority(it, c),
                assignee=ref(a_id) if a_id else None,
                due_date=c.due_date if c is not None else it.due_date,
                labels=list(c.label_names) if c is not None else [],
                cycle={"id": c.cycle_id} if c is not None and c.cycle_id else None,
                estimate_points=None,
                checklist=[],
                attachments=attachments,
                voice=voice,
                blocked_by=[refs[x] for x in blocked_by[it.id] if x in refs],
                blocks=[refs[x] for x in blocks[it.id] if x in refs],
                plane_issue_id=it.plane_issue_id,
                plane_url=plane_url,
                source_message_id=it.source_message_id,
                created_by=ref(it.created_by) if it.created_by is not None else None,
                created_at=it.created_at,
                updated_at=it.updated_at,
                synced_at=it.synced_at,
                live_status=live_status(it, c, now),
            )
        )
    return out


# ---- realtime -------------------------------------------------------------------------


async def publish_work_item_updated(db: AsyncSession, broker: Broker, item: WorkItem) -> None:
    """``work_item.updated`` (WorkItemBadge) to whoever can see the project channel now."""
    try:
        channel = await db.scalar(select(Channel).where(Channel.project_id == item.project_id))
        if channel is None:
            return
        badge = badge_for(item, (await cache_for(db, [item])).get(item.id))
        audience = await channel_audience(db, channel)
        await broker.publish_to_users(
            audience, make_event("work_item.updated", badge), channel_id=channel.id
        )
    except Exception:
        log.exception("work_item.updated publish failed")


# ---- listing --------------------------------------------------------------------------


async def list_items(
    db: AsyncSession,
    user: User,
    project: Project,
    page: PageParams,
    *,
    kind: WorkItemKind | None,
    state_group: str | None,
    mine: bool,
) -> tuple[list[WorkItem], bool]:
    stmt = (
        select(WorkItem)
        .outerjoin(
            IssueCache,
            and_(
                IssueCache.space_id == WorkItem.space_id,
                IssueCache.plane_issue_id == WorkItem.plane_issue_id,
            ),
        )
        .where(WorkItem.project_id == project.id)
    )
    if kind is not None:
        stmt = stmt.where(WorkItem.kind == kind)
    if state_group is not None:
        cached = func.nullif(IssueCache.state_group, "triage")
        stmt = stmt.where(func.coalesce(cached, WorkItem.local_state_group) == state_group)
    if mine:
        member = await db.scalar(
            select(UserPlaneMap.plane_member_id).where(
                UserPlaneMap.space_id == project.space_id, UserPlaneMap.user_id == user.id
            )
        )
        cond = WorkItem.assignee_id == user.id
        if member:
            cond = or_(
                cond,
                and_(
                    WorkItem.assignee_id.is_(None),
                    IssueCache.plane_assignee_ids.contains([member]),
                ),
            )
        stmt = stmt.where(cond)
    stmt = (
        stmt.order_by(WorkItem.created_at.desc(), WorkItem.id.desc())
        .offset(page.cursor)
        .limit(page.limit + 1)
    )
    rows = list(await db.scalars(stmt))
    return rows[: page.limit], len(rows) > page.limit


# ---- create ---------------------------------------------------------------------------


def _description_html(
    item: WorkItem,
    creator_name: str,
    attachment_count: int,
    has_voice: bool,
    settings: Settings,
) -> str:
    return build_description_html(
        description=item.description,
        repro_steps=item.repro_steps,
        creator_name=creator_name,
        work_item_id=item.id,
        attachment_count=attachment_count,
        has_voice=has_voice,
        base_url=settings.public_base_url,
    )


async def _plane_assignment(
    ctx: PlaneCtx, db: AsyncSession, project: Project, assignee: User | None
) -> tuple[list[UUID], list[UUID]]:
    """``(label ids, assignee ids)`` for a TeamHub assignee (option A, or mapped real assignee)."""
    if assignee is None:
        return [], []
    pm = await db.scalar(
        select(UserPlaneMap.plane_member_id).where(
            UserPlaneMap.space_id == project.space_id, UserPlaneMap.user_id == assignee.id
        )
    )
    eff = effective_assignee(assignee.id, {assignee.id: pm})
    labels = [await ensure_member_label(ctx.client, ctx.plane_project_id, assignee)]
    assignees = [UUID(eff.plane_member_id)] if eff.plane_member_id else []
    return labels, assignees


async def create_item(
    db: AsyncSession,
    *,
    user: User,
    pa: ProjectAccess,
    kind: WorkItemKind,
    title: str,
    description: str,
    repro_steps: str | None,
    priority: WorkPriority,
    assignee_id: UUID | None,
    attachment_ids: Sequence[UUID],
    voice_id: UUID | None,
    blocked_by_ids: Sequence[UUID],
    create_in_plane: bool,
    email_assignee: bool,
    source_message: Message | None,
    env: PlaneEnv,
    source_note: Note | None = None,
) -> WorkItem:
    project = pa.project
    _require_writable(pa)
    assignee = await check_assignable(db, project, assignee_id) if assignee_id else None
    blockers = await resolve_related(db, user, project.space_id, blocked_by_ids)
    attachments, voice = await claim_media(
        db,
        space_id=project.space_id,
        author_id=user.id,
        attachment_ids=attachment_ids,
        voice_id=voice_id,
    )
    now = _now()
    item = WorkItem(
        id=uuid.uuid4(),
        space_id=project.space_id,
        project_id=project.id,
        kind=kind,
        title=title,
        description=description,
        repro_steps=repro_steps,
        priority=priority,
        assignee_id=assignee_id,
        source_message_id=source_message.id if source_message is not None else None,
        voice_id=voice.id if voice is not None else None,
        created_by=user.id,
        created_at=now,
        updated_at=now,
        sync_state=SyncState.local_only,
        local_state_group="backlog",
    )

    ctx = await plane_context(db, env, project) if create_in_plane else None
    plane_item = None
    try:
        if ctx is not None:
            try:
                labels = [
                    await ensure_named_label(ctx.client, ctx.plane_project_id, KIND_LABELS[kind])
                ]
                m_labels, m_assignees = await _plane_assignment(ctx, db, project, assignee)
                plane_item = await ctx.client.create_work_item(
                    ctx.plane_project_id,
                    WorkItemCreate(
                        name=title,
                        description_html=_description_html(
                            item, user.name, len(attachments), voice is not None, env.settings
                        ),
                        priority=priority.value,
                        labels=[*labels, *m_labels],
                        assignees=m_assignees or None,
                        external_id=str(item.id),
                        external_source="teamhub",
                    ),
                )
            except PlaneError as exc:
                raise await plane_failure(
                    db, project.space_id, project.id, "create_item", exc
                ) from None
            item.plane_issue_id = str(plane_item.id).lower()
            item.plane_sequence_id = plane_item.sequence_id
            item.sync_state = SyncState.synced
            item.synced_at = now

        db.add(item)
        await db.flush()
        for a in attachments:
            db.add(WorkItemAttachment(work_item_id=item.id, attachment_id=a.id))
        for b in blockers:
            synced = False
            if ctx is not None and item.plane_issue_id and b.plane_issue_id:
                try:
                    await ctx.client.add_relations(
                        ctx.plane_project_id,
                        UUID(item.plane_issue_id),
                        "blocked_by",
                        [UUID(b.plane_issue_id)],
                    )
                    synced = True
                except PlaneError as exc:
                    item.last_sync_error = f"relation: {error_summary(exc)}"
            db.add(
                WorkItemRelation(
                    work_item_id=item.id,
                    related_id=b.id,
                    type=RelType.blocked_by,
                    plane_synced=synced,
                )
            )
        if source_message is not None:
            source_message.work_item_id = item.id
            source_message.updated_at = now
            if source_message.kind is MessageKind.chat:
                source_message.kind = MessageKind(kind.value)
        if source_note is not None:
            source_note.work_item_id = item.id
            source_note.updated_at = now
        if plane_item is not None and ctx is not None:
            project_row = await db.get(Project, project.id)
            if project_row is not None:
                try:  # labels may have been created just now
                    await load_meta(ctx.client, ctx.space_id, ctx.plane_project_id, force=True)
                except PlaneError:
                    pass
                await upsert_from_dict(
                    db,
                    ctx.client,
                    project.space_id,
                    project_row,
                    plane_item.model_dump(mode="json"),
                )
        await db.commit()
    except BaseException as exc:
        await db.rollback()
        if plane_item is not None and ctx is not None:
            try:  # compensate: do not leave an orphan issue in Plane
                await ctx.client.delete_work_item(ctx.plane_project_id, plane_item.id)
            except PlaneError:
                log.warning("could not remove orphan Plane issue after failed save")
        if isinstance(exc, IntegrityError) and source_message is not None:
            raise ApiError(409, "conflict", "this message was already converted") from None
        raise
    finally:
        if ctx is not None:
            await ctx.aclose()

    await db.refresh(item)
    hooks.on_work_item_created(item, email_assignee=email_assignee)
    if assignee is not None:
        hooks.on_work_item_assigned(item, None, assignee, None, actor=user)
    return item


async def convert_message(
    db: AsyncSession,
    *,
    user: User,
    message: Message,
    pa: ProjectAccess,
    body: WorkItemFromMessage,
    env: PlaneEnv,
) -> WorkItem:
    existing = await db.scalar(
        select(WorkItem.id).where(
            or_(WorkItem.source_message_id == message.id, WorkItem.id == message.work_item_id)
        )
    )
    if existing is not None:
        raise ApiError(409, "conflict", f"message already converted to work item {existing}")
    first_line = message.body.strip().splitlines()[0][:200] if message.body.strip() else ""
    title = body.title or first_line
    if not title:
        raise _validation("title is required when the message has no text")
    return await create_item(
        db,
        user=user,
        pa=pa,
        kind=body.kind,
        title=title,
        description=message.body,
        repro_steps=None,
        priority=body.priority,
        assignee_id=body.assignee_id,
        attachment_ids=[],
        voice_id=None,
        blocked_by_ids=[],
        create_in_plane=body.create_in_plane,
        email_assignee=body.email_assignee,
        source_message=message,
        env=env,
    )


async def create_bug_report(
    db: AsyncSession, *, user: User, pa: ProjectAccess, body: BugReportCreate, env: PlaneEnv
) -> WorkItem:
    item = await create_item(
        db,
        user=user,
        pa=pa,
        kind=body.kind,
        title=body.title,
        description=body.description,
        repro_steps=body.repro_steps,
        priority=body.priority,
        assignee_id=body.assignee_id,
        attachment_ids=body.attachment_ids,
        voice_id=body.voice_id,
        blocked_by_ids=body.blocked_by_ids,
        create_in_plane=body.create_in_plane,
        email_assignee=body.email_assignee,
        source_message=None,
        env=env,
    )
    if item.kind is WorkItemKind.bug:
        hooks.on_bug_reported(item, user)
    return item


# ---- update ---------------------------------------------------------------------------


async def _media_counts(db: AsyncSession, item: WorkItem) -> tuple[int, bool]:
    count = await db.scalar(
        select(func.count())
        .select_from(WorkItemAttachment)
        .where(WorkItemAttachment.work_item_id == item.id)
    )
    return int(count or 0), item.voice_id is not None


async def update_item(
    db: AsyncSession,
    *,
    user: User,
    item: WorkItem,
    pa: ProjectAccess,
    patch: WorkItemPatch,
    env: PlaneEnv,
    settings: Settings,
) -> WorkItem:
    _require_writable(pa)
    project = pa.project
    fields = patch.model_fields_set
    old_assignee_id = item.assignee_id
    assignee_changed = "assignee_id" in fields and patch.assignee_id != item.assignee_id
    has_handover = bool(patch.handover_note) or patch.handover_voice_id is not None
    if has_handover and not (assignee_changed and patch.assignee_id is not None):
        raise _validation("handover_note / handover_voice_id require an assignee_id change")
    new_assignee: User | None = None
    if assignee_changed and patch.assignee_id is not None:
        new_assignee = await check_assignable(db, project, patch.assignee_id)
    if "state_id" in fields and patch.state_id and item.plane_issue_id is None:
        raise _validation("state_id needs a work item linked to Plane")
    for name in ("title", "priority", "state_group", "description"):
        if name in fields and getattr(patch, name) is None:
            raise _validation(f"{name} must not be null")

    handover: HandoverNote | None = None
    voice: VoiceNote | None = None
    if patch.handover_voice_id is not None:
        _, voice = await claim_media(
            db,
            space_id=project.space_id,
            author_id=user.id,
            attachment_ids=[],
            voice_id=patch.handover_voice_id,
        )

    ctx: PlaneCtx | None = None
    try:
        if item.plane_issue_id is not None:
            ctx = await plane_context(db, env, project)
            if ctx is None:
                raise await plane_failure(db, project.space_id, project.id, "update_item")
            try:
                await _push_update(
                    db, ctx, item, patch, new_assignee, assignee_changed, user, settings
                )
            except PlaneError as exc:
                raise await plane_failure(
                    db, project.space_id, project.id, "update_item", exc
                ) from None
        elif "state_group" in fields and patch.state_group:
            item.local_state_group = patch.state_group

        if "title" in fields and patch.title is not None:
            item.title = patch.title
        if "description" in fields and patch.description is not None:
            item.description = patch.description
        if "priority" in fields and patch.priority is not None:
            item.priority = patch.priority
        if "due_date" in fields:
            item.due_date = patch.due_date
        if assignee_changed:
            item.assignee_id = patch.assignee_id
        if has_handover and new_assignee is not None:
            handover = HandoverNote(
                work_item_id=item.id,
                from_user=old_assignee_id,
                to_user=new_assignee.id,
                note=patch.handover_note or "",
                voice_id=voice.id if voice is not None else None,
            )
            db.add(handover)
        item.updated_at = _now()
        if ctx is not None:
            item.synced_at = item.updated_at
            item.sync_state = SyncState.synced
            item.last_sync_error = None
            await db.flush()
            try:
                await refresh_issue(
                    db,
                    ctx.client,
                    project.space_id,
                    ctx.plane_project_id,
                    UUID(str(item.plane_issue_id)),
                )
            except PlaneError as exc:  # the write itself succeeded; reconcile fills the cache
                item.last_sync_error = f"cache refresh: {error_summary(exc)}"
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    finally:
        if ctx is not None:
            await ctx.aclose()
    await db.refresh(item)
    if assignee_changed:
        old = await db.get(User, old_assignee_id) if old_assignee_id else None
        hooks.on_work_item_assigned(item, old, new_assignee, handover, actor=user)
    if ("state_id" in fields and patch.state_id) or ("state_group" in fields and patch.state_group):
        hooks.on_work_item_status_changed(item, user, patch.state_group)
    return item


async def _push_update(
    db: AsyncSession,
    ctx: PlaneCtx,
    item: WorkItem,
    patch: WorkItemPatch,
    new_assignee: User | None,
    assignee_changed: bool,
    user: User,
    settings: Settings,
) -> None:
    fields = patch.model_fields_set
    kwargs: dict[str, Any] = {}
    if "title" in fields and patch.title is not None:
        kwargs["name"] = patch.title
    if "priority" in fields and patch.priority is not None:
        kwargs["priority"] = patch.priority.value
    if "due_date" in fields:
        kwargs["target_date"] = patch.due_date
    if "description" in fields and patch.description is not None:
        creator = await db.get(User, item.created_by) if item.created_by is not None else None
        count, has_voice = await _media_counts(db, item)
        tmp = WorkItem(id=item.id, description=patch.description, repro_steps=item.repro_steps)
        kwargs["description_html"] = _description_html(
            tmp, creator.name if creator else user.name, count, has_voice, settings
        )
    if "state_id" in fields and patch.state_id or "state_group" in fields and patch.state_group:
        states = await project_states(ctx)
        state = None
        if patch.state_id:
            state = find_state(states, patch.state_id)
            if state is None or (patch.state_group and state.group != patch.state_group):
                raise _validation("state_id is not a state of this project (and group)")
        elif patch.state_group:
            state = state_for_group(states, patch.state_group)
            if state is None:
                raise _validation("the project has no state in that group")
        if state is not None:
            kwargs["state"] = state.id
    plane_id = UUID(item.plane_issue_id)
    if assignee_changed:
        current = await ctx.client.get_work_item(ctx.plane_project_id, plane_id)
        meta = await load_meta(ctx.client, ctx.space_id, ctx.plane_project_id, force=True)
        keep = [
            lid
            for lid in current.labels
            if not meta.labels.get(str(lid), "").startswith(MEMBER_LABEL_PREFIX)
        ]
        m_labels, m_assignees = await _plane_assignment(
            ctx, db, await _project(db, item), new_assignee
        )
        kwargs["labels"] = [*keep, *m_labels]
        kwargs["assignees"] = m_assignees
    if kwargs:
        await ctx.client.update_work_item(ctx.plane_project_id, plane_id, WorkItemUpdate(**kwargs))
    if assignee_changed:  # a member label may have just been created: refresh name lookups
        await load_meta(ctx.client, ctx.space_id, ctx.plane_project_id, force=True)


async def _project(db: AsyncSession, item: WorkItem) -> Project:
    project = await db.get(Project, item.project_id)
    if project is None:
        raise NotFound()
    return project


# ---- comments -------------------------------------------------------------------------


async def list_comments(
    db: AsyncSession, item: WorkItem, page: PageParams, urls: MediaUrls | None
) -> tuple[list[CommentOut], bool]:
    rows = list(
        await db.scalars(
            select(WorkItemComment)
            .where(WorkItemComment.work_item_id == item.id)
            .order_by(WorkItemComment.created_at, WorkItemComment.id)
            .offset(page.cursor)
            .limit(page.limit + 1)
        )
    )
    more = len(rows) > page.limit
    return await serialize_comments(db, rows[: page.limit], urls), more


async def serialize_comments(
    db: AsyncSession, rows: Sequence[WorkItemComment], urls: MediaUrls | None
) -> list[CommentOut]:
    if not rows:
        return []
    ids = [c.id for c in rows]
    users = {
        u.id: u
        for u in await db.scalars(select(User).where(User.id.in_({c.author_id for c in rows})))
    }
    atts: dict[UUID, list[dict[str, Any]]] = {i: [] for i in ids}
    for cid, att in (
        await db.execute(
            select(WorkItemCommentAttachment.comment_id, Attachment)
            .join(Attachment, Attachment.id == WorkItemCommentAttachment.attachment_id)
            .where(WorkItemCommentAttachment.comment_id.in_(ids))
            .order_by(Attachment.created_at, Attachment.id)
        )
    ).all():
        atts[cid].append(attachment_payload(att))
    voices = {
        v.id: v
        for v in await db.scalars(
            select(VoiceNote).where(VoiceNote.id.in_({c.voice_id for c in rows if c.voice_id}))
        )
    }
    return [
        CommentOut(
            id=c.id,
            author=UserRef(id=c.author_id, name=users[c.author_id].name),
            body=c.body,
            attachments=atts[c.id],
            voice=voice_payload(voices[c.voice_id], urls) if c.voice_id in voices else None,
            plane_comment_id=c.plane_comment_id,
            created_at=c.created_at,
            edited_at=c.edited_at,
        )
        for c in rows
    ]


async def create_comment(
    db: AsyncSession,
    *,
    user: User,
    item: WorkItem,
    pa: ProjectAccess,
    body: CommentCreate,
    env: PlaneEnv,
) -> WorkItemComment:
    _require_writable(pa)
    if not body.body.strip() and not body.attachment_ids and body.voice_id is None:
        raise _validation("one of body, attachment_ids or voice_id is required")
    attachments, voice = await claim_media(
        db,
        space_id=item.space_id,
        author_id=user.id,
        attachment_ids=body.attachment_ids,
        voice_id=body.voice_id,
    )
    comment = WorkItemComment(
        id=uuid.uuid4(),
        work_item_id=item.id,
        author_id=user.id,
        body=body.body,
        voice_id=voice.id if voice is not None else None,
        created_at=_now(),
    )
    ctx: PlaneCtx | None = None
    try:
        if item.plane_issue_id is not None:
            ctx = await plane_context(db, env, pa.project)
            if ctx is None:
                raise await plane_failure(db, item.space_id, item.project_id, "create_comment")
            try:
                plane_comment = await ctx.client.create_comment(
                    ctx.plane_project_id,
                    UUID(item.plane_issue_id),
                    build_comment_html(
                        author_name=user.name,
                        body=body.body,
                        attachment_count=len(attachments),
                        has_voice=voice is not None,
                    ),
                    external_id=str(comment.id),
                    external_source="teamhub",
                )
            except PlaneError as exc:
                raise await plane_failure(
                    db, item.space_id, item.project_id, "create_comment", exc
                ) from None
            comment.plane_comment_id = str(plane_comment.id).lower()
        db.add(comment)
        await db.flush()
        for a in attachments:
            db.add(WorkItemCommentAttachment(comment_id=comment.id, attachment_id=a.id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    finally:
        if ctx is not None:
            await ctx.aclose()
    hooks.on_work_item_commented(item, comment, user)
    return comment


# ---- relations ------------------------------------------------------------------------


def _blocker_blocked(item_id: UUID, other_id: UUID, rtype: RelType) -> tuple[UUID, UUID]:
    """``(blocker, blocked)`` for a relation stated from ``item_id``'s point of view."""
    return (other_id, item_id) if rtype is RelType.blocked_by else (item_id, other_id)


async def add_relation(
    db: AsyncSession,
    *,
    user: User,
    item: WorkItem,
    pa: ProjectAccess,
    rtype: RelType,
    other_id: UUID,
    env: PlaneEnv,
) -> None:
    _require_writable(pa)
    other = await db.get(WorkItem, other_id)
    if other is None or other.space_id != item.space_id:
        raise NotFound()
    await project_access_for(db, user, other.project_id)  # hidden project -> 404
    if other.id == item.id:
        raise ApiError(400, "validation_error", "a work item cannot relate to itself")
    blocker, blocked = _blocker_blocked(item.id, other.id, rtype)
    dup = await db.scalar(
        select(WorkItemRelation).where(
            or_(
                and_(
                    WorkItemRelation.type == RelType.blocks,
                    WorkItemRelation.work_item_id == blocker,
                    WorkItemRelation.related_id == blocked,
                ),
                and_(
                    WorkItemRelation.type == RelType.blocked_by,
                    WorkItemRelation.work_item_id == blocked,
                    WorkItemRelation.related_id == blocker,
                ),
            )
        )
    )
    if dup is not None:
        raise ApiError(409, "conflict", "this relation already exists")

    synced = False
    ctx: PlaneCtx | None = None
    try:
        if item.plane_issue_id is not None and other.plane_issue_id is not None:
            ctx = await plane_context(db, env, pa.project)
            if ctx is not None:
                try:
                    await ctx.client.add_relations(
                        ctx.plane_project_id,
                        UUID(item.plane_issue_id),
                        "blocked_by" if rtype is RelType.blocked_by else "blocking",
                        [UUID(other.plane_issue_id)],
                    )
                except PlaneError as exc:
                    raise await plane_failure(
                        db, item.space_id, item.project_id, "add_relation", exc
                    ) from None
                synced = True
        db.add(
            WorkItemRelation(
                work_item_id=item.id, related_id=other.id, type=rtype, plane_synced=synced
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ApiError(409, "conflict", "this relation already exists") from None
    except BaseException:
        await db.rollback()
        raise
    finally:
        if ctx is not None:
            await ctx.aclose()


async def remove_relation(db: AsyncSession, *, item: WorkItem, related_id: UUID) -> None:
    rows = list(
        await db.scalars(
            select(WorkItemRelation).where(
                or_(
                    and_(
                        WorkItemRelation.work_item_id == item.id,
                        WorkItemRelation.related_id == related_id,
                    ),
                    and_(
                        WorkItemRelation.work_item_id == related_id,
                        WorkItemRelation.related_id == item.id,
                    ),
                )
            )
        )
    )
    if not rows:
        raise NotFound()
    for r in rows:
        if r.plane_synced:
            # Plane 1.4.2 has no relation-delete API: TeamHub only.
            log.warning(
                "relation removed in TeamHub only; Plane keeps it",
                extra={"work_item_id": str(item.id), "related_id": str(related_id)},
            )
            record_event(
                db,
                item.space_id,
                "system",
                "relation.removed_local_only",
                "Relation removed in TeamHub only; Plane still has it",
                {"op": "remove_relation", "work_item_id": item.id, "related_id": related_id},
            )
        await db.delete(r)
    await db.commit()
