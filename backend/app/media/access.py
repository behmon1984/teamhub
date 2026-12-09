"""Scoped loads for attachments and voice notes (membership resolved inside the query)."""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Attachment,
    Channel,
    HandoverNote,
    Message,
    MessageAttachment,
    Project,
    ProjectMember,
    Space,
    SpaceMember,
    User,
    VoiceNote,
    WorkItem,
    WorkItemAttachment,
    WorkItemComment,
    WorkItemCommentAttachment,
)
from app.tenancy import NotFound


def _linked_project_ids(model: type[Attachment] | type[VoiceNote]):  # type: ignore[no-untyped-def]
    """Projects the row is linked to (via message -> channel, work item, comment, handover
    note), as subqueries correlated to the row. No schema change: the links already exist."""
    if model is Attachment:
        return [
            select(Channel.project_id)
            .join(Message, Message.channel_id == Channel.id)
            .join(MessageAttachment, MessageAttachment.message_id == Message.id)
            .where(MessageAttachment.attachment_id == Attachment.id),
            select(WorkItem.project_id)
            .join(WorkItemAttachment, WorkItemAttachment.work_item_id == WorkItem.id)
            .where(WorkItemAttachment.attachment_id == Attachment.id),
            select(WorkItem.project_id)
            .join(WorkItemComment, WorkItemComment.work_item_id == WorkItem.id)
            .join(
                WorkItemCommentAttachment,
                WorkItemCommentAttachment.comment_id == WorkItemComment.id,
            )
            .where(WorkItemCommentAttachment.attachment_id == Attachment.id),
            # The audio file of a voice note follows the voice note's own links.
            select(Channel.project_id)
            .join(Message, Message.channel_id == Channel.id)
            .join(VoiceNote, VoiceNote.id == Message.voice_id)
            .where(VoiceNote.attachment_id == Attachment.id),
            select(WorkItem.project_id)
            .join(VoiceNote, VoiceNote.id == WorkItem.voice_id)
            .where(VoiceNote.attachment_id == Attachment.id),
            select(WorkItem.project_id)
            .join(WorkItemComment, WorkItemComment.work_item_id == WorkItem.id)
            .join(VoiceNote, VoiceNote.id == WorkItemComment.voice_id)
            .where(VoiceNote.attachment_id == Attachment.id),
            select(WorkItem.project_id)
            .join(HandoverNote, HandoverNote.work_item_id == WorkItem.id)
            .join(VoiceNote, VoiceNote.id == HandoverNote.voice_id)
            .where(VoiceNote.attachment_id == Attachment.id),
        ]
    return [
        select(Channel.project_id)
        .join(Message, Message.channel_id == Channel.id)
        .where(Message.voice_id == VoiceNote.id),
        select(WorkItem.project_id).where(WorkItem.voice_id == VoiceNote.id),
        select(WorkItem.project_id)
        .join(WorkItemComment, WorkItemComment.work_item_id == WorkItem.id)
        .where(WorkItemComment.voice_id == VoiceNote.id),
        select(WorkItem.project_id)
        .join(HandoverNote, HandoverNote.work_item_id == WorkItem.id)
        .where(HandoverNote.voice_id == VoiceNote.id),
    ]


def _in_hidden_project(model: type[Attachment] | type[VoiceNote], user: User):  # type: ignore[no-untyped-def]
    """True when the row is linked to a hidden project the caller is not a member of."""
    member = exists().where(
        ProjectMember.project_id == Project.id, ProjectMember.user_id == user.id
    )
    return or_(
        *(
            exists().where(Project.id.in_(sub.scalar_subquery()), Project.hidden.is_(True), ~member)
            for sub in _linked_project_ids(model)
        )
    )


def _visible(model: type[Attachment] | type[VoiceNote], user: User):  # type: ignore[no-untyped-def]
    """Row is visible when it is the caller's own private (space-less) upload, or when it
    belongs to a live space the caller is a member of (superadmin: any live space) and is not
    linked to a hidden project the caller is not on (superadmin: any project)."""
    owner_col = model.uploader_id if model is Attachment else model.author_id  # type: ignore[union-attr]
    live_space = exists().where(Space.id == model.space_id, Space.deleted_at.is_(None))
    in_space: ColumnElement[bool] = live_space
    if not user.is_superadmin:
        member = exists().where(
            SpaceMember.space_id == model.space_id, SpaceMember.user_id == user.id
        )
        in_space = and_(live_space, member, ~_in_hidden_project(model, user))
    return or_(and_(model.space_id.is_(None), owner_col == user.id), in_space)


async def get_attachment_for(db: AsyncSession, user: User, attachment_id: uuid.UUID) -> Attachment:
    row = (
        await db.execute(
            select(Attachment).where(Attachment.id == attachment_id, _visible(Attachment, user))
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFound()
    return row


async def get_voice_for(db: AsyncSession, user: User, voice_id: uuid.UUID) -> VoiceNote:
    row = (
        await db.execute(
            select(VoiceNote).where(VoiceNote.id == voice_id, _visible(VoiceNote, user))
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFound()
    return row
