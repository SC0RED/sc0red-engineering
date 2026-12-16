#!/usr/bin/env bash
# Install, on this Mac, the Agency and agency-tools the box is running: the
# matched set of the newest successful "Deploy Agency runtime" run on
# SC0RED/Agency.
#
#   Run by launchd only (com.sc0red.agency-tools-sync: every 10 minutes and at
#   load). `make sync-tools` kickstarts that job. launchd never starts a job
#   while its previous run is alive, and a sync also holds state/sync.lock (a
#   symlink naming its pid, made atomically) for its whole run: a second sync,
#   however it was started, logs the holder and exits 0 while an Agency build
#   (minutes long) is in progress. A lock whose pid is no longer a sync is
#   taken over.
#
# That run's agency-binary artifact carries build.info (sha: the Agency commit
# the box runs; at_sha: the agency-tools commit it installed; wa_sha: the
# winston-agency commit it deployed) and contracts.tar (the runtime's
# contracts agency-tools reads). Its binary is the box's Linux
# build, so Agency is built here, for this Mac, from that same commit. A run
# that failed is never picked, so a deploy the box restored is never
# installed here.
#
# Layout under $AGENCY_RUNTIME_DIR (default /Volumes/SSD/agency-runtime):
#   agency-tools.git/          bare clone of SC0RED/agency-tools
#   agency.git/                bare clone of SC0RED/Agency
#   agency-src/                its one worktree, checked out at each build's sha
#   agency-target/             cargo's build cache (CARGO_TARGET_DIR), deleted
#                              once it outgrows AGENCY_TARGET_CAP_MB
#   releases/<agency_sha12>-<at_sha12>/agency-tools/   detached worktree + .venv
#   releases/<...>/agency/     agency (release build), the Agency scripts that
#                              go with it, and build.info
#   releases/<...>/contracts/  the run's contracts
#   releases/<...>/.complete   written last; a release with it is never changed
#   current -> releases/<...>  swapped atomically once the release is verified
#   state/                     run id installed, previous release,
#                              deployed: the installed run's three commits,
#                              in-use/<name>: when each release was last in use,
#                              and provisioned: the migration manifest of the
#                              team database's last finished provisioning
#
# Releases are immutable. Each is built in releases/.build.*, marked complete,
# then renamed into place, so a release under releases/<name> is always whole
# and an existing one is reused, never rebuilt. A release is deleted only when
# it is neither current nor previous and both its build and its last time in
# use (current or previous) are over 7 days ago.
#
# A daemon never reads `current` after it starts: scripts/run_on_release.sh
# resolves it once, at spawn, to the real release path. So every sync ends by
# running scripts/restart_stale_daemons.sh, which restarts each daemon on an
# older release once it has no run in flight.
#
# state/deployed is what the box runs, as `key=value` lines: run (the deploy
# run's id), sha (Agency), wa_sha (winston-agency) and at_sha (agency-tools),
# all from that one run's build.info. The board reads it to tell which merged
# changes are deployed. It is not in the release, because a deploy that changes
# only winston-agency installs the same release again: the record is rewritten
# for every newly installed run, and the release is not.
#
# Migrations: a daemon verifies its database at boot and never migrates it.
# Before swapping in a release whose migration manifest (its agency's
# `migration-manifest`) is not state/provisioned, the manifest of the last
# provisioning that finished, the sync does what a deploy does on the box: it
# stops every daemon once all are idle (restart_stale_daemons.sh stop),
# provisions the database with the new release (team_db.sh <release>), records
# its manifest, and only then swaps; the stopped daemons start on the new
# `current` when the sync ends (restart_stale_daemons.sh start). A fresh
# install has no record, so its first release provisions the database. A run
# in flight leaves `current` as it was, with every daemon told to take no new
# job, and the first later sync that finds them all idle goes on. A failed
# provisioning, even one that failed after migrating, records nothing and exits
# 1 with `current` as it was; the daemons start again on it, and the next sync
# provisions again.
#
# Nothing here is copied by hand: the tools are a git worktree at the exact
# sha, the Python env is `uv sync --frozen` from its uv.lock (non-editable, so
# the env holds no path into the build directory), Agency is `cargo build
# --release --locked` at the run's sha (as the deploy builds it), and the
# contracts are the run's own, checked against its SHA256SUMS. If any step
# before the swap fails, or the release does not import, `current` is left as
# it was and the script exits 1. A failure after the swap (recording the run
# id, pruning) exits 1 with the new release already current and whole.
set -euo pipefail
umask 022

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
AGENCY_REPO=${AGENCY_REPO:-SC0RED/Agency}
DEPLOY_WORKFLOW=${DEPLOY_WORKFLOW:-deploy-runtime.yml}
TOOLS_REMOTE=${AGENCY_TOOLS_REMOTE:-https://github.com/SC0RED/agency-tools.git}
AGENCY_REMOTE=${AGENCY_REMOTE:-https://github.com/$AGENCY_REPO.git}
VERIFY_MODULES=${SYNC_VERIFY_MODULES:-agency_tools.board.sweep agency_tools.scarlett.post_review}
# What a daemon needs of Agency beside its binary: the MCP server its runs
# start, and the database provisioning team_db.sh runs.
AGENCY_SCRIPTS="agency_mcp_server.py provision_database.sh lifecycle_provision.sql"
# A build cache past this is deleted after the build; the next starts clean.
TARGET_CAP_MB=${AGENCY_TARGET_CAP_MB:-10240}
KEEP_DAYS=7
RESTART_DAEMONS=${RESTART_DAEMONS:-$(dirname "$0")/restart_stale_daemons.sh}
TEAM_DB=${TEAM_DB:-$(dirname "$0")/team_db.sh}
GH=${GH:-gh}
UV=${UV:-uv}
CARGO=${CARGO:-cargo}
export UV_CACHE_DIR=${UV_CACHE_DIR:-/Volumes/SSD/.uv-cache}

log() { printf '%s sync-agency-tools: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "$*; current left as it was"; exit 1; }

releases="$RUNTIME/releases"
bare="$RUNTIME/agency-tools.git"
agency_bare="$RUNTIME/agency.git"
agency_src="$RUNTIME/agency-src"
agency_target="$RUNTIME/agency-target"
mkdir -p "$releases" "$RUNTIME/state"

# One sync at a time: the lock is a symlink to the holder's pid, which `ln -s`
# creates or refuses atomically.
lock="$RUNTIME/state/sync.lock"
syncing() { ps -o command= -p "$1" 2>/dev/null | grep -q sync_agency_tools; }
if ! ln -s "$$" "$lock" 2>/dev/null; then
  holder=$(readlink "$lock" 2>/dev/null || true)
  if [ -n "$holder" ] && syncing "$holder"; then
    log "sync $holder is still running (an Agency build takes minutes); this one exits"
    exit 0
  fi
  log "taking over the lock of sync ${holder:-?}, which is no longer running"
  rm -f "$lock"
  ln -s "$$" "$lock" 2>/dev/null || { log "another sync took the lock first; this one exits"; exit 0; }
fi

work=""
# 1 once this sync's migration stop found a run in flight and left the daemons
# finishing their runs for a later sync.
stop_waiting=0

# However this sync ends (installed, already installed, or refused with
# `current` unchanged): start any daemon stopped for a migration, on whatever
# `current` now is, then move each daemon still on an older release onto
# `current` once it has no run in flight. A busy daemon is retried by the next
# sync, so it never stays behind. That restart also lets a daemon on `current`
# take jobs again when an earlier sync's migration stop left it finishing its
# runs, so it is not run by a sync whose own stop is still waiting. A failed
# start or restart makes the sync exit 1. The lock goes last.
finish() {
  local status=$?
  [ -n "$work" ] && rm -rf "$work"
  "$RESTART_DAEMONS" start || status=1
  [ "$stop_waiting" = 1 ] || "$RESTART_DAEMONS" || status=1
  rm -f "$lock"
  exit "$status"
}
trap finish EXIT

# A build left by a run that died. Only the lock holder gets here, so any
# .build.* here is abandoned.
for stale in "$releases"/.build.*; do
  [ -e "$stale" ] || continue
  rm -rf "$stale"
  log "removed abandoned $(basename "$stale")"
done
[ -d "$bare" ] && git -C "$bare" worktree prune

work=$(mktemp -d "$releases/.build.XXXXXX")

complete() { [ -f "$1/.complete" ]; }

# A release imports as the daemons load it: its python, the tools root on
# PYTHONPATH, its contracts, from a neutral directory.
verify() {
  local dir=$1 module
  for module in $VERIFY_MODULES; do
    (cd "$work" && PYTHONPATH="$dir/agency-tools" AGENCY_CONTRACTS_DIR="$dir/contracts" \
      "$dir/agency-tools/.venv/bin/python" -c "import $module") || return 1
  done
}

# The box's matched set: the newest successful deploy run.
run_id=$("$GH" run list -R "$AGENCY_REPO" --workflow "$DEPLOY_WORKFLOW" --status success \
  --limit 1 --json databaseId --jq '.[0].databaseId // empty') || die "cannot list $AGENCY_REPO deploy runs"
[ -n "$run_id" ] || die "no successful $DEPLOY_WORKFLOW run on $AGENCY_REPO"

# A current release from before the sync built Agency (no agency/ in it) is
# not installed yet, even for the same run: it is built in the new layout.
installed_run=$(cat "$RUNTIME/state/run-id" 2>/dev/null || true)
if [ "$run_id" = "$installed_run" ] && complete "$RUNTIME/current" && [ -x "$RUNTIME/current/agency/agency" ]; then
  log "run $run_id already installed ($(readlink "$RUNTIME/current"))"
  exit 0
fi

artifact="$work/artifact"
"$GH" run download "$run_id" -R "$AGENCY_REPO" -n agency-binary -D "$artifact" >/dev/null \
  || die "cannot download run $run_id's agency-binary artifact"
for file in build.info contracts.tar SHA256SUMS; do
  [ -f "$artifact/$file" ] || die "run $run_id's artifact has no $file"
done
# Exactly one SHA256SUMS line per file, each checked against that file.
: > "$work/sums"
for file in build.info contracts.tar; do
  lines=$(grep -E '^[0-9a-f]{64}  ' "$artifact/SHA256SUMS" | awk -v f="$file" 'NF == 2 && $2 == f' || true)
  [ -n "$lines" ] && [ "$(printf '%s\n' "$lines" | wc -l | tr -d ' ')" = 1 ] \
    || die "run $run_id's SHA256SUMS does not list $file exactly once"
  printf '%s\n' "$lines" >> "$work/sums"
done
(cd "$artifact" && shasum -a 256 -c --status "$work/sums") \
  || die "run $run_id's build.info or contracts.tar does not match its SHA256SUMS"

info() { sed -n "s/^$1=//p" "$artifact/build.info" | head -1; }
at_sha=$(info at_sha)
agency_sha=$(info sha)
wa_sha=$(info wa_sha)
[[ "$at_sha" =~ ^[0-9a-f]{40}$ ]] || die "run $run_id's build.info has no agency-tools sha (at_sha=$at_sha)"
[[ "$agency_sha" =~ ^[0-9a-f]{40}$ ]] || die "run $run_id's build.info has no Agency sha (sha=$agency_sha)"
[[ "$wa_sha" =~ ^[0-9a-f]{40}$ ]] || die "run $run_id's build.info has no winston-agency sha (wa_sha=$wa_sha)"

name="${agency_sha:0:12}-${at_sha:0:12}"
release="$releases/$name"
current_rel=$(readlink "$RUNTIME/current" 2>/dev/null || true)
previous_rel=$(cat "$RUNTIME/state/previous" 2>/dev/null || true)

git_() { git -c core.hooksPath=/dev/null -c credential.helper= -c "credential.helper=!$GH auth git-credential" "$@"; }

# Agency at the run's sha, built for this Mac, into $1: the binary, its
# scripts and build.info. The source
# worktree and cargo's cache are kept between builds, so a build recompiles
# only what changed; the cache is deleted once it outgrows TARGET_CAP_MB.
build_agency() {
  local dest=$1 script size_mb cargo_path
  [ -d "$agency_bare" ] || git_ clone --quiet --bare "$AGENCY_REMOTE" "$agency_bare" || die "cannot clone $AGENCY_REMOTE"
  git_ -C "$agency_bare" fetch --quiet origin "$agency_sha" || die "cannot fetch Agency $agency_sha"
  if [ ! -e "$agency_src/.git" ]; then
    rm -rf "$agency_src"
    git -C "$agency_bare" worktree prune
    git -C "$agency_bare" worktree add --quiet --detach "$agency_src" "$agency_sha" || die "cannot check out Agency $agency_sha"
  fi
  git -C "$agency_src" checkout --quiet --force --detach "$agency_sha" && git -C "$agency_src" clean -qffdx \
    || die "cannot check out Agency $agency_sha"
  # Only rustup's cargo honours Agency's rust-toolchain.toml; another cargo
  # earlier on PATH (Homebrew's, in /usr/local/bin) builds with whatever it is.
  cargo_path=$(command -v "$CARGO") || die "no $CARGO on PATH"
  [ -x "$(dirname "$cargo_path")/rustup" ] \
    || die "$cargo_path is not rustup's cargo, so Agency's rust-toolchain.toml would be ignored"
  (cd "$agency_src" && CARGO_TARGET_DIR="$agency_target" "$CARGO" build --quiet --release --locked --bin agency) \
    || die "cargo build failed for Agency $agency_sha"
  mkdir -p "$dest/scripts"
  install -m 0755 "$agency_target/release/agency" "$dest/agency" || die "cargo build left no agency for $agency_sha"
  for script in $AGENCY_SCRIPTS; do
    install -m 0644 "$agency_src/scripts/$script" "$dest/scripts/" || die "Agency $agency_sha has no scripts/$script"
  done
  chmod 0755 "$dest/scripts/provision_database.sh"
  printf 'sha=%s\n' "$agency_sha" > "$dest/build.info"
  size_mb=$(( $(du -sk "$agency_target" | cut -f1) / 1024 ))
  if [ "$size_mb" -gt "$TARGET_CAP_MB" ]; then
    rm -rf "$agency_target"
    log "deleted the Agency build cache ($size_mb MB, over $TARGET_CAP_MB MB); the next build starts clean"
  fi
  log "built Agency $agency_sha for this Mac"
}

if complete "$release"; then
  log "reusing release $name"
else
  if [ -e "$release" ]; then
    # Not marked complete: never a release this script finished. Remove it
    # unless something points at it.
    case "releases/$name" in
      "$current_rel" | "$previous_rel") die "release $name is current or previous but not complete" ;;
    esac
    rm -rf "$release"
  fi
  [ -d "$bare" ] || git_ clone --quiet --bare "$TOOLS_REMOTE" "$bare" || die "cannot clone $TOOLS_REMOTE"
  git_ -C "$bare" fetch --quiet origin "$at_sha" || die "cannot fetch agency-tools $at_sha"

  build="$work/release"
  mkdir "$build"
  git_ -C "$bare" worktree add --quiet --detach "$build/agency-tools" "$at_sha" \
    || die "cannot check out agency-tools $at_sha"
  tar -xf "$artifact/contracts.tar" -C "$build" || die "cannot unpack run $run_id's contracts"
  [ -d "$build/contracts" ] || die "run $run_id's contracts.tar has no contracts/"
  (cd "$build/agency-tools" && "$UV" sync --quiet --frozen --no-dev --no-editable) \
    || die "uv sync --frozen failed for agency-tools $at_sha"
  [ -x "$build/agency-tools/.venv/bin/python" ] || die "uv sync left no .venv/bin/python for $at_sha"
  verify "$build" || die "release $name cannot import one of: $VERIFY_MODULES"
  build_agency "$build/agency"
  chmod -R a+rX "$build"
  printf 'run=%s\nat_sha=%s\nsha=%s\n' "$run_id" "$at_sha" "$agency_sha" > "$build/.complete"
  mv "$build" "$release" || die "cannot move release $name into place"
  git -C "$bare" worktree repair "$release/agency-tools" >/dev/null 2>&1 || true
  log "built release $name"
fi

# Check the release in place, whether just built or reused, before it goes live.
head=$(git -C "$release/agency-tools" rev-parse HEAD 2>/dev/null || true)
[ "$head" = "$at_sha" ] || die "release $name is at '$head', not $at_sha"
verify "$release" || die "release $name cannot import one of: $VERIFY_MODULES"
[ "$(cat "$release/agency/build.info" 2>/dev/null)" = "sha=$agency_sha" ] && [ -x "$release/agency/agency" ] \
  || die "release $name has no agency built from $agency_sha"

# A release's retention runs from the last time it was in use (current or
# previous), not from its build: a daemon started on an old build keeps it for
# $KEEP_DAYS days after it stops being current or previous. state/in-use/<name>
# is touched for every release in use just before the swap, so an
# interrupted swap never leaves one unprotected.
mark_in_use() {
  local rel
  mkdir -p "$RUNTIME/state/in-use"
  for rel in "$@"; do
    [ -n "$rel" ] && touch "$RUNTIME/state/in-use/${rel#releases/}"
  done
  return 0
}

# The team database is provisioned for the release before it goes live, with
# every daemon stopped, as a deploy does on the box, unless the last
# provisioning that finished was for the same migrations.
if [ "$current_rel" != "releases/$name" ]; then
  manifest=$("$release/agency/agency" migration-manifest) || die "release $name's agency cannot print its migration manifest"
  if [ "$manifest" != "$(cat "$RUNTIME/state/provisioned" 2>/dev/null)" ]; then
    log "the team database is not provisioned for release $name's migrations; stopping the daemons to provision it"
    stopped=0
    "$RESTART_DAEMONS" stop || stopped=$?
    if [ "$stopped" = 2 ]; then
      log "a daemon has a run in flight; current left as it was until every daemon is idle (a later sync)"
      stop_waiting=1
      exit 0
    fi
    [ "$stopped" = 0 ] || die "the daemons did not all stop for the migration"
    "$TEAM_DB" "$release" || die "provisioning the team database for release $name failed (the daemons start again on ${current_rel:-nothing})"
    mkdir -p "$RUNTIME/state"
    printf '%s\n' "$manifest" > "$RUNTIME/state/provisioned.new"
    mv "$RUNTIME/state/provisioned.new" "$RUNTIME/state/provisioned"
    log "migrated and provisioned the team database for release $name"
  fi
fi

# Swap: previous is written first, then one rename of a symlink, so a reader
# sees the old release or the new, and the old current is protected before
# it stops being current.
if [ "$current_rel" != "releases/$name" ]; then
  mark_in_use "$previous_rel" "$current_rel" "releases/$name"
  if [ -n "$current_rel" ]; then
    echo "$current_rel" > "$RUNTIME/state/previous.new"
    mv "$RUNTIME/state/previous.new" "$RUNTIME/state/previous"
    previous_rel=$current_rel
  fi
  ln -sfn "releases/$name" "$RUNTIME/.current.new"
  python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$RUNTIME/.current.new" "$RUNTIME/current"
  log "installed run $run_id: agency-tools $at_sha, Agency $agency_sha (was ${current_rel:-nothing})"
else
  log "run $run_id is release $name, already current"
fi
# The run's three commits, then its id: a sync that dies between the two finds
# the run not yet installed and writes both again.
printf 'run=%s\nsha=%s\nwa_sha=%s\nat_sha=%s\n' "$run_id" "$agency_sha" "$wa_sha" "$at_sha" > "$RUNTIME/state/deployed.new"
mv "$RUNTIME/state/deployed.new" "$RUNTIME/state/deployed"
echo "$run_id" > "$RUNTIME/state/run-id"

# Delete a release only when it is neither current nor previous, and neither
# its build nor its last time in use is within $KEEP_DAYS days. A directory
# without .complete was never a finished release and goes now.
keep_minutes=$((KEEP_DAYS * 24 * 60))
recent() { [ -e "$1" ] && [ -z "$(find "$1" -mmin +$keep_minutes)" ]; }
for old in "$releases"/*; do
  [ -d "$old" ] || continue
  base=$(basename "$old")
  rel="releases/$base"
  case "$rel" in "releases/$name" | "$previous_rel") continue ;; esac
  if complete "$old" && { recent "$old/.complete" || recent "$RUNTIME/state/in-use/$base"; }; then
    continue
  fi
  rm -f "$RUNTIME/state/in-use/$base"
  git -C "$bare" worktree remove --force "$old/agency-tools" 2>/dev/null || true
  rm -rf "$old"
  log "removed $rel"
done
[ -d "$bare" ] && git -C "$bare" worktree prune
exit 0
