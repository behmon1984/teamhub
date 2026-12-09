"""Extension points other modules wrap (T7's WebSocket publishes ``voice.updated`` here)."""

from __future__ import annotations

from app.models import VoiceNote


def on_voice_updated(voice: VoiceNote) -> None:
    """Called after a voice note's status/transcript changed and was committed. No-op for now.

    Callers always go through this module attribute (``hooks.on_voice_updated(...)``), so a
    later module can replace or wrap it.
    """
    return None


def on_voice_failed(voice: VoiceNote) -> None:
    """Called exactly once each time a voice note becomes ``failed`` (worker result, deadline
    sweeper, exhausted lease), after the commit. No-op for now; T11 turns it into a notification.
    Keep it a single function so others can wrap it."""
    return None
