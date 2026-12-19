#!/usr/bin/env bash
# Start one agent's agency daemon: the launchd job's command.
#
#   start_daemon.sh <agent>
#
# Loads the installed workspace's agent.env, puts the 1Password service
# account's token (the login-keychain item agent.env names in
# OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM) in the environment for Agency's
# SecretManager, and execs the agency binary of the release `current` names
# through run_on_release.sh, so the job's pid is the daemon's. `make install-daemon`
# installs this beside run_on_release.sh; launchd runs that copy.
#
# The login keychain is locked from a reboot until the owner logs in; until
# then this exits 1 and launchd retries it every ThrottleInterval.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
fail() { printf 'start-daemon: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 1 ] || fail "usage: start_daemon.sh <agent>"
agent=$1
env_file="$RUNTIME/workspaces/$agent/agent.env"
[ -f "$env_file" ] || fail "$env_file is missing; run make install-daemon AGENT=$agent"

set -a
# shellcheck source=/dev/null
. "$env_file"
set +a

OP_SERVICE_ACCOUNT_TOKEN=$(security find-generic-password -s "$OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM" -w 2>/dev/null) \
  || fail "no login-keychain item $OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM (keychain locked until login, or item missing)"
export OP_SERVICE_ACCOUNT_TOKEN
# op probes the 1Password desktop app's group container on every call, even
# with a service account token; macOS blocks that read for a background
# process, so op hangs. This turns the probe off.
export OP_LOAD_DESKTOP_APP_SETTINGS=false

# A builder's runs put throwaway test Postgres on a RAM volume (agent.env names
# it); it must be there before a run can start.
if [ -n "${TEST_DATABASE_VOLUME:-}" ]; then
  "$RUNTIME/bin/test_database_volume.sh" "$TEST_DATABASE_VOLUME" || fail "no test database volume $TEST_DATABASE_VOLUME"
  mkdir -p -m 0700 "$WITH_TEST_DATABASE_ROOT" || fail "could not make $WITH_TEST_DATABASE_ROOT"
  # A wrapper that finds Postgres by PATH starts the copy too.
  export PATH="$WITH_TEST_DATABASE_SEARCH:$PATH"
fi

printf 'start-daemon: %s starting %s on port %s on release %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$agent" "$PORT" "$(readlink "$RUNTIME/current")"
exec "$RUNTIME/bin/run_on_release.sh" "$RUNTIME/current/agency/agency"
