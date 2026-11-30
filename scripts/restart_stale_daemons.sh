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
# Every restart, and every daemon left for later, is logged to stdout (the sync
# job's log, sync.log). Exit 1 when a restart failed; the flag is removed then.
set -uo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
LAUNCHCTL=${LAUNCHCTL:-launchctl}
REDIS_CLI=${REDIS_CLI:-redis-cli}
LABEL_PREFIX=${DAEMON_LABEL_PREFIX:-com.sc0red.agency-}

log() { printf '%s restart-daemons: %s\n' "$(date -u +%FT%TZ)" "$*"; }

current=$(readlink "$RUNTIME/current" 2>/dev/null) || exit 0
domain="gui/$(id -u)"
status=0

setting() { sed -n "s/^$1=//p" "$2" | tail -1; }
redis() { "$REDIS_CLI" -u "$redis_url" "$@" 2>&1; }

for env_file in "$RUNTIME"/workspaces/*/agent.env; do
  [ -f "$env_file" ] || continue
  grep -q '^PORT=' "$env_file" || continue
  agent=$(basename "$(dirname "$env_file")")
  label="$LABEL_PREFIX$agent"

  pid=$("$LAUNCHCTL" print "$domain/$label" 2>/dev/null | awk '$1 == "pid" && $2 == "=" { print $3; exit }')
  # Not loaded, or not running: launchd starts it on `current` when it does.
  [ -n "$pid" ] || continue

  record="$RUNTIME/state/daemons/$agent"
  recorded_pid=$(setting pid "$record" 2>/dev/null)
  recorded_release=$(setting release "$record" 2>/dev/null)
  if [ "$recorded_pid" = "$pid" ]; then
    [ "$recorded_release" = "$current" ] && continue
    was=$recorded_release
  else
    was="an unrecorded release"
  fi

  redis_url=$(setting REDIS_URL "$env_file")
  permits=$(setting MAX_CONCURRENT_RUNS "$env_file")
  gate="agency:concurrency:$agent"
  if [ -z "$redis_url" ] || ! [[ "$permits" =~ ^[0-9]+$ ]]; then
    log "$agent (pid $pid) is on $was, not $current, but $env_file has no REDIS_URL or MAX_CONCURRENT_RUNS; not restarted"
    status=1
    continue
  fi

  set_flag=$(redis SET "$gate:draining" 1 NX) || {
    log "$agent (pid $pid) is on $was, not $current; cannot reach its Redis ($set_flag); restart on a later sync"
    continue
  }
  if [ "$set_flag" != "OK" ]; then
    log "$agent (pid $pid) is already draining; left alone"
    continue
  fi

  free=$(redis LLEN "$gate")
  if [[ "$free" =~ ^[0-9]+$ ]] && [ "$free" -ge "$permits" ]; then
    if "$LAUNCHCTL" kickstart -k "$domain/$label"; then
      log "restarted $agent ($label, pid $pid) from $was onto $current: no run in flight"
    else
      redis DEL "$gate:draining" >/dev/null
      log "$agent (pid $pid) is on $was, not $current; launchctl kickstart -k $domain/$label failed"
      status=1
    fi
  else
    undone=$(redis DEL "$gate:draining") || log "$agent: could not remove $gate:draining ($undone)"
    if [[ "$free" =~ ^[0-9]+$ ]]; then
      log "$agent (pid $pid) is on $was, not $current; $((permits - free)) run(s) in flight, restart on a later sync"
    else
      log "$agent (pid $pid) is on $was, not $current; cannot read its free slots ($free); restart on a later sync"
    fi
  fi
done
exit $status
