"""messaging: channels, messages, mentions, channel_reads (+ channels for existing rows)

Revision ID: 0005_messaging
Revises: 0004_plane_sync
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_messaging"
down_revision: str | None = "0004_plane_sync"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = sa.text("gen_random_uuid()")
_NOW = sa.text("now()")


def _channel_kind() -> postgresql.ENUM:
    return postgresql.ENUM("general", "project", name="channel_kind", create_type=False)


def _message_kind() -> postgresql.ENUM:
    return postgresql.ENUM("chat", "task", "bug", name="message_kind", create_type=False)


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("general", "project", name="channel_kind").create(bind)
    postgresql.ENUM("chat", "task", "bug", name="message_kind").create(bind)

    op.create_table(
        "channels",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column(
            "space_id", sa.Uuid(), sa.ForeignKey("spaces.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=True,
            unique=True,
        ),
        sa.Column("kind", _channel_kind(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(kind = 'general' AND project_id IS NULL) OR "
            "(kind = 'project' AND project_id IS NOT NULL)",
            name="ck_channels_kind_project",
        ),
    )
    op.create_index("ix_channels_space_id", "channels", ["space_id"])
    op.create_index(
        "uq_channels_one_general_per_space",
        "channels",
        ["space_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'general'"),
    )

    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column(
            "channel_id",
            sa.Uuid(),
            sa.ForeignKey("channels.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_id", sa.Uuid(), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column(
            "author_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("kind", _message_kind(), nullable=False),
        sa.Column("body", sa.Text(), server_default="", nullable=False),
        sa.Column("client_id", sa.String(100), nullable=True),
        sa.Column("work_item_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("channel_id", "author_id", "client_id", name="uq_messages_client_id"),
    )
    op.create_index(
        "ix_messages_channel_created", "messages", ["channel_id", "created_at", "id"]
    )
    op.create_index(
        "ix_messages_channel_updated", "messages", ["channel_id", "updated_at", "id"]
    )
    op.create_index("ix_messages_parent_id", "messages", ["parent_id"])

    op.create_table(
        "message_mentions",
        sa.Column(
            "message_id",
            sa.Uuid(),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("offset", sa.Integer(), nullable=True),
        sa.Column("length", sa.Integer(), nullable=True),
    )
    op.create_index("ix_message_mentions_user_id", "message_mentions", ["user_id"])

    op.create_table(
        "channel_reads",
        sa.Column(
            "channel_id",
            sa.Uuid(),
            sa.ForeignKey("channels.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "last_read_message_id",
            sa.Uuid(),
            sa.ForeignKey("messages.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("last_read_at", sa.DateTime(timezone=True), nullable=False),
    )

    # Existing rows: one general channel per space, one channel per project.
    op.execute(
        "INSERT INTO channels (space_id, kind, name) "
        "SELECT id, 'general', 'General' FROM spaces"
    )
    op.execute(
        "INSERT INTO channels (space_id, project_id, kind, name) "
        "SELECT space_id, id, 'project', name FROM projects"
    )


def downgrade() -> None:
    op.drop_table("channel_reads")
    op.drop_table("message_mentions")
    op.drop_table("messages")
    op.drop_table("channels")
    bind = op.get_bind()
    postgresql.ENUM(name="message_kind").drop(bind)
    postgresql.ENUM(name="channel_kind").drop(bind)
