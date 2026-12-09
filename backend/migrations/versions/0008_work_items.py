"""work items, relations, comments, handover notes + message media links

Revision ID: 0008_work_items
Revises: 0007_stt_deadline
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_work_items"
down_revision: str | None = "0007_stt_deadline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = sa.text("gen_random_uuid()")
_NOW = sa.text("now()")


def _enum(name: str, *values: str) -> postgresql.ENUM:
    return postgresql.ENUM(*values, name=name, create_type=False)


def _fk(target: str, ondelete: str = "CASCADE") -> sa.ForeignKey:
    return sa.ForeignKey(target, ondelete=ondelete)


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("task", "bug", name="work_item_kind").create(bind)
    postgresql.ENUM("synced", "syncing", "local_only", "error", name="work_item_sync_state").create(
        bind
    )
    postgresql.ENUM("blocked_by", "blocks", name="work_item_relation_type").create(bind)
    postgresql.ENUM("urgent", "high", "medium", "low", name="work_item_priority").create(bind)

    op.create_table(
        "work_items",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("space_id", sa.Uuid(), _fk("spaces.id"), nullable=False),
        sa.Column("project_id", sa.Uuid(), _fk("projects.id"), nullable=False),
        sa.Column("kind", _enum("work_item_kind", "task", "bug"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("repro_steps", sa.Text()),
        sa.Column(
            "priority",
            _enum("work_item_priority", "urgent", "high", "medium", "low"),
            nullable=False,
        ),
        sa.Column("assignee_id", sa.Uuid(), _fk("users.id", "SET NULL")),
        sa.Column("due_date", sa.Date()),
        sa.Column("plane_issue_id", sa.String(64)),
        sa.Column("plane_sequence_id", sa.Integer()),
        sa.Column("source_message_id", sa.Uuid(), _fk("messages.id", "SET NULL"), unique=True),
        sa.Column("local_state_group", sa.String(20), server_default="backlog", nullable=False),
        sa.Column("voice_id", sa.Uuid(), _fk("voice_notes.id", "SET NULL"), unique=True),
        sa.Column("created_by", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("client_id", sa.String(100)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column(
            "sync_state",
            _enum("work_item_sync_state", "synced", "syncing", "local_only", "error"),
            nullable=False,
        ),
        sa.Column("last_sync_error", sa.Text()),
        sa.UniqueConstraint("space_id", "plane_issue_id", name="uq_work_items_space_plane_issue"),
    )
    op.create_index(
        "ix_work_items_project_created", "work_items", ["project_id", "created_at", "id"]
    )
    op.create_index("ix_work_items_assignee_id", "work_items", ["assignee_id"])

    op.create_table(
        "work_item_attachments",
        sa.Column("work_item_id", sa.Uuid(), _fk("work_items.id"), primary_key=True),
        sa.Column("attachment_id", sa.Uuid(), _fk("attachments.id"), primary_key=True, unique=True),
    )
    op.create_table(
        "work_item_relations",
        sa.Column("work_item_id", sa.Uuid(), _fk("work_items.id"), primary_key=True),
        sa.Column("related_id", sa.Uuid(), _fk("work_items.id"), primary_key=True),
        sa.Column(
            "type", _enum("work_item_relation_type", "blocked_by", "blocks"), primary_key=True
        ),
        sa.Column("plane_synced", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
    )
    op.create_index("ix_work_item_relations_related_id", "work_item_relations", ["related_id"])

    op.create_table(
        "work_item_comments",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("work_item_id", sa.Uuid(), _fk("work_items.id"), nullable=False),
        sa.Column("author_id", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("body", sa.Text(), server_default="", nullable=False),
        sa.Column("voice_id", sa.Uuid(), _fk("voice_notes.id", "SET NULL"), unique=True),
        sa.Column("plane_comment_id", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_work_item_comments_item_created", "work_item_comments", ["work_item_id", "created_at"]
    )
    op.create_table(
        "work_item_comment_attachments",
        sa.Column("comment_id", sa.Uuid(), _fk("work_item_comments.id"), primary_key=True),
        sa.Column("attachment_id", sa.Uuid(), _fk("attachments.id"), primary_key=True, unique=True),
    )
    op.create_table(
        "handover_notes",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("work_item_id", sa.Uuid(), _fk("work_items.id"), nullable=False),
        sa.Column("from_user", sa.Uuid(), _fk("users.id", "SET NULL")),
        sa.Column("to_user", sa.Uuid(), _fk("users.id"), nullable=False),
        sa.Column("note", sa.Text(), server_default="", nullable=False),
        sa.Column("voice_id", sa.Uuid(), _fk("voice_notes.id", "SET NULL"), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
    )
    op.create_index("ix_handover_notes_work_item_id", "handover_notes", ["work_item_id"])

    # Message media (T7 seam) and the work item badge FK.
    op.create_table(
        "message_attachments",
        sa.Column("message_id", sa.Uuid(), _fk("messages.id"), primary_key=True),
        sa.Column("attachment_id", sa.Uuid(), _fk("attachments.id"), primary_key=True, unique=True),
    )
    op.add_column("messages", sa.Column("voice_id", sa.Uuid(), _fk("voice_notes.id", "SET NULL")))
    op.create_unique_constraint("uq_messages_voice_id", "messages", ["voice_id"])
    op.create_foreign_key(
        "fk_messages_work_item_id",
        "messages",
        "work_items",
        ["work_item_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_messages_work_item_id", "messages", type_="foreignkey")
    op.drop_constraint("uq_messages_voice_id", "messages", type_="unique")
    op.drop_column("messages", "voice_id")
    op.drop_table("message_attachments")
    op.drop_table("handover_notes")
    op.drop_table("work_item_comment_attachments")
    op.drop_table("work_item_comments")
    op.drop_table("work_item_relations")
    op.drop_table("work_item_attachments")
    op.drop_table("work_items")
    bind = op.get_bind()
    for name in (
        "work_item_priority",
        "work_item_relation_type",
        "work_item_sync_state",
        "work_item_kind",
    ):
        postgresql.ENUM(name=name).drop(bind)
