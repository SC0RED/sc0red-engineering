#!/usr/bin/env bash
# Move each agency daemon onto the release `current` names, never cutting a run.
#
#   restart_stale_daemons.sh         restart each daemon on an older release
#   restart_stale_daemons.sh stop    stop every running daemon, once all are idle
#   restart_stale_daemons.sh start   start the daemons `stop` stopped
#   restart_stale_daemons.sh drain-stop <agent>
#                                    stop one daemon once it is idle, waiting
#                                    for its runs (make install-daemon)
#   restart_stale_daemons.sh drain-restart <agent>
#                                    the same wait, then `kickstart -k`
#                                    (test_daemon_survival.sh)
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
#     stale, and is restarted once it has no run in flight.
#
# "No run in flight" is the daemon's own drain test (Agency server.rs,
# queue/concurrency.rs): every one of its MAX_CONCURRENT_RUNS slots is back in
# its gate, the Redis list agency:concurrency:<agent>. First this sets the
# gate's draining flag, as the daemon's own stop does, so no worker takes a new
# job (a worker that already took a slot sees the flag and gives it back), then
# counts the free slots. All free: `launchctl kickstart -k`, whose SIGTERM finds
# nothing to drain; the new daemon's boot clears the flag and runs on `current`.
# A run in flight: the flag stays, so the daemon finishes the runs it has and
# takes no new job, and a later sync, finding every slot free, restarts it: at
# most its longest run plus one sync after the release. (Were the flag removed,
# a daemon with a full queue would take its next job seconds after each run
# and never be idle at the instant a sync looks: Agency#1147.) The restart
# sets the flag to `stale-restart` (Agency only tests that the key exists), so
# a later sync knows the flag as this script's own, kept from an earlier sync.
# A flag with any other value is another stop's (the daemon is already
# stopping) and is left alone. A daemon on `current` whose `stale-restart`
# flag is set (`current` moved back, or a migration stop that is no longer
# waiting) has the flag removed, or it would take no job again.
#
# `stop` is the box deploy's "stop every service" before a migration: the same
# drain test on every running daemon at once, under the same `stale-restart`
# flag. All idle: each is stopped (stop_launchd_job.sh), its name first
# written to state/stopped-daemons, and it exits 0. Any one busy: nothing is
# stopped and it exits 2, with every flag kept, so each daemon finishes the
# runs it has and takes no new job, and the first later sync that finds them
# all idle stops them. (Were the flags removed, the daemons would have to be
# idle all at the same instant by chance, and with full queues never are: a
# release with a migration is then never installed.) The sync runs no restart
# while its stop waits, and its restart at the end of any other sync is what
# takes a kept flag off a daemon on `current`. A daemon whose Redis cannot be
# reached or whose slots cannot be read counts as busy. One whose agent.env has no limits: exit 1, with the
# flags this call set removed. A stop that fails: exit 1. `start` bootstraps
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
# `drain-stop <agent>` is install-daemon's stop (`drain-restart` the same
# wait, then a restart): it sets the daemon's draining
# flag (so it takes no new job), waits until every slot is back, polling every
# DRAIN_POLL_SECS (default 5) for up to DRAIN_STOP_TIMEOUT_SECS (default 3 h
# 5 min, past the longest stage's runTimeoutSecs), then stops the job
# (stop_launchd_job.sh). The flag stays for the stopped daemon; the next one's
# boot clears it. A daemon not running is just unloaded (or started). Exit 1,
# with its flag removed and the job left running, when the wait times out,
# Redis cannot be read or answers anything but OK or nil to the flag, the stop
# fails, or this script is interrupted. A flag already set means another stop
# owns the daemon: this one exits 1 and changes nothing, since only the flag's
# owner keeps admission closed from its last slot count through its action.
# The one exception is a `stale-restart` flag, which can stand for a whole
# run: this takes it over (sets it to its own value, so no sync acts on it)
# and waits as it would under a flag it set.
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
# The draining flag's value while a daemon finishes its runs for this script:
# a stale daemon before its restart, any daemon before a migration stop.
PENDING=stale-restart
lift() {
  local undone
  undone=$(redis "$(setting REDIS_URL "$(env_of "$1")")" DEL "$(gate_of "$1"):draining") \
    || log "$1: could not remove $(gate_of "$1"):draining ($undone)"
}

# The drain protocol every stop and restart here uses (Agency server.rs,
# queue/concurrency.rs): the daemon's draining flag, so no worker takes a new
# job, then its free slots.
#
# limits <agent>: sets redis_url and permits from its agent.env; 1 when either
# is missing.
limits() {
  local env_file
  env_file=$(env_of "$1")
  redis_url=$(setting REDIS_URL "$env_file" 2>/dev/null)
  permits=$(setting MAX_CONCURRENT_RUNS "$env_file" 2>/dev/null)
  [ -n "$redis_url" ] && [[ "$permits" =~ ^[0-9]+$ ]] && return 0
  log "$1 $2, but $env_file has no REDIS_URL or MAX_CONCURRENT_RUNS"
  return 1
}
# raise_flag <agent> <why> [value]: 0, set by this call; 2, already set; 1,
# Redis unreachable or any other reply (redis-cli exits 0 on an error reply
# such as MISCONF), logged.
raise_flag() {
  local reply
  reply=$(redis "$redis_url" SET "$(gate_of "$1"):draining" "${3:-1}" NX) || {
    log "$1 $2; cannot reach its Redis ($reply)"
    return 1
  }
  case "$reply" in
    OK) return 0 ;;
    "") return 2 ;;
  esac
  log "$1 $2; its Redis answered '$reply' to the draining flag"
  return 1
}
# flag_pending <agent>: the flag already set is a stale restart's.
flag_pending() { [ "$(redis "$redis_url" GET "$(gate_of "$1"):draining")" = "$PENDING" ]; }
# free_slots <agent> <why>: the count on stdout; 1 when unreadable, logged on
# stderr (stdout is the count; the sync's log takes both).
free_slots() {
  local free
  free=$(redis "$redis_url" LLEN "$(gate_of "$1")")
  [[ "$free" =~ ^[0-9]+$ ]] && { echo "$free"; return 0; }
  log "$1 $2; cannot read its free slots ($free)" >&2
  return 1
}

if [ "$mode" = drain-stop ] || [ "$mode" = drain-restart ]; then
  agent=${2:?usage: restart_stale_daemons.sh drain-stop|drain-restart <agent>}
  label="$LABEL_PREFIX$agent"
  if [ "$mode" = drain-stop ]; then verb=stop; else verb=restart; fi
  act() {
    if [ "$verb" = stop ]; then "$STOP_JOB" "$domain/$label"; else "$LAUNCHCTL" kickstart -k "$domain/$label"; fi
  }
  pid=$("$LAUNCHCTL" print "$domain/$label" 2>/dev/null | awk '$1 == "pid" && $2 == "=" { print $3; exit }')
  # Not running (or not loaded): no run can be in flight.
  if [ -z "$pid" ]; then act; exit $?; fi
  why="(pid $pid) must $verb"
  limits "$agent" "$why" || exit 1
  flagged=0
  raise_flag "$agent" "$why" || flagged=$?
  if [ "$flagged" = 2 ]; then
    if ! flag_pending "$agent"; then
      log "$agent $why, but another stop is draining it; not ${verb/stop/stopp}ed"
      exit 1
    fi
    # A sync's pending restart: the flag becomes this stop's own.
    reply=$(redis "$redis_url" SET "$(gate_of "$agent"):draining" 1)
    if [ "$reply" != OK ]; then
      log "$agent $why; its Redis answered '$reply' to the draining flag"
      exit 1
    fi
    log "$agent $why; took over the draining flag of its pending restart"
    flagged=0
  fi
  [ "$flagged" = 0 ] || exit 1
  # The flag this set is removed whenever the daemon is left running: a
  # timeout, a failure, or this script interrupted mid-wait.
  give_up() {
    trap - INT TERM HUP
    lift "$agent"
    log "$1; $agent (pid $pid) not ${verb/stop/stopp}ed"
    exit 1
  }
  trap 'give_up "interrupted"' INT TERM HUP
  limit=${DRAIN_STOP_TIMEOUT_SECS:-11100}
  deadline=$((SECONDS + limit))
  said=""
  while :; do
    free=$(free_slots "$agent" "$why") || give_up "cannot read its free slots"
    [ "$free" -ge "$permits" ] && break
    [ "$SECONDS" -ge "$deadline" ] && give_up "$((permits - free)) run(s) still in flight at the ${limit}s limit"
    if [ "$said" != "$free" ]; then
      log "$agent (pid $pid) takes no new job; waiting for $((permits - free)) run(s) in flight to finish"
      said=$free
    fi
    sleep "${DRAIN_POLL_SECS:-5}"
  done
  act || give_up "the $verb failed"
  trap - INT TERM HUP
  # The flag stays for the stopping daemon; the next one's boot clears it.
  log "${verb/stop/stopp}ed $agent (pid $pid): no run in flight"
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
# slot free. 1: left alone (busy, another stop's flag, Redis unreachable),
# logged with $2, why it was wanted. pending is 1 when the flag is this
# script's own from an earlier sync, not set by this call; raised is 1 when
# this call set it.
#
# The flag stays on a busy daemon, so it takes no new job and a later sync
# restarts or stops it.
drain() {
  local agent=$1 why=$2 flagged=0 free
  pending=0 raised=0
  limits "$agent" "$why" || { status=1; return 1; }
  raise_flag "$agent" "$why" "$PENDING" || flagged=$?
  if [ "$flagged" = 2 ]; then
    if ! flag_pending "$agent"; then
      log "$agent $why, but it is already draining; left alone"
      return 1
    fi
    pending=1
    flagged=0
  fi
  [ "$flagged" = 0 ] || { log "$agent: try again on a later sync"; return 1; }
  [ "$pending" = 1 ] || raised=1
  if free=$(free_slots "$agent" "$why") && [ "$free" -ge "$permits" ]; then
    return 0
  fi
  if [ -n "$free" ]; then
    if [ "$mode" = restart ]; then
      log "$agent $why; it takes no new job and restarts when its $((permits - free)) run(s) in flight end"
    else
      log "$agent $why; it takes no new job and stops on a later sync, when its $((permits - free)) run(s) in flight have ended"
    fi
    return 1
  fi
  # Its slots cannot be read. A stop keeps the flag, like any other it waits
  # under; a restart is called off, and a later sync tries it again.
  [ "$mode" = stop ] || lift "$agent"
  return 1
}

if [ "$mode" = stop ]; then
  # drained: every daemon found idle. flagged: those whose flag this call
  # set. Every daemon is flagged before any is waited for, so they all finish
  # their runs at once.
  drained=() flagged=() waiting=0
  for i in "${!names[@]}"; do
    if drain "${names[$i]}" "(pid ${pids[$i]}) must stop for a migration"; then
      drained+=("${names[$i]}")
    else
      waiting=1
    fi
    [ "$raised" = 1 ] && flagged+=("${names[$i]}")
  done
  if [ "$status" != 0 ]; then
    for agent in ${flagged[@]+"${flagged[@]}"}; do lift "$agent"; done
    exit $status
  fi
  [ "$waiting" = 0 ] || exit 2
  mkdir -p "$(dirname "$stopped_list")"
  for agent in ${drained[@]+"${drained[@]}"}; do
    echo "$agent" >> "$stopped_list"
    if "$STOP_JOB" "$domain/$LABEL_PREFIX$agent"; then
      log "stopped $agent for a migration"
    else
      # Still running: lift the flag this set, or it takes no job until it
      # next restarts.
      case " ${flagged[*]-} " in *" $agent "*) lift "$agent" ;; esac
      log "$agent did not stop"
      status=1
    fi
  done
  exit $status
fi

for i in "${!names[@]}"; do
  agent=${names[$i]} pid=${pids[$i]} was=${wases[$i]}
  if [ -z "$was" ]; then
    # On `current` under a flag an earlier sync kept (`current` moved back,
    # or a migration stop that is no longer waiting): it would keep the
    # daemon from every job.
    redis_url=$(setting REDIS_URL "$(env_of "$agent")" 2>/dev/null)
    if [ -n "$redis_url" ] && flag_pending "$agent"; then
      lift "$agent"
      log "$agent (pid $pid) is on $current again; nothing waits for its runs to end any more, so its draining flag is off and it takes jobs again"
    fi
    continue
  fi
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
