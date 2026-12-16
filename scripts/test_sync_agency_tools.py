"""scripts/sync_agency_tools.sh, scripts/run_on_release.sh and
scripts/restart_stale_daemons.sh against a fake gh, uv, cargo, launchctl,
redis-cli and team_db.sh and local agency-tools and Agency origins, all in
temporary directories.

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


# Builds the checkout it runs in: an `agency` that prints the checkout's
# VERSION, in CARGO_TARGET_DIR, plus a file standing in for cargo's cache.
FAKE_CARGO = """#!/usr/bin/env python3
import os, sys
if os.environ.get("FAKE_CARGO_FAIL"):
    sys.exit("fake cargo: error[E0425]")
assert sys.argv[1:] == ["build", "--quiet", "--release", "--locked", "--bin", "agency"], sys.argv
open(os.environ["FAKE_GH_STATE"] + ".cargo", "a").write(os.getcwd() + "\\n")
release = os.path.join(os.environ["CARGO_TARGET_DIR"], "release")
os.makedirs(release, exist_ok=True)
# Like Agency's `migration-manifest`, the agency prints the migrations built into it.
manifest = " ".join(sorted(os.listdir("migrations")))
with open(os.path.join(release, "agency"), "w") as f:
    f.write('#!/bin/sh\\n[ "$1" = migration-manifest ] && { echo "' + manifest + '"; exit "${FAKE_MANIFEST_STATUS:-0}"; }\\n'
            "echo agency " + open("VERSION").read().strip() + "\\n")
os.chmod(os.path.join(release, "agency"), 0o755)
with open(os.path.join(release, "deps.rlib"), "wb") as f:
    f.write(b"x" * 2 * 1024 * 1024)
"""

AGENCY_SCRIPTS = ("agency_mcp_server.py", "provision_database.sh", "lifecycle_provision.sql")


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
        # rustup beside cargo: the sync builds only with rustup's cargo.
        for name, body in (("gh", FAKE_GH), ("uv", FAKE_UV), ("cargo", FAKE_CARGO), ("rustup", "#!/bin/sh\n")):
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
        # The Agency origin: one commit per Agency the runs name, by letter, each
        # with the scripts a release carries and one more migration than the last.
        self.agency_origin = os.path.join(self.tmp, "Agency")
        os.makedirs(os.path.join(self.agency_origin, "scripts"))
        os.makedirs(os.path.join(self.agency_origin, "migrations"))
        git("init", "-q", cwd=self.agency_origin)
        self.ag = {}
        for number, letter in enumerate("acde", start=1):
            for script in AGENCY_SCRIPTS:
                self.commit(f"scripts/{script}", f"{script} {letter}", repo=self.agency_origin)
            self.commit(f"migrations/{number:04d}_{letter}.sql", "", repo=self.agency_origin)
            self.commit("VERSION", letter, repo=self.agency_origin)
            self.ag[letter] = git("rev-parse", "HEAD", cwd=self.agency_origin)
        self.state = os.path.join(self.tmp, "gh-state.json")
        self.artifacts = {}
        # The daemons and the team database, recorded in one log in call order:
        # each restarter call appends its mode and what `current` was then;
        # each provisioning, the release it was given.
        self.restarts = os.path.join(self.tmp, "restarts")
        self.restarter = os.path.join(bin_dir, "restart-daemons")
        with open(self.restarter, "w") as f:
            f.write('#!/usr/bin/env bash\necho "${1:-restart} $(readlink "$AGENCY_RUNTIME_DIR/current")" >> "$FAKE_RESTARTS"\n'
                    'case "${1:-}" in stop) exit "${FAKE_STOP_STATUS:-0}" ;; start) exit 0 ;; esac\n'
                    'exit "${FAKE_RESTART_STATUS:-0}"\n')
        os.chmod(self.restarter, 0o755)
        self.team_db = os.path.join(bin_dir, "team-db")
        with open(self.team_db, "w") as f:
            f.write('#!/usr/bin/env bash\n'
                    'echo "provision $1" >> "$FAKE_RESTARTS"\n'
                    'exit "${FAKE_PROVISION_STATUS:-0}"\n')
        os.chmod(self.team_db, 0o755)
        self.env = {
            **os.environ, **GIT_ENV,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "AGENCY_RUNTIME_DIR": self.runtime,
            "AGENCY_TOOLS_REMOTE": self.origin,
            "AGENCY_REMOTE": self.agency_origin,
            "SYNC_VERIFY_MODULES": "agency_tools",
            "FAKE_GH_STATE": self.state,
            "FAKE_UV_PYTHON": sys.executable,
            "UV_CACHE_DIR": os.path.join(self.tmp, "uv-cache"),
            "RESTART_DAEMONS": self.restarter,
            "TEAM_DB": self.team_db,
            "FAKE_RESTARTS": self.restarts,
        }

    def commit(self, path, text, repo=None):
        repo = repo or self.origin
        with open(os.path.join(repo, path), "w") as f:
            f.write(text)
        git("add", path, cwd=repo)
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", path, cwd=repo)

    def name(self, at_sha, letter):
        """The release of agency-tools at_sha and the Agency named by letter."""
        return f"{self.ag[letter][:12]}-{at_sha[:12]}"

    def artifact(self, run_id, at_sha, agency_sha=None, contract="v1", tamper=False, info=None,
                 summed=("build.info", "contracts.tar"), wa_sha="b" * 40):
        agency_sha = agency_sha or self.ag["a"]
        d = os.path.join(self.tmp, f"artifact-{run_id}")
        os.makedirs(d)
        with open(os.path.join(d, "build.info"), "w") as f:
            f.write(info if info is not None else f"sha={agency_sha}\nref=development\nwa_sha={wa_sha}\nat_sha={at_sha}\n")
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

    def deployed(self):
        return read(os.path.join(self.runtime, "state", "deployed"))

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
        name = self.name(self.sha1, "a")
        self.assertEqual(self.current(), f"releases/{name}")
        self.assertEqual(self.head(), self.sha1)
        contracts = os.path.join(self.runtime, "current", "contracts", "claims-v1", "claims.json")
        self.assertEqual(read(contracts), "v1")
        self.assertTrue(os.access(os.path.join(self.runtime, "current", "agency-tools", ".venv", "bin", "python"), os.X_OK))
        self.assertIn(f"at_sha={self.sha1}", read(os.path.join(self.releases, name, ".complete")))
        self.assertEqual(self.deployed(),
                         f"run=101\nsha={self.ag['a']}\nwa_sha={'b' * 40}\nat_sha={self.sha1}\n")
        # Built off to the side, then renamed in: nothing left behind.
        self.assertTrue(all("/releases/.build." in d for d in self.uv_dirs()), self.uv_dirs())
        self.assertEqual(self.listing(), [name])

    def cargo_dirs(self):
        path = self.state + ".cargo"
        return read(path).splitlines() if os.path.exists(path) else []

    def test_installs_the_runs_agency_built_for_this_mac(self):
        self.artifact(101, self.sha1, agency_sha=self.ag["c"])
        done = self.synced(101)
        agency = os.path.join(self.runtime, "current", "agency")
        out = subprocess.run([os.path.join(agency, "agency")], capture_output=True, text=True).stdout
        self.assertEqual(out, "agency c\n")
        for script in AGENCY_SCRIPTS:
            self.assertEqual(read(os.path.join(agency, "scripts", script)), f"{script} c")
        self.assertTrue(os.access(os.path.join(agency, "scripts", "provision_database.sh"), os.X_OK))
        self.assertEqual(read(os.path.join(agency, "build.info")), f"sha={self.ag['c']}\n")
        manifest = subprocess.run([os.path.join(agency, "agency"), "migration-manifest"], capture_output=True, text=True).stdout
        self.assertEqual(manifest, "0001_a.sql 0002_c.sql\n")
        self.assertEqual(read(os.path.join(self.runtime, "state", "provisioned")), manifest)
        self.assertIn(f"built Agency {self.ag['c']} for this Mac", done.stdout)
        # One source worktree and one build cache, kept for the next build.
        self.assertEqual(self.cargo_dirs(), [os.path.join(self.runtime, "agency-src")])
        self.assertTrue(os.path.isdir(os.path.join(self.runtime, "agency-target", "release")))

    def test_each_new_agency_is_built_in_the_same_checkout(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha1, agency_sha=self.ag["e"])
        self.synced(101)
        self.synced(102)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "e"))
        out = subprocess.run([os.path.join(self.runtime, "current", "agency", "agency")],
                             capture_output=True, text=True).stdout
        self.assertEqual(out, "agency e\n")
        self.assertEqual(read(os.path.join(self.runtime, "state", "provisioned")),
                         "0001_a.sql 0002_c.sql 0003_d.sql 0004_e.sql\n")
        # The release before keeps its own agency.
        old = os.path.join(self.releases, self.name(self.sha1, "a"), "agency", "agency")
        self.assertEqual(subprocess.run([old], capture_output=True, text=True).stdout, "agency a\n")
        self.assertEqual(len(set(self.cargo_dirs())), 1)

    def test_a_build_cache_over_its_cap_is_deleted(self):
        self.artifact(101, self.sha1)
        done = self.synced(101, AGENCY_TARGET_CAP_MB="1")
        self.assertIn("deleted the Agency build cache", done.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.runtime, "agency-target")))
        self.assertTrue(os.access(os.path.join(self.runtime, "current", "agency", "agency"), os.X_OK))

    def test_the_same_run_is_not_downloaded_again(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        done = self.synced(101)
        self.assertIn("already installed", done.stdout)
        self.assertEqual(sum("run download" in c for c in self.gh_calls()), 1)

    def test_a_current_release_without_agency_is_rebuilt_for_the_same_run(self):
        # A release installed before the sync built Agency: tools and contracts
        # only, under the old name, with the same run already recorded.
        self.artifact(101, self.sha1)
        self.synced(101)
        old = f"{self.sha1[:12]}-{self.ag['a'][:12]}"
        os.rename(os.path.join(self.releases, self.name(self.sha1, "a")), os.path.join(self.releases, old))
        shutil.rmtree(os.path.join(self.releases, old, "agency"))
        os.remove(os.path.join(self.runtime, "current"))
        os.symlink(f"releases/{old}", os.path.join(self.runtime, "current"))
        done = self.synced(101)
        self.assertNotIn("already installed", done.stdout)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "a"))
        self.assertTrue(os.access(os.path.join(self.runtime, "current", "agency", "agency"), os.X_OK))
        self.assertEqual(read(os.path.join(self.runtime, "state", "previous")).strip(), f"releases/{old}")

    def test_a_new_run_of_the_live_release_does_not_rebuild_it(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        self.artifact(102, self.sha1)
        done = self.synced(102, FAKE_UV_FAIL="1")
        self.assertIn("already current", done.stdout)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "a"))
        self.assertEqual(read(os.path.join(self.runtime, "state", "run-id")).strip(), "102")
        self.assertEqual(len(self.uv_dirs()), 1)

    def test_a_run_that_changes_only_winston_agency_records_its_commit(self):
        # Same Agency and agency-tools, so the same release, left untouched:
        # the deployed record is what says the box moved.
        self.artifact(101, self.sha1)
        self.synced(101)
        marker = os.path.join(self.releases, self.name(self.sha1, "a"), ".complete")
        before = read(marker)
        self.artifact(102, self.sha1, wa_sha="c" * 40)
        self.synced(102)
        self.assertEqual(self.deployed(),
                         f"run=102\nsha={self.ag['a']}\nwa_sha={'c' * 40}\nat_sha={self.sha1}\n")
        self.assertEqual(read(marker), before)

    def test_a_complete_release_is_reused_never_rebuilt(self):
        # Back to a matched set already on disk: no uv, no checkout, same files.
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.artifact(103, self.sha1)
        self.synced(101)
        first = self.name(self.sha1, "a")
        marker = read(os.path.join(self.releases, first, ".complete"))
        self.synced(102)
        done = self.synced(103, FAKE_UV_FAIL="1")
        self.assertIn(f"reusing release {first}", done.stdout)
        self.assertEqual(self.current(), f"releases/{first}")
        self.assertEqual(self.head(), self.sha1)
        self.assertEqual(read(os.path.join(self.releases, first, ".complete")), marker)
        self.assertEqual(len(self.uv_dirs()), 2)
        self.assertEqual(len(self.cargo_dirs()), 2)

    def test_a_release_dir_without_complete_is_rebuilt(self):
        name = self.name(self.sha1, "a")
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
        self.assertEqual(self.listing(), [self.name(self.sha1, "a")])

    # --- cleanup ------------------------------------------------------------

    def test_young_releases_are_kept_old_ones_deleted(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.artifact(103, self.sha1, agency_sha=self.ag["d"])
        self.artifact(104, self.sha2, agency_sha=self.ag["e"])
        r1, r2, r3, r4 = (self.name(self.sha1, "a"), self.name(self.sha2, "c"),
                          self.name(self.sha1, "d"), self.name(self.sha2, "e"))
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
        self.artifact(105, self.sha2, agency_sha=self.ag["e"])
        self.synced(105)
        self.assertEqual(self.listing(), sorted([r3, r4]))
        self.assertEqual(read(os.path.join(self.runtime, "state", "previous")).strip(), f"releases/{r3}")
        worktrees = git("worktree", "list", cwd=os.path.join(self.runtime, "agency-tools.git"))
        self.assertNotIn(r1, worktrees)
        self.assertNotIn(r2, worktrees)

    def test_old_current_and_previous_are_kept(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.artifact(103, self.sha2, agency_sha=self.ag["c"])
        r1, r2 = self.name(self.sha1, "a"), self.name(self.sha2, "c")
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
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.artifact(103, self.sha1, agency_sha=self.ag["d"])
        r1, r2, r3 = (self.name(self.sha1, "a"), self.name(self.sha2, "c"), self.name(self.sha1, "d"))
        self.synced(101)
        self.age(r1, 20, in_use_days=0)
        self.synced(102)
        self.synced(103)
        self.assertEqual(self.listing(), sorted([r1, r2, r3]))
        # Seven days after it was last current or previous, it goes.
        self.age(r1, 20, in_use_days=8)
        self.artifact(104, self.sha2, agency_sha=self.ag["e"])
        self.synced(104)
        self.assertNotIn(r1, self.listing())
        self.assertFalse(os.path.exists(os.path.join(self.runtime, "state", "in-use", r1)))

    def test_previous_is_recorded_before_current_swaps(self):
        # An interrupted swap (killed between the two writes) must never leave
        # the old current unprotected: previous is written first.
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.synced(101)
        r1 = self.name(self.sha1, "a")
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
        name = self.name(self.sha1, "a")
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
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "a"))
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

    def test_a_build_info_without_a_winston_agency_sha_is_refused(self):
        self.refused({"at_sha": self.sha2, "wa_sha": "main"}, "has no winston-agency sha")
        self.assertIn("run=101\n", self.deployed())

    def test_an_unknown_tools_sha_is_refused(self):
        self.refused({"at_sha": "e" * 40}, "cannot fetch agency-tools")

    def test_a_failed_agency_build_keeps_current(self):
        self.refused({"at_sha": self.sha2}, "cargo build failed for Agency", FAKE_CARGO_FAIL="1")

    def test_a_cargo_that_is_not_rustups_is_refused(self):
        # Homebrew's cargo ahead of rustup's on the job's PATH would ignore
        # Agency's rust-toolchain.toml.
        brew = os.path.join(self.tmp, "brew-bin")
        os.makedirs(brew)
        shutil.copy(os.path.join(self.tmp, "bin", "cargo"), os.path.join(brew, "cargo"))
        self.refused({"at_sha": self.sha2}, "is not rustup's cargo", PATH=f"{brew}:{self.env['PATH']}")

    def test_an_unknown_agency_sha_is_refused(self):
        self.refused({"at_sha": self.sha2, "agency_sha": "f" * 40}, "cannot fetch Agency")

    def test_a_failed_uv_sync_keeps_current(self):
        self.refused({"at_sha": self.sha2}, "uv sync --frozen failed", FAKE_UV_FAIL="1")

    def test_a_release_that_cannot_import_keeps_current(self):
        self.refused({"at_sha": self.sha2}, "cannot import one of: agency_tools.missing",
                     SYNC_VERIFY_MODULES="agency_tools.missing")
        # Never marked complete, so never under releases/.
        self.assertEqual(self.listing(), [self.name(self.sha1, "a")])

    def test_no_successful_run_installs_nothing(self):
        done = self.sync(None)
        self.assertEqual(done.returncode, 1)
        self.assertIn("no successful", done.stdout)
        self.assertIsNone(self.current())

    # --- every sync ends by restarting daemons left on an older release ------

    def calls(self):
        return read(self.restarts).splitlines() if os.path.exists(self.restarts) else []

    def restart_calls(self):
        return [c.split(" ", 1)[1] for c in self.calls() if c.startswith("restart ")]

    def test_every_sync_ends_by_restarting_stale_daemons(self):
        self.artifact(101, self.sha1)
        self.synced(101)
        new = "releases/" + self.name(self.sha1, "a")
        # A fresh install provisions the database first; any daemon stopped for
        # it starts next, then the stale ones restart.
        release = os.path.join(self.releases, self.name(self.sha1, "a"))
        self.assertEqual(self.calls(), ["stop ", f"provision {release}", f"start {new}", f"restart {new}"],
                         "ran before the swap, or not at all")
        self.synced(101)  # already installed: a daemon busy last time is retried
        self.artifact(102, self.sha2, tamper=True)
        self.assertEqual(self.sync(102).returncode, 1)  # refused: current unchanged
        self.assertEqual(self.restart_calls(), [new, new, new])

    # --- one sync at a time ----------------------------------------------------

    def holder(self):
        """A live process whose command line names sync_agency_tools, as a sync's does."""
        script = os.path.join(self.tmp, "sync_agency_tools.sh")
        with open(script, "w") as f:
            f.write("sleep 30\n")
        proc = subprocess.Popen(["bash", script])
        self.addCleanup(proc.wait)  # cleanups run last-in first: kill, then reap
        self.addCleanup(proc.kill)
        return proc.pid

    def test_a_sync_exits_while_another_holds_the_lock(self):
        pid = self.holder()
        os.makedirs(os.path.join(self.runtime, "state"))
        lock = os.path.join(self.runtime, "state", "sync.lock")
        os.symlink(str(pid), lock)
        self.artifact(101, self.sha1)
        done = self.synced(101)
        self.assertIn(f"sync {pid} is still running", done.stdout)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.calls(), [], "a second sync touched the daemons")
        self.assertIsNone(self.current())
        self.assertEqual(os.readlink(lock), str(pid), "took a live sync's lock")

    def test_a_lock_left_by_a_dead_sync_is_taken_over(self):
        gone = subprocess.run(["bash", "-c", "echo $$"], capture_output=True, text=True).stdout.strip()
        os.makedirs(os.path.join(self.runtime, "state"))
        lock = os.path.join(self.runtime, "state", "sync.lock")
        os.symlink(gone, lock)
        self.artifact(101, self.sha1)
        done = self.synced(101)
        self.assertIn(f"taking over the lock of sync {gone}", done.stdout)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "a"))
        self.assertFalse(os.path.lexists(lock), "the lock outlived the sync")

    # --- a release that brings migrations ---------------------------------------

    def test_migrations_stop_the_daemons_and_migrate_before_the_swap(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.synced(101)
        old, new = "releases/" + self.name(self.sha1, "a"), "releases/" + self.name(self.sha2, "c")
        before = len(self.calls())
        done = self.synced(102)
        release = os.path.join(self.releases, self.name(self.sha2, "c"))
        self.assertEqual(self.calls()[before:], [f"stop {old}", f"provision {release}", f"start {new}", f"restart {new}"])
        self.assertIn("migrated and provisioned the team database", done.stdout)
        self.assertEqual(self.current(), new)

    def test_the_same_migrations_stop_nothing(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2)
        self.synced(101)
        before = len(self.calls())
        self.synced(102)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha2, "a"))
        self.assertFalse([c for c in self.calls()[before:] if c.startswith(("stop", "provision"))])

    def test_a_busy_daemon_leaves_current_until_a_later_sync(self):
        self.artifact(101, self.sha1)
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.synced(101)
        old = "releases/" + self.name(self.sha1, "a")
        before = len(self.calls())
        done = self.synced(102, FAKE_STOP_STATUS="2")
        self.assertIn("a daemon has a run in flight; current left as it was", done.stdout)
        self.assertEqual(self.current(), old)
        # No restart while the stop waits: it would let the daemons on
        # `current` take jobs again, and they would never all be idle.
        self.assertEqual(self.calls()[before:], [f"stop {old}", f"start {old}"])
        self.assertEqual(read(os.path.join(self.runtime, "state", "run-id")).strip(), "101")
        # The next sync, with the daemons idle, installs it from the built release.
        done = self.synced(102)
        self.assertIn(f"reusing release {self.name(self.sha2, 'c')}", done.stdout)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha2, "c"))

    def test_a_failed_migration_keeps_current_and_restarts_the_daemons_on_it(self):
        self.refused({"at_sha": self.sha2, "agency_sha": self.ag["c"]},
                     "provisioning the team database for release", FAKE_PROVISION_STATUS="1")
        old = "releases/" + self.name(self.sha1, "a")
        self.assertEqual(self.calls()[-2:], [f"start {old}", f"restart {old}"])

    def test_daemons_that_do_not_stop_keep_current(self):
        self.refused({"at_sha": self.sha2, "agency_sha": self.ag["c"]},
                     "the daemons did not all stop for the migration", FAKE_STOP_STATUS="1")
        release = os.path.join(self.releases, self.name(self.sha2, "c"))
        self.assertNotIn(f"provision {release}", self.calls())

    def test_a_failed_provisioning_is_provisioned_again_by_the_next_sync(self):
        # Agency's provisioning commits migrations before its grants and checks:
        # a failure after them leaves no migration pending, so only a finished
        # provisioning is recorded, and the next sync provisions again.
        self.refused({"at_sha": self.sha2, "agency_sha": self.ag["c"]},
                     "provisioning the team database for release", FAKE_PROVISION_STATUS="1")
        release = os.path.join(self.releases, self.name(self.sha2, "c"))
        before = len(self.calls())
        self.synced(102)
        self.assertIn(f"provision {release}", self.calls()[before:])
        self.assertEqual(self.current(), "releases/" + self.name(self.sha2, "c"))

    def test_an_agency_with_no_manifest_keeps_current(self):
        self.refused({"at_sha": self.sha2, "agency_sha": self.ag["c"]},
                     "cannot print its migration manifest", FAKE_MANIFEST_STATUS="1")

    def test_a_failed_restart_fails_the_sync_with_the_release_installed(self):
        self.artifact(101, self.sha1)
        done = self.sync(101, FAKE_RESTART_STATUS="1")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha1, "a"))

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
        release = os.path.realpath(os.path.join(self.releases, self.name(self.sha1, "a")))
        self.assertEqual(seen, {
            "AGENCY_TOOLS_ROOT": f"{release}/agency-tools",
            "AGENCY_PYTHON_BINARY": f"{release}/agency-tools/.venv/bin/python",
            "AGENCY_CONTRACTS_DIR": f"{release}/contracts",
        })
        # What restart_stale_daemons.sh reads: the daemon's pid (exec keeps the
        # launcher's) and the release it resolved.
        record = read(os.path.join(self.runtime, "state", "daemons", "patch")).splitlines()
        self.assertRegex(record[0], r"^pid=\d+$")
        self.assertEqual(record[1], "release=releases/" + self.name(self.sha1, "a"))
        # A later sync swaps `current`; what the daemon holds is still that release, whole.
        self.artifact(102, self.sha2, agency_sha=self.ag["c"])
        self.synced(102)
        self.assertEqual(self.current(), "releases/" + self.name(self.sha2, "c"))
        self.assertEqual(git("rev-parse", "HEAD", cwd=seen["AGENCY_TOOLS_ROOT"]), self.sha1)
        self.assertEqual(read(os.path.join(seen["AGENCY_CONTRACTS_DIR"], "claims-v1", "claims.json")), "v1")

    def test_the_daemon_is_its_releases_agency(self):
        # start_daemon.sh's command, and every other path under `current`
        # (the MCP server script), become the release's own.
        self.artifact(101, self.sha1)
        self.synced(101)
        current = os.path.join(self.runtime, "current")
        release = os.path.realpath(os.path.join(self.releases, self.name(self.sha1, "a")))
        env = self.daemon_env(AGENCY_MCP_SERVER_SCRIPT=f"{current}/agency/scripts/agency_mcp_server.py",
                              SSL_CERT_FILE="/etc/ssl/cert.pem")
        probe = os.path.join(self.tmp, "probe")
        with open(probe, "w") as f:
            f.write('#!/bin/sh\necho "$0 $1|$AGENCY_MCP_SERVER_SCRIPT|$SSL_CERT_FILE"\n"$1"\n')
        os.chmod(probe, 0o755)
        done = subprocess.run(["bash", LAUNCHER, probe, f"{current}/agency/agency"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f"{probe} {release}/agency/agency|"
                         f"{release}/agency/scripts/agency_mcp_server.py|/etc/ssl/cert.pem\nagency a\n")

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
label = os.path.basename(args[-1]).removesuffix(".plist")
if args[0] == "print":
    pid = state["pids"].get(label)
    if pid is None:
        sys.exit(113)
    print(f"{args[-1]} = {{\\n\\tstate = running\\n\\tpid = {pid}\\n}}")
elif args[:2] == ["kickstart", "-k"]:
    sys.exit(1 if state.get("kickstart_fails") else 0)
elif args[0] == "bootout":
    state["pids"].pop(label, None)
elif args[0] == "bootstrap":
    if state.get("bootstrap_fails"):
        sys.exit(5)
    state["pids"][label] = 9999
else:
    sys.exit("fake launchctl: unexpected " + " ".join(args))
json.dump(state, open(path, "w"))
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
    value, *only_if_new = rest
    assert only_if_new in ([], ["NX"]), rest
    if state.get("set_reply"):
        print(state["set_reply"])  # an error reply: redis-cli still exits 0
        sys.exit(0)
    print("" if only_if_new and key in keys else "OK")
    if not (only_if_new and key in keys):
        keys[key] = value
elif command == "GET":
    print(keys.get(key, ""))
elif command == "LLEN":
    # A list is the free-slot count each successive LLEN sees; the last stays.
    value = keys.get(key, 0)
    if isinstance(value, list):
        print(value[0])
        keys[key] = value[1:] or value
    else:
        print(value)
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
        self.add_agent("patch", 1)
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        for name, body in (("launchctl", FAKE_LAUNCHCTL), ("redis-cli", FAKE_REDIS_CLI)):
            fake = os.path.join(bin_dir, name)
            with open(fake, "w") as f:
                f.write(body)
            os.chmod(fake, 0o755)
        self.state = os.path.join(self.tmp, "state.json")
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "AGENCY_RUNTIME_DIR": self.runtime, "FAKE_STATE": self.state,
                    "STOP_JOB": os.path.join(HERE, "stop_launchd_job.sh"), "STOP_JOB_POLL_SECS": "0",
                    "LAUNCH_AGENTS_DIR": os.path.join(self.tmp, "LaunchAgents")}

    def add_agent(self, agent, database):
        workspace = os.path.join(self.runtime, "workspaces", agent)
        os.makedirs(workspace)
        with open(os.path.join(workspace, "agent.env"), "w") as f:
            f.write(f"PORT=8810\nREDIS_URL=redis://127.0.0.1:6379/{database}\nMAX_CONCURRENT_RUNS=2\n")

    def record(self, pid, release, agent="patch"):
        records = os.path.join(self.runtime, "state", "daemons")
        os.makedirs(records, exist_ok=True)
        with open(os.path.join(records, agent), "w") as f:
            f.write(f"pid={pid}\nrelease={release}\n")

    def run_restart(self, pid=4242, free=2, pids=None, mode=(), **state):
        redis = {self.GATE: free, **state.pop("redis", {})}
        with open(self.state, "w") as f:
            json.dump({"pids": {**({} if pid is None else {self.LABEL: pid}), **(pids or {})}, "launchctl": [],
                       "redis": redis, **state}, f)
        done = subprocess.run(["bash", RESTARTER, *mode], env=self.env, capture_output=True, text=True)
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
        # The flag stays, so the daemon takes no new job after this run: with
        # a full queue it is otherwise never idle when a sync looks (#1147).
        self.record(4242, "releases/old")
        done, after = self.run_restart(free=1)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.kickstarted(after), [])
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "stale-restart")
        self.assertIn("it takes no new job and restarts when its 1 run(s) in flight end", done.stdout)

    def test_a_later_sync_restarts_the_daemon_once_its_runs_end(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(free=2, redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.kickstarted(after), [f"kickstart -k gui/{os.getuid()}/{self.LABEL}"])
        self.assertIn("restarted patch", done.stdout)
        self.assertIn(f"{self.GATE}:draining", after["redis"])

    def test_a_later_sync_with_the_run_still_in_flight_keeps_waiting(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(free=0, redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.kickstarted(after), [])
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "stale-restart")
        self.assertEqual(done.stdout.count("restarts when its 2 run(s) in flight end"), 1, done.stdout)

    def test_a_pending_restart_with_unreadable_slots_is_called_off(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(free="WRONGTYPE", redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(self.kickstarted(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")

    def test_a_daemon_back_on_current_takes_jobs_again(self):
        # `current` moved back under a pending restart: same pid, no longer
        # stale, and no boot to clear the flag.
        self.record(4242, self.CURRENT)
        done, after = self.run_restart(free=1, redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.kickstarted(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")
        self.assertIn("its draining flag is off and it takes jobs again", done.stdout)

    def test_a_daemon_on_current_under_another_stops_flag_is_left_alone(self):
        self.record(4242, self.CURRENT)
        done, after = self.run_restart(redis={f"{self.GATE}:draining": "1"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "1", "removed a flag it did not set")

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
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "1", "changed a flag it did not set")
        self.assertIn("already draining; left alone", done.stdout)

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

    # --- stop and start, around a migration --------------------------------------

    def changes(self, after):
        """The launchctl calls that change something, in order."""
        return [c for c in after["launchctl"] if not c.startswith("print")]

    def stopped_list(self):
        path = os.path.join(self.runtime, "state", "stopped-daemons")
        return read(path).splitlines() if os.path.exists(path) else None

    def test_stop_stops_every_idle_daemon_and_lists_it(self):
        # Stale or not: a migration needs every daemon down.
        self.add_agent("scarlett", 2)
        self.record(4242, self.CURRENT)
        done, after = self.run_restart(mode=["stop"], pids={"com.sc0red.agency-scarlett": 5151},
                                       redis={"agency:concurrency:scarlett": 2})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        uid = os.getuid()
        self.assertEqual(self.changes(after), [f"bootout gui/{uid}/{self.LABEL}",
                                               f"bootout gui/{uid}/com.sc0red.agency-scarlett"])
        self.assertEqual(self.stopped_list(), ["patch", "scarlett"])
        self.assertEqual(self.kickstarted(after), [])

    def test_stop_with_any_daemon_busy_stops_none_exits_2_and_keeps_every_flag(self):
        # patch sorts first and is the busy one: scarlett is flagged all the same.
        self.add_agent("scarlett", 2)
        done, after = self.run_restart(mode=["stop"], free=1, pids={"com.sc0red.agency-scarlett": 5151},
                                       redis={"agency:concurrency:scarlett": 2})
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [], "stopped a daemon while another had a run")
        for gate in (self.GATE, "agency:concurrency:scarlett"):
            self.assertEqual(after["redis"].get(f"{gate}:draining"), "stale-restart", "let the daemon take a new job")
        self.assertIn("1 run(s) in flight", done.stdout)
        self.assertIsNone(self.stopped_list())

    def stop_pass(self, state):
        """One sync's migration stop on the keyspace the last pass left."""
        with open(self.state, "w") as f:
            json.dump({**state, "launchctl": []}, f)
        done = subprocess.run(["bash", RESTARTER, "stop"], env=self.env, capture_output=True, text=True)
        with open(self.state) as f:
            return done, json.load(f)

    def test_a_stop_keeps_its_flags_until_a_pass_finds_every_daemon_idle(self):
        # scarlett has a run in flight for three passes; patch is idle throughout.
        self.add_agent("scarlett", 2)
        flags = [f"{self.GATE}:draining", "agency:concurrency:scarlett:draining"]
        state = {"pids": {self.LABEL: 4242, "com.sc0red.agency-scarlett": 5151},
                 "redis": {self.GATE: 2, "agency:concurrency:scarlett": [1, 1, 1, 2]}}
        for number in (1, 2, 3):
            done, state = self.stop_pass(state)
            self.assertEqual(done.returncode, 2, f"pass {number}: " + done.stdout + done.stderr)
            self.assertEqual(self.changes(state), [], f"pass {number} stopped a daemon")
            self.assertEqual([state["redis"].get(flag) for flag in flags], ["stale-restart"] * 2,
                             f"pass {number} lifted a flag")
            self.assertIsNone(self.stopped_list())
        done, state = self.stop_pass(state)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        uid = os.getuid()
        self.assertEqual(self.changes(state), [f"bootout gui/{uid}/{self.LABEL}",
                                               f"bootout gui/{uid}/com.sc0red.agency-scarlett"])
        self.assertEqual(self.stopped_list(), ["patch", "scarlett"])

    def test_stop_with_unreadable_slots_exits_2_and_keeps_every_flag(self):
        self.add_agent("scarlett", 2)
        done, after = self.run_restart(mode=["stop"], free="WRONGTYPE", pids={"com.sc0red.agency-scarlett": 5151},
                                       redis={"agency:concurrency:scarlett": 2})
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        for gate in (self.GATE, "agency:concurrency:scarlett"):
            self.assertEqual(after["redis"].get(f"{gate}:draining"), "stale-restart", "let the daemon take a new job")

    def test_a_kept_stop_flag_is_lifted_by_a_sync_that_is_not_waiting(self):
        # The sync ended another way (a newer run, a refused release): its
        # closing restart lets the daemon on `current` take jobs again.
        self.record(4242, self.CURRENT)
        done, state = self.stop_pass({"pids": {self.LABEL: 4242}, "redis": {self.GATE: 1}})
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        done, after = self.run_restart(free=1, redis=state["redis"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")

    def test_stop_with_a_daemon_it_cannot_drain_exits_1_and_lifts_the_flags_it_set(self):
        self.add_agent("scarlett", 2)
        with open(os.path.join(self.runtime, "workspaces", "scarlett", "agent.env"), "w") as f:
            f.write("PORT=8811\n")
        done, after = self.run_restart(mode=["stop"], pids={"com.sc0red.agency-scarlett": 5151})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left an idle daemon refusing work")

    def test_stop_stops_an_idle_daemon_whose_restart_is_pending(self):
        done, after = self.run_restart(mode=["stop"], redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [f"bootout gui/{os.getuid()}/{self.LABEL}"])
        self.assertEqual(self.stopped_list(), ["patch"])

    def test_stop_with_a_pending_restart_still_busy_exits_2_and_keeps_its_flag(self):
        # scarlett sorts after patch: idle, flagged by this stop, and kept.
        self.add_agent("scarlett", 2)
        done, after = self.run_restart(mode=["stop"], free=1, pids={"com.sc0red.agency-scarlett": 5151},
                                       redis={"agency:concurrency:scarlett": 2,
                                              f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "stale-restart", "called off the restart")
        self.assertEqual(after["redis"].get("agency:concurrency:scarlett:draining"), "stale-restart")
        self.assertIsNone(self.stopped_list())

    def test_stop_with_another_daemon_busy_keeps_a_pending_restarts_flag(self):
        self.add_agent("scarlett", 2)
        done, after = self.run_restart(mode=["stop"], free=2, pids={"com.sc0red.agency-scarlett": 5151},
                                       redis={"agency:concurrency:scarlett": 1,
                                              f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "stale-restart", "called off the restart")
        self.assertEqual(after["redis"].get("agency:concurrency:scarlett:draining"), "stale-restart")

    def test_a_failed_stop_keeps_a_pending_restarts_flag(self):
        self.env["STOP_JOB"] = "false"
        done, after = self.run_restart(mode=["stop"], redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "stale-restart")

    def test_a_daemon_that_does_not_stop_takes_jobs_again(self):
        # Still running after a failed stop: the flag the stop set is lifted,
        # or the daemon would refuse every job until its next restart.
        self.env["STOP_JOB"] = "false"
        done, after = self.run_restart(mode=["stop"])
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left a running daemon refusing work")
        self.assertIn("patch did not stop", done.stdout)

    def test_stop_with_no_daemon_running_stops_nothing(self):
        done, after = self.run_restart(pid=None, mode=["stop"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])

    def test_start_bootstraps_the_stopped_daemons_once(self):
        os.makedirs(os.path.join(self.runtime, "state"), exist_ok=True)
        with open(os.path.join(self.runtime, "state", "stopped-daemons"), "w") as f:
            f.write("patch\n")
        done, after = self.run_restart(pid=None, mode=["start"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        plist = os.path.join(self.env["LAUNCH_AGENTS_DIR"], f"{self.LABEL}.plist")
        self.assertEqual(self.changes(after), [f"bootstrap gui/{os.getuid()} {plist}"])
        self.assertIsNone(self.stopped_list())
        done, after = self.run_restart(pid=None, mode=["start"])
        self.assertEqual(self.changes(after), [])

    def test_a_failed_start_is_retried_by_the_next_sync(self):
        os.makedirs(os.path.join(self.runtime, "state"), exist_ok=True)
        with open(os.path.join(self.runtime, "state", "stopped-daemons"), "w") as f:
            f.write("patch\n")
        done, after = self.run_restart(pid=None, mode=["start"], bootstrap_fails=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("the next sync starts it", done.stdout)
        self.assertEqual(self.stopped_list(), ["patch"], "forgot the daemon it could not start")
        done, after = self.run_restart(pid=None, mode=["start"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([c.split()[0] for c in self.changes(after)], ["bootstrap"])
        self.assertIsNone(self.stopped_list())

    def test_start_leaves_a_loaded_daemon_alone(self):
        os.makedirs(os.path.join(self.runtime, "state"), exist_ok=True)
        with open(os.path.join(self.runtime, "state", "stopped-daemons"), "w") as f:
            f.write("patch\n")
        done, after = self.run_restart(mode=["start"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        self.assertIsNone(self.stopped_list())

    # --- drain-stop: make install-daemon's stop ------------------------------

    def drain_stop(self, **kwargs):
        return self.run_restart(mode=["drain-stop", "patch"], **kwargs)

    def test_drain_stop_waits_for_the_runs_in_flight_then_stops(self):
        self.env["DRAIN_POLL_SECS"] = "0"
        done, after = self.drain_stop(free=[0, 1, 1, 2])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [f"bootout gui/{os.getuid()}/{self.LABEL}"])
        self.assertIn("waiting for 2 run(s) in flight", done.stdout)
        self.assertIn("waiting for 1 run(s) in flight", done.stdout)
        self.assertIn("stopped patch (pid 4242): no run in flight", done.stdout)
        # The stopped daemon keeps the flag; the next one's boot clears it.
        self.assertIn(f"{self.GATE}:draining", after["redis"])

    def test_drain_stop_of_an_idle_daemon_stops_it_at_once(self):
        done, after = self.drain_stop()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [f"bootout gui/{os.getuid()}/{self.LABEL}"])
        self.assertNotIn("waiting", done.stdout)

    def test_drain_stop_at_its_limit_stops_nothing_and_lifts_the_flag(self):
        self.env.update(DRAIN_POLL_SECS="0", DRAIN_STOP_TIMEOUT_SECS="0")
        done, after = self.drain_stop(free=1)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [], "stopped a daemon with a run in flight")
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")
        self.assertIn("1 run(s) still in flight", done.stdout)

    def test_drain_stop_under_another_stops_flag_changes_nothing(self):
        # Only the flag's owner may act: the owner can time out and lift it,
        # reopening admission between a waiter's last slot count and its stop.
        done, after = self.drain_stop(free=2, redis={f"{self.GATE}:draining": "1"})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [], "acted under another stop's flag")
        self.assertIn(f"{self.GATE}:draining", after["redis"], "removed a flag it did not set")
        self.assertIn("another stop is draining it", done.stdout)
        self.assertNotIn("waiting", done.stdout)

    def test_drain_stop_takes_over_a_pending_restarts_flag(self):
        self.env["DRAIN_POLL_SECS"] = "0"
        done, after = self.drain_stop(free=[1, 2], redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [f"bootout gui/{os.getuid()}/{self.LABEL}"])
        self.assertIn("took over the draining flag of its pending restart", done.stdout)
        self.assertIn("waiting for 1 run(s) in flight", done.stdout)
        # Its own now: no sync acts on it while this waits.
        self.assertEqual(after["redis"].get(f"{self.GATE}:draining"), "1")

    def test_drain_stop_at_its_limit_lifts_the_flag_it_took_over(self):
        self.env.update(DRAIN_POLL_SECS="0", DRAIN_STOP_TIMEOUT_SECS="0")
        done, after = self.drain_stop(free=1, redis={f"{self.GATE}:draining": "stale-restart"})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")

    def test_drain_stop_with_unreachable_redis_stops_nothing(self):
        done, after = self.drain_stop(redis_down=True)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.changes(after), [])
        self.assertIn("cannot reach its Redis", done.stdout)

    def test_drain_stop_of_a_daemon_not_running_just_unloads_it(self):
        done, after = self.drain_stop(pid=None)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [])

    def test_drain_stop_on_a_redis_error_reply_stops_nothing(self):
        done, after = self.drain_stop(set_reply="MISCONF Redis is configured to save RDB snapshots")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [], "stopped a daemon it never flagged")
        self.assertIn("MISCONF", done.stdout)

    def test_a_restart_on_a_redis_error_reply_restarts_nothing(self):
        self.record(4242, "releases/old")
        done, after = self.run_restart(set_reply="MISCONF Redis is configured to save RDB snapshots")
        self.assertEqual(self.kickstarted(after), [])

    def test_drain_stop_with_unreadable_slots_lifts_its_flag(self):
        done, after = self.drain_stop(free="WRONGTYPE")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.changes(after), [])
        self.assertNotIn(f"{self.GATE}:draining", after["redis"])
        self.assertIn("cannot read its free slots (WRONGTYPE)", done.stderr)

    def test_an_interrupted_drain_stop_lifts_its_flag(self):
        with open(self.state, "w") as f:
            json.dump({"pids": {self.LABEL: 4242}, "launchctl": [], "redis": {self.GATE: 1}}, f)
        proc = subprocess.Popen(["bash", RESTARTER, "drain-stop", "patch"], env={**self.env, "DRAIN_POLL_SECS": "0.2"},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Interrupt it mid-wait: once its flag is set and it has polled again.
        deadline = time.time() + 20
        while f"{self.GATE}:draining" not in read(self.state) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        proc.terminate()
        out, err = proc.communicate(timeout=20)
        with open(self.state) as f:
            after = json.load(f)
        self.assertEqual(proc.returncode, 1, out + err)
        self.assertNotIn(f"{self.GATE}:draining", after["redis"], "left the daemon refusing work")
        self.assertEqual(self.changes(after), [])
        self.assertIn("interrupted", out)

    def test_drain_restart_waits_then_kickstarts(self):
        self.env["DRAIN_POLL_SECS"] = "0"
        done, after = self.run_restart(mode=["drain-restart", "patch"], free=[1, 2])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.changes(after), [f"kickstart -k gui/{os.getuid()}/{self.LABEL}"])
        self.assertIn("restarted patch (pid 4242): no run in flight", done.stdout)


class DaemonPlistTest(unittest.TestCase):
    """launchd cuts a gui-domain job's ExitTimeOut to 60 s; the plist says so."""

    PLIST = os.path.join(os.path.dirname(HERE), "launchd", "com.sc0red.agency-daemon.plist")

    def test_exit_timeout_is_what_launchd_allows(self):
        import plistlib

        with open(self.PLIST, "rb") as handle:
            job = plistlib.loads(handle.read().replace(b"@", b"x"))
        self.assertLessEqual(job["ExitTimeOut"], 60)

    def test_the_launcher_runs_under_the_installed_bash(self):
        # The daemon's TCC responsible process is the first non-Apple binary
        # the job execs: the bash install-daemon names, never /bin/bash.
        import plistlib

        with open(self.PLIST) as handle:
            job = plistlib.loads(handle.read().replace("@BASH@", "/brew/bin/bash").replace("@", "x").encode())
        self.assertEqual(job["ProgramArguments"][2].split()[:2], ["exec", "/brew/bin/bash"])


class LaunchAgentTest(unittest.TestCase):
    """The launchd job's own ProgramArguments, run as launchd would run them.

    launchd may open nothing on the external SSD (every run exited 78,
    EX_CONFIG, before the script started), so bash opens the log: the plist
    names no StandardOutPath/StandardErrorPath, and its command appends both
    streams of the script to the log and returns the script's status.
    """

    PLIST = os.path.join(os.path.dirname(HERE), "launchd", "com.sc0red.agency-tools-sync.plist")

    def rendered(self, script, runtime, bash="/brew/bin/bash"):
        import plistlib

        with open(self.PLIST) as handle:
            text = (handle.read().replace("@SCRIPT@", script).replace("@RUNTIME@", runtime)
                    .replace("@PATH@", "/usr/bin:/bin").replace("@HOME@", runtime).replace("@BASH@", bash))
        return plistlib.loads(text.encode())

    def run_job(self, body, work=None):
        if work is None:
            work = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, work)
        script = os.path.join(work, "job.sh")
        with open(script, "w") as handle:
            handle.write(body)
        # The job's bash: a stand-in that says it ran, then runs the script.
        bash = os.path.join(work, "job-bash")
        with open(bash, "w") as handle:
            handle.write(f'#!/bin/bash\necho "job-bash $*" >> "{work}/job-bash.log"\nexec /bin/bash "$@"\n')
        os.chmod(bash, 0o755)
        job = self.rendered(script, work, bash)
        status = subprocess.run(job["ProgramArguments"], env=job["EnvironmentVariables"], stdin=subprocess.DEVNULL, capture_output=True).returncode
        log = os.path.join(work, "sync.log")
        return work, status, read(log) if os.path.exists(log) else None

    def test_the_job_names_its_home_and_runtime(self):
        # rustup (cargo's proxy) and gh look under HOME; the job never relies
        # on launchd's defaults for it.
        env = self.rendered("/x/sync.sh", "/x")["EnvironmentVariables"]
        self.assertEqual(env["HOME"], "/x")
        self.assertEqual(env["AGENCY_RUNTIME_DIR"], "/x")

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

    def test_the_script_runs_under_the_installed_bash(self):
        # /bin/bash only opens the log; the script runs under the bash
        # install-sync names, so every program the sync starts asks TCC as
        # that bash, never as itself (each new release's agency is a new path).
        work, status, log = self.run_job('echo ran\n')
        self.assertEqual(status, 0)
        self.assertEqual(log, "ran\n")
        self.assertEqual(read(os.path.join(work, "job-bash.log")), f"job-bash {work}/job.sh\n")

    def test_the_script_status_is_the_job_status(self):
        _, status, log = self.run_job('echo failing; exit 3\n')
        self.assertEqual(status, 3)
        self.assertEqual(log, "failing\n")


if __name__ == "__main__":
    unittest.main()
