#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Dewpoint on one host with Docker Compose, from a clean checkout to a sign-in page:
#
#   ./deploy/compose/setup.sh
#
# It writes .env with generated secrets (an existing .env is left as it is), makes PostgreSQL's certificate
# (postgres/make-dev-ca.sh), builds and starts every service, and prints the command that creates the first
# administrator. Run it again after an upgrade or a change to .env: every step is safe to repeat.
set -eu
cd "$(dirname "$0")"

for tool in docker openssl; do
  command -v "$tool" >/dev/null || { echo "setup: $tool isn't installed" >&2; exit 1; }
done
docker compose version >/dev/null 2>&1 || { echo "setup: Docker Compose v2 isn't installed" >&2; exit 1; }

if [ ! -e .env ]; then
  # Passwords are hex: each one sits inside a database URL. Keys are 32 random bytes in base64.
  (
    umask 077
    {
      echo "# Written by setup.sh. Keep this file: losing DEWPOINT_KEK_B64 makes every stored secret unreadable."
      for name in POSTGRES_PASSWORD DEWPOINT_API_DB_PASSWORD DEWPOINT_ADMIN_DB_PASSWORD \
        DEWPOINT_AUDITOR_DB_PASSWORD DEWPOINT_WORKER_DB_PASSWORD DEWPOINT_DISPATCH_DB_PASSWORD \
        DEWPOINT_INGRESS_DB_PASSWORD DEWPOINT_RETENTION_DB_PASSWORD DEWPOINT_TEMPORAL_DB_PASSWORD; do
        echo "$name=$(openssl rand -hex 24)"
      done
      for name in DEWPOINT_KEK_B64 DEWPOINT_INGRESS_KEY_B64 DEWPOINT_AUDIT_SIGNING_KEY_B64; do
        echo "$name=$(openssl rand -base64 32)"
      done
      echo "# Beyond localhost, serve HTTPS in front of \`web\` and set both to the public host (see README.md)."
      echo "DEWPOINT_PUBLIC_ORIGIN=http://localhost:8080"
      echo "DEWPOINT_RP_ID=localhost"
    } > .env
  )
  echo "setup: wrote $(pwd)/.env"
fi

sh postgres/make-dev-ca.sh
docker compose up -d --build --wait

# Schedules are refused until this is recorded, once (an upgrade step of earlier builds; nothing to catch up on a
# new database). The API's container, as the key admin, with Temporal's address for the command's own check.
# The URL is passed by name, from this script's environment: never on a command line, where `ps` shows it.
admin_password=$(sed -n 's/^DEWPOINT_ADMIN_DB_PASSWORD=//p' .env)
DEWPOINT_DATABASE_URL="postgresql+asyncpg://dewpoint_admin_login:${admin_password}@postgres/dewpoint" \
  docker compose exec -T -e DEWPOINT_DATABASE_URL -e DEWPOINT_TEMPORAL_ADDRESS=temporal:7233 \
  api dewpoint schedules inventory-cutover --attest --confirm >/dev/null

origin=$(sed -n 's/^DEWPOINT_PUBLIC_ORIGIN=//p' .env)
cat <<EOF

Dewpoint is running at ${origin:-http://localhost:8080}

Create the first administrator (it asks for a password; a second run refuses):

  docker compose --project-directory "$(pwd)" exec api dewpoint admin init --email you@example.com

Then sign in and enrol a passkey or an authenticator app.
EOF
