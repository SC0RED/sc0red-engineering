#!/usr/bin/env bash
# Move each agency daemon onto the release `current` names, never cutting a run.
#
#   restart_stale_daemons.sh         restart each daemon on an older release
#   restart_stale_daemons.sh stop    stop every running daemon, once all are idle
#   restart_stale_daemons.sh start   start the daemons `stop` stopped
#   restart_stale_daemons.sh drain-stop <agent>
#                                    stop one daemon once it is idle, waiting
#                                    for its runs (make install-daemon)
#
# scripts/sync_agency_tools.sh runs `start`, then the restart, at the end of
# every sync, whether or not it installed a release; it runs `stop` before it
# swaps in a release whose migrations the team database lacks.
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
# `stop` is the box deploy's "stop every service" before a migration: the same
# drain test on every running daemon at once. All idle: each is stopped
# (stop_launchd_job.sh), its name first written to state/stopped-daemons, and
# it exits 0. Any one busy (or unreachable): every flag it set is removed,
# nothing is stopped, exit 2. A stop that fails: exit 1. `start` bootstraps
# each daemon in state/stopped-daemons from its launchd plist (one still
# loaded is left alone) and removes the list once all are running, so a
# daemon left stopped by a sync that died is started by the next.
#
# Why a stop must find the daemon idle: launchd allows a gui-domain job at
# most 60 s between SIGTERM and SIGKILL, whatever its ExitTimeOut says (macOS
# 26: an ExitTimeOut of 15 is honoured, 120 or 330 is cut to 60). Agency's own
# drain waits up to 300 s for runs in flight, so a SIGTERM to a daemon with a
# run is a SIGKILL a minute later, and the run's claude and tools, in process
# groups of their own, outlive it (Agency#1057). So nothing here stops or
# restarts a daemon that has a run in flight.
#
# `drain-stop <agent>` is install-daemon's stop: it sets the daemon's draining
# flag (so it takes no new job), waits until every slot is back, polling every
# DRAIN_POLL_SECS (default 5) for up to DRAIN_STOP_TIMEOUT_SECS (default 3 h
# 5 min, past the longest stage's runTimeoutSecs), then stops the job
# (stop_launchd_job.sh). The flag stays for the stopped daemon; the next one's
# boot clears it. A daemon not running is just unloaded. Exit 1, with its flag
# removed and the job left running, when the wait times out, Redis cannot be
# read or the stop fails. A flag it did not set (another stop is draining the
# daemon) it waits under and leaves.
#
# Every restart, stop and start, and every daemon left for later, is logged to
# stdout (the sync job's log, sync.log). Exit 1 when one failed; the flags this
# set are removed then.
set -uo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
LAUNCHCTL=${LAUNCHCTL:-launchctl}
REDIS_CLI=${REDIS_CLI:-redis-cli}
LABEL_PREFIX=${DAEMON_LABEL_PREFIX:-com.sc0red.agency-}
LAUNCH_AGENTS=${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}
STOP_JOB=${STOP_JOB:-$(dirname "$0")/stop_launchd_job.sh}

log() { printf '%s restart-daemons: %s\n' "$(date -u +%FT%TZ)" "$*"; }

mode=${1:-restart}
domain="gui/$(id -u)"
stopped_list="$RUNTIME/state/stopped-daemons"
status=0

loaded() { "$LAUNCHCTL" print "$domain/$LABEL_PREFIX$1" >/dev/null 2>&1; }

if [ "$mode" = start ]; then
  [ -f "$stopped_list" ] || exit 0
  for agent in $(sort -u "$stopped_list"); do
    label="$LABEL_PREFIX$agent"
    loaded "$agent" && continue
    if "$LAUNCHCTL" bootstrap "$domain" "$LAUNCH_AGENTS/$label.plist"; then
      log "started $agent ($label) on $(readlink "$RUNTIME/current")"
    else
      log "launchctl bootstrap $domain $LAUNCH_AGENTS/$label.plist failed; $agent is not running, the next sync starts it"
      status=1
    fi
  done
  [ "$status" = 0 ] && rm -f "$stopped_list"
  exit $status
fi

setting() { sed -n "s/^$1=//p" "$2" | tail -1; }
env_of() { echo "$RUNTIME/workspaces/$1/agent.env"; }
redis() { local url=$1; shift; "$REDIS_CLI" -u "$url" "$@" 2>&1; }
gate_of() { echo "agency:concurrency:$1"; }
lift() {
  local undone
  undone=$(redis "$(setting REDIS_URL "$(env_of "$1")")" DEL "$(gate_of "$1"):draining") \
    || log "$1: could not remove $(gate_of "$1"):draining ($undone)"
}

if [ "$mode" = drain-stop ]; then
  agent=${2:?usage: restart_stale_daemons.sh drain-stop <agent>}
  label="$LABEL_PREFIX$agent"
  pid=$("$LAUNCHCTL" print "$domain/$label" 2>/dev/null | awk '$1 == "pid" && $2 == "=" { print $3; exit }')
  # Not running (or not loaded): no run can be in flight.
  [ -n "$pid" ] || exec "$STOP_JOB" "$domain/$label"
  env_file=$(env_of "$agent")
  redis_url=$(setting REDIS_URL "$env_file" 2>/dev/null)
  permits=$(setting MAX_CONCURRENT_RUNS "$env_file" 2>/dev/null)
  gate=$(gate_of "$agent")
  if [ -z "$redis_url" ] || ! [[ "$permits" =~ ^[0-9]+$ ]]; then
    log "$agent (pid $pid) must stop, but $env_file has no REDIS_URL or MAX_CONCURRENT_RUNS; not stopped"
    exit 1
  fi
  set_flag=$(redis "$redis_url" SET "$gate:draining" 1 NX) || {
    log "$agent (pid $pid) must stop; cannot reach its Redis ($set_flag); not stopped"
    exit 1
  }
  ours=false
  [ "$set_flag" = OK ] && ours=true
  give_up() { [ "$ours" = true ] && lift "$agent"; log "$1; $agent (pid $pid) not stopped"; exit 1; }
  deadline=$((SECONDS + ${DRAIN_STOP_TIMEOUT_SECS:-11100}))
  said=""
  while :; do
    free=$(redis "$redis_url" LLEN "$gate")
    [[ "$free" =~ ^[0-9]+$ ]] || give_up "cannot read $agent's free slots ($free)"
    [ "$free" -ge "$permits" ] && break
    [ "$SECONDS" -ge "$deadline" ] && give_up "$((permits - free)) run(s) still in flight at the ${DRAIN_STOP_TIMEOUT_SECS:-11100}s limit"
    if [ "$said" != "$free" ]; then
      log "$agent (pid $pid) takes no new job; waiting for $((permits - free)) run(s) in flight to finish"
      said=$free
    fi
    sleep "${DRAIN_POLL_SECS:-5}"
  done
  "$STOP_JOB" "$domain/$label" || give_up "the stop failed"
  log "stopped $agent (pid $pid): no run in flight"
  exit 0
fi

current=$(readlink "$RUNTIME/current" 2>/dev/null) || exit 0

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
# slot free. 1: left alone (busy, already draining, Redis unreachable), no flag
# of ours left set, logged with $2, why it was wanted.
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

if [ "$mode" = stop ]; then
  drained=()
  for i in "${!names[@]}"; do
    if drain "${names[$i]}" "(pid ${pids[$i]}) must stop for a migration"; then
      drained+=("${names[$i]}")
    else
      for agent in ${drained[@]+"${drained[@]}"}; do lift "$agent"; done
      [ "$status" = 0 ] && exit 2
      exit $status
    fi
  done
  mkdir -p "$(dirname "$stopped_list")"
  for agent in ${drained[@]+"${drained[@]}"}; do
    echo "$agent" >> "$stopped_list"
    if "$STOP_JOB" "$domain/$LABEL_PREFIX$agent"; then
      log "stopped $agent for a migration"
    else
      log "$agent did not stop"
      status=1
    fi
  done
  exit $status
fi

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
