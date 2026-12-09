# ADR-0001: Tenancy and isolation

Status: Accepted (2026-11-15)

## Context
TeamHub serves several independent groups (e.g. two companies) from one deployment. Members of
one group must never learn that another group, its projects, members or messages exist. Only the
superadmin creates spaces and invites people. Some projects must be hidden even from other
members of the same space.

## Decision
- A **space** is the isolation boundary. Roles per space: `admin`, `member`, `viewer`
  (viewer = progress only, read-only). A **project** is visible to a subset of space members;
  `hidden` projects are visible only to explicitly added members.
- **404, never 403**, for any resource in a space the caller is not a member of (or a hidden
  project they are not on). `403 forbidden_role` is returned only to a member whose role is
  insufficient. Existence is never leaked through status codes or error text (e.g. OTP send
  returns the same 202 for uninvited phones).
- All data access goes through a scoped repository that takes the caller and resolves
  `space_id` + membership + project membership inside the query itself (no "fetch then check").
  Handlers cannot obtain an unscoped session.
- The same rules apply to REST, `/ws` subscriptions, attachment/voice URLs and MCP tools.
- Superadmin endpoints live under `/v1/admin`; the superadmin sees every space but private
  notes/todos stay owner-only (they are per-user, not space-scoped).
- Every new endpoint ships with a cross-space IDOR test in CI.

## Consequences
- Clients treat 404 as "not available to me"; they cannot distinguish missing from forbidden.
- Slightly more complex queries and a mandatory test per endpoint; in exchange isolation is
  enforced in one place and is auditable.
- Admin tooling needs explicit `/v1/admin` routes rather than bypass flags.

## Coverage map
The mapping from plan section 4 features to operationIds is in `docs/openapi-coverage.md`.
