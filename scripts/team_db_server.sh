#!/usr/bin/env bash
# The team database server: the command of the launchd job
# com.sc0red.agency-team-db (launchd/com.sc0red.agency-team-db.plist).
#
#   team_db_server.sh
#
# Runs Homebrew's Postgres 16 on the team data directory, which team_db.sh
# initialized. It runs in the foreground as this script's child, listening on
# 127.0.0.1:5460 only, with its socket in the team-db directory.
#
# Why not Docker: the team database used to be the container agency-team-pg.
# Docker Desktop's backend wedged four times (10/26, 10/29, 11/23, 12/03).
# Each time the VM powered off while the backend kept 127.0.0.1:5460 listening
# with nothing behind it. Both daemons' schedulers then went dark: on 12/03 no
# board check ran for 24 hours. Here Postgres is a plain process that launchd
# keeps alive.
#
# Stopping: launchd sends SIGTERM and SIGKILLs the job at most 60 s later (it
# cuts a gui-domain job's ExitTimeOut to 60). Postgres's SIGTERM is a "smart"
# shutdown, which waits for every client to disconnect, and the daemons' pools
# never do. So this turns SIGTERM into SIGINT, Postgres's "fast" shutdown,
# which rolls back open transactions and stops in seconds.
#
# launchd runs this under Homebrew's bash (see the plist), so Postgres opens
# the SSD with that bash's TCC grant, not one of its own.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
DIR="$RUNTIME/team-db"
DATA="$DIR/data"
# team_db.sh names the same port: the daemons' URLs in 1Password carry it.
PORT=5460

fail() { printf 'team-db-server: %s\n' "$*" >&2; exit 1; }

# No cluster yet (installed before team_db.sh made one): nothing to serve.
# Exit 0, which launchd does not restart (KeepAlive: SuccessfulExit false);
# team_db.sh starts the job once it has made the cluster.
if [ ! -f "$DATA/PG_VERSION" ]; then
  printf 'team-db-server: no cluster in %s yet; make team-db makes one and starts this job\n' "$DATA"
  exit 0
fi
pg_bin=$(cat "$DIR/pg-bin" 2>/dev/null) || fail "no $DIR/pg-bin (the Postgres that initialized $DATA); run make team-db"
[ -x "$pg_bin/postgres" ] || fail "$pg_bin/postgres is missing (the Postgres that initialized $DATA)"

printf 'team-db-server: %s starting %s on 127.0.0.1:%s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$pg_bin/postgres" "$PORT"
"$pg_bin/postgres" -D "$DATA" -c listen_addresses=127.0.0.1 -c "port=$PORT" \
  -c "unix_socket_directories=$DIR" &
pg=$!
trap 'kill -INT "$pg" 2>/dev/null || true' TERM INT
# A trapped signal ends `wait` early while Postgres is still running: wait
# again. Postgres's own exit status is the job's: launchd restarts it after a
# crash (non-zero), not after the fast shutdown a stop asked for.
while :; do
  status=0
  wait "$pg" || status=$?
  kill -0 "$pg" 2>/dev/null || exit "$status"
done
