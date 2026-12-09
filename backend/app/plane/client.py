"""Async client for the parts of Plane's public REST API (``/api/v1``) that TeamHub needs.

Verified against Plane Community 1.4.2 source.

Security notes:
* The API key is a ``SecretStr`` and is attached per request (never as a client-wide default),
  so the optional storage upload step cannot leak it to the object store.
* Errors never contain headers, the key, or query strings (see ``errors.py``).
"""

from __future__ import annotations

import asyncio
import email.utils
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError

from app.plane.errors import (
    PlaneAPIError,
    PlaneAuthError,
    PlaneConflictError,
    PlaneNotConfiguredError,
    PlaneNotFoundError,
    PlaneRateLimitError,
    PlaneResponseError,
    PlaneServerError,
    PlaneTransportError,
    PlaneValidationError,
    scrub,
)
from app.plane.models import (
    ROLE_MEMBER,
    AttachmentUpload,
    Comment,
    CreatedRelation,
    Cycle,
    Invitation,
    Label,
    Page,
    PlaneUser,
    Project,
    RelationType,
    State,
    WorkItem,
    WorkItemCreate,
    WorkItemRelations,
    WorkItemUpdate,
)

API_PREFIX = "/api/v1"
MAX_PER_PAGE = 100  # Plane's paginator caps per_page at 100 (BasePaginator default max)
_RETRY_STATUSES = frozenset({500, 502, 503, 504})
_MAX_RETRY_AFTER = 60.0
_MAX_PAGES = 10_000  # runaway-loop guard

Sleep = Callable[[float], Awaitable[None]]


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    parsed = email.utils.parsedate_to_datetime(value) if value else None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, (parsed - datetime.now(UTC)).total_seconds())


class PlaneClient:
    """One client per Plane workspace (= one TeamHub space)."""

    def __init__(
        self,
        base_url: str,
        workspace_slug: str,
        api_key: SecretStr,
        *,
        timeout: float = 15.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._slug = workspace_slug
        self._api_key = api_key
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + API_PREFIX,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
            transport=transport,
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"PlaneClient(base_url={str(self._http.base_url)!r}, workspace={self._slug!r})"

    async def __aenter__(self) -> PlaneClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    def _ws(self, path: str) -> str:
        return f"/workspaces/{self._slug}{path}"

    def _backoff(self, attempt: int) -> float:
        base: float = self._backoff_base * (2**attempt)
        return base * (0.5 + random.random() / 2)  # noqa: S311  # jitter, not security

    def _error_for(self, response: httpx.Response, method: str, path: str) -> PlaneAPIError:
        secrets = (self._api_key.get_secret_value(),)
        detail = ""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            for key in ("error", "detail", "message"):
                if isinstance(body.get(key), str):
                    detail = body[key]
                    break
            else:
                detail = ",".join(sorted(str(k) for k in body))  # field names only
        elif response.text:
            detail = response.text
        detail = scrub(detail, secrets)
        status = response.status_code
        if status in (401, 403):
            return PlaneAuthError(status, method, path, detail)
        if status == 404:
            return PlaneNotFoundError(status, method, path, detail)
        if status == 409:
            return PlaneConflictError(status, method, path, detail)
        if status == 400:
            return PlaneValidationError(status, method, path, detail)
        if status == 429:
            return PlaneRateLimitError(
                method, path, _parse_retry_after(response.headers.get("Retry-After")), detail
            )
        if status >= 500:
            return PlaneServerError(status, method, path, detail)
        return PlaneAPIError(status, method, path, detail)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Send a request with retry/backoff; return parsed JSON (``None`` for 204/empty)."""
        if not self._http.base_url.host:
            raise PlaneNotConfiguredError("TEAMHUB_PLANE_BASE_URL is not set")
        headers = {"X-API-Key": self._api_key.get_secret_value(), "Accept": "application/json"}
        attempt = 0
        while True:
            try:
                response = await self._http.request(
                    method, path, params=params, json=json, headers=headers
                )
            except httpx.TransportError as exc:
                # POST is only retried when the request provably never reached the server.
                retryable = method != "POST" or isinstance(
                    exc, httpx.ConnectError | httpx.ConnectTimeout
                )
                if retryable and attempt < self._max_retries:
                    await self._sleep(self._backoff(attempt))
                    attempt += 1
                    continue
                raise PlaneTransportError(method, path, type(exc).__name__) from None

            status = response.status_code
            if status == 429 and attempt < self._max_retries:
                wait = _parse_retry_after(response.headers.get("Retry-After"))
                if wait is None:
                    wait = self._backoff(attempt)
                await self._sleep(min(wait, _MAX_RETRY_AFTER))
                attempt += 1
                continue
            if status in _RETRY_STATUSES and method != "POST" and attempt < self._max_retries:
                await self._sleep(self._backoff(attempt))
                attempt += 1
                continue
            if status >= 400:
                raise self._error_for(response, method, path)
            if status == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                raise PlaneResponseError(f"Non-JSON body from {method} {path}") from None

    @staticmethod
    def _validate[M: BaseModel](model: type[M], data: Any, what: str) -> M:
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            raise PlaneResponseError(
                f"Unexpected {what} shape ({exc.error_count()} errors)"
            ) from None

    @staticmethod
    def _validate_list[M: BaseModel](model: type[M], data: Any, what: str) -> list[M]:
        try:
            return TypeAdapter(list[model]).validate_python(data)  # type: ignore[valid-type]
        except ValidationError as exc:
            raise PlaneResponseError(
                f"Unexpected {what} shape ({exc.error_count()} errors)"
            ) from None

    async def _iter_pages[M: BaseModel](
        self,
        path: str,
        model: type[M],
        *,
        params: dict[str, Any] | None = None,
        per_page: int = MAX_PER_PAGE,
    ) -> AsyncIterator[M]:
        """Walk Plane's cursor pagination (``cursor`` + ``per_page`` query params)."""
        query: dict[str, Any] = dict(params or {})
        query["per_page"] = min(per_page, MAX_PER_PAGE)
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            data = await self._request("GET", path, params=query)
            if isinstance(data, list):  # some views (e.g. cycle_view=current) return a bare list
                for item in self._validate_list(model, data, path):
                    yield item
                return
            try:
                page = Page[model].model_validate(data)  # type: ignore[valid-type]
            except ValidationError as exc:
                raise PlaneResponseError(
                    f"Unexpected page shape on {path} ({exc.error_count()} errors)"
                ) from None
            for item in page.results:
                yield item
            cursor = page.next_cursor
            if not page.next_page_results or not cursor or cursor in seen:
                return
            seen.add(cursor)
            query["cursor"] = cursor
        raise PlaneResponseError(f"Pagination did not terminate on {path}")

    # -------------------------------------------------------- projects / meta

    def iter_projects(self) -> AsyncIterator[Project]:
        return self._iter_pages(self._ws("/projects/"), Project)

    async def get_project(self, project_id: UUID) -> Project:
        data = await self._request("GET", self._ws(f"/projects/{project_id}/"))
        return self._validate(Project, data, "project")

    def iter_states(self, project_id: UUID) -> AsyncIterator[State]:
        return self._iter_pages(self._ws(f"/projects/{project_id}/states/"), State)

    def iter_labels(self, project_id: UUID) -> AsyncIterator[Label]:
        return self._iter_pages(self._ws(f"/projects/{project_id}/labels/"), Label)

    async def create_label(
        self,
        project_id: UUID,
        name: str,
        *,
        color: str | None = None,
        description: str | None = None,
    ) -> Label:
        body: dict[str, Any] = {"name": name}
        if color is not None:
            body["color"] = color
        if description is not None:
            body["description"] = description
        data = await self._request("POST", self._ws(f"/projects/{project_id}/labels/"), json=body)
        return self._validate(Label, data, "label")

    # ---------------------------------------------------------------- members

    async def list_workspace_members(self) -> list[PlaneUser]:
        """Non-paginated; needs a workspace-admin key. Includes ``role``."""
        data = await self._request("GET", self._ws("/members/"))
        return self._validate_list(PlaneUser, data, "workspace members")

    async def list_project_members(self, project_id: UUID) -> list[PlaneUser]:
        """Non-paginated; users only (no role in this endpoint)."""
        data = await self._request("GET", self._ws(f"/projects/{project_id}/members/"))
        return self._validate_list(PlaneUser, data, "project members")

    # ------------------------------------------------------------- work items

    def iter_work_items(
        self, project_id: UUID, *, order_by: str = "-created_at", per_page: int = MAX_PER_PAGE
    ) -> AsyncIterator[WorkItem]:
        return self._iter_pages(
            self._ws(f"/projects/{project_id}/work-items/"),
            WorkItem,
            params={"order_by": order_by},
            per_page=per_page,
        )

    async def iter_work_items_updated_since(
        self, project_id: UUID, since: datetime, *, assume_ordered: bool = False
    ) -> AsyncIterator[WorkItem]:
        """Plane 1.4.2 has NO server-side ``updated_at`` filter (pql/filters are rejected).

        Default: scan every page and filter client-side (always correct). With
        ``assume_ordered=True`` the scan uses ``order_by=-updated_at`` and stops at the first
        older item; only enable it once ``-updated_at`` is confirmed live to be honoured
        (an unknown ``order_by`` is silently replaced by ``-created_at`` server-side).
        """
        order = "-updated_at" if assume_ordered else "-created_at"
        async for item in self.iter_work_items(project_id, order_by=order):
            if item.updated_at is not None and item.updated_at >= since:
                yield item
            elif assume_ordered:
                return

    async def get_work_item(self, project_id: UUID, work_item_id: UUID) -> WorkItem:
        data = await self._request(
            "GET", self._ws(f"/projects/{project_id}/work-items/{work_item_id}/")
        )
        return self._validate(WorkItem, data, "work item")

    async def create_work_item(self, project_id: UUID, payload: WorkItemCreate) -> WorkItem:
        data = await self._request(
            "POST",
            self._ws(f"/projects/{project_id}/work-items/"),
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return self._validate(WorkItem, data, "work item")

    async def update_work_item(
        self, project_id: UUID, work_item_id: UUID, payload: WorkItemUpdate
    ) -> WorkItem:
        data = await self._request(
            "PATCH",
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/"),
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        return self._validate(WorkItem, data, "work item")

    async def delete_work_item(self, project_id: UUID, work_item_id: UUID) -> None:
        await self._request(
            "DELETE", self._ws(f"/projects/{project_id}/work-items/{work_item_id}/")
        )

    # --------------------------------------------------------------- comments

    def iter_comments(self, project_id: UUID, work_item_id: UUID) -> AsyncIterator[Comment]:
        return self._iter_pages(
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/comments/"),
            Comment,
            params={"order_by": "created_at"},
        )

    async def create_comment(
        self,
        project_id: UUID,
        work_item_id: UUID,
        comment_html: str,
        *,
        external_id: str | None = None,
        external_source: str | None = None,
    ) -> Comment:
        body: dict[str, Any] = {"comment_html": comment_html}
        if external_id and external_source:
            body["external_id"] = external_id
            body["external_source"] = external_source
        data = await self._request(
            "POST",
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/comments/"),
            json=body,
        )
        return self._validate(Comment, data, "comment")

    # -------------------------------------------------------------- relations

    async def get_relations(self, project_id: UUID, work_item_id: UUID) -> WorkItemRelations:
        data = await self._request(
            "GET", self._ws(f"/projects/{project_id}/work-items/{work_item_id}/relations/")
        )
        return self._validate(WorkItemRelations, data, "relations")

    async def add_relations(
        self,
        project_id: UUID,
        work_item_id: UUID,
        relation_type: RelationType,
        related_ids: list[UUID],
    ) -> list[CreatedRelation]:
        """Create relations. Plane 1.4.2 exposes no delete endpoint for relations."""
        data = await self._request(
            "POST",
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/relations/"),
            json={"relation_type": relation_type, "issues": [str(i) for i in related_ids]},
        )
        return self._validate_list(CreatedRelation, data, "relations")

    # ----------------------------------------------------------------- cycles

    def iter_cycles(
        self, project_id: UUID, *, cycle_view: str | None = None
    ) -> AsyncIterator[Cycle]:
        params = {"cycle_view": cycle_view} if cycle_view else None
        return self._iter_pages(self._ws(f"/projects/{project_id}/cycles/"), Cycle, params=params)

    def iter_cycle_work_items(self, project_id: UUID, cycle_id: UUID) -> AsyncIterator[WorkItem]:
        return self._iter_pages(
            self._ws(f"/projects/{project_id}/cycles/{cycle_id}/cycle-issues/"), WorkItem
        )

    # ------------------------------------------------------------ invitations

    async def create_invitation(self, email_address: str, role: int = ROLE_MEMBER) -> Invitation:
        """Needs a workspace-owner key. Roles: 20 admin, 15 member, 5 guest."""
        data = await self._request(
            "POST", self._ws("/invitations/"), json={"email": email_address, "role": role}
        )
        return self._validate(Invitation, data, "invitation")

    async def list_invitations(self) -> list[Invitation]:
        data = await self._request("GET", self._ws("/invitations/"))
        return self._validate_list(Invitation, data, "invitations")

    async def delete_invitation(self, invitation_id: UUID) -> None:
        await self._request("DELETE", self._ws(f"/invitations/{invitation_id}/"))

    # ------------------------------------------------------------ attachments

    async def create_attachment_upload(
        self, project_id: UUID, work_item_id: UUID, *, name: str, mime_type: str, size: int
    ) -> AttachmentUpload:
        """Step 1: register the asset and get an S3 presigned POST."""
        data = await self._request(
            "POST",
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/attachments/"),
            json={"name": name, "type": mime_type, "size": size},
        )
        return self._validate(AttachmentUpload, data, "attachment upload")

    async def complete_attachment(
        self, project_id: UUID, work_item_id: UUID, asset_id: UUID
    ) -> None:
        """Step 3: mark the asset uploaded (204)."""
        await self._request(
            "PATCH",
            self._ws(f"/projects/{project_id}/work-items/{work_item_id}/attachments/{asset_id}/"),
            json={"is_uploaded": True},
        )

    async def upload_attachment(
        self,
        project_id: UUID,
        work_item_id: UUID,
        *,
        name: str,
        mime_type: str,
        content: bytes,
    ) -> UUID:
        """Full 3-step flow: register, POST the bytes to storage (no API key), confirm."""
        upload = await self.create_attachment_upload(
            project_id, work_item_id, name=name, mime_type=mime_type, size=len(content)
        )
        try:
            response = await self._http.post(
                upload.upload_data.url,
                data=upload.upload_data.fields,
                files={"file": (name, content, mime_type)},
            )
        except httpx.TransportError as exc:
            raise PlaneTransportError("POST", "<storage>", type(exc).__name__) from None
        if response.status_code >= 400:
            raise PlaneAPIError(response.status_code, "POST", "<storage>", "upload rejected")
        await self.complete_attachment(project_id, work_item_id, upload.asset_id)
        return upload.asset_id
