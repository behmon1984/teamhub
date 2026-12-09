# ADR-0002: Plane synchronisation

Status: Accepted (2026-11-15)

## Context
Plane (self-hosted Community edition) is where the team files real work.
TeamHub shows progress, mirrors tasks/bugs and lets people create them from chat. Community
Plane has no Epic type or PQL, and its public API cannot create users, only workspace
invitations by email.

## Decision
- **Plane is the source of truth** for work-item state. TeamHub stores the link
  (`plane_issue_id`, `plane_project_id`) and a read cache (`issue_cache`: state group,
  priority, assignees, labels, cycle, updated_at).
- **Sync = webhook + reconcile.** `POST /webhooks/plane/{space_id}` verifies the per-space HMAC
  signature, stores the event, returns 200 immediately and updates the cache asynchronously. A
  periodic reconcile job re-reads recently changed issues to repair missed webhooks.
  `live_status` (`synced|syncing|stale|local_only|error`) and `SyncHealth` expose lag.
- **Writes go Plane-first** when `create_in_plane` is true; on Plane failure the API returns
  `502 plane_unavailable` and persists nothing half-done, unless the request explicitly allows a
  `local_only` item. Writes are idempotent (client_id / link lookup).
- One space = one Plane workspace; one project = one Plane project. The Plane API key and
  webhook secret are encrypted at rest and entered only through the server CLI
  (`teamhub-admin plane-link`); the HTTP API exposes link status only.
- **Assignee ownership, option A:** TeamHub owns the assignee. The Plane item gets an
  auto-created per-member label plus a TeamHub link; no Plane account is needed. Progress,
  notifications and MCP read the assignee from TeamHub.
- **Manual Plane invite:** the superadmin may call `POST /v1/admin/users/{id}/plane-invite`
  (requires an email). Nothing is invited automatically. After the person accepts, the reconcile
  job maps them (`user_plane_map`) and the real Plane assignee is used from then on.
- Progress uses the labels `Feature` and `Bug`; comments sync with Plane (Plane comment id
  stored).

## Consequences
- Plane outages degrade to a stale cache and queued writes, not downtime of chat.
- Two assignee representations coexist until a member is mapped; code must read through a
  single "effective assignee" function.
- The webhook endpoint is unauthenticated except for the HMAC; it must be rate limited and
  answer unknown spaces and bad signatures identically (404).
