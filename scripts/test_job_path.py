"""scripts/job_path.sh, and the PATH make install-daemon and make install-sync
give their launchd jobs: the pinned toolchains (rustup's rustc, pyenv's
python3) win over Homebrew's (12/04, Agency#1103: a Patch run's make got
Homebrew's rustc 1.99.1 and a python3 with no yaml).

Run: python3 scripts/test_job_path.py   (make test-job-path)
"""

import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(HERE, "job_path.sh")


def make_variable(name):
    """A variable as the Makefile sets it (macOS's make 3.81 has no --eval)."""
    with tempfile.NamedTemporaryFile("w", suffix=".mk", dir=ROOT, prefix=".validate.") as extra:
        extra.write(f"print-var:\n\t@echo $({name})\n")
        extra.flush()
        return subprocess.run(["make", "-s", "--no-print-directory", "-f", "Makefile", "-f", extra.name, "print-var"],
                              cwd=ROOT, check=True, capture_output=True, text=True).stdout.split()


class JobPathTests(unittest.TestCase):
    def setUp(self):
        # Scratch under the repo (gitignored .validate.*/), never the boot disk.
        self.work = tempfile.mkdtemp(prefix=".validate.jobpath.", dir=ROOT)
        self.addCleanup(shutil.rmtree, self.work)
        # The owner's shell: rustup's and pyenv's directories first, Homebrew's
        # (/usr/local/bin) with its own rustc, cargo and python3 after them.
        self.dirs = {}
        layout = {
            "rustup": ["cargo", "rustup", "rustc"],
            "pyenv": ["python3"],
            "local": ["claude", "gh", "node"],
            "brew": ["cargo", "rustc", "python3", "op", "git", "docker", "redis-cli", "brew", "bash"],
            "framework": ["uv", "python3"],
        }
        for name, tools in layout.items():
            self.dirs[name] = os.path.join(self.work, name)
            os.mkdir(self.dirs[name])
            for tool in tools:
                path = os.path.join(self.dirs[name], tool)
                with open(path, "w") as handle:
                    handle.write("#!/bin/sh\n")
                os.chmod(path, 0o755)
        self.shell_path = ":".join(self.dirs[n] for n in ("rustup", "pyenv", "local", "brew", "framework"))

    def job_path(self, tools):
        return subprocess.run(["/bin/bash", SCRIPT, *tools], env={"PATH": self.shell_path + ":/usr/bin:/bin"},
                              capture_output=True, text=True)

    def resolves(self, path, program):
        return shutil.which(program, path=path)

    def test_the_daemon_runs_the_pinned_toolchains(self):
        result = self.job_path(make_variable("DAEMON_TOOLS"))
        self.assertEqual(result.returncode, 0, result.stderr)
        path = result.stdout.strip()
        self.assertEqual(self.resolves(path, "rustc"), os.path.join(self.dirs["rustup"], "rustc"))
        self.assertEqual(self.resolves(path, "cargo"), os.path.join(self.dirs["rustup"], "cargo"))
        self.assertEqual(self.resolves(path, "python3"), os.path.join(self.dirs["pyenv"], "python3"))

    def test_the_sync_builds_with_rustup(self):
        result = self.job_path(make_variable("SYNC_TOOLS"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.resolves(result.stdout.strip(), "rustc"), os.path.join(self.dirs["rustup"], "rustc"))

    def test_each_directory_once_in_the_order_given(self):
        result = self.job_path(["gh", "claude", "op", "git"])
        self.assertEqual(result.stdout.strip(), f"{self.dirs['local']}:{self.dirs['brew']}")

    def test_a_cargo_that_is_not_rustups_fails(self):
        self.shell_path = ":".join(self.dirs[n] for n in ("brew", "rustup", "pyenv", "local", "framework"))
        result = self.job_path(["cargo", "gh"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not rustup's cargo", result.stderr)

    def test_a_missing_tool_fails(self):
        result = self.job_path(["gh", "no-such-tool"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no no-such-tool on PATH", result.stderr)


if __name__ == "__main__":
    unittest.main()
