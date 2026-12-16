#!/usr/bin/env bash
# The team database both daemons serve from: Homebrew's Postgres 16 under
# launchd, never the shared agency-dev-pg. Safe to rerun.
#
#   team_db.sh [<release dir>]    provision the database with that release's
#                                 agency and agency-tools (steps 1-4; default
#                                 the release `current` names)
#   team_db.sh --no-provision     steps 1-3 only: the cluster, the server and an
#                                 empty agency_team (team_db_move_off_docker.sh
#                                 restores into it)
#
# scripts/sync_agency_tools.sh runs it before it swaps in a release whose
# migrations the database was not last provisioned for: it stops the idle
# daemons, provisions with that release, and swaps only once that succeeded.
#
#   1. The 1Password item "Agency team daemons" (Engineering vault): the
#      daemons' shared bearer tokens and run-claim key, and both database
#      logins. Created once, with generated values, from a JSON template on
#      stdin; never rewritten. No value is printed, logged or put on argv.
#   2. The cluster: $AGENCY_RUNTIME_DIR/team-db/data, initialized once by
#      Homebrew's postgresql@16 (TEAM_DB_PG_BIN overrides its bin directory),
#      whose bin directory is recorded in team-db/pg-bin. Its superuser
#      agency_team_admin migrates and owns. Every login authenticates with
#      scram-sha-256, including over the socket: an agent's run on this Mac
#      must never reach the database as the superuser without its password.
#   3. The server: the launchd job com.sc0red.agency-team-db
#      (scripts/team_db_server.sh; `make install-team-db` installs it and
#      renders the job) runs it on 127.0.0.1:5460. This loads the job when it
#      is not loaded, waits for the server to answer, then creates the
#      database agency_team when missing.
#   4. Agency's own provisioning (scripts/provision_database.sh from the
#      release's agency, beside the binary it migrates with): migrate,
#      agency-tools tables, grants, lifecycle_provision.sql, migration-verify.
#      The daemons serve as agency_team_writer, an ordinary login.
#
# The team database ran in the Docker container agency-team-pg until Docker
# Desktop's backend wedged for the fourth time (12/03: no board check for
# 24 h); team_db_move_off_docker.sh moved it here.
#
# 1Password access: the service account whose token is in the login-keychain
# item OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM (the one the daemons use).
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
KEYCHAIN_ITEM=${OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM:-sc0red-agency-op-service-account}
VAULT=Engineering
ITEM="Agency team daemons"
DIR="$RUNTIME/team-db"
DATA="$DIR/data"
# team_db_server.sh listens on the same port; the URLs in 1Password carry it.
HOST_PORT=5460
DATABASE=agency_team
ADMIN=agency_team_admin
WRITER=agency_team_writer

fail() { printf 'team-db: %s\n' "$*" >&2; exit 1; }

provision=1
if [ "${1:-}" = --no-provision ]; then
  provision=0
else
  release=$(cd "${1:-$RUNTIME/current}" 2>/dev/null && pwd -P) || fail "no release ${1:-$RUNTIME/current}; the sync installs one (make install-sync)"
  [ -x "$release/agency/agency" ] || fail "release $release has no agency/agency; the sync installs one (make install-sync)"
fi
OP_SERVICE_ACCOUNT_TOKEN=$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null) \
  || fail "no login-keychain item $KEYCHAIN_ITEM"
export OP_SERVICE_ACCOUNT_TOKEN
# op probes the 1Password desktop app's group container on every call, even
# with a service account token; macOS blocks that read for a background
# process, so op hangs. This turns the probe off.
export OP_LOAD_DESKTOP_APP_SETTINGS=false

field() { op read "op://$VAULT/$ITEM/$1"; }

# Created only when 1Password says there is no such item; any other failure
# (network, token) stops here with op's own message.
if ! lookup=$(op item get "$ITEM" --vault "$VAULT" --format json 2>&1 >/dev/null); then
  case "$lookup" in *"isn't an item"*) ;; *) fail "1Password lookup of \"$ITEM\" failed: $lookup" ;; esac
  echo "team-db: creating the 1Password item \"$ITEM\" in $VAULT"
  python3 - "$ITEM" "$ADMIN" "$WRITER" "$HOST_PORT" "$DATABASE" <<'PY' | op item create --vault "$VAULT" - >/dev/null
import json, secrets, sys
title, admin, writer, port, database = sys.argv[1:]
admin_pw, writer_pw = secrets.token_hex(24), secrets.token_hex(24)
def url(login, password):
    return f"postgres://{login}:{password}@127.0.0.1:{port}/{database}"
values = {
    "agent_token": secrets.token_hex(32),
    "internal_event_token": secrets.token_hex(32),
    "run_claim_key": secrets.token_hex(32),
    "admin_password": admin_pw,
    "admin_database_url": url(admin, admin_pw),
    "writer_database_url": url(writer, writer_pw),
}
print(json.dumps({
    "title": title,
    "category": "SECURE_NOTE",
    "fields": [{"id": key, "label": key, "type": "CONCEALED", "value": value} for key, value in values.items()],
}))
PY
fi

if [ ! -f "$DATA/PG_VERSION" ]; then
  [ -z "$(ls -A "$DATA" 2>/dev/null)" ] || fail "$DATA holds files but no cluster; nothing changed"
  pg_bin=${TEAM_DB_PG_BIN:-$(brew --prefix postgresql@16 2>/dev/null)/bin}
  [ -x "$pg_bin/initdb" ] || fail "no initdb in $pg_bin (Homebrew's postgresql@16)"
  # Something already serves the port (the container, before the move): a
  # new cluster here would be empty and never reached.
  if "$pg_bin/pg_isready" -q -h 127.0.0.1 -p "$HOST_PORT"; [ $? != 2 ]; then
    fail "something already serves 127.0.0.1:$HOST_PORT (agency-team-pg?); run scripts/team_db_move_off_docker.sh; nothing changed"
  fi
  echo "team-db: initializing the cluster $DATA with $pg_bin"
  mkdir -p "$DIR"
  # The password reaches initdb through a file descriptor, never argv.
  "$pg_bin/initdb" -D "$DATA" -U "$ADMIN" --pwfile=<(field admin_password) \
    --auth=scram-sha-256 -E UTF8 --locale=C >/dev/null || fail "initdb failed for $DATA"
  printf '%s\n' "$pg_bin" > "$DIR/pg-bin"
fi
pg_bin=$(cat "$DIR/pg-bin" 2>/dev/null) || fail "no $DIR/pg-bin (the Postgres that initialized $DATA)"
PGPASSWORD=$(field admin_password)
export PGPASSWORD
admin_psql="$pg_bin/psql -h 127.0.0.1 -p $HOST_PORT -U $ADMIN"
server="gui/$(id -u)/com.sc0red.agency-team-db"
server_plist="$HOME/Library/LaunchAgents/com.sc0red.agency-team-db.plist"
if ! launchctl print "$server" >/dev/null 2>&1; then
  [ -f "$server_plist" ] || fail "no $server_plist; run make install-team-db"
  echo "team-db: loading com.sc0red.agency-team-db"
  launchctl bootstrap "gui/$(id -u)" "$server_plist" || fail "could not load $server_plist"
fi
# Started if it is not running (its launcher exited 0 while there was no
# cluster); a running server is left alone.
launchctl kickstart "$server" >/dev/null || fail "could not start $server"
for _ in $(seq 1 60); do
  "$pg_bin/pg_isready" -q -h 127.0.0.1 -p "$HOST_PORT" && break
  sleep 1
done
"$pg_bin/pg_isready" -q -h 127.0.0.1 -p "$HOST_PORT" \
  || fail "nothing answers on 127.0.0.1:$HOST_PORT after 60s (com.sc0red.agency-team-db; log $DIR/postgres.log)"
if [ -z "$($admin_psql -d postgres -X -Atc "SELECT 1 FROM pg_database WHERE datname = '$DATABASE'")" ]; then
  echo "team-db: creating the database $DATABASE"
  $admin_psql -d postgres -X -q -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DATABASE OWNER $ADMIN"
fi
if [ "$provision" = 0 ]; then
  echo "team-db: $DATABASE on 127.0.0.1:$HOST_PORT is up; not provisioned (--no-provision)"
  exit 0
fi

AGENCY_MIGRATION_DATABASE_URL=$(field admin_database_url)
AGENCY_EVENTS_DATABASE_URL=$(field writer_database_url)
export AGENCY_MIGRATION_DATABASE_URL AGENCY_EVENTS_DATABASE_URL
# The agency and agency-tools of one release, by its real path.
AGENCY_BIN="$release/agency/agency" \
  AGENCY_TOOLS_ROOT="$release/agency-tools" \
  AGENCY_PYTHON_BINARY="$release/agency-tools/.venv/bin/python" \
  AGENCY_CONTRACTS_DIR="$release/contracts" \
  PSQL="$admin_psql -d $DATABASE" \
  "$release/agency/scripts/provision_database.sh"
echo "team-db: $DATABASE on 127.0.0.1:$HOST_PORT is migrated and provisioned; the daemons serve as $WRITER"
