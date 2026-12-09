#!/usr/bin/env bash
# Creates all required secret files. Generated ones are created automatically
# (skipped if they already exist); typed ones prompt with a hidden input.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
secrets="$here/../secrets"
one="$here/set-secret.sh"

for n in postgres_password jwt_signing_key master_key media_url_key; do
  if [ -e "$secrets/$n" ]; then echo "exists $n (kept)"; else "$one" "$n" --generate; fi
done

if [ -e "$secrets/database_url" ]; then
  echo "exists database_url (kept)"
else
  # Compose the URL from the password without ever printing it.
  printf 'postgresql+asyncpg://teamhub:%s@postgres:5432/teamhub' "$(cat "$secrets/postgres_password")" \
    | "$one" database_url
fi

for n in resend_api_key finnotech_client_id finnotech_client_secret finnotech_nid; do
  if [ -e "$secrets/$n" ]; then echo "exists $n (kept)"; else "$one" "$n"; fi
done

# Shared secret between the API and the stt-worker (X-Worker-Token).
if [ -e "$secrets/stt_worker_token" ]; then echo "exists stt_worker_token (kept)"; else "$one" stt_worker_token --generate; fi

# Web Push VAPID key pair (EC P-256). The private key is a PEM file; the public key is the
# base64url of the uncompressed point (what browsers pass as applicationServerKey). Generated
# together with openssl in a private temp dir; neither value is printed.
if [ -e "$secrets/vapid_private_key" ] && [ -e "$secrets/vapid_public_key" ]; then
  echo "exists vapid_private_key, vapid_public_key (kept)"
elif [ -e "$secrets/vapid_private_key" ] || [ -e "$secrets/vapid_public_key" ]; then
  echo "MISSING half of the VAPID pair: remove the other with your own hands and re-run (never regenerated half-way)"
else
  vtmp="$(mktemp -d)"
  trap 'rm -rf "$vtmp"' EXIT
  openssl ecparam -name prime256v1 -genkey -noout -out "$vtmp/private.pem" 2>/dev/null
  openssl ec -in "$vtmp/private.pem" -pubout -outform DER 2>/dev/null | tail -c 65 \
    | basenc --base64url -w0 | tr -d '=' > "$vtmp/public"
  "$one" vapid_private_key --from-file "$vtmp/private.pem"
  "$one" vapid_public_key --from-file "$vtmp/public"
  rm -rf "$vtmp"
  trap - EXIT
fi

# Files that are copied in, never typed or generated here (see infra/secrets/README.md).
for n in stt_ssh_key stt_known_hosts; do
  if [ -e "$secrets/$n" ]; then
    echo "exists $n (kept)"
  else
    echo "MISSING $n: copy it in with: infra/scripts/set-secret.sh $n --from-file PATH"
  fi
done
