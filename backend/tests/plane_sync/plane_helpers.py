"""A fake Plane (httpx MockTransport) plus webhook signing helpers. No network is used."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx

API_KEY = "plane_api_FAKEKEY_do_not_leak_123"
SECRET = "whsec_FAKESECRET_do_not_leak_456"
SLUG = "acme"
MASTER_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
SENTINELS = (API_KEY, SECRET, MASTER_KEY)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def sign(secret: str, payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    """Body + headers exactly as Plane sends them (default ``json.dumps``)."""
    body = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-Plane-Signature": sig, "Content-Type": "application/json"}


def issue_payload(
    plane_project: str,
    *,
    issue_id: str | None = None,
    name: str = "Fix login",
    state: Any = None,
    updated: datetime | None = None,
    action: str = "updated",
    labels: list[Any] | None = None,
    assignees: list[Any] | None = None,
) -> dict[str, Any]:
    updated = updated or datetime.now(UTC)
    return {
        "event": "issue",
        "action": action,
        "webhook_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "workspace_slug": SLUG,
        "data": {
            "id": issue_id or str(uuid4()),
            "name": name,
            "sequence_id": 7,
            "project": plane_project,
            "state": state,
            "priority": "high",
            "labels": labels or [],
            "assignees": assignees or [],
            "target_date": "2026-12-01",
            "updated_at": iso(updated),
        },
        "activity": {"field": "name", "new_value": name, "old_value": None},
    }


def deleted_payload(issue_id: str) -> dict[str, Any]:
    return {
        "event": "issue",
        "action": "deleted",
        "webhook_id": str(uuid4()),
        "workspace_slug": SLUG,
        "data": {"id": issue_id},
        "activity": {"field": None},
    }


class FakePlane:
    """Enough of Plane's /api/v1 for the sync code. ``requests`` records every call."""

    def __init__(self, *, page_size: int = 2) -> None:
        self.api_key = API_KEY
        self.page_size = page_size
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.projects: dict[str, list[dict[str, Any]]] = {}
        self.states: dict[str, list[dict[str, Any]]] = {}
        self.labels: dict[str, list[dict[str, Any]]] = {}
        self.cycles: dict[str, list[dict[str, Any]]] = {}  # T12: project id -> cycles
        self.members: list[dict[str, Any]] = []
        self.invitations: list[dict[str, Any]] = []
        self.honour_order_by = True
        self.rate_limit_next = 0  # next N work-item list calls answer 429
        self.rate_limit_always = False
        self.fail_status: int | None = None  # every call answers this status
        self.invite_calls = 0
        # T8 failure injection: key (method, "work-items" | "item" | "comments" | "relations")
        # -> status to answer instead of working (e.g. ("POST", "work-items"): 503)
        self.fail_writes: dict[tuple[str, str], int] = {}
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.relations: list[tuple[str, str, list[str]]] = []

    # -- fixtures -------------------------------------------------------------------------
    def add_project(self, pid: str) -> None:
        self.projects.setdefault(pid, [])
        self.states[pid] = [
            {"id": str(uuid4()), "name": "Todo", "group": "unstarted"},
            {"id": str(uuid4()), "name": "Done", "group": "completed"},
        ]
        self.labels[pid] = []

    def add_issue(
        self,
        pid: str,
        name: str,
        updated: datetime,
        *,
        state_idx: int = 0,
        created: datetime | None = None,
    ) -> dict[str, Any]:
        created = created or updated - timedelta(days=1) + timedelta(seconds=len(name))
        item = {
            "id": str(uuid4()),
            "name": name,
            "sequence_id": len(self.projects[pid]) + 1,
            "project": pid,
            "state": self.states[pid][state_idx]["id"],
            "priority": "medium",
            "assignees": [],
            "labels": [],
            "created_at": iso(created),
            "updated_at": iso(updated),
        }
        self.projects[pid].append(item)
        return item

    def work_item_requests(self) -> int:
        return sum(1 for _, p, _ in self.requests if p.endswith("/work-items/"))

    # -- transport ------------------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if request.headers.get("X-API-Key") != self.api_key:
            return httpx.Response(401, json={"error": "Given API token is not valid"})
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"error": "boom"})
        prefix = f"/api/v1/workspaces/{SLUG}"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"error": "workspace not found"})
        rest = path[len(prefix) :]
        parts = [p for p in rest.split("/") if p]
        method = request.method
        if parts == ["projects"] and method == "GET":
            return self._page(
                [{"id": p, "name": p, "identifier": "P"} for p in self.projects], params
            )
        if parts == ["members"] and method == "GET":
            return httpx.Response(200, json=self.members)
        if parts == ["invitations"] and method == "GET":
            return httpx.Response(200, json=self.invitations)
        if parts == ["invitations"] and method == "POST":
            return self._invite(json.loads(request.content))
        if len(parts) >= 3 and parts[0] == "projects":
            return self._project(parts[1], parts[2:], method, params, request)
        return httpx.Response(404, json={"error": "not found"})

    def _page(self, items: list[dict[str, Any]], params: dict[str, str]) -> httpx.Response:
        offset = int(params.get("cursor", "0") or 0)
        chunk = items[offset : offset + self.page_size]
        more = offset + self.page_size < len(items)
        return httpx.Response(
            200,
            json={
                "results": chunk,
                "next_cursor": str(offset + self.page_size) if more else None,
                "next_page_results": more,
            },
        )

    def _write_item(
        self, pid: str, rest: list[str], method: str, request: httpx.Request
    ) -> httpx.Response:
        """Work-item writes used by T8: create, patch, delete, comments, relations."""
        key = (method, rest[2] if len(rest) > 2 else ("item" if len(rest) == 2 else "work-items"))
        if key in self.fail_writes:
            return httpx.Response(self.fail_writes[key], json={"error": "injected"})
        body = json.loads(request.content) if request.content else {}
        self.writes.append((method, "/".join(rest), body))
        if rest == ["work-items"]:
            ext = body.get("external_id")
            if ext and any(i.get("external_id") == ext for i in self.projects[pid]):
                return httpx.Response(409, json={"error": "exists"})
            item = {
                "id": str(uuid4()),
                "name": body["name"],
                "sequence_id": len(self.projects[pid]) + 1,
                "project": pid,
                "state": self.states[pid][0]["id"],
                "priority": body.get("priority", "none"),
                "description_html": body.get("description_html"),
                "assignees": body.get("assignees", []),
                "labels": body.get("labels", []),
                "target_date": body.get("target_date"),
                "external_id": ext,
                "created_at": iso(datetime.now(UTC)),
                "updated_at": iso(datetime.now(UTC)),
            }
            self.projects[pid].append(item)
            return httpx.Response(201, json=item)
        found = next((i for i in self.projects[pid] if i["id"] == rest[1]), None)
        if found is None:
            return httpx.Response(404, json={"error": "not found"})
        if len(rest) == 2 and method == "PATCH":
            found.update(body)
            found["updated_at"] = iso(datetime.now(UTC))
            return httpx.Response(200, json=found)
        if len(rest) == 2 and method == "DELETE":
            self.projects[pid].remove(found)
            return httpx.Response(204)
        if rest[2:] == ["comments"] and method == "POST":
            comment = {"id": str(uuid4()), "comment_html": body["comment_html"]}
            self.comments.setdefault(found["id"], []).append(comment)
            return httpx.Response(201, json=comment)
        if rest[2:] == ["relations"] and method == "POST":
            self.relations.append((found["id"], body["relation_type"], body["issues"]))
            return httpx.Response(201, json=[{"id": i} for i in body["issues"]])
        return httpx.Response(404, json={"error": "not found"})

    def _invite(self, body: dict[str, Any]) -> httpx.Response:
        self.invite_calls += 1
        if any(i["email"].lower() == body["email"].lower() for i in self.invitations):
            return httpx.Response(400, json={"error": "EMAIL_ALREADY_INVITED"})
        inv = {"id": str(uuid4()), "email": body["email"], "role": body["role"], "accepted": False}
        self.invitations.append(inv)
        return httpx.Response(201, json=inv)

    def _project(
        self,
        pid: str,
        rest: list[str],
        method: str,
        params: dict[str, str],
        request: httpx.Request,
    ) -> httpx.Response:
        if pid not in self.projects:
            return httpx.Response(404, json={"error": "project not found"})
        if rest == ["states"]:
            return self._page(self.states[pid], params)
        if rest == ["cycles"] and method == "GET":
            return self._page(self.cycles.get(pid, []), params)
        if rest == ["labels"] and method == "GET":
            return self._page(self.labels[pid], params)
        if rest == ["labels"] and method == "POST":
            body = json.loads(request.content)
            label = {"id": str(uuid4()), "name": body["name"], "project": pid}
            self.labels[pid].append(label)
            return httpx.Response(201, json=label)
        if rest == ["work-items"] and method == "GET":
            if self.rate_limit_always or self.rate_limit_next > 0:
                self.rate_limit_next -= 1
                return httpx.Response(429, headers={"Retry-After": "0"}, json={"detail": "slow"})
            items = list(self.projects[pid])
            key = "updated_at" if params.get("order_by") == "-updated_at" else "created_at"
            if not self.honour_order_by:
                key = "created_at"
            items.sort(key=lambda i: i[key], reverse=True)
            return self._page(items, params)
        if (rest == ["work-items"] and method == "POST") or (
            len(rest) >= 2 and rest[0] == "work-items" and method in ("PATCH", "POST", "DELETE")
        ):
            return self._write_item(pid, rest, method, request)
        if len(rest) == 2 and rest[0] == "work-items" and method == "GET":
            found = next((i for i in self.projects[pid] if i["id"] == rest[1]), None)
            if found is None:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json=found)
        return httpx.Response(404, json={"error": "not found"})


async def no_sleep(_: float) -> None:
    return None
