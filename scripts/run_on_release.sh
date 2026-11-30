#!/usr/bin/env bash
# Start a daemon on one release, its agency and agency-tools, for its whole life.
#
#   scripts/run_on_release.sh <command> [args...]
#
# The daemon's launchd job loads agent.env, then runs its command
# ($AGENCY_RUNTIME_DIR/current/agency/agency) through this. agent.env names
# AGENCY_TOOLS_ROOT, AGENCY_PYTHON_BINARY, AGENCY_CONTRACTS_DIR and the MCP
# server script under $AGENCY_RUNTIME_DIR/current. This resolves `current`
# once, at spawn, to the real release directory, rewrites every environment
# value and argument under `current` to the same path inside that release, and
# execs the command, so the pid is the daemon's. The daemon is that release's
# agency binary, and every tool process it spawns inherits the real paths: a
# sync that swaps `current` later changes nothing under it. A restart picks up
# the new release: each sync restarts a daemon left on an older one once it
# has no run in flight (scripts/restart_stale_daemons.sh), by the release this
# records in state/daemons/<agent>.
#
# team_db.sh runs Agency's provisioning through this too, with no
# AGENCY_WORKSPACE_DIR: it is not a daemon, so nothing is recorded.
#
# Releases are immutable and kept while current or previous, and for 7 days
# after they were last either (scripts/sync_agency_tools.sh), so restart a
# daemon within a week of its release leaving current and previous.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
current="$RUNTIME/current"

fail() { printf 'run-on-release: %s\n' "$*" >&2; exit 1; }

[ "$#" -gt 0 ] || fail "usage: run_on_release.sh <command> [args...]"
link=$(readlink "$current" 2>/dev/null) || fail "$current is not a release link; run make sync-tools"
release=$(cd "$RUNTIME" && cd "$link" && pwd -P) || fail "$current points at $link, which does not exist"
[ -f "$release/.complete" ] || fail "release $link is not complete"

for key in $(compgen -e); do
  value=${!key}
  case "$value" in
    "$current"/*) export "$key=$release/${value#"$current"/}" ;;
  esac
done
for key in AGENCY_TOOLS_ROOT AGENCY_PYTHON_BINARY AGENCY_CONTRACTS_DIR; do
  value=${!key:-}
  case "$value" in
    "$release"/*) ;;
    *) fail "$key is '$value', not a path under $current (agent.env)" ;;
  esac
done
[ -d "$AGENCY_TOOLS_ROOT" ] || fail "release $link has no $AGENCY_TOOLS_ROOT"
[ -x "$AGENCY_PYTHON_BINARY" ] || fail "release $link has no $AGENCY_PYTHON_BINARY"
[ -d "$AGENCY_CONTRACTS_DIR" ] || fail "release $link has no $AGENCY_CONTRACTS_DIR"

command=()
for arg in "$@"; do
  case "$arg" in
    "$current"/*) command+=("$release/${arg#"$current"/}") ;;
    *) command+=("$arg") ;;
  esac
done
[ -x "${command[0]}" ] || command -v "${command[0]}" >/dev/null || fail "release $link has no ${command[0]}"

# Record the release this daemon runs, under its pid (exec keeps this shell's),
# for scripts/restart_stale_daemons.sh. The agent is the workspace directory's
# name, as Agency derives its agent id.
if [ -n "${AGENCY_WORKSPACE_DIR:-}" ]; then
  agent=$(basename "$AGENCY_WORKSPACE_DIR")
  records="$RUNTIME/state/daemons"
  mkdir -p "$records" || fail "cannot create $records"
  printf 'pid=%s\nrelease=%s\n' "$$" "$link" > "$records/.$agent.$$" \
    && mv "$records/.$agent.$$" "$records/$agent" || fail "cannot record $agent's release in $records"
fi

exec "${command[@]}"
