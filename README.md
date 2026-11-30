# sc0red-engineering

<img src="workspaces/patch/avatars/patch.jpg" alt="Patch" width="140" align="right">
<img src="workspaces/scarlett/avatars/scarlett.jpg" alt="Scarlett" width="140" align="right">

The Agency workspaces for sc0red's engineering agents. **Patch** (Claude) plans, builds, fixes and merges. **Scarlett** (Codex) reviews plans and pull requests. They work the cards on the GitHub Project boards: NeuroBloom (`neurobloom-lilly` project 2) and, later, Winston (`SC0RED` project 1).

## How work moves

The board is the state. Every two minutes, Patch's `board-check` schedule rule runs `agency_tools.board.sweep` in preRun and stops before any LLM run. The sweep claims cards in the agents' columns and dispatches each stage as a `routing.internal` task:

| Column | Agent | Stage (taskType) | Ends with |
|---|---|---|---|
| New → Triage | Patch | `triage-<board>` | `board.rate_value` (the issue's `## Business value` section and the Business Value field, per that board's guide; → Backlog), or `board.block` |
| Plan → Planning | Patch | `plan` | `board.submit_plan` (→ Plan Review), `board.propose_split`, or `board.block` |
| Plan Review | Scarlett | `plan-review` | `board.post_verdict` (approve → Ready for Development) |
| Ready for Development → In Development | Patch | `build` | `board.open_for_review` (→ Code Review) |
| Code Review | Scarlett | `code-review` | read-only review (diff, Astra, GitHub CI; she never runs the PR's code), then `scarlett/review/<base>` posted by `scarlett.post_review` (the gate's `scarlett-review`; only Scarlett's code-review stage holds it), or `board.block` with the findings |
| Code Review | Patch | `code-review` | merge through the gate once Scarlett's status is on the head, deploy watched, then `board.merged` |
| Hotfix | Patch | `hotfix` | two PRs (production fix and trunk back-merge), then `board.open_for_review`; the card moves on only when both have merged. A single-trunk repo (production branch = default branch) has one PR and no back-merge |

Rollout order for the single-trunk hotfix: the agency-tools release whose `board.open_for_review` registers a single-trunk hotfix as one PR (and marks it hotfix for Scarlett) must be deployed through the Agency runtime and synced into `current` (`make sync-tools`), and the daemons restarted onto it, before this workspace is installed. An older release refuses a hotfix without a back-merge.

Rollout order for the run-failure retry: the agency-tools release whose `board.sweep` writes the `waiting for a new release` record and retries it must be synced into `current` (`make sync-tools`) and Patch's daemon restarted onto it. Until then a run-failure block waits in Blocked for a person, and a card blocked before that release keeps its old `waiting for you` record and is never retried on its own.

Rollout order for Triage: the agency-tools release with `board.rate_value` and the Triage column must be synced into `current` (`make sync-tools`) before this workspace is installed. An older release refuses the `Triage` stage in `boards.json` and the whole sweep stops, planning and builds included. Bare `make`'s `tool-refs` check, run against the synced release, fails until then.

Each board rates with its own guide. A board's `Triage` stage in `boards.json` names its own task type, whose rule and template cite that board's guide: Winston's is `triage-winston`, citing engineering-standards `shared/business-value-winston.md`. A board with no `Triage` stage leaves its New cards in New, unrated; NeuroBloom has none until its own guide is in.

Triage is the cheap stage: Sonnet at low effort, 15 turns, a 10-minute timeout and a read-only run token. The sweep dispatches it after every other stage, so with Patch's one slot per board a plan or build waits behind at most one triage run. A rating is a proposal: the owner changes the Business Value field on the board, and a level already there stands (`board.rate_value` refuses a different one).

Plans have no human gate (owner 11/28): Scarlett's approval moves the card to Ready for Development, and a split puts its sub-issues in Plan and closes the parent. A card stops for the owner only in the cases in `shared/owner-calls.md`: a finding rated likely or very likely still open at the plan-review round cap, or one owner-only call (money, family or staff copy, clinical judgment, policy) asked as one question with a recommendation through `board.block`. PRs have no per-PR human approval; they merge when the gate's and GitHub's rules are met, and Scarlett's status stands for green CI (which runs bare `make`) and her Astra "merge" on that head. Only Scarlett posts it; the gate's merge checks that GitHub shows it.

Each stage's tool allowlist holds only that stage's board moves. Patch's own run token has no Projects permission, so the board tools are the only way a card moves. Every stage rule sets `runTimeoutSecs`, and a failed or timed-out run is re-dispatched once by the sweep, then blocked with the reason. That block does not wait for the owner: its Agent record names the column and the agency-tools release the failed runs used, and once a different release is installed (synced into `current` and the daemons restarted onto it) the sweep moves the card back to that column and starts it fresh. On the same release it stays in Blocked, so it never loops. Only a block an agent asks through `board.block`, and the sweep's blocks that need a person to check something (a dispatch whose task id never landed, a refused dispatch, a PR the board cannot follow), wait for the owner.

The full design is in `ENGINEERING_TEAM_DESIGN.md` (the lead's copy, beside this checkout).

## Layout

- `workspaces/<agent>/agency.yaml`: the rules. `scripts/check_workspace.py` pins each stage's allowlist, so a change to what a stage may do changes that table in the same PR.
- `workspaces/patch/boards.json`: the board config, by board name: project, repos (each with the `production_branch` a hotfix's fix must target), stages and run slots. The sweep step in `agency.yaml` names a board here, and `board.open_for_review` and `board.merged` read the same file for a repo's production branch, so no agent ever supplies it.
- `workspaces/<agent>/templates/`: one prompt per stage. Each opens with `## Intent` and cites engineering-standards rather than restating it.
- `workspaces/<agent>/identity/`: SOUL and IDENTITY.
- `workspaces/<agent>/agent.env`: daemon settings the launchd job loads (`MAX_CONCURRENT_RUNS`: Patch 2, Scarlett 2, each the sum of that agent's `slots` over every board in `boards.json`, since the sweep counts slots per board; `REDIS_URL`, required, a database of each agent's own, since Agency's keys are not namespaced by agent; the agency-tools and contracts paths below).
- Every stage rule runs at most one job per card: `singleFlightKey: '{{ repo }}#{{ issue }}'`, `singleFlightFailClosed: true`, and a `singleFlightTtlSecs` of at least `runTimeoutSecs` plus the sweep's 30-minute queue wait. A second dispatch of a stage for a card (two overlapping sweeps) waits behind that stage's live run, then stops when the card has left its column (Scarlett's plan review also stops when her verdict names the plan comment's current revision, its id and `updated_at`). The lock is per stage rule, not across stages; `board.open_for_review`'s registration relies on it because only the stage of the card's current column can register.
- The `board-check` rule in `workspaces/patch/agency.yaml` names each board to sweep as the `board.sweep` `board` argument, a key in `boards.json`, which holds that board's config (project, repos, which column dispatches which agent and stage, run slots); who a block mentions is `BOARD_NOTIFY_LOGIN` in each `agent.env`. The sweep dispatches each stage with context `{project, repo, issue, column, attempt}`, plus `pull_number` for both Code Review turns.

## The Agency and agency-tools the daemons run

Both daemons run the Agency, agency-tools and contracts the box runs, never a dev checkout or a hand install. `scripts/sync_agency_tools.sh` installs the newest successful "Deploy Agency runtime" run on SC0RED/Agency into `/Volumes/SSD/agency-runtime`. It takes agency-tools at that run's `build.info` `at_sha` (a detached worktree, `uv sync --frozen --no-dev --no-editable`) and the run's `contracts.tar`, both checked against the artifact's `SHA256SUMS`. The run's own binary is the box's Linux build, so the sync builds Agency for this Mac at the run's `build.info` `sha` (`cargo build --release --locked --bin agency`, as the deploy does) into the release's `agency/`: the binary, the Agency scripts that go with it (`agency_mcp_server.py`, `provision_database.sh`, `lifecycle_provision.sql`), `build.info`, and `migrations` (the version of every migration it applies). It builds in one kept checkout (`agency-src/`) with one kept cargo cache (`agency-target/`), so a new Agency recompiles only what changed; the cache is deleted after a build once it passes `AGENCY_TARGET_CAP_MB` (10 GB). No GitHub Actions minutes are spent on a macOS build. `current` is swapped atomically only after the release imports `board.sweep` and `scarlett.post_review` and its `agency/` is built from the run's sha. Any failure before the swap leaves `current` as it was and exits 1; a failure after it (recording the run id, pruning) exits 1 with the new release already current and whole.

- **The sync job:** `make install-sync` copies `sync_agency_tools.sh`, `restart_stale_daemons.sh`, `run_on_release.sh`, `team_db.sh` and `stop_launchd_job.sh` into `/Volumes/SSD/agency-runtime/bin/` (rerun it after changing any of them) and loads the launchd job that runs that copy (never this checkout) every 10 minutes and at load (log: `/Volumes/SSD/agency-runtime/sync.log`). Its PATH carries cargo (the build), docker and op (the team database). `make sync-tools` kickstarts it. Only launchd runs the sync, and it never starts the job while a run is alive, so syncs never overlap and there is no lock. One-time setup: give `/bin/bash` Full Disk Access (System Settings → Privacy & Security → Full Disk Access → +, ⌘⇧G `/bin/bash`). macOS blocks launchd jobs from the external SSD otherwise, so the job opens its log through bash, never through launchd's own `StandardOutPath`.
- **Immutable releases:** each release is built in a temporary directory, marked `.complete` last, and renamed into `releases/`. An existing release is reused, never rebuilt. A release is deleted only when it is neither `current` nor the previous release and both its build and its last time in use (as `current` or previous, recorded in `state/in-use/`) are over 7 days ago. The previous release is recorded before `current` swaps, so an interrupted swap leaves no release unprotected.
- **One release per daemon:** the daemon is `current/agency/agency`, and `agent.env` names `AGENCY_TOOLS_ROOT`, `AGENCY_PYTHON_BINARY`, `AGENCY_CONTRACTS_DIR` and `AGENCY_MCP_SERVER_SCRIPT` under `current`. Each daemon's launchd job starts it through `scripts/run_on_release.sh`, which resolves `current` once, at spawn, to the real release path, rewrites every environment value and argument under `current` to it and execs the daemon. A sync never changes the code under a running daemon; a restart picks up the new release, binary and tools together. Every sync ends with `restart_stale_daemons.sh`, which restarts each daemon on an older release once it has no run in flight.
- **Migrations:** a daemon verifies its database at boot and never migrates it. When `current`'s `agency/migrations` names a version `agency-team-pg` has not applied (`team_db.sh pending`), the restarter does what a deploy does on the box: once every running daemon is idle, it stops them all, provisions the database for `current` (`team_db.sh`, Agency's own `provision_database.sh`), and starts them again. A run in flight defers the migration to a later sync.
- **Rollback:** point `current` at the previous release and restart the daemons. The sync leaves it there until a newer successful deploy run appears and is installed, so the lasting fix is a new deploy.

## The daemons on this Mac

Each agent is one `agency` daemon under launchd in the owner's login session (`gui/<uid>`), label `com.sc0red.agency-<agent>`, rendered from `launchd/com.sc0red.agency-daemon.plist`. Patch serves on 127.0.0.1:8810, Scarlett on 127.0.0.1:8811 (`AGENCY_BIND_LOOPBACK=true`: loopback only). Install in this order:

1. `make install-sync`, then wait for the sync log to show the release installed: Agency, agency-tools and contracts in `/Volumes/SSD/agency-runtime/current` (above).
2. `make team-db`: the team database, idempotent (`scripts/team_db.sh`), provisioned with `current`'s agency. The 1Password item "Agency team daemons" (Engineering) is created once with generated values: the daemons' shared `AGENCY_AGENT_TOKEN`, `AGENCY_INTERNAL_EVENT_TOKEN` and `AGENCY_RUN_CLAIM_KEY`, and both database logins. The Docker container `agency-team-pg` (postgres:16.15-alpine, `127.0.0.1:5460`, volume `agency-team-pgdata`, `--restart unless-stopped`) holds database `agency_team`; its superuser `agency_team_admin` migrates, and Agency's own `provision_database.sh` provisions it. The daemons serve as `agency_team_writer`, an ordinary login. After this first run, the sync's restarter migrates it whenever a release brings migrations.
3. `make install-daemon AGENT=patch`, then `AGENT=scarlett`: each agent's workspace beside the vendored `shared/` in `/Volumes/SSD/agency-runtime/workspaces/`, the launcher `scripts/start_daemon.sh`, and the launchd job, (re)loaded. A loaded job is booted out first, which waits for the daemon to drain its runs (up to 5 minutes).
4. `make daemon-health AGENT=<agent>`; `make test-survival AGENT=<agent>` (layer 2 below).

How it runs:

- **Launch:** launchd runs `/bin/bash -c 'exec /bin/bash start_daemon.sh <agent> >>log 2>&1'`, so bash, not launchd, opens the log on the SSD. `start_daemon.sh` sources the installed `agent.env`, reads the 1Password service-account token from the login-keychain item `OP_SERVICE_ACCOUNT_KEYCHAIN_ITEM` names, and execs the daemon through `run_on_release.sh`, so the job's pid is the daemon's. KeepAlive restarts it (at most every 30 s); on stop launchd sends SIGTERM, allows 330 s for the drain, then kills what is left in the job's own process group.
- **Orphaned runs (known risk):** Agency starts claude and its python tools in process groups of their own, and launchd, unlike systemd's cgroup on the Linux boxes, kills only the job's group. A normal stop drains runs first, but if the daemon crashes or is SIGKILLed, a run in flight keeps going under no daemon, and the restarted daemon can start the same stage beside it. Until Agency reaps its own children on macOS (SC0RED/Agency#1057), after a daemon crash check `pgrep -lf 'claude -p'` for claude processes whose parent is gone, and stop them by PID.
- **Per daemon, on the SSD:** `/Volumes/SSD/agency-runtime/<agent>/agency.log`, `audit.log` (`AGENCY_AUDIT_LOG_PATH`; each tool call and its result, the board sweep's included) and `events-buffer.jsonl` (`AGENCY_EVENTS_BUFFER_PATH`, where events wait while Postgres is down).
- **No inbound network:** `AGENCY_BIND_LOOPBACK=true`, so the daemon listens on 127.0.0.1 only (needs an agency with Agency PR "op token and bind address").
- **Secrets:** `AGENCY_OP_BINDINGS_FILE` is `workspaces/<agent>/op-bindings.json`, key to `op://` reference, never a value. Agency's SecretManager resolves them with the service account "The Agency" (Engineering vault), kept in the login keychain as `sc0red-agency-op-service-account`, so the 1Password app's lock never matters. Agency withholds that token from every run and tool it starts; only its own `op` child gets it.
- **TLS:** the tools' python (the python.org framework build) has no CA bundle, so `agent.env` sets `SSL_CERT_FILE=/etc/ssl/cert.pem`.

**The owner's manual steps** (layer 2 parts a script must not do):

- **Reboot:** the login keychain stays locked until you log in, so the daemon can't read its service-account token: `start_daemon.sh` exits 1 and launchd retries every 30 s. Once you log in, check `make daemon-health AGENT=patch` and that `audit.log` shows a new `board.sweep` within 2 minutes. Docker Desktop must start at login too (it restarts `agency-team-pg`).
- **Sleep attempt:** the Mac is set never to sleep; try it anyway (Apple menu → Sleep), wake it, and check the same two things.
- **Locked 1Password app:** lock it and check that the next sweep still runs (the daemons use the service account, never the app).
- **Separation of duties:** every service account we have reads the whole Engineering vault, so Patch's daemon can read Scarlett's App key. The design's fix is the owner's: a vault and service account per agent, and each daemon under its own macOS user.

Shared discipline (the constitution, engineering loop, shipping, review core, issue guides) lives in engineering-standards' `shared/`. `workspaces/shared/` vendors exactly the docs the templates cite, unedited, and `systemDocRoots: [..]` resolves `{{system-doc:shared/...}}` against it. To pick up a change in engineering-standards, run `make vendor-shared` and commit the result; never edit the copy here.

## Checks

Bare `make` runs every check:

- `check-structure`: no symlinks, `check_workspace.py` (with its self-test), `test-sync` (the sync, `run_on_release.sh` and `restart_stale_daemons.sh` against a fake `gh`, `uv`, `cargo`, `launchctl`, `redis-cli` and `team_db.sh` and local agency-tools and Agency origins, in temporary directories only), and `test-stop-launchd-job` (`stop_launchd_job.sh`, which `install-daemon` runs before it swaps anything and `install-sync` before it reloads: bootout, then wait up to 30 minutes until `launchctl print` no longer finds the job, against a fake `launchctl`). Actions runs this subset.
- `check-system-docs`: each vendored doc in `workspaces/shared/` is byte-identical to `$(ENGINEERING_STANDARDS)/shared`.
- `validate-workspace`: `agency validate-workspace` on each workspace, staged beside the vendored `shared/`, with `AGENCY_BIN` built from Agency `development`.
- `tool-refs`: agency-tools' `validate_workspace.py`, so every `module.python` reference resolves in `$(AGENCY_TOOLS)` (by default the synced release under `/Volumes/SSD/agency-runtime/current`).
