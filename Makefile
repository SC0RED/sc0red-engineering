.PHONY: check check-structure no-symlinks check-workspace test-sync test-stop-launchd-job test-job-path check-system-docs \
        validate-workspace tool-refs vendor-shared pyyaml sync-tools install-sync help \
        team-db install-team-db test-team-db install-daemon daemon-health test-survival test-database-volume

.DEFAULT_GOAL := check

# Sibling checkouts this repo is checked against. Override on the command line
# or in the environment when they live elsewhere.
#   ENGINEERING_STANDARDS  engineering-standards checkout; workspaces/shared/
#                          vendors exactly the docs of its shared/ that the
#                          templates cite ({{system-doc:shared/...}}), unedited
#   AGENCY_TOOLS           agency-tools the tool refs must resolve in; by
#                          default the release the daemons run (sync-tools)
#   AGENCY_BIN             an `agency` binary built from Agency development
ENGINEERING_STANDARDS ?= ../agency-standards
AGENCY_TOOLS ?= $(AGENCY_RUNTIME_DIR)/current/agency-tools
AGENCY_BIN ?= $(shell command -v agency 2>/dev/null)
# An agent is a directory under workspaces/ that holds an agent.env. Its
# AGENCY_AGENT_ROLE (builder or reviewer) names the role directory it shares
# with the other agents of that role: workspaces/roles/<role>/ (SOUL, IDENTITY,
# avatar, templates).
AGENTS := $(patsubst workspaces/%/agent.env,%,$(wildcard workspaces/*/agent.env))
# stage-workspace,<agent>,<dir>: lay an agent's workspace into <dir>/<agent> as
# its daemon runs it: its role's directory first, then its own on top (real
# copies; the runtime refuses symlinks). install-daemon and the checks that
# read a whole workspace stage it this way.
define stage-workspace
role=$$(sed -n 's/^AGENCY_AGENT_ROLE=//p' "workspaces/$(1)/agent.env") && mkdir -p "$(2)/$(1)" \
	&& cp -R "workspaces/roles/$${role:?workspaces/$(1)/agent.env has no AGENCY_AGENT_ROLE}/." "workspaces/$(1)/." "$(2)/$(1)/"
endef
# stage-workspaces,<target>: every agent's workspace beside the vendored
# shared/, the layout the daemons run, in a temporary $$stage under the repo
# (gitignored .validate.*/) that is removed when the recipe's shell exits.
define stage-workspaces
stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "$(1): could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	for agent in $(AGENTS); do \
		$(call stage-workspace,$$agent,$$stage) || { echo "$(1): could not stage $$agent's workspace"; exit 1; }; \
	done; \
	cp -R workspaces/shared "$$stage/" || { echo "$(1): could not stage workspaces/shared"; exit 1; }
endef
# Where sync-tools installs the box's agency-tools + contracts, and the launchd
# job that refreshes it. Fixed (`override`, so neither the command line nor the
# environment changes it): every agent.env and check_workspace.py name it.
override AGENCY_RUNTIME_DIR := /Volumes/SSD/agency-runtime
SYNC_LABEL := com.sc0red.agency-tools-sync
SYNC_PLIST := $(HOME)/Library/LaunchAgents/$(SYNC_LABEL).plist
# The bash both launchd jobs run their script under: bash as this shell
# resolves it, Homebrew's. The first non-Apple binary a launchd job execs is
# its TCC "responsible process", and every program the job starts asks TCC for
# the SSD as that binary. Under Apple's /bin/bash, every program asked on its
# own, so each new release's agency (a new path) needed a grant of its own,
# and one unanswered prompt blocked every SSD open (12/01). Under this bash
# they all share its one grant. Apple's bash is refused.
JOB_BASH := $(shell command -v bash 2>/dev/null)
define check-job-bash
case "$(JOB_BASH)" in "" | /bin/* | /usr/bin/*) echo "$(1): bash on PATH is '$(JOB_BASH)', not Homebrew's; the job's SSD grant is its bash's (put Homebrew's bin first on PATH)"; exit 1 ;; esac
endef

check: check-structure check-system-docs validate-workspace tool-refs ## Every check (bare make)
	@echo "sc0red-engineering: every check passed"

# The checks that need no private sibling checkout: the subset Actions runs,
# since this repo has no credentials for engineering-standards, agency-tools
# or Agency.
check-structure: no-symlinks check-workspace test-sync test-stop-launchd-job test-job-path test-team-db test-database-volume ## Checks that need no sibling checkout (Actions)

# The Agency runtime rejects a symlink that escapes the workspace root, and the
# vendored shared docs are a real sibling directory, never a link.
no-symlinks:
	@found=$$(find workspaces -type l); \
	if [ -n "$$found" ]; then echo "symlink(s) under workspaces/, which the runtime refuses:"; echo "$$found"; exit 1; fi; \
	echo "no-symlinks: OK"

# The design's promises: stage rules, pinned allowlists, timeouts, the board
# check that never runs an LLM, concurrency, and teams that share no board,
# port or Redis database. Self-test first.
check-workspace: pyyaml
	@python3 scripts/check_workspace.py --self-test >/dev/null || (python3 scripts/check_workspace.py --self-test; exit 1)
	@python3 scripts/check_workspace.py

# scripts/sync_agency_tools.sh, scripts/run_on_release.sh and
# scripts/restart_stale_daemons.sh against a fake gh, uv, cargo, launchctl,
# redis-cli and team_db.sh and local agency-tools and Agency origins, all in
# temporary directories under the repo (gitignored .validate.*/).
test-sync:
	@stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "test-sync: could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	TMPDIR="$$stage" python3 scripts/test_sync_agency_tools.py >"$$stage/out" 2>&1 \
		&& echo "test-sync: OK" || { cat "$$stage/out"; exit 1; }

# scripts/stop_launchd_job.sh against a fake launchctl (every stop waits for
# launchd to let the old job go before anything is swapped; install-daemon's
# goes through restart_stale_daemons.sh drain-stop, which first waits for the
# daemon's runs), in a temporary
# directory under the repo.
test-stop-launchd-job:
	@stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "test-stop-launchd-job: could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	TMPDIR="$$stage" python3 scripts/test_stop_launchd_job.py >"$$stage/out" 2>&1 \
		&& echo "test-stop-launchd-job: OK" || { cat "$$stage/out"; exit 1; }

# scripts/job_path.sh, and the PATH install-daemon and install-sync give their
# jobs: the pinned toolchains win over Homebrew's.
test-job-path:
	@stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "test-job-path: could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	TMPDIR="$$stage" python3 scripts/test_job_path.py >"$$stage/out" 2>&1 \
		&& echo "test-job-path: OK" || { cat "$$stage/out"; exit 1; }

# scripts/team_db_server.sh against a fake postgres, and
# scripts/team_db_move_off_docker.sh against a fake docker, launchctl, op,
# Postgres and the scripts it runs, in a temporary directory under the repo.
test-team-db:
	@stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "test-team-db: could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	TMPDIR="$$stage" python3 scripts/test_team_db.py >"$$stage/out" 2>&1 \
		&& echo "test-team-db: OK" || { cat "$$stage/out"; exit 1; }

# scripts/test_database_volume.sh against a fake hdiutil, diskutil and mount,
# in a temporary directory under the repo.
test-database-volume:
	@stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "test-database-volume: could not make a staging directory"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	TMPDIR="$$stage" python3 scripts/test_database_volume.py >"$$stage/out" 2>&1 \
		&& echo "test-database-volume: OK" || { cat "$$stage/out"; exit 1; }

# Run the launchd sync job now. Only launchd runs scripts/sync_agency_tools.sh,
# and it never starts the job while a run is alive, so syncs never overlap;
# kickstart without -k leaves a running sync alone. Output: the sync log.
sync-tools: ## Run the agency-tools sync job now (after install-sync)
	@launchctl print "gui/$$(id -u)/$(SYNC_LABEL)" >/dev/null 2>&1 || { echo "sync-tools: $(SYNC_LABEL) is not loaded; run make install-sync"; exit 1; }
	@launchctl kickstart -p "gui/$$(id -u)/$(SYNC_LABEL)" && echo "sync-tools: started; see $(AGENCY_RUNTIME_DIR)/sync.log"

# Copy the sync script, the daemon restarter it runs, the daemon launcher and
# what the restarter runs to migrate (team_db.sh, stop_launchd_job.sh) into
# $(AGENCY_RUNTIME_DIR)/bin (each replaced by a rename, so a run never reads a
# half-copied file), then render the launchd job (every 10 minutes and at
# load) against that copy and (re)load it: the job never depends on this
# checkout. Rerun after changing any of them. PATH is the directories of the
# tools below as this shell resolves them (scripts/job_path.sh), in this order: cargo builds Agency
# and must be rustup's (the only one that honours rust-toolchain.toml), so its
# directory comes before /usr/local/bin, where Homebrew's cargo is; op and
# brew reach the team database (brew only finds the Postgres a first cluster
# is initialized with). HOME is this shell's (rustup, gh).
SYNC_TOOLS := cargo gh uv git python3 redis-cli op brew
install-sync: ## Install the scripts + load the launchd job that runs the sync
	@$(call check-job-bash,install-sync)
	@path=$$(scripts/job_path.sh $(SYNC_TOOLS)):/usr/bin:/bin || { echo "install-sync: no PATH for the job"; exit 1; }; \
	mkdir -p "$(AGENCY_RUNTIME_DIR)/bin" "$(dir $(SYNC_PLIST))" || exit 1; \
	install -S -m 0755 scripts/sync_agency_tools.sh scripts/restart_stale_daemons.sh scripts/run_on_release.sh \
		scripts/team_db.sh scripts/stop_launchd_job.sh "$(AGENCY_RUNTIME_DIR)/bin/" || exit 1; \
	new="$(SYNC_PLIST).new"; trap 'rm -f "$$new"' EXIT; \
	sed -e "s|@SCRIPT@|$(AGENCY_RUNTIME_DIR)/bin/sync_agency_tools.sh|g" -e "s|@RUNTIME@|$(AGENCY_RUNTIME_DIR)|g" \
		-e "s|@PATH@|$$path|g" -e "s|@HOME@|$(HOME)|g" -e "s|@BASH@|$(JOB_BASH)|g" launchd/$(SYNC_LABEL).plist > "$$new" || exit 1; \
	plutil -lint -s "$$new" || { echo "install-sync: rendered plist is invalid; nothing loaded"; exit 1; }; \
	mv "$$new" "$(SYNC_PLIST)" || exit 1; \
	domain="gui/$$(id -u)"; \
	scripts/stop_launchd_job.sh "$$domain/$(SYNC_LABEL)" || { echo "install-sync: $(SYNC_LABEL) did not stop; nothing loaded"; exit 1; }; \
	launchctl bootstrap "$$domain" "$(SYNC_PLIST)" || exit 1; \
	echo "install-sync: $(SYNC_LABEL) loaded; log $(AGENCY_RUNTIME_DIR)/sync.log"

team-db: ## Create/start the team Postgres, then migrate + provision it (idempotent)
	@scripts/team_db.sh

# Install the team database server: scripts/team_db_server.sh into
# $(AGENCY_RUNTIME_DIR)/bin (replaced by a rename) and its launchd job
# (launchd/com.sc0red.agency-team-db.plist) rendered into LaunchAgents. Nothing
# is loaded here: team_db.sh loads the job once there is a cluster (a fresh
# install's make team-db, or scripts/team_db_move_off_docker.sh). A job already
# loaded keeps running; the new launcher and plist take effect at its next
# load. Needs Homebrew's postgresql@16.
TEAM_DB_LABEL := com.sc0red.agency-team-db
TEAM_DB_PLIST := $(HOME)/Library/LaunchAgents/$(TEAM_DB_LABEL).plist
install-team-db: ## Install the team Postgres server's script + launchd job (Homebrew postgresql@16)
	@$(call check-job-bash,install-team-db)
	@test -x "$$(brew --prefix postgresql@16 2>/dev/null)/bin/postgres" || { echo "install-team-db: no Homebrew postgresql@16 (brew install postgresql@16)"; exit 1; }; \
	mkdir -p "$(AGENCY_RUNTIME_DIR)/bin" "$(AGENCY_RUNTIME_DIR)/team-db" "$(dir $(TEAM_DB_PLIST))" || exit 1; \
	install -S -m 0755 scripts/team_db_server.sh "$(AGENCY_RUNTIME_DIR)/bin/" || exit 1; \
	new="$(TEAM_DB_PLIST).new"; trap 'rm -f "$$new"' EXIT; \
	sed -e "s|@SERVER@|$(AGENCY_RUNTIME_DIR)/bin/team_db_server.sh|g" -e "s|@LOG@|$(AGENCY_RUNTIME_DIR)/team-db/postgres.log|g" \
		-e "s|@RUNTIME@|$(AGENCY_RUNTIME_DIR)|g" -e "s|@BASH@|$(JOB_BASH)|g" launchd/$(TEAM_DB_LABEL).plist > "$$new" || exit 1; \
	plutil -lint -s "$$new" || { echo "install-team-db: rendered plist is invalid; nothing installed"; exit 1; }; \
	mv "$$new" "$(TEAM_DB_PLIST)" || exit 1; \
	if launchctl print "gui/$$(id -u)/$(TEAM_DB_LABEL)" >/dev/null 2>&1; then \
		echo "install-team-db: installed; $(TEAM_DB_LABEL) is running and takes it up at its next load"; \
	else \
		echo "install-team-db: installed; make team-db (or scripts/team_db_move_off_docker.sh) loads $(TEAM_DB_LABEL)"; \
	fi

# Install one agent's daemon: its workspace (its role's directory with its own
# on top, stage-workspace above) beside the vendored shared/, the
# launcher, and its launchd job (launchd/com.sc0red.agency-daemon.plist,
# label com.sc0red.agency-<agent>), then (re)load the job. Everything is
# staged first; only then is a loaded job booted out (which waits for the
# daemon to drain its runs), the staged copies renamed into place and the job
# bootstrapped. PATH is the directories of the tools a run uses, as this shell
# resolves them (scripts/job_path.sh), the pinned toolchains first: rustup's
# cargo (its rustc honours a repo's rust-toolchain.toml) and pyenv's python3
# come before /usr/local/bin, where Homebrew's newer rustc and its python3
# (no yaml) are, or a run's make builds and tests with the wrong ones (12/04,
# Agency#1103). An agent's agent.env must carry the daemon settings (PORT and
# the rest).
AGENT ?=
DAEMON_TOOLS := cargo python3 claude op gh git uv make docker node
DAEMON_AGENT = $(if $(filter $(AGENT),$(AGENTS)),$(AGENT),$(error AGENT must be one of $(AGENTS)))
install-daemon: ## Install + (re)load an agent's daemon: AGENT=patch
	@grep -q '^PORT=' workspaces/$(DAEMON_AGENT)/agent.env || { echo "install-daemon: workspaces/$(AGENT)/agent.env has no daemon settings (PORT)"; exit 1; }
	@$(call check-job-bash,install-daemon)
	@test -x "$(AGENCY_RUNTIME_DIR)/current/agency/agency" || { echo "install-daemon: no agency in $(AGENCY_RUNTIME_DIR)/current; run make install-sync and let the sync install a release"; exit 1; }
	@path=$$(scripts/job_path.sh $(DAEMON_TOOLS)):/usr/bin:/bin:/usr/sbin:/sbin || { echo "install-daemon: no PATH for the job"; exit 1; }; \
	label="com.sc0red.agency-$(AGENT)"; plist="$(HOME)/Library/LaunchAgents/$$label.plist"; domain="gui/$$(id -u)"; \
	ws="$(AGENCY_RUNTIME_DIR)/workspaces"; stage="$$ws/.staging-$(AGENT)"; new="$$plist.new"; \
	trap 'rm -rf "$$new" "$$stage"' EXIT; \
	mkdir -p "$(AGENCY_RUNTIME_DIR)/bin" "$$ws" "$(AGENCY_RUNTIME_DIR)/$(AGENT)" "$(dir $(SYNC_PLIST))" || exit 1; \
	sed -e "s|@LABEL@|$$label|g" -e "s|@LAUNCHER@|$(AGENCY_RUNTIME_DIR)/bin/start_daemon.sh|g" -e "s|@AGENT@|$(AGENT)|g" \
		-e "s|@LOG@|$(AGENCY_RUNTIME_DIR)/$(AGENT)/agency.log|g" -e "s|@RUNTIME@|$(AGENCY_RUNTIME_DIR)|g" \
		-e "s|@PATH@|$$path|g" -e "s|@BASH@|$(JOB_BASH)|g" launchd/com.sc0red.agency-daemon.plist > "$$new" || exit 1; \
	plutil -lint -s "$$new" || { echo "install-daemon: rendered plist is invalid; nothing changed"; exit 1; }; \
	rm -rf "$$stage" && mkdir -p "$$stage" || exit 1; \
	{ $(call stage-workspace,$(AGENT),$$stage) && cp -R workspaces/shared "$$stage/"; } || { echo "install-daemon: could not stage the workspace; nothing changed"; exit 1; }; \
	install -m 0755 scripts/start_daemon.sh scripts/run_on_release.sh scripts/test_database_volume.sh "$$stage/" || { echo "install-daemon: could not stage the launchers; nothing changed"; exit 1; }; \
	command -v redis-cli >/dev/null || { echo "install-daemon: no redis-cli on PATH (the stop waits on the daemon's run slots)"; exit 1; }; \
	AGENCY_RUNTIME_DIR="$(AGENCY_RUNTIME_DIR)" scripts/restart_stale_daemons.sh drain-stop $(AGENT) || { echo "install-daemon: $$label did not stop idle; nothing was swapped or loaded"; exit 1; }; \
	mv "$$stage/start_daemon.sh" "$$stage/run_on_release.sh" "$$stage/test_database_volume.sh" "$(AGENCY_RUNTIME_DIR)/bin/" || exit 1; \
	for dir in $(AGENT) shared; do \
		rm -rf "$$stage/old-$$dir"; \
		if [ -e "$$ws/$$dir" ]; then mv "$$ws/$$dir" "$$stage/old-$$dir" || exit 1; fi; \
		mv "$$stage/$$dir" "$$ws/$$dir" || exit 1; \
	done; \
	mv "$$new" "$$plist" || exit 1; \
	launchctl bootstrap "$$domain" "$$plist" || exit 1; \
	echo "install-daemon: $$label loaded; log $(AGENCY_RUNTIME_DIR)/$(AGENT)/agency.log"

daemon-health: ## Show an agent's launchd state + /api/health: AGENT=patch
	@launchctl print "gui/$$(id -u)/com.sc0red.agency-$(DAEMON_AGENT)" | grep -E '^\s+(state|pid|last exit code|runs) ='
	@port=$$(sed -n 's/^PORT=//p' "$(AGENCY_RUNTIME_DIR)/workspaces/$(AGENT)/agent.env"); \
	health=$$(curl -fsS --max-time 5 "http://127.0.0.1:$$port/api/health") || { echo "daemon-health: no answer on $$port"; exit 1; }; echo "$$health"

# Layer 2 of the test plan on this Mac: the daemon survives a restart, a
# Postgres outage and a launchd reload. Reboot, sleep and a locked 1Password
# are the owner's manual steps (README).
test-survival: ## Layer-2 survival checks against the installed daemon: AGENT=patch
	@scripts/test_daemon_survival.sh "$(DAEMON_AGENT)"

check-system-docs: pyyaml
	@test -d "$(ENGINEERING_STANDARDS)/shared" || { echo "ENGINEERING_STANDARDS=$(ENGINEERING_STANDARDS) has no shared/"; exit 1; }
	@python3 scripts/check_workspace.py --shared "$(ENGINEERING_STANDARDS)/shared"

# check_workspace.py reads YAML: every target that runs it depends on this one.
pyyaml:
	@python3 -c "import yaml" 2>/dev/null || pip3 install --quiet pyyaml

# The daemon's own loader, on the layout the daemon runs: each workspace (its
# role's directory with its own on top) beside the vendored shared/.
validate-workspace:
	@test -x "$(AGENCY_BIN)" || { echo "AGENCY_BIN must name an agency binary built from Agency development (got '$(AGENCY_BIN)')"; exit 1; }
	@$(call stage-workspaces,validate-workspace); \
	for agent in $(AGENTS); do \
		"$(AGENCY_BIN)" validate-workspace "$$stage/$$agent" || exit 1; \
	done

# Every module.python reference resolves in agency-tools: each workspace's
# rules and, staged as the daemon runs it, its role's templates.
tool-refs:
	@test -f "$(AGENCY_TOOLS)/scripts/validate_workspace.py" || { echo "AGENCY_TOOLS=$(AGENCY_TOOLS) is not an agency-tools checkout"; exit 1; }
	@$(call stage-workspaces,tool-refs); \
	for agent in $(AGENTS); do \
		python3 "$(AGENCY_TOOLS)/scripts/validate_workspace.py" --workspace "$$stage/$$agent" --tools-root "$(AGENCY_TOOLS)" || exit 1; \
	done
	@echo "tool-refs: OK"

# Re-vendor workspaces/shared/ from engineering-standards: exactly the shared/
# docs the templates cite, copied unedited. check-system-docs fails on drift.
vendor-shared: pyyaml ## Copy the cited shared/ docs from engineering-standards
	@test -d "$(ENGINEERING_STANDARDS)/shared" || { echo "ENGINEERING_STANDARDS=$(ENGINEERING_STANDARDS) has no shared/"; exit 1; }
	@docs=$$(python3 scripts/check_workspace.py --cited-shared) || exit 1; \
	test -n "$$docs" || { echo "vendor-shared: no template cites a shared/ doc; workspaces/shared/ left as it was"; exit 1; }; \
	stage=$$(mktemp -d "$(CURDIR)/.validate.XXXXXX") || { echo "vendor-shared: could not make a staging directory; workspaces/shared/ left as it was"; exit 1; }; \
	trap 'rm -rf "$$stage"' EXIT; \
	for doc in $$docs; do \
		test -f "$(ENGINEERING_STANDARDS)/shared/$$doc" || { echo "vendor-shared: $(ENGINEERING_STANDARDS)/shared/$$doc is missing; workspaces/shared/ left as it was"; exit 1; }; \
		mkdir -p "$$stage/shared/$$(dirname "$$doc")" && cp "$(ENGINEERING_STANDARDS)/shared/$$doc" "$$stage/shared/$$doc" || exit 1; \
	done; \
	if [ -e workspaces/shared ]; then mv workspaces/shared "$$stage/previous" || exit 1; fi; \
	mv "$$stage/shared" workspaces/shared || { \
		if [ ! -e "$$stage/previous" ] || mv "$$stage/previous" workspaces/shared; then \
			echo "vendor-shared: could not install the new copy; workspaces/shared/ left as it was"; exit 1; fi; \
		trap - EXIT; \
		echo "vendor-shared: could not install the new copy nor restore the old one; the old copy is at $$stage/previous"; exit 1; }; \
	echo "vendor-shared: $$(find workspaces/shared -type f | wc -l | tr -d ' ') doc(s) from $(ENGINEERING_STANDARDS)/shared"

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-18s %s\n",$$1,$$2}'
