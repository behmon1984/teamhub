# ADR-0003: Voice pipeline

Status: Accepted, amended 2026-11-16 (redundancy, deadline, retry; see Amendment)

## Context
Voice input is required wherever text is allowed, with Persian transcription. The API host may
have no GPU and may not be able to call hosted LLM APIs. A second machine (the "STT host") can
run faster-whisper behind a `transcribe-stdin` program, reachable from the API host over SSH
with a forced command.

## Decision
- **Audio is stored on the API host permanently** (media volume); the STT host never keeps
  audio. Users can always replay the original if the transcript is wrong. Limits: 10 MB, 5 min.
- `POST /v1/voice` stores the file, creates a `voice_note` (`queued`) and an `stt_job`, and
  returns 202. The transcript is attached to the voice note, never auto-inserted; clients offer
  "insert into text".
- **Worker pull model.** A worker container in the API stack calls
  `POST /v1/internal/stt/jobs/claim` (header `X-Worker-Token`) and receives a job with a
  short-lived audio URL and a lease. It pipes the audio over SSH to the STT host (dedicated
  locked user, key restricted with `restrict,command="..."`, pinned host key), reads the
  transcript from stdout and posts `POST /v1/internal/stt/jobs/{id}/result`.
- **States:** `queued -> processing -> done | failed`. Lease expiry (default 5 min) returns a
  `processing` job to `queued`. Retries with backoff, max 3 attempts; after that, or on a
  non-retryable error (`retryable=false`, e.g. unreadable audio), the status is `failed` with a
  short `error`. Failed notes keep their audio and can be retried later.
- Status changes emit `voice.updated` on `/ws`; clients without WebSocket poll
  `GET /v1/voice/{id}`.
- Internal endpoints are `x-internal`, token-authenticated, and not callable with user bearer
  tokens; the worker token is a compose secret.

## Consequences
- Transcript latency is the poll interval plus transcription time; acceptable for notes/chat.
- If the STT host or the SSH path is down, jobs queue and nothing is lost; the events feed
  records `stt` failures.

## Amendment 2026-12-29: tinyASR replaces faster-whisper
Both engines now run [tinyASR](https://github.com/dkaraush/tinyasr) with the `persian-lombalo` model. On the
same Persian recordings it made about a third of the word errors of `large-v3-turbo` (7.8 % against
20.6 % on 60 FLEURS clips) and took under a second instead of about 19 s for a short clip, in under
200 MB of memory. The protocol, deadlines and engine order below are unchanged; where the text below
says faster-whisper, `large-v3-turbo`, the `stt-models` volume, `stt-fetch-model` or `model.bin`, this
amendment applies:
- The local engine decodes the audio with PyAV and pipes PCM to `tinyasr-cli`, a separate GPL-3.0
  program built from `stt-worker/tinyasr-cli`. The worker only starts it; do not link the two.
- The model is part of the image (`/opt/tinyasr`), pinned by checksum. There is no download step.
- Known weak spot: English abbreviations inside Persian speech.

## Amendment 2026-11-16: redundancy, deadline and retry
Requirement: the link to the STT host may drop, yet nothing may hang. The voice request stays
asynchronous (202), the app keeps working, the transcript arrives via `voice.updated` /
`GET /v1/voice/{id}`, and on timeout or error the user is told. (This supersedes "jobs queue"
above for the STT-host-down case.)

- **Two engines in the worker, same protocol.** Chain: the remote engine (the SSH path above),
  then `LocalEngine` - a subprocess `python -m teamhub_stt.local_engine` running faster-whisper
  (`large-v3-turbo`, CPU int8, `cpu_threads=2`, VAD) on the API host. It speaks exactly the
  `transcribe-stdin` protocol (stdin audio, one JSON line, exit 0/1, error codes
  `too_large|decode_failed|bad_command|busy|internal`), so one parser and one timeout/kill path
  serve both. Weights live in the `stt-models` volume (filled by `stt-fetch-model`); without
  `model.bin` the local engine is disabled with one startup warning and the remote engine is the
  only one.
- **Deadline.** Every voice note has `deadline_at` (default `created_at + 600 s`,
  `TEAMHUB_STT_DEADLINE_SECONDS`). The claim response carries it (`SttJob.deadline_at`); leases
  are capped at it and no job is leased after it. A sweeper (`expire_overdue`; at the start of
  every claim, on `GET /v1/voice/{id}`, and every 30 s from the API lifespan, 0 disables) fails
  every queued/processing voice past its deadline with `stt_timeout`. Backoff never schedules
  past the deadline; with no time left the voice fails instead of being requeued.
- **Worker policy per job.** budget = `deadline_at - now - 10 s`. Remote first with timeout
  `min(budget, 60 + 3 x duration_s)` (300 s if the duration is unknown). On remote
  `unreachable|timeout|busy|internal` the local engine runs at once with the remaining budget
  (no sleep). Final remote errors (`decode_failed|too_large|bad_command`: the audio is bad) are
  posted `retryable=false` without trying local. Local disabled or failing too -> post
  `stt_unavailable` `retryable=true`; the API decides requeue vs fail by the deadline. No budget
  left before starting -> `stt_timeout`, `retryable=false`, nothing spawned or downloaded.
- **Circuit breaker.** After remote `unreachable` the worker skips the STT host and goes straight
  to local for `TEAMHUB_STT_REMOTE_COOLDOWN_SECONDS` (300), then tries it again; transitions
  are logged (`state=open|closed`). Without a usable local engine the remote one is always tried.
- **Stable voice error codes** (`voice_notes.error`, never free text or engine output):
  `stt_timeout` (no transcript before the deadline), `stt_unavailable` (all engines down),
  `audio_unreadable` (decode failed / non-retryable), `audio_too_large`, `audio_gone`. The
  worker's posted codes are mapped by the API; unknown retryable -> `stt_unavailable`, unknown
  final -> `audio_unreadable`.
- **Failure notification hook.** Each time a voice becomes `failed` (worker result, sweeper,
  lease expiry with attempts used) the API calls `hooks.on_voice_updated` and exactly once
  `hooks.on_voice_failed`, which notifications turn into a message to the user.
- **Retry.** `POST /v1/voice/{id}/retry` (author only, voice must be `failed` else 409, max 5
  per voice then 429 `rate_limited`) resets the note to `queued` with a fresh deadline and
  attempt 0 (the single `stt_job` row is reused). Others get the same 404 as for an unknown id.
- **Resources.** The worker container is limited to 2 CPUs / 3 GB and a 64 MB `/tmp`; one job at
  a time, so a local run never competes with a second one.
