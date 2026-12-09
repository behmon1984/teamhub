"""ORM models. Import every model module here so ``Base.metadata`` is complete."""

from app.models.auth import AuthSession, OtpChallenge, RateEvent, RefreshToken, User
from app.models.base import Base
from app.models.events import Event
from app.models.mcp import AuditLog, McpToken
from app.models.media import Attachment, AttachmentKind, SttJob, VoiceNote, VoiceStatus
from app.models.messaging import (
    Channel,
    ChannelKind,
    ChannelRead,
    Message,
    MessageAttachment,
    MessageKind,
    MessageMention,
)
from app.models.notes import Note, Todo
from app.models.notifications import (
    NOTIFICATION_TYPES,
    Notification,
    NotificationDelivery,
    NotificationPrefs,
    PushSubscription,
)
from app.models.plane import CycleCache, IssueCache, PlaneEvent, PlaneLink, UserPlaneMap
from app.models.tenancy import (
    ROLE_RANK,
    Invitation,
    Project,
    ProjectMember,
    Space,
    SpaceMember,
    SpaceRole,
)
from app.models.work_items import (
    HandoverNote,
    RelationType,
    SyncState,
    WorkItem,
    WorkItemAttachment,
    WorkItemComment,
    WorkItemCommentAttachment,
    WorkItemKind,
    WorkItemRelation,
    WorkPriority,
)

__all__ = [
    "AuditLog",
    "McpToken",
    "NOTIFICATION_TYPES",
    "ROLE_RANK",
    "Notification",
    "NotificationDelivery",
    "NotificationPrefs",
    "PushSubscription",
    "Attachment",
    "AttachmentKind",
    "AuthSession",
    "Base",
    "Channel",
    "ChannelKind",
    "ChannelRead",
    "CycleCache",
    "Event",
    "HandoverNote",
    "Invitation",
    "IssueCache",
    "Message",
    "MessageAttachment",
    "MessageKind",
    "MessageMention",
    "Note",
    "OtpChallenge",
    "PlaneEvent",
    "PlaneLink",
    "Project",
    "ProjectMember",
    "RateEvent",
    "RefreshToken",
    "RelationType",
    "Space",
    "SpaceMember",
    "SpaceRole",
    "SttJob",
    "SyncState",
    "Todo",
    "User",
    "UserPlaneMap",
    "VoiceNote",
    "VoiceStatus",
    "WorkItem",
    "WorkItemAttachment",
    "WorkItemComment",
    "WorkItemCommentAttachment",
    "WorkItemKind",
    "WorkItemRelation",
    "WorkPriority",
]
