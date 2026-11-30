#!/usr/bin/env bash
# Move each agency daemon onto the release `current` names, never cutting a run.
#
#   restart_stale_daemons.sh   (scripts/sync_agency_tools.sh runs it at the end
#                               of every sync, whether or not it installed one)
#
# A daemon resolves `current` once, at spawn (scripts/run_on_release.sh), so a
# sync that swaps `current` reaches a running daemon only when it restarts.
# run_on_release.sh records, in state/daemons/<agent>, the pid it execs as and
# the release it resolved. For each agent installed under workspaces/ (an
# agent.env with PORT) whose launchd job com.sc0red.agency-<agent> has a pid:
#   - the record names that pid and `current`: nothing to do;
#   - otherwise (an older release, or a daemon started before records) it is
#     stale, and is restarted only when it has no run in flight.
#
# "No run in flight" is the daemon's own drain test (Agency server.rs,
# queue/concurrency.rs): every one of its MAX_CONCURRENT_RUNS slots is back in
# its gate, the Redis list agency:concurrency:<agent>. First this sets the
# gate's draining flag, as the daemon's own stop does, so no worker takes a new
# job (a worker that already took a slot sees the flag and gives it back), then
# counts the free slots. All free: `launchctl kickstart -k`, whose SIGTERM finds
# nothing to drain; the new daemon's boot clears the flag and runs on `current`.
# A run in flight: the flag is removed and a later sync tries again. A flag
# this script did not set (the daemon is already stopping) is left alone.
#
# Migrations: a daemon verifies its database at boot and never migrates it, so
# an agency with migrations the team database lacks cannot start until they are
# applied. When `current`'s agency/migrations names a version the database has
# not applied (team_db.sh pending), this does what a deploy does on the box:
# once every running daemon is idle (the drain test above, on all of them at
# once), it stops them all (stop_launchd_job.sh), provisions the database for
# `current` (team_db.sh, Agency's own provision_database.sh), and starts them
# again from their launchd plists. A daemon with a run in flight leaves the
# migration, and every restart, to a later sync. A failed provisioning still
# starts the daemons (they refuse to boot until a later sync migrates) and
# exits 1.
#
# Every restart, and every daemon left for later, is logged to stdout (the sync
# job's log, sync.log). Exit 1 when a restart, a stop, the database check or
# provisioning failed; the flags this set are removed then.
set -uo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
LAUNCHCTL=${LAUNCHCTL:-launchctl}
REDIS_CLI=${REDIS_CLI:-redis-cli}
LABEL_PREFIX=${DAEMON_LABEL_PREFIX:-com.sc0red.agency-}
LAUNCH_AGENTS=${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}
TEAM_DB=${TEAM_DB:-$(dirname "$0")/team_db.sh}
STOP_JOB=${STOP_JOB:-$(dirname "$0")/stop_launchd_job.sh}

log() { printf '%s restart-daemons: %s\n' "$(date -u +%FT%TZ)" "$*"; }

current=$(readlink "$RUNTIME/current" 2>/dev/null) || exit 0
domain="gui/$(id -u)"
status=0

setting() { sed -n "s/^$1=//p" "$2" | tail -1; }
env_of() { echo "$RUNTIME/workspaces/$1/agent.env"; }
redis() { local url=$1; shift; "$REDIS_CLI" -u "$url" "$@" 2>&1; }
gate_of() { echo "agency:concurrency:$1"; }
lift() { local undone; undone=$(redis "$(setting REDIS_URL "$(env_of "$1")")" DEL "$(gate_of "$1"):draining") || log "$1: could not remove $(gate_of "$1"):draining ($undone)"; }

# Every running daemon (names[i], pids[i]) and the release it is on (wases[i],
# empty when `current`).
names=() pids=() wases=()
for env_file in "$RUNTIME"/workspaces/*/agent.env; do
  [ -f "$env_file" ] || continue
  grep -q '^PORT=' "$env_file" || continue
  agent=$(basename "$(dirname "$env_file")")
  pid=$("$LAUNCHCTL" print "$domain/$LABEL_PREFIX$agent" 2>/dev/null | awk '$1 == "pid" && $2 == "=" { print $3; exit }')
  # Not loaded, or not running: launchd starts it on `current` when it does.
  [ -n "$pid" ] || continue

  record="$RUNTIME/state/daemons/$agent"
  recorded_pid=$(setting pid "$record" 2>/dev/null)
  recorded_release=$(setting release "$record" 2>/dev/null)
  if [ "$recorded_pid" = "$pid" ]; then
    if [ "$recorded_release" = "$current" ]; then was=""; else was=$recorded_release; fi
  else
    was="an unrecorded release"
  fi
  names+=("$agent") pids+=("$pid") wases+=("$was")
done

# Set the daemon's draining flag, then count its free slots. 0: flagged, every
# slot free. 1: left alone (busy, already draining, Redis unreachable; the flag
# is not left set), logged with $2, why it was wanted.
drain() {
  local agent=$1 why=$2 env_file redis_url permits gate set_flag free
  env_file=$(env_of "$agent")
  redis_url=$(setting REDIS_URL "$env_file")
  permits=$(setting MAX_CONCURRENT_RUNS "$env_file")
  gate=$(gate_of "$agent")
  if [ -z "$redis_url" ] || ! [[ "$permits" =~ ^[0-9]+$ ]]; then
    log "$agent $why, but $env_file has no REDIS_URL or MAX_CONCURRENT_RUNS; not restarted"
    status=1
    return 1
  fi
  set_flag=$(redis "$redis_url" SET "$gate:draining" 1 NX) || {
    log "$agent $why; cannot reach its Redis ($set_flag); restart on a later sync"
    return 1
  }
  if [ "$set_flag" != "OK" ]; then
    log "$agent $why, but it is already draining; left alone"
    return 1
  fi
  free=$(redis "$redis_url" LLEN "$gate")
  [[ "$free" =~ ^[0-9]+$ ]] && [ "$free" -ge "$permits" ] && return 0
  lift "$agent"
  if [[ "$free" =~ ^[0-9]+$ ]]; then
    log "$agent $why; $((permits - free)) run(s) in flight, restart on a later sync"
  else
    log "$agent $why; cannot read its free slots ($free); restart on a later sync"
  fi
  return 1
}

versions="$RUNTIME/$current/agency/migrations"
if [ ! -f "$versions" ]; then
  log "$current has no agency/migrations, so the team database cannot be checked; no daemon restarted"
  exit 1
fi
pending=$("$TEAM_DB" pending "$versions" 2>&1)
if ! [[ "$pending" =~ ^[0-9]+$ ]]; then
  log "cannot check the team database against $current ($pending); no daemon restarted"
  exit 1
fi

if [ "$pending" -eq 0 ]; then
  for i in "${!names[@]}"; do
    agent=${names[$i]} pid=${pids[$i]} was=${wases[$i]}
    [ -n "$was" ] || continue
    drain "$agent" "(pid $pid) is on $was, not $current" || continue
    label="$LABEL_PREFIX$agent"
    if "$LAUNCHCTL" kickstart -k "$domain/$label"; then
      log "restarted $agent ($label, pid $pid) from $was onto $current: no run in flight"
    else
      lift "$agent"
      log "$agent (pid $pid) is on $was, not $current; launchctl kickstart -k $domain/$label failed"
      status=1
    fi
  done
  exit $status
fi

# Migrations pending: every running daemon idle, or nothing changes.
why="must stop for $current's $pending migration(s) the team database lacks"
drained=()
for i in "${!names[@]}"; do
  if drain "${names[$i]}" "(pid ${pids[$i]}) $why"; then
    drained+=("${names[$i]}")
  else
    for agent in ${drained[@]+"${drained[@]}"}; do lift "$agent"; done
    log "the team database is not migrated for $current; migrate on a later sync"
    exit $status
  fi
done

stopped=()
for agent in ${drained[@]+"${drained[@]}"}; do
  if "$STOP_JOB" "$domain/$LABEL_PREFIX$agent"; then
    stopped+=("$agent")
  else
    lift "$agent"
    log "$agent did not stop; it is not started again by this sync"
    status=1
  fi
done
if "$TEAM_DB"; then
  log "migrated and provisioned the team database for $current"
else
  log "provisioning the team database for $current failed; the daemons start, and refuse to boot until a later sync migrates"
  status=1
fi
for agent in ${stopped[@]+"${stopped[@]}"}; do
  label="$LABEL_PREFIX$agent"
  if "$LAUNCHCTL" bootstrap "$domain" "$LAUNCH_AGENTS/$label.plist"; then
    log "started $agent ($label) on $current"
  else
    log "launchctl bootstrap $domain $LAUNCH_AGENTS/$label.plist failed; $agent is not running"
    status=1
  fi
done
exit $status
