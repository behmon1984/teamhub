from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.plane.client import PlaneClient
from app.plane.errors import (
    PlaneAuthError,
    PlaneConflictError,
    PlaneNotConfiguredError,
    PlaneNotFoundError,
    PlaneRateLimitError,
    PlaneResponseError,
    PlaneServerError,
    PlaneTransportError,
)
from app.plane.models import WorkItemCreate, WorkItemUpdate

API_KEY = "plane_api_SUPERSECRETKEY123"
PROJECT = uuid4()
ISSUE = uuid4()
Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, sleeps: list[float] | None = None, **kw: Any) -> PlaneClient:
    record = sleeps if sleeps is not None else []

    async def fake_sleep(seconds: float) -> None:
        record.append(seconds)

    return PlaneClient(
        "https://plane.example",
        "acme",
        SecretStr(API_KEY),
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        **kw,
    )


def issue_json(name: str = "t", updated: str = "2026-01-02T00:00:00Z") -> dict[str, Any]:
    return {"id": str(uuid4()), "name": name, "priority": "high", "updated_at": updated}


def page(results: list[Any], next_cursor: str | None = None) -> dict[str, Any]:
    return {
        "results": results,
        "next_cursor": next_cursor,
        "next_page_results": next_cursor is not None,
    }


async def test_unconfigured_base_url_fails_without_a_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request may be sent")

    async with PlaneClient(
        "", "acme", SecretStr(API_KEY), transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(PlaneNotConfiguredError):
            await client.list_invitations()


async def test_auth_header_and_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"id": str(PROJECT), "name": "P", "identifier": "P", "network": 2}
        )

    async with make_client(handler) as client:
        project = await client.get_project(PROJECT)
    assert project.identifier == "P"
    assert seen[0].headers["X-API-Key"] == API_KEY
    assert seen[0].url.path == f"/api/v1/workspaces/acme/projects/{PROJECT}/"


async def test_cursor_pagination_follows_next_cursor() -> None:
    cursors: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor")
        cursors.append(cursor)
        assert request.url.params["per_page"] == "100"
        if cursor is None:
            return httpx.Response(200, json=page([issue_json("a"), issue_json("b")], "100:1:0"))
        if cursor == "100:1:0":
            return httpx.Response(200, json=page([issue_json("c")], "100:2:0"))
        return httpx.Response(200, json=page([issue_json("d")]))

    async with make_client(handler) as client:
        names = [i.name async for i in client.iter_work_items(PROJECT)]
    assert names == ["a", "b", "c", "d"]
    assert cursors == [None, "100:1:0", "100:2:0"]


async def test_pagination_stops_on_repeated_cursor() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=page([issue_json()], "same"))

    async with make_client(handler) as client:
        items = [i async for i in client.iter_work_items(PROJECT)]
    assert len(items) == 2 and calls == 2


async def test_bare_list_response_is_accepted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": str(uuid4()), "name": "Sprint"}])

    async with make_client(handler) as client:
        cycles = [c async for c in client.iter_cycles(PROJECT, cycle_view="current")]
    assert cycles[0].name == "Sprint"


async def test_429_retried_honouring_retry_after() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"detail": "slow"})
        return httpx.Response(200, json=issue_json("ok"))

    sleeps: list[float] = []
    async with make_client(handler, sleeps) as client:
        item = await client.get_work_item(PROJECT, ISSUE)
    assert item.name == "ok"
    assert attempts == 3
    assert sleeps == [7.0, 7.0]


async def test_429_exhausted_raises_rate_limit_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, json={})

    sleeps: list[float] = []
    async with make_client(handler, sleeps, max_retries=2) as client:
        with pytest.raises(PlaneRateLimitError) as info:
            await client.get_work_item(PROJECT, ISSUE)
    assert info.value.retry_after == 120.0
    assert sleeps == [60.0, 60.0]  # capped


async def test_5xx_retried_for_get_but_not_for_post() -> None:
    gets = posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gets, posts
        if request.method == "GET":
            gets += 1
            if gets == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=issue_json())
        posts += 1
        return httpx.Response(502)

    async with make_client(handler) as client:
        await client.get_work_item(PROJECT, ISSUE)
        with pytest.raises(PlaneServerError):
            await client.create_work_item(PROJECT, WorkItemCreate(name="x"))
    assert gets == 2
    assert posts == 1  # a possibly-processed POST is never replayed


async def test_transport_error_is_wrapped_and_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("boom", request=request)

    async with make_client(handler, max_retries=2) as client:
        with pytest.raises(PlaneTransportError) as info:
            await client.get_work_item(PROJECT, ISSUE)
    assert attempts == 3
    assert info.value.reason == "ConnectError"


async def test_error_mapping() -> None:
    codes = {
        401: PlaneAuthError,
        403: PlaneAuthError,
        404: PlaneNotFoundError,
        409: PlaneConflictError,
    }
    for status, exc_type in codes.items():

        def handler(request: httpx.Request, status: int = status) -> httpx.Response:
            return httpx.Response(status, json={"error": "nope"})

        async with make_client(handler) as client:
            with pytest.raises(exc_type):
                await client.get_work_item(PROJECT, ISSUE)


async def test_errors_never_contain_api_key_or_headers(caplog: pytest.LogCaptureFixture) -> None:
    # Hostile server echoing the key back in the body and in headers.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            headers={"X-Echo": request.headers["X-API-Key"]},
            json={"error": f"bad key {request.headers['X-API-Key']} in request"},
        )

    caplog.set_level(logging.DEBUG)
    async with make_client(handler, max_retries=0) as client:
        with pytest.raises(PlaneServerError) as info:
            await client.get_work_item(PROJECT, ISSUE)
        text = str(info.value) + repr(info.value) + repr(client) + repr(client._api_key)
    assert API_KEY not in text
    assert "X-API-Key" not in text and "x-api-key" not in text.lower()
    assert API_KEY not in caplog.text
    assert API_KEY not in "".join(r.getMessage() for r in caplog.records)
    assert "***" in str(info.value)


async def test_transport_error_message_has_no_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout {request.headers['X-API-Key']}", request=request)

    async with make_client(handler, max_retries=0) as client:
        with pytest.raises(PlaneTransportError) as info:
            await client.get_work_item(PROJECT, ISSUE)
    assert API_KEY not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_response_shape_error_does_not_echo_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "not-a-uuid", "secret_field": "leakme"})

    async with make_client(handler) as client:
        with pytest.raises(PlaneResponseError) as info:
            await client.get_work_item(PROJECT, ISSUE)
    assert "leakme" not in str(info.value)


async def test_create_sends_only_set_fields_and_update_uses_fields_set() -> None:
    bodies: list[tuple[str, dict[str, Any]]] = []
    state = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append((request.method, json.loads(request.content)))
        return httpx.Response(201 if request.method == "POST" else 200, json=issue_json())

    async with make_client(handler) as client:
        await client.create_work_item(
            PROJECT, WorkItemCreate(name="n", priority="urgent", assignees=[state])
        )
        await client.update_work_item(PROJECT, ISSUE, WorkItemUpdate(state=state, target_date=None))
    assert bodies[0] == ("POST", {"name": "n", "priority": "urgent", "assignees": [str(state)]})
    assert bodies[1] == ("PATCH", {"state": str(state), "target_date": None})


async def test_updated_since_client_side_filter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["order_by"] == "-created_at"
        return httpx.Response(
            200,
            json=page(
                [
                    issue_json("old", "2026-01-01T00:00:00Z"),
                    issue_json("new", "2026-03-01T00:00:00Z"),
                ]
            ),
        )

    since = datetime(2026, 2, 1, tzinfo=UTC)
    async with make_client(handler) as client:
        names = [i.name async for i in client.iter_work_items_updated_since(PROJECT, since)]
    assert names == ["new"]


async def test_relations_read_and_write() -> None:
    other = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(f"/work-items/{ISSUE}/relations/")
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"blocked_by": [{"project_id": str(PROJECT), "issue_id": str(other)}]},
            )
        assert json.loads(request.content) == {
            "relation_type": "blocked_by",
            "issues": [str(other)],
        }
        return httpx.Response(201, json=[{"id": str(other), "relation_type": "blocked_by"}])

    async with make_client(handler) as client:
        rel = await client.get_relations(PROJECT, ISSUE)
        created = await client.add_relations(PROJECT, ISSUE, "blocked_by", [other])
    assert rel.blocked_by[0].issue_id == other and rel.blocking == []
    assert created[0].relation_type == "blocked_by"


async def test_relations_404_maps_to_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<html>Not Found</html>")

    async with make_client(handler) as client:
        with pytest.raises(PlaneNotFoundError):
            await client.get_relations(PROJECT, ISSUE)


async def test_invitations_and_members() -> None:
    uid = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/invitations/"):
            assert json.loads(request.content) == {"email": "a@example.com", "role": 15}
            return httpx.Response(201, json={"id": str(uid), "email": "a@example.com", "role": 15})
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/members/"):
            return httpx.Response(200, json=[{"id": str(uid), "display_name": "x", "role": 20}])
        return httpx.Response(200, json=[{"id": str(uid), "email": "a@example.com", "role": 15}])

    async with make_client(handler) as client:
        inv = await client.create_invitation("a@example.com")
        assert inv.accepted is False
        assert len(await client.list_invitations()) == 1
        await client.delete_invitation(inv.id)
        members = await client.list_workspace_members()
    assert members[0].role == 20


async def test_attachment_flow_does_not_send_api_key_to_storage() -> None:
    asset = uuid4()
    seen: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "storage.example":
            seen["storage"] = request
            return httpx.Response(204)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "upload_data": {
                        "url": "https://storage.example/bucket",
                        "fields": {"key": "k", "policy": "p"},
                    },
                    "asset_id": str(asset),
                    "attachment": {},
                },
            )
        seen["confirm"] = request
        return httpx.Response(204)

    async with make_client(handler) as client:
        got = await client.upload_attachment(
            PROJECT, ISSUE, name="a.png", mime_type="image/png", content=b"\x89PNG"
        )
    assert got == asset
    assert "x-api-key" not in seen["storage"].headers
    assert json.loads(seen["confirm"].content) == {"is_uploaded": True}
    assert isinstance(got, UUID)
