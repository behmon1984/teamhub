# ADR-0004: MCP server

Status: Accepted (2026-11-15)

## Context
Claude should operate TeamHub on a user's behalf (reading progress, posting, creating tasks,
building the weekly digest). There is no server-side LLM, so TeamHub exposes tools and the LLM
stays on the client.

## Decision
- Endpoint **`/mcp`**, MCP **Streamable HTTP** transport, served by the same FastAPI app.
- **Auth:** per-user MCP tokens created via `POST /v1/me/mcp-tokens` (plaintext shown once;
  only a hash is stored; a short prefix is kept for recognition; revocable; optional expiry).
  The token acts as that user with that user's memberships; it is not a superadmin bypass.
- **Tools (v1):** `list_projects`, `get_progress`, `list_messages`, `post_message`, `reply`,
  `list_bug_reports`, `create_task_from_message`, `assign_task`, `update_status`,
  `weekly_digest`.
- **Read vs write:** read tools carry `readOnlyHint: true`. `post_message`, `reply`,
  `create_task_from_message`, `assign_task` and `update_status` are annotated non-read-only so
  the client asks for approval. Messages posted via MCP are marked as such in their metadata.
- **Tenancy:** tools call the same service layer and scoped repositories as REST. A cross-space
  id yields the same "not found" result as REST 404.
- **Audit:** every call (tool, user, token id, argument digest, outcome) is written to
  `audit_log` and surfaced as an `events` entry (`source=mcp`). The token is never logged.
  A per-token rate limit applies.
- Tool inputs are validated with the same schemas as REST; errors are returned as MCP tool
  errors carrying the stable `code` values.

## Consequences
- One authorization path for REST, WebSocket and MCP; new features go into the service layer,
  not only a router.
- A leaked MCP token grants that user's access until revoked; the token list and `last_used_at`
  make misuse visible.
