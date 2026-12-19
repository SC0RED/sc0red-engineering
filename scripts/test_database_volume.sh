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
SIZE_MIB=${TEST_DATABASE_VOLUME_MIB:-2048}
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

# Not ready, so no run is using it yet: each keg is copied beside its place
# and renamed in, over whatever a setup that was killed left there.
for keg in $KEGS; do
  [ -d "$mount_point/$keg" ] && continue
  source_dir=$(cd "$OPT/$keg" && pwd -P)
  rm -rf "$mount_point/$keg.copying"
  cp -R "$source_dir" "$mount_point/$keg.copying" || fail "could not copy $keg onto $mount_point"
  mv "$mount_point/$keg.copying" "$mount_point/$keg"
done
touch "$mount_point/.ready"
device=
printf 'test-database-volume: %s ready (%s MiB)\n' "$mount_point" "$SIZE_MIB"
