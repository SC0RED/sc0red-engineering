#!/usr/bin/env bash
# Make sure the team Mac's RAM volume for throwaway test Postgres is there.
#
#   test_database_volume.sh <volume name>
#
# Test clusters on the external SSD fail now and then with "Interrupted system
# call" (Agency#1144, neurobloom-backend#811), and the boot disk is not for
# scratch. So builders' runs put their clusters on one RAM volume, and run a
# copy of Postgres from it as well (one make in four failed reading an
# extension file from the SSD install). start_daemon.sh calls this for an
# agent whose agent.env names TEST_DATABASE_VOLUME; the volume lasts until a
# reboot and nothing detaches it.
#
# One volume: the daemons start together at login, so the whole of this runs
# under lockf(1), a lock the kernel drops when its holder exits. A volume that
# is mounted and marked ready is left alone. A setup that fails detaches the
# device it attached, so a retried start begins from nothing.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
VOLUMES=${TEST_DATABASE_VOLUME_ROOT:-/Volumes}
# 8 GiB: the two Postgres copies take 1.1 GiB before any cluster starts, and
# two suites at once (Agency and NeuroBloom) filled what 2 GiB left over
# (Agency#1317). A RAM volume uses memory only for what is written to it.
SIZE_MIB=${TEST_DATABASE_VOLUME_MIB:-8192}
OPT=${TEST_DATABASE_POSTGRES_OPT:-/usr/local/opt}
KEGS=${TEST_DATABASE_POSTGRES_KEGS:-postgresql@16 postgresql@17}
fail() { printf 'test-database-volume: %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" != --locked ]; then
  [ "$#" -eq 1 ] && [ -n "$1" ] || fail "usage: test_database_volume.sh <volume name>"
  exec lockf -t 120 "$RUNTIME/test-database-volume.lock" "$0" --locked "$1"
fi
name=$2
mount_point="$VOLUMES/$name"

mounted() { mount | grep -qF " on $mount_point ("; }

if mounted && [ -e "$mount_point/.ready" ]; then exit 0; fi

for keg in $KEGS; do
  [ -d "$OPT/$keg" ] || fail "no $OPT/$keg to copy (brew install $keg)"
done

device=
reclaim() { [ -z "$device" ] || hdiutil detach "$device" -force >/dev/null || printf 'test-database-volume: could not detach %s; detach it by hand\n' "$device" >&2; }
trap reclaim EXIT

if ! mounted; then
  device=$(hdiutil attach -nomount "ram://$((SIZE_MIB * 2048))" | awk '{print $1; exit}')
  [ -n "$device" ] || fail "hdiutil attached no RAM device"
  diskutil erasevolume APFS "$name" "$device" >/dev/null || fail "could not format $device as $name"
  mounted || fail "$device was formatted but $mount_point is not mounted"
fi

# Not ready, so no run is using it yet. Postgres finds its share and library
# directories from where its binaries are only when the copy keeps Homebrew's
# layout (Cellar/<keg>/<version>/bin); a flat copy still reads them from the
# SSD. So each keg goes to its Cellar place, the share and library directories
# the copy then names are filled from the ones the install names, and
# <volume>/<keg> links to the copy for agent.env to point at. The library
# directory is among them because the copy's bin is first on a run's PATH: a
# client that asks pg_config where libpq is (psycopg does) must find it there.
for keg in $KEGS; do
  [ -e "$mount_point/$keg" ] && continue
  source_dir=$(cd "$OPT/$keg" && pwd -P)
  copy="$mount_point/Cellar/$keg/$(basename "$source_dir")"
  rm -rf "$copy"
  mkdir -p "$(dirname "$copy")"
  cp -R "$source_dir" "$copy" || fail "could not copy $keg onto $mount_point"
  for kind in sharedir libdir pkglibdir; do
    from=$("$source_dir/bin/pg_config" "--$kind")
    to=$("$copy/bin/pg_config" "--$kind")
    case $to in "$mount_point"/*) ;; *) fail "the copy of $keg still names $to for its $kind" ;; esac
    mkdir -p "$(dirname "$to")"
    rm -rf "$to"
    cp -RL "$from" "$to" || fail "could not copy $keg's $kind onto $mount_point"
  done
  ln -s "Cellar/$keg/$(basename "$source_dir")" "$mount_point/$keg"
done
touch "$mount_point/.ready"
device=
printf 'test-database-volume: %s ready (%s MiB)\n' "$mount_point" "$SIZE_MIB"
