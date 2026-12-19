"""scripts/test_database_volume.sh against a fake hdiutil, diskutil and mount:
one RAM volume however many daemons start at once, with the Postgres copy on
it, and a ready volume left alone.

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

HDIUTIL = """#!/bin/sh
echo "$@" >> "$STATE/attached"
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


class TestDatabaseVolumeTests(unittest.TestCase):
    def setUp(self):
        # Scratch under the repo (gitignored .validate.*/), never the boot disk.
        self.work = tempfile.mkdtemp(prefix=".validate.volume.", dir=ROOT)
        self.addCleanup(shutil.rmtree, self.work)
        for directory in ("bin", "state", "volumes", "runtime", "opt/postgresql@16/bin"):
            os.makedirs(os.path.join(self.work, directory))
        with open(os.path.join(self.work, "opt/postgresql@16/bin/initdb"), "w") as handle:
            handle.write("#!/bin/sh\n")
        for tool, body in (("hdiutil", HDIUTIL), ("diskutil", DISKUTIL), ("mount", MOUNT)):
            path = os.path.join(self.work, "bin", tool)
            with open(path, "w") as handle:
                handle.write(body)
            os.chmod(path, 0o755)
        self.env = {
            "PATH": os.path.join(self.work, "bin") + ":/usr/bin:/bin",
            "STATE": os.path.join(self.work, "state"),
            "AGENCY_RUNTIME_DIR": os.path.join(self.work, "runtime"),
            "TEST_DATABASE_VOLUME_ROOT": os.path.join(self.work, "volumes"),
            "TEST_DATABASE_POSTGRES_OPT": os.path.join(self.work, "opt"),
        }
        self.volume = os.path.join(self.work, "volumes", "Scratch")
        self.lock = os.path.join(self.work, "runtime", "test-database-volume.lock")

    def start(self, **extra):
        return subprocess.Popen(["/bin/bash", SCRIPT, "Scratch"], env={**self.env, **extra},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def attaches(self):
        path = os.path.join(self.work, "state", "attached")
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return handle.read().splitlines()

    def test_makes_the_volume_with_the_postgres_copy(self):
        self.assertEqual(self.start().wait(), 0)
        self.assertEqual(self.attaches(), ["attach -nomount ram://4194304"])
        self.assertTrue(os.path.isfile(os.path.join(self.volume, "postgresql@16", "bin", "initdb")))
        self.assertFalse(os.path.exists(os.path.join(self.volume, "postgresql@17")))
        self.assertTrue(os.path.exists(os.path.join(self.volume, ".ready")))
        self.assertFalse(os.path.exists(self.lock))

    def test_four_daemons_starting_together_make_one_volume(self):
        starts = [self.start() for _ in range(4)]
        self.assertEqual([start.wait() for start in starts], [0, 0, 0, 0])
        self.assertEqual(len(self.attaches()), 1)

    def test_a_ready_volume_is_left_alone(self):
        self.assertEqual(self.start().wait(), 0)
        marker = os.path.join(self.volume, "postgresql@16", "kept")
        open(marker, "w").close()
        self.assertEqual(self.start().wait(), 0)
        self.assertEqual(len(self.attaches()), 1)
        self.assertTrue(os.path.exists(marker))

    def test_a_lock_left_by_a_dead_start_does_not_block(self):
        os.mkdir(self.lock)
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        with open(os.path.join(self.lock, "pid"), "w") as handle:
            handle.write(str(gone.pid))
        self.assertEqual(self.start().wait(), 0)
        self.assertTrue(os.path.exists(os.path.join(self.volume, ".ready")))

    def test_a_volume_that_will_not_format_fails_the_start(self):
        start = self.start(FAIL_FORMAT="1")
        self.assertEqual(start.wait(), 1)
        self.assertIn("could not format", start.stderr.read())
        self.assertFalse(os.path.exists(os.path.join(self.volume, ".ready")))
        self.assertFalse(os.path.exists(self.lock))


if __name__ == "__main__":
    unittest.main()
