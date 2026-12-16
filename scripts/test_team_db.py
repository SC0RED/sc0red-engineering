"""scripts/team_db_server.sh against a fake postgres, and
scripts/team_db_move_off_docker.sh against a fake docker, launchctl, security,
op, Postgres (postgres, psql, pg_restore) and fakes of the scripts it runs
(team_db.sh, restart_stale_daemons.sh, stop_launchd_job.sh), all in a
temporary directory.

Run: python3 scripts/test_team_db.py   (make test-team-db)
"""

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "team_db_server.sh")
MOVE = os.path.join(HERE, "team_db_move_off_docker.sh")
MAKEFILE = os.path.join(HERE, os.pardir, "Makefile")
PLIST = os.path.join(HERE, os.pardir, "launchd", "com.sc0red.agency-team-db.plist")

# Postgres installs its own handlers whatever it inherits (bash starts a
# background job with SIGINT ignored), so this one does too. It records its
# argv, then each signal it gets; SIGINT and SIGTERM end it with 0.
FAKE_POSTGRES = """#!/usr/bin/env python3
import os, signal, sys, time
out = os.environ["FAKE_PG_OUT"]
if os.environ.get("FAKE_PG_EXIT"):
    sys.exit(int(os.environ["FAKE_PG_EXIT"]))
def got(sig, _frame):
    open(out + ".signals", "a").write(signal.Signals(sig).name + "\\n")
    sys.exit(0)
signal.signal(signal.SIGINT, got)
signal.signal(signal.SIGTERM, got)
open(out + ".args", "w").write("\\n".join(sys.argv[1:]))
open(out + ".pid", "w").write(str(os.getpid()))
while True:
    time.sleep(0.05)
"""


def write(path, text, mode=0o755):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)
    os.chmod(path, mode)


def read(path):
    with open(path) as handle:
        return handle.read()


class Server(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.runtime = os.path.join(self.dir, "runtime")
        self.pg_bin = os.path.join(self.dir, "pg")
        write(os.path.join(self.pg_bin, "postgres"), FAKE_POSTGRES)
        self.out = os.path.join(self.dir, "postgres")
        self.env = {**os.environ, "AGENCY_RUNTIME_DIR": self.runtime, "FAKE_PG_OUT": self.out}

    def tearDown(self):
        shutil.rmtree(self.dir)

    def cluster(self):
        write(os.path.join(self.runtime, "team-db", "data", "PG_VERSION"), "16\n", 0o600)
        write(os.path.join(self.runtime, "team-db", "pg-bin"), self.pg_bin + "\n", 0o644)

    def wait_for(self, path):
        deadline = time.time() + 10
        while not os.path.exists(path):
            self.assertLess(time.time(), deadline, f"{path} never appeared")
            time.sleep(0.05)

    def test_no_cluster_exits_0_without_starting_postgres(self):
        # Exit 0: launchd's KeepAlive (SuccessfulExit false) leaves it stopped.
        done = subprocess.run([SERVER], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("no cluster", done.stdout)
        self.assertFalse(os.path.exists(self.out + ".args"))

    def test_serves_on_loopback_5460_with_its_socket_in_team_db(self):
        self.cluster()
        launcher = subprocess.Popen([SERVER], env=self.env, stdout=subprocess.PIPE, text=True)
        try:
            self.wait_for(self.out + ".pid")
            args = read(self.out + ".args").splitlines()
        finally:
            launcher.send_signal(signal.SIGTERM)
            launcher.wait(timeout=10)
            launcher.stdout.close()
        self.assertEqual(args[:2], ["-D", os.path.join(self.runtime, "team-db", "data")])
        self.assertIn("listen_addresses=127.0.0.1", args)
        self.assertIn("port=5460", args)
        self.assertIn("unix_socket_directories=" + os.path.join(self.runtime, "team-db"), args)

    def test_launchd_sigterm_is_a_fast_shutdown_and_exit_0(self):
        # Postgres's SIGTERM waits for every client to leave, and the daemons'
        # pools never do; launchd SIGKILLs at 60 s. So the launcher sends SIGINT.
        self.cluster()
        launcher = subprocess.Popen([SERVER], env=self.env, stdout=subprocess.PIPE, text=True)
        self.wait_for(self.out + ".pid")
        launcher.send_signal(signal.SIGTERM)
        self.assertEqual(launcher.wait(timeout=10), 0)
        launcher.stdout.close()
        self.assertEqual(read(self.out + ".signals").split(), ["SIGINT"])

    def test_a_crash_is_the_jobs_exit_status(self):
        # Non-zero: launchd restarts it.
        self.cluster()
        done = subprocess.run([SERVER], env={**self.env, "FAKE_PG_EXIT": "3"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 3, done.stderr)

    def test_missing_postgres_fails(self):
        self.cluster()
        os.remove(os.path.join(self.pg_bin, "postgres"))
        done = subprocess.run([SERVER], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn("is missing", done.stderr)


# Every fake appends "<name> <args>" to $CALLS, one line per call.
LOG = 'printf "%s\\n" "$(basename "$0") $*" >> "$CALLS"\n'
FAKES = {
    "bin/docker": "#!/usr/bin/env bash\n" + LOG + """case "$*" in
  "inspect "*) echo "$FAKE_CONTAINER_RUNNING" ;;
  *"SHOW server_version_num"*) echo 160015 ;;
  *pg_dumpall*) printf '%s\\n' 'CREATE ROLE agency_team_admin;' \\
      "ALTER ROLE agency_team_admin WITH SUPERUSER LOGIN PASSWORD 'SCRAM-admin';" \\
      'CREATE ROLE agency_team_writer;' "ALTER ROLE agency_team_writer WITH LOGIN PASSWORD 'SCRAM-writer';" ;;
  *"pg_dump "*) echo DUMP ;;
  *"exec agency-team-pg psql"*) echo "$FAKE_COUNTS_BEFORE" | tr , '\\n' ;;
esac
""",
    "bin/launchctl": "#!/usr/bin/env bash\n" + LOG + """case "$1" in
  print) for agent in $FAKE_LOADED; do [ "$2" = "gui/$(id -u)/com.sc0red.agency-$agent" ] && exit 0; done; exit 113 ;;
esac
""",
    "bin/security": "#!/usr/bin/env bash\necho service-account-token\n",
    # As on this Mac from a background process: op answers only with its
    # desktop-app probe turned off.
    "bin/op": "#!/usr/bin/env bash\n" + LOG
              + '[ "${OP_LOAD_DESKTOP_APP_SETTINGS:-}" = false ] || { echo "op: would hang on the desktop app" >&2; exit 1; }\n'
              + "echo admin-password\n",
    "pg/postgres": "#!/usr/bin/env bash\necho \"postgres (PostgreSQL) $FAKE_NATIVE_VERSION (Homebrew)\"\n",
    "pg/psql": "#!/usr/bin/env bash\n" + LOG + """case "$*" in
  *-Atc*) echo "$FAKE_COUNTS_AFTER" | tr , '\\n' ;;
  *) cat >> "$CALLS.restored" ;;
esac
""",
    "pg/pg_restore": "#!/usr/bin/env bash\n" + LOG + "[ \"$PGPASSWORD\" = admin-password ]\n",
    "scripts/team_db.sh": "#!/usr/bin/env bash\n" + LOG + """if [ "${1:-}" = --no-provision ]; then
  mkdir -p "$AGENCY_RUNTIME_DIR/team-db/data"
  touch "$AGENCY_RUNTIME_DIR/team-db/data/PG_VERSION"
  echo "$FAKE_PG_BIN" > "$AGENCY_RUNTIME_DIR/team-db/pg-bin"
else
  [ -z "$FAKE_PROVISION_FAILS" ]
fi
""",
    "scripts/restart_stale_daemons.sh": "#!/usr/bin/env bash\n" + LOG + """[ "$1" = drain-stop ] && [ "$2" = "$FAKE_DRAIN_FAILS" ] && exit 1
[ "$1" = start ] && [ -n "$FAKE_START_FAILS" ] && exit 1
exit 0
""",
    "scripts/stop_launchd_job.sh": "#!/usr/bin/env bash\n" + LOG + """case "$1" in *agency-team-db) [ -z "$FAKE_SERVER_STOP_FAILS" ] ;; esac
""",
}
BEFORE = "public.events 5,public.runs 2"


class Move(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        for name, text in FAKES.items():
            write(os.path.join(self.dir, name), text)
        shutil.copy(MOVE, os.path.join(self.dir, "scripts"))
        self.runtime = os.path.join(self.dir, "runtime")
        for agent, env in (("patch", "PORT=8810\n"), ("scarlett", "PORT=8811\n"), ("notes", "X=1\n")):
            write(os.path.join(self.runtime, "workspaces", agent, "agent.env"), env, 0o644)
        self.home = os.path.join(self.dir, "home")
        for label in ("com.sc0red.agency-tools-sync", "com.sc0red.agency-team-db"):
            write(os.path.join(self.home, "Library", "LaunchAgents", label + ".plist"), "<plist/>", 0o644)
        self.calls = os.path.join(self.dir, "calls")
        self.data = os.path.join(self.runtime, "team-db", "data")
        pg_bin = os.path.join(self.dir, "pg")
        self.env = {
            **os.environ,
            "PATH": os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"],
            "HOME": self.home, "AGENCY_RUNTIME_DIR": self.runtime, "CALLS": self.calls,
            "TEAM_DB_PG_BIN": pg_bin, "FAKE_PG_BIN": pg_bin,
            "FAKE_CONTAINER_RUNNING": "true", "FAKE_LOADED": "patch scarlett",
            "FAKE_NATIVE_VERSION": "16.15", "FAKE_COUNTS_BEFORE": BEFORE, "FAKE_COUNTS_AFTER": BEFORE,
            "FAKE_DRAIN_FAILS": "", "FAKE_PROVISION_FAILS": "", "FAKE_START_FAILS": "", "FAKE_SERVER_STOP_FAILS": "",
        }

    def tearDown(self):
        shutil.rmtree(self.dir)

    def move(self, **env):
        done = subprocess.run([os.path.join(self.dir, "scripts", "team_db_move_off_docker.sh")],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        calls = read(self.calls).splitlines() if os.path.exists(self.calls) else []
        return done, calls

    def at(self, calls, pattern):
        """Index of the one call matching pattern."""
        found = [i for i, call in enumerate(calls) if re.search(pattern, call)]
        self.assertEqual(len(found), 1, f"{pattern!r} in {calls}")
        return found[0]

    def assert_none(self, calls, pattern):
        self.assertEqual([c for c in calls if re.search(pattern, c)], [], pattern)

    def assert_daemons_and_sync_back(self, calls):
        self.at(calls, r"^restart_stale_daemons\.sh start$")
        self.at(calls, r"^launchctl bootstrap gui/\d+ .*com\.sc0red\.agency-tools-sync\.plist$")

    def test_moves_with_writers_stopped_and_counts_matching(self):
        done, calls = self.move()
        self.assertEqual(done.returncode, 0, done.stderr)
        order = [
            r"^stop_launchd_job\.sh gui/\d+/com\.sc0red\.agency-tools-sync$",
            r"^restart_stale_daemons\.sh drain-stop patch$",
            r"^restart_stale_daemons\.sh drain-stop scarlett$",
            r"^docker exec agency-team-pg pg_dumpall ",
            r"^docker exec agency-team-pg pg_dump ",
            r"^docker update --restart no agency-team-pg$",
            r"^docker stop agency-team-pg$",
            r"^team_db\.sh --no-provision$",
            r"^pg_restore ",
            r"^team_db\.sh ?$",
            r"^restart_stale_daemons\.sh start$",
            r"agency-tools-sync\.plist$",
        ]
        steps = [self.at(calls, pattern) for pattern in order]
        self.assertEqual(steps, sorted(steps), calls)
        # Only daemons: an agent.env with no PORT is no daemon.
        self.assert_none(calls, r"drain-stop notes")
        self.assert_none(calls, r"^docker start|restart unless-stopped|com\.sc0red\.agency-team-db")
        self.assertEqual(read(os.path.join(self.runtime, "state", "stopped-daemons")).split(), ["patch", "scarlett"])
        # Every role but the admin initdb already made, with its password hash.
        restored = read(self.calls + ".restored")
        self.assertNotIn("agency_team_admin", restored)
        self.assertIn("ALTER ROLE agency_team_writer WITH LOGIN PASSWORD 'SCRAM-writer';", restored)
        self.assertIn("row counts match: 2 tables, 7 rows", done.stdout)

    def test_a_daemon_not_loaded_is_not_stopped(self):
        done, calls = self.move(FAKE_LOADED="patch")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_none(calls, r"drain-stop scarlett")
        self.assertEqual(read(os.path.join(self.runtime, "state", "stopped-daemons")).split(), ["patch"])

    def assert_undone(self, done, calls):
        self.assertEqual(done.returncode, 1)
        stop = self.at(calls, r"^stop_launchd_job\.sh gui/\d+/com\.sc0red\.agency-team-db$")
        policy = self.at(calls, r"^docker update --restart unless-stopped agency-team-pg$")
        start = self.at(calls, r"^docker start agency-team-pg$")
        self.assertLess(stop, policy)
        self.assertLess(policy, start)
        self.assertLess(start, self.at(calls, r"^restart_stale_daemons\.sh start$"))
        self.assert_daemons_and_sync_back(calls)
        self.assertFalse(os.path.exists(self.data), "the new cluster was kept")

    def test_a_count_that_differs_undoes_the_move(self):
        done, calls = self.move(FAKE_COUNTS_AFTER="public.events 4,public.runs 2")
        self.assertIn("row counts differ", done.stderr)
        self.assert_undone(done, calls)
        self.assert_none(calls, r"^team_db\.sh ?$")

    def test_a_table_missing_after_the_restore_undoes_the_move(self):
        done, calls = self.move(FAKE_COUNTS_AFTER="public.events 5")
        self.assertIn("row counts differ", done.stderr)
        self.assert_undone(done, calls)

    def test_a_server_that_does_not_stop_keeps_every_writer_stopped(self):
        # The partial cluster may still serve 5460; the container has the only
        # whole copy.
        done, calls = self.move(FAKE_PROVISION_FAILS="1", FAKE_SERVER_STOP_FAILS="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("the daemons and the sync stay stopped", done.stderr)
        self.assertTrue(os.path.exists(self.data))
        self.assert_none(calls, r"^docker start|restart_stale_daemons\.sh start|bootstrap")

    def test_a_failed_provisioning_undoes_the_move(self):
        done, calls = self.move(FAKE_PROVISION_FAILS="1")
        self.assert_undone(done, calls)

    def test_daemons_that_do_not_start_again_fail_the_run(self):
        # Moved, but not serving: never reported as done.
        done, calls = self.move(FAKE_START_FAILS="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("not every daemon started", done.stderr)
        self.assertIn("moved, but not everything started again", done.stderr)
        self.assertNotIn("done:", done.stdout)
        # Both are tried, and the move is not undone.
        self.assert_daemons_and_sync_back(calls)
        self.assert_none(calls, r"^docker start")

    def test_a_daemon_that_does_not_stop_idle_changes_nothing(self):
        done, calls = self.move(FAKE_DRAIN_FAILS="scarlett")
        self.assertEqual(done.returncode, 1)
        self.assertIn("scarlett did not stop idle; nothing changed", done.stderr)
        self.assert_none(calls, r"^docker (exec agency-team-pg pg_dump|update|stop|start)")
        self.assert_none(calls, r"^team_db\.sh")
        self.assert_daemons_and_sync_back(calls)

    def assert_refused(self, done, calls, says):
        self.assertEqual(done.returncode, 1)
        self.assertIn(says, done.stderr)
        self.assert_none(calls, r"^(stop_launchd_job|restart_stale_daemons|team_db)\.sh|^docker (update|stop|start)|bootstrap")

    def test_refuses_when_the_move_has_run(self):
        os.makedirs(self.data)
        done, calls = self.move()
        self.assert_refused(done, calls, "already exists")

    def test_refuses_when_the_container_is_not_running(self):
        done, calls = self.move(FAKE_CONTAINER_RUNNING="false")
        self.assert_refused(done, calls, "nothing to move")

    def test_refuses_a_postgres_older_than_the_containers(self):
        # pg_restore must read the container's dump.
        done, calls = self.move(FAKE_NATIVE_VERSION="16.9")
        self.assert_refused(done, calls, "no older than agency-team-pg's 160015")

    def test_refuses_another_major_version(self):
        done, calls = self.move(FAKE_NATIVE_VERSION="17.2")
        self.assert_refused(done, calls, "the move needs 16")

    def test_refuses_without_the_servers_job_installed(self):
        os.remove(os.path.join(self.home, "Library", "LaunchAgents", "com.sc0red.agency-team-db.plist"))
        done, calls = self.move()
        self.assert_refused(done, calls, "make install-team-db")


class OpCallers(unittest.TestCase):
    """op probes the 1Password desktop app's group container on every call,
    and macOS blocks that read for a background process, so op hangs. Every
    script here that calls op turns the probe off before its first call, and
    so does one that only exports the service account's token for a child that
    calls op (start_daemon.sh, for the daemon)."""

    CALL = re.compile(r"(?<![\w./-])op\s+(read|item|run|inject|whoami)\b")
    TOKEN = "export OP_SERVICE_ACCOUNT_TOKEN"
    SETTING = "export OP_LOAD_DESKTOP_APP_SETTINGS=false"

    def test_every_script_that_calls_op_turns_the_desktop_app_probe_off_first(self):
        callers = []
        for name in sorted(os.listdir(HERE)):
            if not name.endswith(".sh"):
                continue
            code = [line for line in read(os.path.join(HERE, name)).splitlines() if not line.lstrip().startswith("#")]
            calls = [number for number, line in enumerate(code) if self.CALL.search(line)]
            if not calls and not any(line.strip() == self.TOKEN for line in code):
                continue
            callers.append(name)
            setting = [number for number, line in enumerate(code) if line.strip() == self.SETTING]
            self.assertTrue(setting, f"{name} gives op its token without `{self.SETTING}`")
            if calls:
                self.assertLess(setting[0], calls[0], f"{name} calls op before `{self.SETTING}`")
        self.assertEqual(callers, ["start_daemon.sh", "team_db.sh", "team_db_move_off_docker.sh",
                                   "test_daemon_survival.sh"])


class Job(unittest.TestCase):
    """The job's exec chain and its install."""

    def test_job_execs_homebrew_bash_not_apples(self):
        # /bin/bash only opens the log; the launcher runs under @BASH@, so
        # Postgres reaches the SSD with Homebrew bash's one TCC grant.
        text = read(PLIST)
        self.assertIn('<string>exec @BASH@ "$0" &gt;&gt;"$1" 2&gt;&amp;1</string>', text)
        self.assertNotIn("<key>StandardOutPath</key>", text)

    def test_install_team_db_refuses_apples_bash_and_renders_every_placeholder(self):
        makefile = read(MAKEFILE)
        recipe = re.search(r"^install-team-db:.*?\n((?:\t.*\n)+)", makefile, re.MULTILINE).group(1)
        self.assertIn("$(call check-job-bash,install-team-db)", recipe)
        placeholders = set(re.findall(r"@[A-Z]+@", read(PLIST)))
        rendered = set(re.findall(r'"s\|(@[A-Z]+@)\|', recipe))
        self.assertEqual(placeholders, rendered)
        self.assertNotIn("launchctl bootstrap", recipe)


if __name__ == "__main__":
    unittest.main()
