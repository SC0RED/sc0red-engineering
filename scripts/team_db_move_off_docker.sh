#!/usr/bin/env bash
# Move the team database from the Docker container agency-team-pg to the
# native server (team_db_server.sh under com.sc0red.agency-team-db), once.
#
#   team_db_move_off_docker.sh
#
# Run it after `brew install postgresql@16` and `make install-team-db
# install-sync`, from the checkout, in the foreground. Steps:
#   0. Refuse, changing nothing, unless the container runs, no native cluster
#      exists, both jobs' plists are installed, and Homebrew's Postgres is
#      16 and no older than the container's (its pg_restore reads the dump).
#   1. Stop the tools sync job (it provisions the database), then each loaded
#      daemon once it is idle (restart_stale_daemons.sh drain-stop: no new
#      job, then it waits for every run in flight). Each is first listed in
#      state/stopped-daemons, so `restart_stale_daemons.sh start` brings it
#      back. A drain that fails or times out: nothing is changed, exit 1.
#   2. Dump the container's roles (pg_dumpall --roles-only, which keeps each
#      login's password hash, so the URLs in 1Password still work) and
#      agency_team (pg_dump -Fc) into team-db/move-<time>/, readable by the
#      owner only. Count every table's rows.
#   3. Stop the container, and stop Docker from restarting it, which frees
#      127.0.0.1:5460. The container and its volume are kept, for a rollback.
#   4. team_db.sh --no-provision: the cluster, the server's job loaded and
#      answering on 5460, an empty agency_team.
#   5. Restore the roles (all but agency_team_admin, which initdb made with the
#      same password) and the dump, then count every table's rows again. Any
#      table or count that differs fails the move.
#   6. team_db.sh: provision with `current` (ending in migration-verify).
#   7. Start the daemons (restart_stale_daemons.sh start) and the sync job.
# A failure or an interrupt from step 1 on undoes the move: from step 3 on,
# the server's job is stopped, the new cluster removed and the container
# started again with its restart policy back; then the daemons and the sync
# are started. Exit 1. If the server's job does not stop, the partial cluster
# is kept and nothing that writes is started; the message says what to do.
# Safe to re-run: a refused or undone move leaves no cluster behind, and a
# move that finished is refused at step 0.
#
# agency-dev-pg (127.0.0.1:5433, the builders' database) is not touched.
#
# Once the move has run and the daemons have served from the native server for
# a week, delete the container and its volume (docker rm agency-team-pg;
# docker volume rm agency-team-pgdata), the move-<time>/ directory, and this
# script.
set -euo pipefail
umask 077

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
export AGENCY_RUNTIME_DIR=$RUNTIME
HERE=$(cd "$(dirname "$0")" && pwd)
CONTAINER=agency-team-pg
ADMIN=agency_team_admin
DATABASE=agency_team
HOST_PORT=5460
DIR="$RUNTIME/team-db"
DATA="$DIR/data"
domain="gui/$(id -u)"
SYNC_LABEL=com.sc0red.agency-tools-sync
SERVER_LABEL=com.sc0red.agency-team-db
SYNC_PLIST="$HOME/Library/LaunchAgents/$SYNC_LABEL.plist"
SERVER_PLIST="$HOME/Library/LaunchAgents/$SERVER_LABEL.plist"
KEYCHAIN_ITEM=${OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM:-sc0red-agency-op-service-account}

log() { printf 'team-db-move: %s\n' "$*"; }
fail() { printf 'team-db-move: %s\n' "$*" >&2; exit 1; }

# Every table's exact row count, one "schema.table count" line each, sorted.
COUNTS="SELECT table_schema || '.' || table_name || ' ' ||
  (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text
  FROM information_schema.tables
  WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')
  ORDER BY 1"

[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = true ] \
  || fail "$CONTAINER is not running; nothing to move"
[ ! -e "$DATA" ] || fail "$DATA already exists; the move has run (or a cluster was made by hand); nothing changed"
[ -f "$SERVER_PLIST" ] || fail "no $SERVER_PLIST; run make install-team-db first"
[ -f "$SYNC_PLIST" ] || fail "no $SYNC_PLIST; run make install-sync first"
# The Postgres team_db.sh initializes with, as it finds it.
pg_bin=${TEAM_DB_PG_BIN:-$(brew --prefix postgresql@16 2>/dev/null)/bin}
[ -x "$pg_bin/postgres" ] || fail "no postgres in $pg_bin; brew install postgresql@16 first"
native=$("$pg_bin/postgres" -V | sed -nE 's/.* ([0-9]+)\.([0-9]+).*/\1 \2/p')
read -r native_major native_minor <<<"$native" || true
container=$(docker exec "$CONTAINER" psql -U "$ADMIN" -d "$DATABASE" -X -Atc 'SHOW server_version_num')
[ "${native_major:-0}" = 16 ] && [ "$((native_major * 10000 + native_minor))" -ge "$container" ] \
  || fail "$pg_bin/postgres is ${native_major:-?}.${native_minor:-?}; the move needs 16, no older than $CONTAINER's $container; nothing changed"
OP_SERVICE_ACCOUNT_TOKEN=$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null) \
  || fail "no login-keychain item $KEYCHAIN_ITEM"
export OP_SERVICE_ACCOUNT_TOKEN
# op probes the 1Password desktop app's group container on every call, even
# with a service account token; macOS blocks that read for a background
# process, so op hangs. This turns the probe off.
export OP_LOAD_DESKTOP_APP_SETTINGS=false

# Start the daemons and the sync job again: both are tried, and the exit is
# non-zero, named on stderr, when either did not start.
start_again() {
  local status=0
  "$HERE/restart_stale_daemons.sh" start \
    || { printf 'team-db-move: not every daemon started; run scripts/restart_stale_daemons.sh start\n' >&2; status=1; }
  launchctl bootstrap "$domain" "$SYNC_PLIST" \
    || { printf 'team-db-move: %s did not load; run make install-sync\n' "$SYNC_LABEL" >&2; status=1; }
  return $status
}

container_stopped=0
undo() {
  local status=$?
  set +e
  log "the move stopped; undoing it"
  if [ "$container_stopped" = 1 ]; then
    if "$HERE/stop_launchd_job.sh" "$domain/$SERVER_LABEL"; then
      rm -rf "$DATA" "$DIR/pg-bin"
      docker update --restart unless-stopped "$CONTAINER" >/dev/null || log "could not restore $CONTAINER's restart policy"
      docker start "$CONTAINER" >/dev/null || log "could not start $CONTAINER"
    else
      # The partial cluster may still serve 5460: nothing that writes starts.
      printf 'team-db-move: %s did not stop, so %s is kept, %s stays stopped, and the daemons and the sync stay stopped. Stop the job, remove %s, docker update --restart unless-stopped %s, docker start %s, then scripts/restart_stale_daemons.sh start and make install-sync\n' \
        "$SERVER_LABEL" "$DATA" "$CONTAINER" "$DATA" "$CONTAINER" "$CONTAINER" >&2
      exit "$status"
    fi
  fi
  start_again
  exit "$status"
}
trap undo EXIT

# 1. Nothing writes while the data moves.
log "stopping the sync job"
"$HERE/stop_launchd_job.sh" "$domain/$SYNC_LABEL" || fail "$SYNC_LABEL did not stop; nothing changed"
mkdir -p "$RUNTIME/state"
for env_file in "$RUNTIME"/workspaces/*/agent.env; do
  [ -f "$env_file" ] && grep -q '^PORT=' "$env_file" || continue
  agent=$(basename "$(dirname "$env_file")")
  launchctl print "$domain/com.sc0red.agency-$agent" >/dev/null 2>&1 || continue
  echo "$agent" >> "$RUNTIME/state/stopped-daemons"
  log "stopping $agent once it is idle (waits for its runs in flight)"
  "$HERE/restart_stale_daemons.sh" drain-stop "$agent" || fail "$agent did not stop idle; nothing changed"
done

# 2. Dump and count.
move="$DIR/move-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$move"
log "dumping $DATABASE from $CONTAINER into $move"
docker exec "$CONTAINER" pg_dumpall -U "$ADMIN" --roles-only > "$move/roles.sql"
docker exec "$CONTAINER" pg_dump -U "$ADMIN" -Fc "$DATABASE" > "$move/$DATABASE.dump"
docker exec "$CONTAINER" psql -U "$ADMIN" -d "$DATABASE" -X -Atc "$COUNTS" > "$move/counts.before"
[ -s "$move/counts.before" ] || fail "no tables counted in $CONTAINER"

# 3. Free the port, keep the container.
log "stopping $CONTAINER (kept, with its volume, for a rollback)"
docker update --restart no "$CONTAINER" >/dev/null
container_stopped=1
docker stop "$CONTAINER" >/dev/null

# 4. The native cluster and server.
"$HERE/team_db.sh" --no-provision
pg_bin=$(cat "$DIR/pg-bin")
PGPASSWORD=$(op read "op://Engineering/Agency team daemons/admin_password")
export PGPASSWORD
psql_admin() { "$pg_bin/psql" -h 127.0.0.1 -p "$HOST_PORT" -U "$ADMIN" -X -q -v ON_ERROR_STOP=1 "$@"; }

# 5. Restore and compare.
log "restoring the roles and $DATABASE"
grep -v -e "^CREATE ROLE $ADMIN;\$" -e "^ALTER ROLE $ADMIN WITH " "$move/roles.sql" | psql_admin -d postgres >/dev/null
"$pg_bin/pg_restore" --exit-on-error -h 127.0.0.1 -p "$HOST_PORT" -U "$ADMIN" -d "$DATABASE" "$move/$DATABASE.dump"
psql_admin -d "$DATABASE" -Atc "$COUNTS" > "$move/counts.after"
if ! diff "$move/counts.before" "$move/counts.after" > "$move/counts.diff"; then
  fail "row counts differ after the restore (see $move/counts.diff)"
fi
log "row counts match: $(wc -l < "$move/counts.after" | tr -d ' ') tables, $(awk '{n += $2} END {print n}' "$move/counts.after") rows"

# 6. Provision, as every release does.
"$HERE/team_db.sh"

# 7. Serve from it.
trap - EXIT
start_again || fail "the team database moved, but not everything started again (above)"
log "done: the team database is $DATABASE on the native server, 127.0.0.1:$HOST_PORT ($DATA)"
log "$CONTAINER is stopped and will not restart; delete it, its volume and $move after a week"
