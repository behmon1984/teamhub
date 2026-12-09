# ADR-0005: Work items (T8)

Status: Accepted (2026-11-16)

## Decisions
- **Plane-first writes.** With `create_in_plane=true` and a linked space + mapped project, the
  Plane call happens before anything is saved; any Plane failure rolls the transaction back and
  returns `502 plane_unavailable` (network/5xx/429) or `plane_rejected` (other 4xx). If the DB
  commit fails after Plane succeeded, the new Plane issue is deleted (best effort). An unlinked
  space/project, or `create_in_plane=false`, creates a `local_only` item.
- **Idempotency.** Converting a message twice returns `409 conflict` naming the existing work
  item (`source_message_id` is unique). The Plane issue carries `external_source=teamhub`,
  `external_id=<work item id>`. The spec has no `client_id`, so the column exists but is unused.
- **Attachments are not uploaded to Plane.** The 3-step upload is unverified live (presigned URL
  host reachability, 5 MB limit; spike gap 8) and signed TeamHub URLs expire, so Plane receives
  only the line "N attachment(s) in TeamHub" (and "Voice note in TeamHub"). Media stays in
  TeamHub and is returned by the API.
- **Mirror.** `getWorkItem` merges TeamHub fields with `issue_cache`; Plane (cache) wins for
  title, state, priority, labels, cycle, due date. `live_status` is `stale` when the cache is
  older than 15 minutes. `plane_url` = `{plane_base_url}/{slug}/projects/{plane_project}/issues/{issue}`
  (the browse/identifier form would need the project identifier, which is not stored).
  `checklist` is `[]` and `estimate_points` null: the cache has no source for them yet.
- **Comments** are TeamHub rows (author = TeamHub user) pushed to Plane with the author name in
  the HTML. Plane-only comments are not merged into `listComments`: `Comment.author` needs a
  TeamHub user and a per-request Plane read costs rate budget; mirror them via the
  `issue_comment` webhook later.
- **Relations.** `blocked_by`/`blocks` stored as stated; the same fact in either form is a
  duplicate (409). Same space only (else 404), hidden project -> 404. Plane `blocked_by` /
  `blocking` is written when both items are linked. Removal is TeamHub-only (Plane 1.4.2 has no
  delete API); a warning is logged because T12's events table does not exist yet.
- **Labels.** bug -> `Bug`, task -> `Task` (created on demand), plus the per-member label.
- **Hooks** for T11: `app.work_items.hooks.on_work_item_assigned` / `on_work_item_created`.
