# ADR 0007: Email + one-time code login

Status: accepted (2026-12-08). Scope: backend (THUB-35).

## Context
Login was SMS OTP only (Finnotech). Email becomes the default method; SMS stays optional.

## Decision
- `TEAMHUB_AUTH_METHODS` (comma-separated `email`, `phone`; default `email`) lists the enabled
  methods in order of preference. Clients read it from `GET /v1/auth/methods`. A disabled method
  answers `422 auth_method_disabled`.
- Email codes are ours: 6 digits from `secrets`, stored salted and hashed, with the same attempt
  limit (5 per code) and rate limits as SMS. They live 600 s
  (`TEAMHUB_EMAIL_OTP_TTL_SECONDS`, 60-3600) because mail can be slow; SMS codes live 120 s and
  stay with the OTP provider.
- Both methods also cap wrong codes per identifier across codes: after 10 within an hour (sliding
  window) every verify answers `429 otp_attempts_exceeded`. Without it, 3 sends x 5 tries per
  10 minutes allowed about 2,160 guesses a day on one address; the cap allows 240.
- Delivery uses the existing mailer, with a `resend` (default) or `smtp` backend
  (`TEAMHUB_EMAIL_BACKEND`). It happens after the `202`, so a slow mail server does not reveal
  whether an address is registered. Outside production a fake in-process sink is used.
- Sign-in mail ignores `TEAMHUB_EMAIL_ENABLED`, which only switches notification mail.
- In production the API refuses to start if email login is enabled and mail cannot be sent:
  `TEAMHUB_EMAIL_FROM` plus either the Resend key, or SMTP host, username and password.
- A user has a phone, an email, or both. Emails are unique case-insensitively and stored
  lower-cased. An invitation names exactly one identifier; a successful login accepts the pending
  invitations for both the phone and the email of the user.
- Users cannot set or change their own email: `PATCH /v1/me` answers
  `422 email_change_not_allowed` for any value other than the current one, because nothing there
  proves ownership. Operators use `set-email`; there is no admin API for it yet.

## Operations
- Migration `0014_email_login` stops, changing nothing, if any user has an email and
  `TEAMHUB_0014_EMAILS_REVIEWED` is not `1`, or if two users share an email. With compose, pass the
  variable to the one-off container (`run --rm -e TEAMHUB_0014_EMAILS_REVIEWED=1 migrate`).
  Downgrade stops if any row has no phone.
- `python -m app.cli set-email --phone ... --email ...` gives an existing user an email;
  `create-superadmin` takes `--phone` or `--email`.

## Consequences and limits
- `users.email` is now a credential. Until this change it was a free, unverified profile field,
  so migration `0014_email_login` refuses to upgrade while any user has an email, unless
  `TEAMHUB_0014_EMAILS_REVIEWED=1` confirms that every stored address belongs to its user.
- The superadmin's Plane invite still saves its email to a user who has none, which makes that
  address a sign-in credential.
- The cap of 10 wrong codes per hour per identifier lets someone who knows an address lock its
  owner out for up to an hour. Accepted trade-off; the phone and email buckets are separate.
- A send for an unknown or inactive identifier (or a failed SMS initiate) stores a decoy challenge
  with no code hash and no trace id, and sends nothing. Without it verify would answer
  `otp_expired` instead of `otp_invalid` and reveal who is registered.
- SMTP supports STARTTLS (port 587), not implicit TLS (port 465).

## Follow-up
- Email change by the user with proof of ownership: send a code to the new address and store it
  only after that code is verified.
