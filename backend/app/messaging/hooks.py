"""Extension points for messaging. Callers use ``hooks.<name>(...)`` (T11 wraps these)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from app.models import Message


def on_message_created(message: Message, mentioned_user_ids: Sequence[uuid.UUID]) -> None:
    """After a new message (not an idempotent replay) was committed and published."""
    return None
