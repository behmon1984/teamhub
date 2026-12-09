"""Extension points (T11 notifications wrap these). Callers use ``hooks.<name>(...)``."""

from __future__ import annotations

from app.models import HandoverNote, User, WorkItem, WorkItemComment


def on_work_item_assigned(
    work_item: WorkItem,
    from_user: User | None,
    to_user: User | None,
    handover: HandoverNote | None,
    actor: User | None = None,
) -> None:
    """After an assignee change was committed (``handover`` set when a note was given)."""
    return None


def on_work_item_created(work_item: WorkItem, *, email_assignee: bool) -> None:
    """After a work item was created; ``email_assignee`` is the form toggle (T11 sends mail)."""
    return None


def on_work_item_status_changed(
    work_item: WorkItem, actor: User, new_state_group: str | None
) -> None:
    """After a PATCH changed the status (``state_id`` or ``state_group``) and was committed."""
    return None


def on_work_item_commented(work_item: WorkItem, comment: WorkItemComment, actor: User) -> None:
    """After a comment was committed."""
    return None


def on_bug_reported(work_item: WorkItem, actor: User) -> None:
    """After a work item of kind ``bug`` was created through the bug-report form."""
    return None
