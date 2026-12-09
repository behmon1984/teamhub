"""Publish ``voice.updated`` to the voice author's sockets (wraps T9/T10b media hooks).

``install(app)`` points the module at the app's broker/settings and wraps
``app.media.hooks.on_voice_updated`` (and ``on_voice_failed`` when it exists) once. Delivery is
fire-and-forget: it never blocks or fails the hook's caller.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from app.config import Settings
from app.media import hooks
from app.messaging.broker import Broker, make_event
from app.models import VoiceNote

log = logging.getLogger(__name__)
_MARK = "_teamhub_voice_ws"
_state: dict[str, Any] = {}
_tasks: set[asyncio.Task[None]] = set()


def _publish(voice: VoiceNote) -> None:
    broker: Broker | None = _state.get("broker")
    settings: Settings | None = _state.get("settings")
    if broker is None or settings is None:
        return
    try:
        from app.api.v1.media import voice_out_for

        base = settings.public_base_url or ""
        data = voice_out_for(voice, settings, base).model_dump(mode="json")
        event = make_event("voice.updated", data)
        loop = asyncio.get_running_loop()
    except Exception:
        log.exception("voice.updated build failed")
        return
    task = loop.create_task(_deliver(broker, voice.author_id, event))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _deliver(broker: Broker, user_id: Any, event: dict[str, Any]) -> None:
    try:
        await broker.publish_to_user(user_id, event)
    except Exception:
        log.exception("voice.updated publish failed")


def _wrap(name: str) -> None:
    original: Callable[..., None] | None = getattr(hooks, name, None)
    if original is None or getattr(original, _MARK, False):
        return

    def wrapper(voice: VoiceNote, *args: Any, **kwargs: Any) -> None:
        try:
            original(voice, *args, **kwargs)
        finally:
            _publish(voice)

    setattr(wrapper, _MARK, True)
    setattr(hooks, name, wrapper)


def install(app: FastAPI) -> None:
    _state["broker"] = app.state.broker
    _state["settings"] = app.state.settings
    _wrap("on_voice_updated")
    _wrap("on_voice_failed")
