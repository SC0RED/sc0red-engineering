#!/usr/bin/env bash
# Layer 2 of the test plan, the scripted part: an installed daemon survives
#   1. a daemon restart   (launchctl kickstart -k: SIGTERM, drain, respawn),
#   2. a Postgres outage  (the team database server, launchd job
#                          com.sc0red.agency-team-db, stopped across a board
#                          check, then started: the daemon keeps running, buffers
#                          that check's event and writes it once Postgres is
#                          back),
#   3. a launchd reload   (bootout + bootstrap of its plist).
# The proof each time is a row the running daemon wrote to the team database
# after the step: the board check's job.skipped event (the schedule rule
# stops in preRun), which needs the daemon alive, the schedule firing and its
# database connection working. /api/health and the pid change (a new daemon
# after 1 and 3, the same one after 2) are supporting evidence.
#
#   test_daemon_survival.sh <agent>
#
# Both the restart and the reload wait until the daemon is idle
# (restart_stale_daemons.sh drain-restart / drain-stop): launchd SIGKILLs a
# stopping daemon 60 s after SIGTERM, so a stop with a run in flight would
# orphan the run (Agency#1057). The daemon takes no new job while it waits.
#
# Reboot, a sleep attempt and a locked 1Password app are the owner's manual
# steps (README). Exits 1 at the first failed check.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
agent=${1:?usage: test_daemon_survival.sh <agent>}
label="com.sc0red.agency-$agent"
domain="gui/$(id -u)"
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$RUNTIME/$agent/agency.log"
port=$(sed -n 's/^PORT=//p' "$RUNTIME/workspaces/$agent/agent.env")
server="$domain/com.sc0red.agency-team-db"
pg_bin=$(cat "$RUNTIME/team-db/pg-bin")
# The admin login's password, from the item team_db.sh made, as it reads it.
OP_SERVICE_ACCOUNT_TOKEN=$(security find-generic-password -s "${OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM:-sc0red-agency-op-service-account}" -w)
export OP_SERVICE_ACCOUNT_TOKEN
# op probes the 1Password desktop app's group container on every call, even
# with a service account token; macOS blocks that read for a background
# process, so op hangs. This turns the probe off.
export OP_LOAD_DESKTOP_APP_SETTINGS=false
PGPASSWORD=$(op read "op://Engineering/Agency team daemons/admin_password")
export PGPASSWORD
PSQL=("$pg_bin/psql" -h 127.0.0.1 -p 5460 -U agency_team_admin -d agency_team -X -tAc)
# One fifteen-minute cron tick plus a restart.
WAIT_SECS=980

fail() { printf 'survival: FAIL %s\n' "$*" >&2; exit 1; }
pass() { printf 'survival: ok   %s\n' "$*"; }
job_pid() { launchctl print "$domain/$label" 2>/dev/null | sed -n 's/^[[:space:]]*pid = //p'; }
# Start the team database's job once its launcher has exited: a kickstart while
# it is still shutting down does nothing, and its clean exit is not restarted.
start_team_db() {
  local deadline=$((SECONDS + 90))
  while launchctl print "$server" 2>/dev/null | grep -q '^[[:space:]]*pid = '; do
    [ "$SECONDS" -lt "$deadline" ] || { echo "survival: $server still running 90s after SIGTERM" >&2; return 1; }
    sleep 1
  done
  launchctl kickstart "$server" >/dev/null
}
utc_now() { date -u '+%Y-%m-%d %H:%M:%S+00'; }

wait_healthy() {
  local deadline=$((SECONDS + 120))
  until curl -fsS --max-time 5 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || fail "$1: /api/health on $port did not answer within 120s"
    sleep 2
  done
  pass "$1: /api/health answers on $port"
}

wait_postgres() {
  local deadline=$((SECONDS + 60))
  until "$pg_bin/pg_isready" -q -h 127.0.0.1 -p 5460; do
    [ "$SECONDS" -lt "$deadline" ] || fail "$1: the team database not ready within 60s"
    sleep 1
  done
}

# Board-check events this agent wrote with a timestamp in [$2, $3).
board_check_events() {
  "${PSQL[@]}" "SELECT count(*) FROM events WHERE agent_id = '$agent'
    AND route_id = 'schedule/board-check' AND ts >= '$1' AND ts < '$2'"
}

# $3 board-check events (default 1) stamped at or after $2, written to the
# database.
wait_written() {
  local deadline=$((SECONDS + WAIT_SECS))
  until [ "$(board_check_events "$2" 'infinity')" -ge "${3:-1}" ]; do
    [ "$SECONDS" -lt "$deadline" ] || fail "$1: no board-check event written since $2 within ${WAIT_SECS}s"
    sleep 5
  done
  pass "$1: board check fired and its event is in the database"
}

launchctl print "$domain/$label" >/dev/null 2>&1 || fail "$label is not loaded; run make install-daemon AGENT=$agent"
before=$(job_pid); [ -n "$before" ] || fail "$label has no running pid"
wait_healthy "baseline"

# 1. Daemon restart.
since=$(utc_now)
AGENCY_RUNTIME_DIR="$RUNTIME" "$(dirname "$0")/restart_stale_daemons.sh" drain-restart "$agent" \
  || fail "daemon restart: $label did not restart idle"
wait_healthy "daemon restart"
after=$(job_pid)
[ -n "$after" ] && [ "$after" != "$before" ] || fail "daemon restart: pid still $before"
pass "daemon restart: pid $before -> $after"
wait_written "daemon restart" "$since"

# 2. Postgres outage across a board check.
before=$after
offset=$(wc -c <"$log")
down=$(utc_now)
# However the test ends while the shared database is down, it comes back.
# SIGTERM is a fast shutdown (team_db_server.sh) and exit 0, which launchd's
# KeepAlive leaves stopped until the kickstart.
trap 'start_team_db' EXIT
launchctl kill SIGTERM "$server"
deadline=$((SECONDS + 60))
while "$pg_bin/pg_isready" -q -h 127.0.0.1 -p 5460; do
  [ "$SECONDS" -lt "$deadline" ] || fail "postgres outage: the team database still answers 60s after SIGTERM"
  sleep 1
done
pass "postgres outage: the team database stopped"
deadline=$((SECONDS + WAIT_SECS))
until tail -c "+$((offset + 1))" "$log" | grep '"schedule stopped in preRun' >/dev/null; do
  [ "$SECONDS" -lt "$deadline" ] || fail "postgres outage: no board check fired within ${WAIT_SECS}s"
  sleep 5
done
pass "postgres outage: a board check fired with the database down"
trap - EXIT
start_team_db || fail "postgres outage: the team database did not start again"
wait_postgres "postgres outage"
pass "postgres outage: the team database is back"
wait_healthy "postgres outage"
[ "$(job_pid)" = "$before" ] || fail "postgres outage: the daemon restarted (pid $before -> $(job_pid))"
pass "postgres outage: daemon kept running (pid $before)"
# The outage's event is written when the next insert drains the buffer,
# stamped with the drain's time (Agency inserts buffered rows anew), so the
# proof is the drain in the log, an empty buffer and two rows since $down:
# the drained one and the insert that drained it. They land a second or two
# apart, so the wait is for both.
wait_written "postgres outage" "$down" 2
tail -c "+$((offset + 1))" "$log" | grep '"events: drained buffer rows after recovery"' >/dev/null \
  || fail "postgres outage: the daemon never drained its events buffer"
[ ! -s "$RUNTIME/$agent/events-buffer.jsonl" ] || fail "postgres outage: events left in the buffer"
pass "postgres outage: the event buffered while down was written"

# 3. launchd reload.
since=$(utc_now)
AGENCY_RUNTIME_DIR="$RUNTIME" "$(dirname "$0")/restart_stale_daemons.sh" drain-stop "$agent" \
  || fail "launchd reload: $label did not stop idle"
launchctl bootstrap "$domain" "$plist"
wait_healthy "launchd reload"
after=$(job_pid)
[ -n "$after" ] && [ "$after" != "$before" ] || fail "launchd reload: pid still $before"
pass "launchd reload: pid $before -> $after"
wait_written "launchd reload" "$since"

echo "survival: all three passed for $agent"
