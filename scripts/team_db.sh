#!/usr/bin/env bash
# The team database both daemons serve from: one Docker Postgres of its own,
# never the shared agency-dev-pg. Safe to rerun.
#
#   team_db.sh [<release dir>]    provision the database with that release's
#                                 agency and agency-tools (steps 1-3; default
#                                 the release `current` names)
#   team_db.sh pending <file>     print how many of the migration versions in
#                                 <file> (a release's agency/migrations) the
#                                 database has not applied
#
# scripts/sync_agency_tools.sh runs both before it swaps in a release: when
# the release brings migrations, it stops the idle daemons and provisions with
# that release, and swaps only once that succeeded.
#
#   1. The 1Password item "Agency team daemons" (Engineering vault): the
#      daemons' shared bearer tokens and run-claim key, and both database
#      logins. Created once, with generated values, from a JSON template on
#      stdin; never rewritten. No value is printed, logged or put on argv.
#   2. The container agency-team-pg (postgres:16.15-alpine, 127.0.0.1:5460, named
#      volume agency-team-pgdata, restarted by Docker), database agency_team.
#      Its superuser agency_team_admin migrates and owns; created on first
#      run, started when stopped.
#   3. Agency's own provisioning (scripts/provision_database.sh from the
#      release's agency, beside the binary it migrates with): migrate,
#      agency-tools tables, grants, lifecycle_provision.sql, migration-verify.
#      The daemons serve as agency_team_writer, an ordinary login.
#
# 1Password access: the service account whose token is in the login-keychain
# item OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM (the one the daemons use).
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
KEYCHAIN_ITEM=${OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM:-sc0red-agency-op-service-account}
VAULT=Engineering
ITEM="Agency team daemons"
CONTAINER=agency-team-pg
# Pinned: the volume's data directory belongs to this major version.
IMAGE=postgres:16.15-alpine
VOLUME=agency-team-pgdata
HOST_PORT=5460
DATABASE=agency_team
ADMIN=agency_team_admin
WRITER=agency_team_writer

fail() { printf 'team-db: %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" = pending ]; then
  versions=${2:?usage: team_db.sh pending <migrations file>}
  [ -f "$versions" ] || fail "no migrations file $versions"
  applied=$(docker exec "$CONTAINER" psql -X -q -tA -U "$ADMIN" -d "$DATABASE" \
    -c 'select version from _sqlx_migrations where success' 2>&1) \
    || fail "cannot read $DATABASE's applied migrations from $CONTAINER: $applied"
  comm -23 <(sort -u "$versions") <(printf '%s\n' "$applied" | sort -u) | grep -c . || true
  exit 0
fi

release=$(cd "${1:-$RUNTIME/current}" 2>/dev/null && pwd -P) || fail "no release ${1:-$RUNTIME/current}; the sync installs one (make install-sync)"
[ -x "$release/agency/agency" ] || fail "release $release has no agency/agency; the sync installs one (make install-sync)"
OP_SERVICE_ACCOUNT_TOKEN=$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null) \
  || fail "no login-keychain item $KEYCHAIN_ITEM"
export OP_SERVICE_ACCOUNT_TOKEN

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

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "team-db: creating container $CONTAINER on 127.0.0.1:$HOST_PORT"
  # POSTGRES_PASSWORD is passed by name, so its value comes from this
  # process's environment, not argv.
  POSTGRES_PASSWORD=$(field admin_password) docker run -d --name "$CONTAINER" \
    --restart unless-stopped -p "127.0.0.1:$HOST_PORT:5432" -v "$VOLUME:/var/lib/postgresql/data" \
    -e POSTGRES_PASSWORD -e POSTGRES_USER="$ADMIN" -e POSTGRES_DB="$DATABASE" "$IMAGE" >/dev/null
elif [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" != "true" ]; then
  echo "team-db: starting container $CONTAINER"
  docker start "$CONTAINER" >/dev/null
fi
for _ in $(seq 1 60); do
  docker exec "$CONTAINER" pg_isready -U "$ADMIN" -d "$DATABASE" >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U "$ADMIN" -d "$DATABASE" >/dev/null || fail "$CONTAINER is not accepting connections after 60s"

AGENCY_MIGRATION_DATABASE_URL=$(field admin_database_url)
AGENCY_EVENTS_DATABASE_URL=$(field writer_database_url)
export AGENCY_MIGRATION_DATABASE_URL AGENCY_EVENTS_DATABASE_URL
# The agency and agency-tools of one release, by its real path.
AGENCY_BIN="$release/agency/agency" \
  AGENCY_TOOLS_ROOT="$release/agency-tools" \
  AGENCY_PYTHON_BINARY="$release/agency-tools/.venv/bin/python" \
  AGENCY_CONTRACTS_DIR="$release/contracts" \
  PSQL="docker exec -i $CONTAINER psql -U $ADMIN -d $DATABASE" \
  "$release/agency/scripts/provision_database.sh"
echo "team-db: $DATABASE on 127.0.0.1:$HOST_PORT is migrated and provisioned; the daemons serve as $WRITER"
