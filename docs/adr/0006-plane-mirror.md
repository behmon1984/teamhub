# ADR-0006: Mirror Plane-only issues as TeamHub work items (T12b)

Status: accepted. Extends ADR-0002 (Plane is the source of truth; TeamHub mirrors it).

## Decision
Every issue of a project linked to a Plane project gets a TeamHub `work_items` row, whether it
was created in TeamHub or filed directly in Plane. Progress lists, the weekly digest, the app
and MCP therefore always have a `work_item_id`. No API contract change.

## Mechanics
- `app/plane_sync/mirror.py::ensure_mirrored_work_item(db, space_id, project, cache_row)` runs
  after every cache upsert in webhook processing and reconcile (and in the CLI backfill).
- Idempotent and race-safe: `INSERT ... ON CONFLICT DO NOTHING` on
  `uq_work_items_space_plane_issue`.
- New row: kind `bug` if a label named "Bug" (case-insensitive) exists, else `task`; title and
  description from Plane (HTML stripped to text); priority mapped (unknown/none -> medium);
  assignee = first Plane assignee mapped through `user_plane_map` (active space member who can
  see the project), else the `👤 <name>` member label, else null; `sync_state=synced`.
- Migration `0013_plane_mirror`: `work_items.origin` (`teamhub` default | `plane`) and
  `created_by` becomes nullable. Mirrored items have no creator; `created_by` is optional in the
  spec and is omitted from the response when absent.
- Existing items: only `origin='plane'` rows get title/kind refreshed. TeamHub-created items are
  never overwritten.
- Issues created by TeamHub itself (`external_source == "teamhub"`) are never mirrored by
  the webhook: the creating request inserts its own row.
- Deletion in Plane: a `plane` item is soft-removed by setting `local_state_group='cancelled'`
  and `sync_state='local_only'` (no new column); it is revived if the issue reappears.
  TeamHub-created items keep the previous behaviour.
- Mirroring sends no notifications (the notification hooks are only called from API paths).
- `python -m app.cli plane-mirror-backfill [--space slug] [--apply]` mirrors existing cache rows
  (dry-run by default, prints counts only). Backfilled `created_at` is the issue's
  `plane_updated_at`, since the cache does not store Plane's creation time.
