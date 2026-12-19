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
# One volume: the daemons start together at login, so the check and the
# attach are under one lock. A volume that is mounted and marked ready is
# left alone.
set -euo pipefail

RUNTIME=${AGENCY_RUNTIME_DIR:-/Volumes/SSD/agency-runtime}
VOLUMES=${TEST_DATABASE_VOLUME_ROOT:-/Volumes}
SIZE_MIB=${TEST_DATABASE_VOLUME_MIB:-2048}
OPT=${TEST_DATABASE_POSTGRES_OPT:-/usr/local/opt}
KEGS=${TEST_DATABASE_POSTGRES_KEGS:-postgresql@16 postgresql@17}
fail() { printf 'test-database-volume: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 1 ] && [ -n "$1" ] || fail "usage: test_database_volume.sh <volume name>"
name=$1
mount_point="$VOLUMES/$name"
lock="$RUNTIME/test-database-volume.lock"

mounted() { mount | grep -qF " on $mount_point ("; }

# The lock is a directory holding its owner's pid: mkdir is atomic, and a lock
# whose owner is gone (a start killed mid-way) is taken over.
held=
for _ in $(seq 1 120); do
  if mkdir "$lock" 2>/dev/null; then held=1; break; fi
  holder=$(cat "$lock/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; then
    rm -f "$lock/pid"; rmdir "$lock" 2>/dev/null || true
    continue
  fi
  sleep 1
done
[ -n "$held" ] || fail "another start has held $lock for two minutes"
trap 'rm -f "$lock/pid"; rmdir "$lock"' EXIT
echo $$ > "$lock/pid"

if mounted && [ -e "$mount_point/.ready" ]; then exit 0; fi

if ! mounted; then
  device=$(hdiutil attach -nomount "ram://$((SIZE_MIB * 2048))" | awk '{print $1; exit}')
  [ -n "$device" ] || fail "hdiutil attached no RAM device"
  diskutil erasevolume APFS "$name" "$device" >/dev/null || fail "could not format $device as $name"
  mounted || fail "$device was formatted but $mount_point is not mounted"
fi

# The volume is new (or its first setup was cut short before .ready): nothing
# on it is in use yet, so a keg is copied only where there is none.
for keg in $KEGS; do
  [ -d "$OPT/$keg" ] || continue
  [ -d "$mount_point/$keg" ] && continue
  source_dir=$(cd "$OPT/$keg" && pwd -P)
  staging=$(mktemp -d "$mount_point/.copying.XXXXXX")
  cp -R "$source_dir" "$staging/$keg" || fail "could not copy $keg onto $mount_point"
  mv "$staging/$keg" "$mount_point/$keg"
  rmdir "$staging"
done
touch "$mount_point/.ready"
printf 'test-database-volume: %s ready (%s MiB)\n' "$mount_point" "$SIZE_MIB"
