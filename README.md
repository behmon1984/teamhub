# TeamHub

TeamHub is a self-hosted backend for team coordination. This repository holds the API (FastAPI,
PostgreSQL) and the speech-to-text worker. The client app (Flutter) lives in
[behmon1984/teamhub-app](https://github.com/behmon1984/teamhub-app).

## Why the source is public

TeamHub was built as an internal tool and kept private. We decided to publish its source. It
is licensed under the Elastic License 2.0: you may use, change and self-host it, but you may not
offer it to others as a hosted or managed service.

## What it does

- Spaces and projects with roles and invitations; sign-in with a one-time code, by email or SMS.
- Channels and messages, delivered live over a WebSocket, with attachments and voice notes.
- Speech-to-text for voice notes, through a separate worker.
- Work items (tasks and bug reports), optionally synced with a [Plane](https://plane.so) instance.
- Personal notes and to-dos.
- Notifications in the app, by email and by Web Push.
- Progress and weekly digest figures, computed from work items and synced Plane issues.
- An MCP server at `/mcp`, so AI assistants can read and update TeamHub with a user's token.
  TeamHub itself does not call a language model.

## Current limits

- SMS sign-in works only through Finnotech, with Iranian mobile numbers (`09...`).
- Week boundaries in progress and digest figures use the Asia/Tehran time zone.
- Run a single API instance: live events are distributed in memory.

## Self-hosting

You need Docker with Compose, `openssl`, a TLS reverse proxy, and a way to send mail.

1. Settings. Copy `infra/.env.example` to `infra/.env` and set:

   | Setting | Purpose |
   |---|---|
   | `TEAMHUB_PUBLIC_BASE_URL` | Public URL of the API. Needed for the Plane webhook URL. |
   | `TEAMHUB_EMAIL_FROM` | Sender address. Required while email sign-in is enabled. |
   | `TEAMHUB_EMAIL_LOGO_URL` | Optional https URL of a logo for the email header, e.g. `https://example.com/logo.png`. Empty = text wordmark only. |
   | `TEAMHUB_EMAIL_BACKEND` | `resend` (default) or `smtp`. |
   | `TEAMHUB_AUTH_METHODS` | `email` (default), `phone`, or `email,phone`. |
   | `TEAMHUB_LOCALE` | Language of notifications and email: `en` (default) or `fa`. |
   | `TEAMHUB_PLANE_BASE_URL` | URL of your Plane instance. Needed only for Plane sync. |
   | `TEAMHUB_PLANE_RECONCILE_INTERVAL_SECONDS` | Periodic Plane sync; `0` (default) is off, `300` is a usual value. |
   | `TEAMHUB_CORS_ALLOW_ORIGINS` | Origins of the web client. Empty turns CORS off. |

2. Secrets. As root, run `infra/scripts/set-secrets.sh` (root lets it hand the files to the user
   of the API container). It generates what it can and prompts for the rest. The compose file
   expects every secret file to exist: if you do not use SMS, enter a placeholder at the three
   `finnotech_*` prompts. See `infra/secrets/README.md`.

   The compose file is set up for Resend. For SMTP, set `TEAMHUB_SMTP_HOST`,
   `TEAMHUB_SMTP_PORT` and `TEAMHUB_SMTP_USERNAME` in `infra/.env`, add an `smtp_password`
   secret to `infra/compose.yml` with `TEAMHUB_SMTP_PASSWORD_FILE` pointing at it, and enter a
   placeholder starting with `re_` at the `resend_api_key` prompt. SMTP uses STARTTLS.

3. Start, and create the first administrator:

   ```sh
   cd infra
   docker compose build api
   docker compose --profile ops run --rm migrate
   docker compose up -d postgres api backup
   docker compose exec api python -m app.cli create-superadmin --email <your-email> --name "<name>"
   ```

4. Put your reverse proxy in front of `127.0.0.1:8000`, including WebSocket upgrades for `/ws`.
   Set the proxy's request body limit to 1 MB by default (`client_max_body_size 1m;` in nginx) and
   to about 11 MB for `/v1/uploads` and `/v1/voice`; the API enforces the same caps itself
   (`TEAMHUB_MAX_BODY_BYTES`, `TEAMHUB_MEDIA_MAX_BYTES`).

Optional services:

- Web client: put the `flutter build web` output in `infra/web/`, then
  `docker compose up -d web` (published on `127.0.0.1:8080`).
- Speech-to-text: the worker needs a host reachable over SSH (`TEAMHUB_STT_SSH_HOST`, plus the
  `stt_ssh_key` and `stt_known_hosts` secrets); a local fallback model can be downloaded with
  `docker compose --profile ops run --rm stt-fetch-model`. The compose file sets the
  transcription language to Persian; change `TEAMHUB_STT_LANG` there to `en` or `auto`. Start it
  with `docker compose up -d --build stt-worker`.
- Plane: create a space, then
  `docker compose exec api python -m app.cli plane-link <space-slug> <plane-workspace-slug>`.

## Configuration

All settings and their defaults are in `backend/app/config.py` (prefix `TEAMHUB_`) and
`stt-worker/teamhub_stt/config.py` (prefix `TEAMHUB_STT_`). The API contract is
`docs/openapi.yaml`; design decisions are in `docs/adr/`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributions require agreement to the [CLA](CLA.md).

## Security

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

## Licence

Copyright 2026 Behrang MontazerZohour, trading as Tarava Online. The source is published under the
[Elastic License 2.0](LICENSE); it is source-available. The TeamHub and Tarava names and logos are
not covered by that licence; see [NOTICE](NOTICE).
