"""scripts/test_database_volume.sh against a fake hdiutil, diskutil and mount:
one RAM volume however many daemons start at once, with the Postgres copies on
it, a ready volume left alone, and a failed setup that leaves nothing behind.
And the launcher: a builder's runs find the copied Postgres first on PATH.

Run: python3 scripts/test_database_volume.py   (make test-database-volume)
"""

import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(HERE, "test_database_volume.sh")
LAUNCHER = os.path.join(HERE, "start_daemon.sh")

HDIUTIL = """#!/bin/sh
echo "$@" >> "$STATE/hdiutil"
[ "$1" = attach ] || exit 0
sleep 1
echo "/dev/disk99  "
"""
DISKUTIL = """#!/bin/sh
[ "$FAIL_FORMAT" = 1 ] && exit 1
mkdir -p "$TEST_DATABASE_VOLUME_ROOT/$3" && echo "$TEST_DATABASE_VOLUME_ROOT/$3" >> "$STATE/mounted"
"""
MOUNT = """#!/bin/sh
[ -f "$STATE/mounted" ] || exit 0
while read -r point; do echo "/dev/disk99s1 on $point (apfs, local)"; done < "$STATE/mounted"
"""
# As Postgres does: the share and library directories follow the binaries.
PG_CONFIG = """#!/bin/sh
root=$(cd "$(dirname "$0")/../../../.." && pwd -P)
case $1 in --sharedir) echo "$root/share/@KEG@" ;; --libdir) echo "$root/lib" ;; --pkglibdir) echo "$root/lib/@KEG@" ;; esac
"""
KEGS = ("postgresql@16", "postgresql@17")


def write_tool(path, body):
    with open(path, "w") as handle:
        handle.write(body)
    os.chmod(path, 0o755)


# The script is the team Mac's: lockf(1) is BSD's, so the Linux runner that
# runs check-structure has nothing to run it with.
@unittest.skipUnless(shutil.which("lockf"), "macOS only: needs lockf(1)")
class TestDatabaseVolumeTests(unittest.TestCase):
    def setUp(self):
        # Scratch under the repo (gitignored .validate.*/), never the boot disk.
        self.work = tempfile.mkdtemp(prefix=".validate.volume.", dir=ROOT)
        self.addCleanup(shutil.rmtree, self.work)
        for directory in ("bin", "state", "volumes", "runtime"):
            os.makedirs(os.path.join(self.work, directory))
        # Homebrew's layout: the keg in the Cellar, opt/<keg> linking to it, and
        # the share and library directories Postgres names outside the keg.
        os.makedirs(os.path.join(self.work, "opt"))
        for keg in KEGS:
            cellar = os.path.join(self.work, "Cellar", keg, "1.0")
            os.makedirs(os.path.join(cellar, "bin"))
            write_tool(os.path.join(cellar, "bin", "initdb"), "#!/bin/sh\n")
            write_tool(os.path.join(cellar, "bin", "pg_config"), PG_CONFIG.replace("@KEG@", keg))
            os.symlink(os.path.join("..", "Cellar", keg, "1.0"), os.path.join(self.work, "opt", keg))
            os.makedirs(os.path.join(self.work, "share", keg, "extension"))
            open(os.path.join(self.work, "share", keg, "extension", "pg_trgm.control"), "w").close()
            os.makedirs(os.path.join(self.work, "lib", keg))
            open(os.path.join(self.work, "lib", "libpq.dylib"), "w").close()
        # An older Postgres already on the job's PATH, as Homebrew leaves one.
        write_tool(os.path.join(self.work, "bin", "initdb"), "#!/bin/sh\n")
        for tool, body in (("hdiutil", HDIUTIL), ("diskutil", DISKUTIL), ("mount", MOUNT)):
            write_tool(os.path.join(self.work, "bin", tool), body)
        self.env = {
            "PATH": os.path.join(self.work, "bin") + ":/usr/bin:/bin",
            "STATE": os.path.join(self.work, "state"),
            "AGENCY_RUNTIME_DIR": os.path.join(self.work, "runtime"),
            "TEST_DATABASE_VOLUME_ROOT": os.path.join(self.work, "volumes"),
            "TEST_DATABASE_POSTGRES_OPT": os.path.join(self.work, "opt"),
        }
        self.volume = os.path.join(self.work, "volumes", "Scratch")

    def start(self, **extra):
        return subprocess.Popen(["/bin/bash", SCRIPT, "Scratch"], env={**self.env, **extra},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def hdiutil_calls(self, verb):
        path = os.path.join(self.work, "state", "hdiutil")
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return [line for line in handle.read().splitlines() if line.split()[0] == verb]

    def test_makes_the_volume_with_the_postgres_copies(self):
        self.assertEqual(self.start().wait(), 0)
        self.assertEqual(self.hdiutil_calls("attach"), ["attach -nomount ram://16777216"])
        for keg in KEGS:
            self.assertTrue(os.path.isfile(os.path.join(self.volume, keg, "bin", "initdb")))
            self.assertTrue(os.path.isfile(os.path.join(self.volume, "share", keg, "extension", "pg_trgm.control")))
            self.assertTrue(os.path.isdir(os.path.join(self.volume, "lib", keg)))
        # The copy's bin is first on PATH, so pg_config --libdir must lead to libpq.
        self.assertTrue(os.path.isfile(os.path.join(self.volume, "lib", "libpq.dylib")))
        self.assertTrue(os.path.exists(os.path.join(self.volume, ".ready")))
        self.assertEqual(self.hdiutil_calls("detach"), [])

    def test_four_daemons_starting_together_make_one_volume(self):
        starts = [self.start() for _ in range(4)]
        self.assertEqual([start.wait() for start in starts], [0, 0, 0, 0])
        self.assertEqual(len(self.hdiutil_calls("attach")), 1)

    def test_a_ready_volume_is_left_alone(self):
        self.assertEqual(self.start().wait(), 0)
        marker = os.path.join(self.volume, "share", "postgresql@16", "kept")
        open(marker, "w").close()
        self.assertEqual(self.start().wait(), 0)
        self.assertEqual(len(self.hdiutil_calls("attach")), 1)
        self.assertTrue(os.path.exists(marker))

    def test_a_missing_keg_fails_the_start_before_anything_is_attached(self):
        os.unlink(os.path.join(self.work, "opt", "postgresql@17"))
        start = self.start()
        self.assertEqual(start.wait(), 1)
        self.assertIn("postgresql@17", start.stderr.read())
        self.assertEqual(self.hdiutil_calls("attach"), [])

    def test_a_volume_that_will_not_format_is_detached_and_fails_the_start(self):
        start = self.start(FAIL_FORMAT="1")
        self.assertEqual(start.wait(), 1)
        self.assertIn("could not format", start.stderr.read())
        self.assertEqual(self.hdiutil_calls("detach"), ["detach /dev/disk99 -force"])
        self.assertFalse(os.path.exists(os.path.join(self.volume, ".ready")))

    def test_the_launcher_puts_the_copied_postgres_first_on_a_runs_path(self):
        """Both repos' wrappers must start the copy: Agency's reads
        WITH_TEST_DATABASE_SEARCH, NeuroBloom's resolves by PATH."""
        runtime = self.env["AGENCY_RUNTIME_DIR"]
        os.makedirs(os.path.join(runtime, "workspaces", "builder"))
        os.makedirs(os.path.join(runtime, "bin"))
        os.makedirs(os.path.join(runtime, "releases", "one", "agency"))
        os.symlink(os.path.join(runtime, "releases", "one"), os.path.join(runtime, "current"))
        search = os.path.join(self.volume, "postgresql@17", "bin")
        with open(os.path.join(runtime, "workspaces", "builder", "agent.env"), "w") as handle:
            handle.write("PORT=1\nOP_SERVICE_ACCOUNT_KEYCHAIN_ITEM=item\nTEST_DATABASE_VOLUME=Scratch\n"
                         f"WITH_TEST_DATABASE_ROOT={self.volume}/root.noindex\nWITH_TEST_DATABASE_SEARCH={search}\n")
        shutil.copy(SCRIPT, os.path.join(runtime, "bin", "test_database_volume.sh"))
        write_tool(os.path.join(self.work, "bin", "security"), "#!/bin/sh\necho token\n")
        write_tool(os.path.join(runtime, "bin", "run_on_release.sh"), "#!/bin/sh\ncommand -v initdb\n")
        started = subprocess.run(["/bin/bash", LAUNCHER, "builder"], env=self.env, capture_output=True, text=True)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(started.stdout.splitlines()[-1], os.path.join(search, "initdb"))
        self.assertTrue(os.path.isdir(os.path.join(self.volume, "root.noindex")))


if __name__ == "__main__":
    unittest.main()
