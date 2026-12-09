"""notifications, preferences, push subscriptions, delivery log

Revision ID: 0009_notifications
Revises: 0011_notes_todos
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_notifications"
down_revision: str | None = "0011_notes_todos"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = sa.text("gen_random_uuid()")
_NOW = sa.text("now()")
_TYPES = (
    "mention",
    "assigned",
    "status_changed",
    "comment",
    "bug_reported",
    "handover",
    "digest",
    "voice_failed",
)


def _fk(target: str, ondelete: str = "CASCADE") -> sa.ForeignKey:
    return sa.ForeignKey(target, ondelete=ondelete)


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("user_id", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("space_id", sa.Uuid(), _fk("spaces.id")),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), server_default="", nullable=False),
        sa.Column("target_kind", sa.String(20)),
        sa.Column("target_id", sa.Uuid()),
        sa.Column("actor_id", sa.Uuid(), _fk("users.id", "SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_notifications_user_created", "notifications", ["user_id", "created_at", "id"]
    )
    all_events = "ARRAY[" + ",".join(f"'{t}'" for t in _TYPES) + "]::text[]"
    op.create_table(
        "notification_prefs",
        sa.Column("user_id", sa.Uuid(), _fk("users.id"), primary_key=True),
        sa.Column("in_app", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("email", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("web_push", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "events",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text(all_events),
            nullable=False,
        ),
    )
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("user_id", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("endpoint", sa.String(2048), nullable=False, unique=True),
        sa.Column("p256dh", sa.String(256), nullable=False),
        sa.Column("auth", sa.String(128), nullable=False),
        sa.Column("user_agent", sa.String(300)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("last_error", sa.String(100)),
        sa.Column("failures", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])
    op.create_table(
        "notification_deliveries",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("notification_id", sa.Uuid(), _fk("notifications.id")),
        sa.Column("user_id", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(10), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("error", sa.String(100)),
        sa.Column("attempted_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.CheckConstraint("channel in ('email','push')", name="ck_deliveries_channel"),
        sa.CheckConstraint("status in ('sent','failed','skipped')", name="ck_deliveries_status"),
    )
    op.create_index(
        "ix_notification_deliveries_notification_id", "notification_deliveries", ["notification_id"]
    )


def downgrade() -> None:
    op.drop_table("notification_deliveries")
    op.drop_table("push_subscriptions")
    op.drop_table("notification_prefs")
    op.drop_table("notifications")
