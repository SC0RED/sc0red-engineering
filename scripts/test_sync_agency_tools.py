"""scripts/sync_agency_tools.sh, scripts/run_on_release.sh and
scripts/restart_stale_daemons.sh against a fake gh, uv, launchctl and
redis-cli and a local agency-tools origin, all in temporary directories.

Run: python3 scripts/test_sync_agency_tools.py   (make test-sync)
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "sync_agency_tools.sh")
LAUNCHER = os.path.join(HERE, "run_on_release.sh")
RESTARTER = os.path.join(HERE, "restart_stale_daemons.sh")
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
DAY = 24 * 3600

FAKE_GH = """#!/usr/bin/env python3
import json, os, shutil, sys
state = json.load(open(os.environ["FAKE_GH_STATE"]))
open(os.environ["FAKE_GH_STATE"] + ".log", "a").write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["run", "list"]:
    assert "--status" in args and args[args.index("--status") + 1] == "success", args
    print(state["run_id"] if state["run_id"] else "")
elif args[:2] == ["run", "download"]:
    run = args[2]
    dest = args[args.index("-D") + 1]
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(state["artifacts"][run]):
        shutil.copy(os.path.join(state["artifacts"][run], name), dest)
elif args[:2] == ["auth", "git-credential"]:
    pass
else:
    sys.exit("fake gh: unexpected " + " ".join(args))
"""

# Logs each sync's directory: a release is always built off to the side.
FAKE_UV = """#!/usr/bin/env python3
import os, sys
if os.environ.get("FAKE_UV_FAIL"):
    sys.exit("fake uv: lock is stale")
assert sys.argv[1:] == ["sync", "--quiet", "--frozen", "--no-dev", "--no-editable"], sys.argv
open(os.environ["FAKE_GH_STATE"] + ".uv", "a").write(os.getcwd() + "\\n")
os.makedirs(".venv/bin", exist_ok=True)
if not os.path.exists(".venv/bin/python"):
    os.symlink(os.environ["FAKE_UV_PYTHON"], ".venv/bin/python")
"""


def read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def git(*args, cwd):
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sync-test.", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.runtime = os.path.join(self.tmp, "runtime")
        self.releases = os.path.join(self.runtime, "releases")
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        for name, body in (("gh", FAKE_GH), ("uv", FAKE_UV)):
            path = os.path.join(bin_dir, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        # The agency-tools origin: two commits, the second importable as agency_tools.v2.
        self.origin = os.path.join(self.tmp, "agency-tools")
        os.makedirs(os.path.join(self.origin, "agency_tools"))
        git("init", "-q", cwd=self.origin)
        self.commit("agency_tools/__init__.py", "")
        self.sha1 = git("rev-parse", "HEAD", cwd=self.origin)
        self.commit("agency_tools/v2.py", "")
        self.sha2 = git("rev-parse", "HEAD", cwd=self.origin)
        self.state = os.path.join(self.tmp, "gh-state.json")
        self.artifacts = {}
        # The sync's last step, recorded: each call appends what `current` was then.
        self.restarts = os.path.join(self.tmp, "restarts")
        self.restarter = os.path.join(bin_dir, "restart-daemons")
        with open(self.restarter, "w") as f:
            f.write('#!/usr/bin/env bash\nreadlink "$AGENCY_RUNTIME_DIR/current" >> "$FAKE_RESTARTS"\n'
                    'exit "${FAKE_RESTART_STATUS:-0}"\n')
        os.chmod(self.restarter, 0o755)
        self.env = {
            **os.environ, **GIT_ENV,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "AGENCY_RUNTIME_DIR": self.runtime,
            "AGENCY_TOOLS_REMOTE": self.origin,
            "SYNC_VERIFY_MODULES": "agency_tools",
            "FAKE_GH_STATE": self.state,
            "FAKE_UV_PYTHON": sys.executable,
            "UV_CACHE_DIR": os.path.join(self.tmp, "uv-cache"),
            "RESTART_DAEMONS": self.restarter,
            "FAKE_RESTARTS": self.restarts,
        }

    def commit(self, path, text):
        with open(os.path.join(self.origin, path), "w") as f:
            f.write(text)
        git("add", path, cwd=self.origin)
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", path, cwd=self.origin)

    def artifact(self, run_id, at_sha, agency_sha="a" * 40, contract="v1", tamper=False, info=None,
                 summed=("build.info", "contracts.tar")):
        d = os.path.join(self.tmp, f"artifact-{run_id}")
        os.makedirs(d)
        with open(os.path.join(d, "build.info"), "w") as f:
            f.write(info if info is not None else f"sha={agency_sha}\nref=development\nwa_sha={'b' * 40}\nat_sha={at_sha}\n")
        with tarfile.open(os.path.join(d, "contracts.tar"), "w") as tar:
            data = contract.encode()
            member = tarfile.TarInfo("contracts/claims-v1/claims.json")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        sums = []
        for name in summed:
            digest = hashlib.sha256(read(os.path.join(d, name), "rb")).hexdigest()
            sums.append(f"{digest}  {name}")
        if tamper:
            with open(os.path.join(d, "contracts.tar"), "ab") as f:
                f.write(b"x")
        with open(os.path.join(d, "SHA256SUMS"), "w") as f:
            f.write("\n".join(sums) + "\n")
        self.artifacts[str(run_id)] = d

    def sync(self, run_id, **extra):
        with open(self.state, "w") as f:
            json.dump({"run_id": run_id, "artifacts": self.artifacts}, f)
        return subprocess.run(["bash", SCRIPT], env={**self.env, **extra},
                              capture_output=True, text=True)

    def synced(self, run_id, **extra):
        done = self.sync(run_id, **extra)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def current(self):
        link = os.path.join(self.runtime, "current")
        return os.readlink(link) if os.path.islink(link) else None

    def head(self):
        return git("rev-parse", "HEAD", cwd=os.path.join(self.runtime, "current", "agency-tools"))

    def gh_calls(self):
        path = self.state + ".log"
        return read(path).splitlines() if os.path.exists(path) else []

    def uv_dirs(self):
        path = self.state + ".uv"
        return read(path).splitlines() if os.path.exists(path) else []

    def listing(self):
        return sorted(os.listdir(self.releases))

    def age(self, name, days, in_use_days=None):
        """Backdate a release's build to `days` ago and its last time in use
        (current or previous) to `in_use_days` ago (default: the same)."""
        build = time.time() - days * DAY
        os.utime(os.path.join(self.releases, name, ".complete"), (build, build))
        used = time.time() - (days if in_use_days is None else in_use_days) * DAY
        marker = os.path.join(self.runtime, "state", "in-use", name)
        if os.path.exists(marker):
            os.utime(marker, (used, used))

    # --- install ------------------------------------------------------------

    def test_installs_the_runs_tools_and_contracts(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        name = f"{self.sha1}-{'a' * 12}"
        self.assertEqual(self.current(), f"releases/{name}")
        self.assertEqual(self.head(), self.sha1)
        contracts = os.path.join(self.runtime, "current", "contracts", "claims-v1", "claims.json")
        self.assertEqual(read(contracts), "v1")
        self.assertTrue(os.access(os.path.join(self.runtime, "current", "agency-tools", ".venv", "bin", "python"), os.X_OK))
        self.assertIn(f"at_sha={self.sha1}", read(os.path.join(self.releases, name, ".complete")))
        # Built off to the side, then renamed in: nothing left behind.
        self.assertTrue(all("/releases/.build." in d for d in self.uv_dirs()), self.uv_dirs())
        self.assertEqual(self.listing(), [name])

    def test_the_same_run_is_not_downloaded_again(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        done = self.synced(101)
        self.assertIn("already installed", done.stdout)
        self.assertEqual(sum("run download" in c for c in self.gh_calls()), 1)

    def test_a_new_run_of_the_live_release_does_not_rebuild_it(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        self.artifact(102, self.sha1)
        done = self.synced(102, FAKE_UV_FAIL="1")
        self.assertIn("already current", done.stdout)
        self.assertEqual(self.current(), f"releases/{self.sha1}-{'a' * 12}")
        self.assertEqual(read(os.path.join(self.runtime, "state", "run-id")).strip(), "102")
        self.assertEqual(len(self.uv_dirs()), 1)

    def test_a_complete_release_is_reused_never_rebuilt(self):
        # Back to a matched set already on disk: no uv, no checkout, same files.
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.artifact(103, self.sha1)
        self.synced(101)
        first = f"{self.sha1}-{'a' * 12}"
        marker = read(os.path.join(self.releases, first, ".complete"))
        self.synced(102)
        done = self.synced(103, FAKE_UV_FAIL="1")
        self.assertIn(f"reusing release {first}", done.stdout)
        self.assertEqual(self.current(), f"releases/{first}")
        self.assertEqual(self.head(), self.sha1)
        self.assertEqual(read(os.path.join(self.releases, first, ".complete")), marker)
        self.assertEqual(len(self.uv_dirs()), 2)

    def test_a_release_dir_without_complete_is_rebuilt(self):
        name = f"{self.sha1}-{'a' * 12}"
        os.makedirs(os.path.join(self.releases, name, "agency-tools"))
        with open(os.path.join(self.releases, name, "junk"), "w") as f:
            f.write("half a build")
        self.artifact(101, self.sha1)
        self.synced(101)
        self.assertFalse(os.path.exists(os.path.join(self.releases, name, "junk")))
        self.assertTrue(os.path.isfile(os.path.join(self.releases, name, ".complete")))
        self.assertEqual(self.head(), self.sha1)

    def test_an_abandoned_build_is_removed(self):
        stale = os.path.join(self.releases, ".build.dead01")
        os.makedirs(os.path.join(stale, "release"))
        self.artifact(101, self.sha1)
        done = self.synced(101)
        self.assertIn("removed abandoned .build.dead01", done.stdout)
        self.assertEqual(self.listing(), [f"{self.sha1}-{'a' * 12}"])

    # --- cleanup ------------------------------------------------------------

    def test_young_releases_are_kept_old_ones_deleted(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.artifact(103, self.sha1, agency_sha="d" * 40)
        self.artifact(104, self.sha2, agency_sha="e" * 40)
        r1, r2, r3, r4 = (f"{self.sha1}-{'a' * 12}", f"{self.sha2}-{'c' * 12}",
                          f"{self.sha1}-{'d' * 12}", f"{self.sha2}-{'e' * 12}")
        for run in (101, 102, 103):
            self.synced(run)
        # 101 is neither current nor previous, but built today: kept.
        self.assertEqual(self.listing(), sorted([r1, r2, r3]))
        self.assertEqual(self.current(), f"releases/{r3}")
        self.assertEqual(self.head(), self.sha1)
        # Built and last in use over 7 days ago: once 104 is current and 103
        # previous, 101 goes. 102 was previous until this sync, so it stays
        # 7 more days, however old its build.
        self.age(r1, 8)
        self.age(r2, 8)
        self.synced(104)
        self.assertEqual(self.listing(), sorted([r2, r3, r4]))
        self.age(r2, 8)
        self.artifact(105, self.sha2, agency_sha="e" * 40)
        self.synced(105)
        self.assertEqual(self.listing(), sorted([r3, r4]))
        self.assertEqual(read(os.path.join(self.runtime, "state", "previous")).strip(), f"releases/{r3}")
        worktrees = git("worktree", "list", cwd=os.path.join(self.runtime, "agency-tools.git"))
        self.assertNotIn(r1, worktrees)
        self.assertNotIn(r2, worktrees)

    def test_old_current_and_previous_are_kept(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.artifact(103, self.sha2, agency_sha="c" * 40)
        r1, r2 = f"{self.sha1}-{'a' * 12}", f"{self.sha2}-{'c' * 12}"
        self.synced(101)
        self.synced(102)
        self.age(r1, 30)
        self.age(r2, 30)
        self.synced(103)
        self.assertEqual(self.listing(), sorted([r1, r2]))

    def test_an_old_build_in_use_lately_is_kept_for_7_days_after(self):
        # Built 20 days ago, current until today: a daemon started on it
        # yesterday keeps its release through two swaps in a row.
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.artifact(103, self.sha1, agency_sha="d" * 40)
        r1, r2, r3 = (f"{self.sha1}-{'a' * 12}", f"{self.sha2}-{'c' * 12}", f"{self.sha1}-{'d' * 12}")
        self.synced(101)
        self.age(r1, 20, in_use_days=0)
        self.synced(102)
        self.synced(103)
        self.assertEqual(self.listing(), sorted([r1, r2, r3]))
        # Seven days after it was last current or previous, it goes.
        self.age(r1, 20, in_use_days=8)
        self.artifact(104, self.sha2, agency_sha="e" * 40)
        self.synced(104)
        self.assertNotIn(r1, self.listing())
        self.assertFalse(os.path.exists(os.path.join(self.runtime, "state", "in-use", r1)))

    def test_previous_is_recorded_before_current_swaps(self):
        # An interrupted swap (killed between the two writes) must never leave
        # the old current unprotected: previous is written first.
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.synced(101)
        r1 = f"{self.sha1}-{'a' * 12}"
        stop = os.path.join(self.tmp, "stop-python")
        os.makedirs(stop)
        with open(os.path.join(stop, "python3"), "w") as f:
            f.write("#!/bin/sh\ncase \"$2\" in *os.replace*) exit 1;; esac\nexec "
                    f"{sys.executable} \"$@\"\n")
        os.chmod(os.path.join(stop, "python3"), 0o755)
        done = self.sync(102, PATH=f"{stop}:{self.env['PATH']}")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.current(), f"releases/{r1}")
        self.assertEqual(read(os.path.join(self.runtime, "state", "previous")).strip(), f"releases/{r1}")
        self.assertTrue(os.path.exists(os.path.join(self.runtime, "state", "in-use", r1)))

    def test_an_incomplete_current_is_refused_not_rebuilt(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        name = f"{self.sha1}-{'a' * 12}"
        os.remove(os.path.join(self.releases, name, ".complete"))
        self.artifact(102, self.sha1)
        done = self.sync(102)
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"release {name} is current or previous but not complete", done.stdout + done.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.releases, name, "agency-tools")))

    # --- refusals: current is never touched ----------------------------------

    def assert_refused_and_kept(self, done, want):
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(want, done.stdout + done.stderr)
        self.assertIn("current left as it was", done.stdout + done.stderr)
        self.assertEqual(self.current(), f"releases/{self.sha1}-{'a' * 12}")
        self.assertEqual(read(os.path.join(self.runtime, "state", "run-id")).strip(), "101")
        # No half-built release is ever under releases/.
        for name in self.listing():
            self.assertFalse(name.startswith(".build."), self.listing())
            self.assertTrue(os.path.isfile(os.path.join(self.releases, name, ".complete")), name)

    def refused(self, artifact_kwargs, want, **extra):
        self.artifact(101, self.sha1)
        self.synced(101)
        self.artifact(102, **artifact_kwargs)
        self.assert_refused_and_kept(self.sync(102, **extra), want)

    def test_a_tampered_artifact_is_refused(self):
        self.refused({"at_sha": self.sha2, "tamper": True}, "does not match its SHA256SUMS")

    def test_sums_that_skip_the_contracts_are_refused(self):
        self.refused({"at_sha": self.sha2, "summed": ("build.info",)}, "does not list contracts.tar exactly once")

    def test_sums_that_list_one_file_twice_are_refused(self):
        # Two build.info lines would pass a line count while contracts.tar goes unchecked.
        self.refused({"at_sha": self.sha2, "summed": ("build.info", "build.info")}, "does not list")

    def test_sums_that_list_a_file_twice_alongside_the_other_are_refused(self):
        self.refused({"at_sha": self.sha2, "summed": ("build.info", "contracts.tar", "contracts.tar")},
                     "does not list contracts.tar exactly once")

    def test_a_build_info_without_a_tools_sha_is_refused(self):
        self.refused({"at_sha": "main"}, "has no agency-tools sha")

    def test_an_unknown_tools_sha_is_refused(self):
        self.refused({"at_sha": "e" * 40}, "cannot fetch agency-tools")

    def test_a_failed_uv_sync_keeps_current(self):
        self.refused({"at_sha": self.sha2}, "uv sync --frozen failed", FAKE_UV_FAIL="1")

    def test_a_release_that_cannot_import_keeps_current(self):
        self.refused({"at_sha": self.sha2}, "cannot import one of: agency_tools.missing",
                     SYNC_VERIFY_MODULES="agency_tools.missing")
        # Never marked complete, so never under releases/.
        self.assertEqual(self.listing(), [f"{self.sha1}-{'a' * 12}"])

    def test_no_successful_run_installs_nothing(self):
        done = self.sync(None)
        self.assertEqual(done.returncode, 1)
        self.assertIn("no successful", done.stdout)
        self.assertIsNone(self.current())

    # --- every sync ends by restarting daemons left on an older release ------

    def restart_calls(self):
        return read(self.restarts).splitlines() if os.path.exists(self.restarts) else []

    def test_every_sync_ends_by_restarting_stale_daemons(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        new = f"releases/{self.sha1}-{'a' * 12}"
        self.assertEqual(self.restart_calls(), [new], "restart ran before the swap, or not at all")
        self.synced(101)  # already installed: a daemon busy last time is retried
        self.artifact(102, self.sha2, tamper=True)
        self.assertEqual(self.sync(102).returncode, 1)  # refused: current unchanged
        self.assertEqual(self.restart_calls(), [new, new, new])

    def test_a_failed_restart_fails_the_sync_with_the_release_installed(self):
        self.artifact(101, self.sha1)
        done = self.sync(101, FAKE_RESTART_STATUS="1")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.current(), f"releases/{self.sha1}-{'a' * 12}")

    # --- run_on_release: a daemon resolves `current` once, at spawn -----------

    def daemon_env(self, **overrides):
        current = os.path.join(self.runtime, "current")
        return {**self.env,
                "AGENCY_TOOLS_ROOT": f"{current}/agency-tools",
                "AGENCY_PYTHON_BINARY": f"{current}/agency-tools/.venv/bin/python",
                "AGENCY_CONTRACTS_DIR": f"{current}/contracts",
                "AGENCY_WORKSPACE_DIR": os.path.join(self.runtime, "workspaces", "patch"),
                **overrides}

    def spawn(self, env):
        """What a daemon started through run_on_release.sh sees."""
        probe = ("import json, os; print(json.dumps({k: os.environ[k] for k in "
                 "('AGENCY_TOOLS_ROOT', 'AGENCY_PYTHON_BINARY', 'AGENCY_CONTRACTS_DIR')}))")
        return subprocess.run(["bash", LAUNCHER, sys.executable, "-c", probe], env=env,
                              capture_output=True, text=True)

    def test_a_daemon_runs_on_the_real_release_path(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        done = self.spawn(self.daemon_env())
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = json.loads(done.stdout)
        release = os.path.realpath(os.path.join(self.releases, f"{self.sha1}-{'a' * 12}"))
        self.assertEqual(seen, {
            "AGENCY_TOOLS_ROOT": f"{release}/agency-tools",
            "AGENCY_PYTHON_BINARY": f"{release}/agency-tools/.venv/bin/python",
            "AGENCY_CONTRACTS_DIR": f"{release}/contracts",
        })
        # What restart_stale_daemons.sh reads: the daemon's pid (exec keeps the
        # launcher's) and the release it resolved.
        record = read(os.path.join(self.runtime, "state", "daemons", "patch")).splitlines()
        self.assertRegex(record[0], r"^pid=\d+$")
        self.assertEqual(record[1], f"release=releases/{self.sha1}-{'a' * 12}")
        # A later sync swaps `current`; what the daemon holds is still that release, whole.
        self.artifact(102, self.sha2, agency_sha="c" * 40)
        self.synced(102)
        self.assertEqual(self.current(), f"releases/{self.sha2}-{'c' * 12}")
        self.assertEqual(git("rev-parse", "HEAD", cwd=seen["AGENCY_TOOLS_ROOT"]), self.sha1)
        self.assertEqual(read(os.path.join(seen["AGENCY_CONTRACTS_DIR"], "claims-v1", "claims.json")), "v1")

    def test_a_daemon_env_off_current_is_refused(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        done = self.spawn(self.daemon_env(AGENCY_TOOLS_ROOT="/Volumes/SSD/Code/agency-tools"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("AGENCY_TOOLS_ROOT is '/Volumes/SSD/Code/agency-tools', not a path under", done.stderr)

    def test_no_release_starts_no_daemon(self):
        done = self.spawn(self.daemon_env())
        self.assertEqual(done.returncode, 1)
        self.assertIn("is not a release link", done.stderr)


FAKE_LAUNCHCTL = """#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state["launchctl"].append(" ".join(args))
json.dump(state, open(path, "w"))
label = args[-1].rsplit("/", 1)[1]
if args[0] == "print":
    pid = state["pids"].get(label)
    if pid is None:
        sys.exit(113)
    print(f"{args[-1]} = {{\\n\\tstate = running\\n\\tpid = {pid}\\n}}")
elif args[:2] == ["kickstart", "-k"]:
    sys.exit(1 if state.get("kickstart_fails") else 0)
else:
    sys.exit("fake launchctl: unexpected " + " ".join(args))
"""

# Just the commands restart_stale_daemons.sh sends, on one JSON keyspace.
FAKE_REDIS_CLI = """#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_STATE"]
state = json.load(open(path))
assert sys.argv[1] == "-u", sys.argv
if state.get("redis_down"):
    sys.exit("Could not connect to Redis at 127.0.0.1:6379: Connection refused")
command, key, *rest = sys.argv[3:]
keys = state["redis"]
if command == "SET":
    assert rest == ["1", "NX"], rest
    print("" if key in keys else "OK")
    keys.setdefault(key, "1")
elif command == "LLEN":
    print(keys.get(key, 0))
elif command == "DEL":
    print(1 if keys.pop(key, None) is not None else 0)
else:
    sys.exit("fake redis-cli: unexpected " + command)
json.dump(state, open(path, "w"))
"""


class RestartStaleDaemonsTest(unittest.TestCase):
    """restart_stale_daemons.sh: a daemon off `current` is restarted only when
    every one of its run slots is free, under the draining flag, so no run is
    ever cut."""

    CURRENT = "releases/new"
    GATE = "agency:concurrency:patch"
    LABEL = "com.sc0red.agency-patch"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="restart-test.", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(os.path.join(self.runtime, "releases", "new"))
        os.symlink(self.CURRENT, os.path.join(self.runtime, "current"))
        workspace = os.path.join(self.runtime, "workspaces", "patch")
        os.makedirs(workspace)
        with open(os.path.join(workspace, "agent.env"), "w") as f:
            f.write("PORT=8810\nREDIS_URL=redis://127.0.0.1:6379/1\nMAX_CONCURRENT_RUNS=2\n")
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        for name, body in (("launchctl", FAKE_LAUNCHCTL), ("redis-cli", FAKE_REDIS_CLI)):
            fake = os.path.join(bin_dir, name)
            with open(fake, "w") as f:
                f.write(body)
            os.chmod(fake, 0o755)
        self.state = os.path.join(self.tmp, "state.json")
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "AGENCY_RUNTIME_DIR": self.runtime, "FAKE_STATE": self.state}

    def record(self, pid, release):
        records = os.path.join(self.runtime, "state", "daemons")
        os.makedirs(records, exist_ok=True)
        with open(os.path.join(records, "patch"), "w") as f:
            f.write(f"pid={pid}\nrelease={release}\n")

    def run_restart(self, pid=4242, free=2, **state):
        redis = {self.GATE: free, **state.pop("redis", {})}
        with open(self.state, "w") as f:
            json.dump({"pids": {} if pid is None else {self.LABEL: pid}, "launchctl": [],
                       "redis": redis, **state}, f)
        done = subprocess.run(["bash", RESTARTER], env=self.env, capture_output=True, text=True)
        with open(self.state) as f:
            return done, json.load(f)

    def kickstarted(self, after):
        return [c for c in after["launchctl"] if c.startswith("kickstart")]

    def test_an_idle_daemon_on_an_older_release_is_restarted(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.kickstarted(after), [f"kickstart -k gui/{os.getuid()}/{self.LABEL}"])
        self.assertIn("restarted patch", done.stdout)
        # The flag stays for the old daemon's stop; the new daemon's boot clears it.
        self.assertIn(f"{self.GATE}:draining", after["redis"])

    def test_a_daemon_on_current_is_left_alone(self):
        self.record(4242, self.CURRENT)
        done, after = self.run_restart()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(after["launchctl"], [f"print gui/{os.getuid()}/{self.LABEL}"])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"])

    def test_a_daemon_with_a_run_in_flight_waits_for_a_later_sync(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(free=1)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.kickstarted(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")
        self.assertIn("1 run(s) in flight", done.stdout)

    def test_a_daemon_started_before_records_is_stale(self):
        self.record(1111, self.CURRENT)  # another pid's record: not this daemon's
        done, after = self.run_restart()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len(self.kickstarted(after)), 1)
        self.assertIn("an unrecorded release", done.stdout)

    def test_a_daemon_already_draining_is_left_alone(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(redis={f"{self.GATE}:draining": "1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.kickstarted(after), [])
        self.assertIn(f"{self.GATE}:draining", after["redis"], "removed a flag it did not set")

    def test_a_daemon_not_running_is_left_to_launchd(self):
        done, after = self.run_restart(pid=None)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.kickstarted(after), [])

    def test_unreachable_redis_restarts_nothing(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(redis_down=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.kickstarted(after), [])
        self.assertIn("cannot reach its Redis", done.stdout)

    def test_a_failed_kickstart_exits_1_and_lifts_the_flag(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(kickstart_fails=True)
        self.assertEqual(done.returncode, 1)
        self.assertNotIn(f"{self.GATE}:draining", after["redis"])


class LaunchAgentTest(unittest.TestCase):
    """The launchd job's own ProgramArguments, run as launchd would run them.

    launchd may open nothing on the external SSD (every run exited 78,
    EX_CONFIG, before the script started), so bash opens the log: the plist
    names no StandardOutPath/StandardErrorPath, and its command appends both
    streams of the script to the log and returns the script's status.
    """

    PLIST = os.path.join(os.path.dirname(HERE), "launchd", "com.sc0red.agency-tools-sync.plist")

    def rendered(self, script, runtime):
        import plistlib

        with open(self.PLIST) as handle:
            text = handle.read().replace("@SCRIPT@", script).replace("@RUNTIME@", runtime).replace("@PATH@", "/usr/bin:/bin")
        return plistlib.loads(text.encode())

    def run_job(self, body, work=None):
        if work is None:
            work = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, work)
        script = os.path.join(work, "job.sh")
        with open(script, "w") as handle:
            handle.write(body)
        job = self.rendered(script, work)
        status = subprocess.run(job["ProgramArguments"], env=job["EnvironmentVariables"], stdin=subprocess.DEVNULL, capture_output=True).returncode
        log = os.path.join(work, "sync.log")
        return work, status, read(log) if os.path.exists(log) else None

    def test_launchd_opens_no_output_path(self):
        job = self.rendered("/x/sync.sh", "/x")
        self.assertNotIn("StandardOutPath", job)
        self.assertNotIn("StandardErrorPath", job)

    def test_bash_appends_both_streams_to_the_log(self):
        work, status, log = self.run_job('echo out; echo err >&2\n')
        self.assertEqual(status, 0)
        self.assertEqual(log, "out\nerr\n")
        _, _, log = self.run_job('echo again\n', work)
        self.assertEqual(log, "out\nerr\nagain\n")

    def test_the_script_status_is_the_job_status(self):
        _, status, log = self.run_job('echo failing; exit 3\n')
        self.assertEqual(status, 3)
        self.assertEqual(log, "failing\n")


if __name__ == "__main__":
    unittest.main()
