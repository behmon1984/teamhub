"""Messaging business logic. Routes call these after resolving channel access."""

from __future__ import annotations

import base64
import binascii
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.messaging.access import ChannelAccess, channel_audience, visible_channels
from app.messaging.broker import Broker, make_event
from app.messaging.media_link import MediaUrls, link_media, load_media
from app.messaging.schemas import (
    ChannelUnread,
    MentionIn,
    MentionOut,
    MessageCreate,
    MessageEdit,
    MessageOut,
    MessagePage,
    ReadStateOut,
    UnreadCountsOut,
    UserOut,
)
from app.models import (
    Channel,
    ChannelKind,
    ChannelRead,
    Message,
    MessageMention,
    Project,
    Space,
    User,
)
from app.tenancy import Forbidden, NotFound
from app.work_items.badge import load_badges

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


# ---- lifecycle ------------------------------------------------------------------------


def add_general_channel(db: AsyncSession, space: Space) -> Channel:
    channel = Channel(space_id=space.id, kind=ChannelKind.general, name="General")
    db.add(channel)
    return channel


def add_project_channel(db: AsyncSession, project: Project) -> Channel:
    channel = Channel(
        space_id=project.space_id,
        project_id=project.id,
        kind=ChannelKind.project,
        name=project.name,
    )
    db.add(channel)
    return channel


# ---- serialization --------------------------------------------------------------------


async def serialize_messages(
    db: AsyncSession, messages: Sequence[Message], urls: MediaUrls | None = None
) -> list[MessageOut]:
    if not messages:
        return []
    ids = [m.id for m in messages]
    authors = {
        u.id: u
        for u in await db.scalars(select(User).where(User.id.in_({m.author_id for m in messages})))
    }
    mentions: dict[uuid.UUID, list[MentionOut]] = {}
    for mm in await db.scalars(
        select(MessageMention)
        .where(MessageMention.message_id.in_(ids))
        .order_by(MessageMention.offset.nulls_last(), MessageMention.user_id)
    ):
        mentions.setdefault(mm.message_id, []).append(
            MentionOut(user_id=mm.user_id, offset=mm.offset, length=mm.length)
        )
    count_rows = await db.execute(
        select(Message.parent_id, func.count())
        .where(Message.parent_id.in_(ids), Message.deleted_at.is_(None))
        .group_by(Message.parent_id)
    )
    reply_counts: dict[uuid.UUID, int] = {
        row[0]: int(row[1]) for row in count_rows.all() if row[0] is not None
    }
    media = await load_media(db, ids, urls)
    badges = await load_badges(db, {m.work_item_id for m in messages if m.work_item_id})
    out: list[MessageOut] = []
    for m in messages:
        deleted = m.deleted_at is not None
        attachments, voice = ([], None) if deleted else media.get(m.id, ([], None))
        author = authors[m.author_id]
        out.append(
            MessageOut(
                id=m.id,
                channel_id=m.channel_id,
                parent_id=m.parent_id,
                author=UserOut(id=author.id, name=author.name),
                kind=m.kind,
                body="" if deleted else m.body,
                mentions=[] if deleted else mentions.get(m.id, []),
                attachments=attachments,
                voice=voice,
                work_item=None if deleted or m.work_item_id is None else badges.get(m.work_item_id),
                reply_count=reply_counts.get(m.id, 0),
                created_at=m.created_at,
                edited_at=m.edited_at,
                deleted=deleted,
            )
        )
    return out


# ---- realtime -------------------------------------------------------------------------


async def publish_message_event(
    db: AsyncSession, broker: Broker, type_: str, channel: Channel, message: MessageOut
) -> None:
    """Fan out to whoever can see the channel *now*. Never fails the request."""
    try:
        audience = await channel_audience(db, channel)
        event = make_event(type_, message.model_dump(mode="json"))
        await broker.publish_to_users(audience, event, channel_id=channel.id)
    except Exception:
        log.exception("event publish failed", extra={"event_type": type_})


# ---- cursors --------------------------------------------------------------------------


def _encode_cursor(ts: datetime, id_: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"k:{ts.isoformat()}|{id_}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode().removeprefix("k:")
        ts, _, id_ = raw.partition("|")
        return datetime.fromisoformat(ts), uuid.UUID(id_)
    except (ValueError, binascii.Error):
        raise ApiError(400, "validation_error", "invalid cursor") from None


# ---- reading --------------------------------------------------------------------------


async def list_messages(
    db: AsyncSession,
    channel: Channel,
    *,
    cursor: str | None,
    limit: int,
    since: datetime | None,
    parent_id: uuid.UUID | None,
    urls: MediaUrls | None = None,
) -> MessagePage:
    stmt = select(Message).where(Message.channel_id == channel.id)
    if since is not None:
        # Polling: ascending by last change, includes edits, tombstones and replies.
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        key = Message.updated_at
        stmt = stmt.where(key > since)
        if parent_id is not None:
            stmt = stmt.where(Message.parent_id == parent_id)
        ascending = True
    else:
        key = Message.created_at
        stmt = stmt.where(
            Message.parent_id == parent_id if parent_id is not None else Message.parent_id.is_(None)
        )
        ascending = False
    if cursor:
        c_ts, c_id = _decode_cursor(cursor)
        pair = tuple_(key, Message.id)
        stmt = stmt.where(pair > (c_ts, c_id) if ascending else pair < (c_ts, c_id))
    order = (key, Message.id) if ascending else (key.desc(), Message.id.desc())
    rows = list(await db.scalars(stmt.order_by(*order).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = _encode_cursor(getattr(rows[-1], key.key), rows[-1].id) if more and rows else None
    return MessagePage(items=await serialize_messages(db, rows, urls), next_cursor=next_cursor)


async def get_message_in_channel(
    db: AsyncSession, channel_id: uuid.UUID, message_id: uuid.UUID
) -> Message | None:
    return await db.scalar(
        select(Message).where(Message.id == message_id, Message.channel_id == channel_id)
    )


# ---- writing --------------------------------------------------------------------------


def _validation(detail: str) -> ApiError:
    return ApiError(422, "validation_error", detail)


async def _check_mentions(
    db: AsyncSession, channel: Channel, mentions: Sequence[MentionIn]
) -> list[MentionIn]:
    unique: dict[uuid.UUID, MentionIn] = {}
    for mention in mentions:
        unique.setdefault(mention.user_id, mention)
    if unique:
        audience = await channel_audience(db, channel)
        if not set(unique) <= audience:
            # Same answer for unknown users and users who cannot see this channel.
            raise _validation("mentions must be members who can see this channel")
    return list(unique.values())


def _add_mentions(db: AsyncSession, message_id: uuid.UUID, mentions: Sequence[MentionIn]) -> None:
    for m in mentions:
        db.add(
            MessageMention(
                message_id=message_id, user_id=m.user_id, offset=m.offset, length=m.length
            )
        )


async def post_message(
    db: AsyncSession,
    access: ChannelAccess,
    author: User,
    body: MessageCreate,
    *,
    via: str | None = None,
) -> tuple[Message, bool]:
    """Create a message: ``(message, created)``. A repeated client_id returns the original."""
    channel = access.channel
    if body.client_id is not None:
        existing = await db.scalar(
            select(Message).where(
                Message.channel_id == channel.id,
                Message.author_id == author.id,
                Message.client_id == body.client_id,
            )
        )
        if existing is not None:
            return existing, False
    if not body.body.strip() and not body.attachment_ids and body.voice_id is None:
        raise _validation("one of body, attachment_ids or voice_id is required")
    if len(set(body.attachment_ids)) != len(body.attachment_ids):
        raise _validation("attachment_ids must be unique")

    parent_id: uuid.UUID | None = None
    if body.parent_id is not None:
        parent = await get_message_in_channel(db, channel.id, body.parent_id)
        if parent is None:
            raise _validation("parent_id is not a message of this channel")
        parent_id = parent.parent_id or parent.id  # one level: reply-to-reply attaches to root

    mentions = await _check_mentions(db, channel, body.mentions)
    now = _now()
    message = Message(
        id=uuid.uuid4(),
        channel_id=channel.id,
        parent_id=parent_id,
        author_id=author.id,
        kind=body.kind,
        body=body.body,
        client_id=body.client_id,
        via=via,
        created_at=now,
        updated_at=now,
    )
    db.add(message)
    try:
        await db.flush()
        await link_media(
            db,
            space_id=channel.space_id,
            author_id=author.id,
            attachment_ids=body.attachment_ids,
            voice_id=body.voice_id,
            message_id=message.id,
        )
        _add_mentions(db, message.id, mentions)
        await db.execute(
            update(Channel)
            .where(Channel.id == channel.id)
            .values(last_message_at=func.greatest(func.coalesce(Channel.last_message_at, now), now))
        )
        await db.commit()
    except IntegrityError:
        # Lost a client_id race: return the winner.
        await db.rollback()
        if body.client_id is not None:
            existing = await db.scalar(
                select(Message).where(
                    Message.channel_id == channel.id,
                    Message.author_id == author.id,
                    Message.client_id == body.client_id,
                )
            )
            if existing is not None:
                return existing, False
        raise
    except BaseException:
        await db.rollback()
        raise
    await db.refresh(message)
    return message, True


def _require_writable(access: ChannelAccess) -> None:
    if access.read_only:
        raise ApiError(409, "conflict", "this channel is read-only (archived project)")


def require_writable(access: ChannelAccess) -> None:
    _require_writable(access)


async def edit_message(
    db: AsyncSession, access: ChannelAccess, user: User, message: Message, body: MessageEdit
) -> Message:
    _require_writable(access)
    if message.author_id != user.id:
        raise Forbidden()
    if message.deleted_at is not None:
        raise NotFound()
    if not body.body.strip():
        attachments, voice = (await load_media(db, [message.id]))[message.id]
        if not attachments and voice is None:
            raise _validation("body must not be empty")
    mentions = (
        await _check_mentions(db, access.channel, body.mentions)
        if body.mentions is not None
        else None
    )
    now = _now()
    message.body = body.body
    message.edited_at = now
    message.updated_at = now
    if mentions is not None:
        await db.execute(delete(MessageMention).where(MessageMention.message_id == message.id))
        _add_mentions(db, message.id, mentions)
    await db.commit()
    await db.refresh(message)
    return message


async def delete_message(
    db: AsyncSession, access: ChannelAccess, user: User, message: Message
) -> bool:
    """Soft delete (tombstone). Returns True if state changed."""
    _require_writable(access)
    is_author = message.author_id == user.id
    if not (is_author or access.role.value == "admin" or access.is_superadmin):
        raise Forbidden()
    if message.deleted_at is not None:
        return False
    now = _now()
    message.deleted_at = now
    message.updated_at = now
    message.body = ""
    await db.execute(delete(MessageMention).where(MessageMention.message_id == message.id))
    await db.commit()
    await db.refresh(message)
    return True


# ---- unread ---------------------------------------------------------------------------


async def unread_for_channels(
    db: AsyncSession, user_id: uuid.UUID, channel_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """``{channel_id: (unread, mentions)}`` for channels with anything unread."""
    if not channel_ids:
        return {}
    mention_hit = case((MessageMention.user_id.is_not(None), 1), else_=0)
    stmt = (
        select(Message.channel_id, func.count(Message.id), func.coalesce(func.sum(mention_hit), 0))
        .outerjoin(
            ChannelRead,
            and_(ChannelRead.channel_id == Message.channel_id, ChannelRead.user_id == user_id),
        )
        .outerjoin(
            MessageMention,
            and_(MessageMention.message_id == Message.id, MessageMention.user_id == user_id),
        )
        .where(
            Message.channel_id.in_(channel_ids),
            Message.author_id != user_id,
            Message.deleted_at.is_(None),
            or_(ChannelRead.last_read_at.is_(None), Message.created_at > ChannelRead.last_read_at),
        )
        .group_by(Message.channel_id)
    )
    return {r[0]: (int(r[1]), int(r[2])) for r in (await db.execute(stmt)).all()}


async def unread_counts(db: AsyncSession, user: User) -> UnreadCountsOut:
    channel_ids = list(await db.scalars(visible_channels(user).with_only_columns(Channel.id)))
    counts = await unread_for_channels(db, user.id, channel_ids)
    items = [
        ChannelUnread(
            channel_id=cid,
            unread_count=counts.get(cid, (0, 0))[0],
            mention_count=counts.get(cid, (0, 0))[1],
        )
        for cid in channel_ids
    ]
    return UnreadCountsOut(total=sum(i.unread_count for i in items), channels=items)


async def mark_read(
    db: AsyncSession, user: User, channel: Channel, last_read_message_id: uuid.UUID
) -> ReadStateOut:
    message = await get_message_in_channel(db, channel.id, last_read_message_id)
    if message is None:
        raise _validation("last_read_message_id is not a message of this channel")
    stmt = pg_insert(ChannelRead).values(
        channel_id=channel.id,
        user_id=user.id,
        last_read_message_id=message.id,
        last_read_at=message.created_at,
    )
    # Monotonic: the marker never moves backwards.
    advance = ChannelRead.last_read_at < stmt.excluded.last_read_at
    stmt = stmt.on_conflict_do_update(
        index_elements=[ChannelRead.channel_id, ChannelRead.user_id],
        set_={
            "last_read_message_id": case(
                (advance, stmt.excluded.last_read_message_id),
                else_=ChannelRead.last_read_message_id,
            ),
            "last_read_at": func.greatest(ChannelRead.last_read_at, stmt.excluded.last_read_at),
        },
    )
    await db.execute(stmt)
    await db.commit()
    counts = await unread_for_channels(db, user.id, [channel.id])
    row = await db.get(ChannelRead, (channel.id, user.id), populate_existing=True)
    return ReadStateOut(
        channel_id=channel.id,
        last_read_message_id=row.last_read_message_id if row else None,
        unread_count=counts.get(channel.id, (0, 0))[0],
    )


async def channel_outs(
    db: AsyncSession, user: User, rows: Sequence[tuple[Channel, str]]
) -> list[dict[str, Any]]:
    counts = await unread_for_channels(db, user.id, [c.id for c, _ in rows])
    return [
        {
            "id": c.id,
            "space_id": c.space_id,
            "project_id": c.project_id,
            "kind": c.kind,
            "name": name,
            "unread_count": counts.get(c.id, (0, 0))[0],
            "last_message_at": c.last_message_at,
        }
        for c, name in rows
    ]
