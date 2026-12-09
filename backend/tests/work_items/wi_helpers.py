from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from media_helpers import png_bytes, upload, wav_bytes
from plane_world import PlaneWorld
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


@dataclass
class WiWorld:
    pw: PlaneWorld
    channels: dict[str, str]  # project_id (or "general-<space>") -> channel id

    @property
    def w(self) -> Any:
        return self.pw.world

    @property
    def plane(self) -> Any:
        return self.pw.plane

    @property
    def client(self) -> httpx.AsyncClient:
        return self.pw.client

    @property
    def ch_a(self) -> str:
        return self.channels[self.w.proj_a]

    async def call(self, method: str, url: str, who: dict[str, str], **kw: Any) -> httpx.Response:
        return await self.w.call(method, url, who, **kw)

    async def msg(
        self, who: dict[str, str], channel: str | None = None, body: str = "Login broken"
    ) -> dict[str, Any]:
        r = await self.call(
            "POST",
            f"/v1/channels/{channel or self.ch_a}/messages",
            who,
            json={"body": body},
        )
        assert r.status_code == 201, r.text
        out: dict[str, Any] = r.json()
        return out

    async def bug(
        self, who: dict[str, str], project: str | None = None, **body: Any
    ) -> httpx.Response:
        payload = {"title": "Crash on save", **body}
        return await self.call(
            "POST", f"/v1/projects/{project or self.w.proj_a}/bug-reports", who, json=payload
        )

    async def bug_ok(
        self, who: dict[str, str], project: str | None = None, **body: Any
    ) -> dict[str, Any]:
        r = await self.bug(who, project, **body)
        assert r.status_code == 201, r.text
        out: dict[str, Any] = r.json()
        return out

    async def upload(self, who: dict[str, str], *, space_id: str | None = None) -> dict[str, Any]:
        r = await upload(self.client, who, png_bytes(), space_id=space_id)
        assert r.status_code == 201, r.text
        out: dict[str, Any] = r.json()
        return out

    async def voice(self, who: dict[str, str], *, space_id: str | None = None) -> dict[str, Any]:
        r = await upload(
            self.client, who, wav_bytes(), filename="v.wav", space_id=space_id, path="/v1/voice"
        )
        assert r.status_code == 202, r.text
        out: dict[str, Any] = r.json()
        return out

    async def sql(self, query: str, **params: Any) -> list[Any]:
        engine = create_async_engine(self.w.db_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(query), params)
                return list(result.all()) if result.returns_rows else []
        finally:
            await engine.dispose()


def random_id() -> str:
    return str(uuid.uuid4())
