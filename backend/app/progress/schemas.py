"""Response models for progress, events and digest (docs/openapi.yaml)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.plane import SyncHealth
from app.schemas.tenancy import ProjectOut


class ProgressItem(BaseModel):
    work_item_id: uuid.UUID
    title: str
    completed_at: datetime | None = None
    plain_summary: str | None = None


class CycleProgress(BaseModel):
    name: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    done: int
    total: int
    percent: float | None = None


class KpiCounts(BaseModel):
    open_bugs: int = 0
    open_tasks: int = 0
    done_this_week: int = 0
    overdue: int = 0
    unassigned: int = 0

    def add(self, other: KpiCounts) -> KpiCounts:
        return KpiCounts(
            **{k: getattr(self, k) + getattr(other, k) for k in KpiCounts.model_fields}
        )


class ProjectProgress(BaseModel):
    project_id: uuid.UUID
    done: int
    total: int
    percent: float | None = None
    new_features: list[ProgressItem] = Field(default_factory=list)
    fixed_bugs: list[ProgressItem] = Field(default_factory=list)
    current_cycle: CycleProgress | None = None
    kpis: KpiCounts
    sync: SyncHealth
    generated_at: datetime | None = None


class SpaceProgress(BaseModel):
    space_id: uuid.UUID
    projects: list[ProjectProgress]
    kpis: KpiCounts
    sync: SyncHealth
    generated_at: datetime | None = None


class WorkItemRef(BaseModel):
    id: uuid.UUID
    title: str
    state_group: Literal["backlog", "unstarted", "started", "completed", "cancelled"] | None = None


class DigestProject(BaseModel):
    project: ProjectOut
    progress: ProjectProgress
    completed: list[ProgressItem] = Field(default_factory=list)
    opened: list[WorkItemRef] = Field(default_factory=list)
    overdue: list[WorkItemRef] = Field(default_factory=list)


class Digest(BaseModel):
    space_id: uuid.UUID
    week_of: date
    projects: list[DigestProject]
    kpis: KpiCounts | None = None
    generated_at: datetime | None = None


class EventOut(BaseModel):
    id: uuid.UUID
    source: Literal["plane_webhook", "reconcile", "mcp", "system", "stt"]
    type: str
    summary: str | None = None
    payload: dict[str, Any] | None = None
    created_at: datetime


class EventPage(BaseModel):
    items: list[EventOut]
    next_cursor: str | None
