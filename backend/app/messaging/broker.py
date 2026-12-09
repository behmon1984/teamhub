"""In-process pub/sub for realtime events.

The ``Broker`` interface is delivery only: callers decide *who* may receive an event (they
recompute channel access at publish time) and the broker hands it to those users' live
connections. A Postgres LISTEN/NOTIFY implementation can replace ``InMemoryBroker`` later
(single API instance in prod, so in-memory is enough today).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)

Event = dict[str, Any]


def make_event(type_: str, data: Any) -> Event:
    return {
        "type": type_,
        "id": str(uuid.uuid4()),
        "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "data": data,
    }


class Connection:
    """One live websocket, as seen by the broker."""

    def __init__(self, user_id: uuid.UUID, queue_size: int = 256) -> None:
        self.user_id = user_id
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=queue_size)
        # None = every channel the user can see; otherwise only these (after `subscribe`).
        self.channel_filter: set[uuid.UUID] | None = None
        self.overflowed = False

    def wants(self, channel_id: uuid.UUID | None) -> bool:
        if channel_id is None or self.channel_filter is None:
            return True
        return channel_id in self.channel_filter

    def offer(self, event: Event) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # Slow consumer: flag it; the socket loop closes it and the client resyncs.
            self.overflowed = True


class Broker(ABC):
    @abstractmethod
    def register(self, conn: Connection) -> None: ...

    @abstractmethod
    def unregister(self, conn: Connection) -> None: ...

    @abstractmethod
    async def publish_to_users(
        self, user_ids: Iterable[uuid.UUID], event: Event, *, channel_id: uuid.UUID | None = None
    ) -> None:
        """Deliver to the given users' connections (honouring their channel filter)."""

    async def publish_to_user(self, user_id: uuid.UUID, event: Event) -> None:
        """Deliver to a single user (e.g. ``voice.updated`` for the author)."""
        await self.publish_to_users([user_id], event)

    @abstractmethod
    def is_online(self, user_id: uuid.UUID) -> bool: ...


class InMemoryBroker(Broker):
    def __init__(self) -> None:
        self._by_user: dict[uuid.UUID, set[Connection]] = {}

    def register(self, conn: Connection) -> None:
        self._by_user.setdefault(conn.user_id, set()).add(conn)

    def unregister(self, conn: Connection) -> None:
        conns = self._by_user.get(conn.user_id)
        if conns is not None:
            conns.discard(conn)
            if not conns:
                del self._by_user[conn.user_id]

    def is_online(self, user_id: uuid.UUID) -> bool:
        return user_id in self._by_user

    async def publish_to_users(
        self, user_ids: Iterable[uuid.UUID], event: Event, *, channel_id: uuid.UUID | None = None
    ) -> None:
        for uid in set(user_ids):
            for conn in list(self._by_user.get(uid, ())):
                if conn.wants(channel_id):
                    conn.offer(event)
