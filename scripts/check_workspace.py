#!/usr/bin/env python3
"""Structural gate for the engineering teams' workspaces.

An agent is a directory under workspaces/ holding an agent.env, whose
AGENCY_AGENT_ROLE (builder or reviewer) says which rules below apply to it;
its workspace is that directory laid over workspaces/roles/<role>/ (SOUL,
IDENTITY, avatar, templates), as the install stages it. A team is a builder,
the boards in its boards.json, and the one reviewer those boards name. No
agent's name is written in this file.

The Agency loader (`agency validate-workspace`) checks that a workspace boots;
agency-tools' validate_workspace.py checks that every tool reference resolves.
Neither knows what this design promises, so this checks that:

- every stage rule is a routing.internal rule with a positive runTimeoutSecs
  (a run that hangs must end as failed, so the board check can restart it);
- every stage rule's tool allowlist is exactly the pinned set for that role
  and stage, so no stage can make a card move it doesn't own, and nothing
  outside agency_tools.board.* can touch the board;
- no rule anywhere (stage, schedule or preRun) reaches a tool that could move a
  card except through agency_tools.board.*;
- each schedule rule ends its preRun in predicate.always_stop and grants no
  tools, so no LLM run is ever queued for it, and each builder's board check
  runs board.sweep every fifteen minutes, the safety net; a reviewer has no
  schedule;
- a stage run's end starts a board check: every agent is sent its own
  job.run_completed events (internalEvents and the run-end provider, one
  bearer secret), and its one routing.run-end rule matches exactly its stage
  rules' route ids, so a board check (never a stage run) cannot start
  another. A builder's rule queues board.sweep (scheduled_tasks.run_async:
  Agency waits 15 seconds for the rule and a pass takes longer) for exactly
  the boards its schedule sweeps, and its `board-check` internal rule does
  the same; a reviewer's dispatches that task to her team's builder. Each
  stops in preRun and grants no tools;
- every swept stage's stall_minutes outlasts its rule's runTimeoutSecs plus
  queue wait, so the sweep never counts a live run as stalled;
- the runner per role (builder claude-cli, reviewer codex), its model named, so
  no agent runs on its CLI's default;
- MAX_CONCURRENT_RUNS in each agent.env equals the agent's run slots summed
  over its team's swept boards (the sweep counts slots per board);
- every stage rule declares githubRunToken, so each run gets a token minted
  for its card's repo as the agent's own App (BOARD_GITHUB_APP_ID and
  BOARD_GITHUB_APP_PRIVATE_KEY, which each daemon binds to its own App), and
  that token has no Projects permission, so only the board tools move cards;
  a reviewer's has no contents write, so she cannot push, and a builder's has
  no statuses write;
- every stage rule's githubRunToken reads is exactly the pinned map, so a
  run's git and gh get a read-only token for each repo in it and write only
  the card's repo. A builder's stage on a board with a spec repo (SPEC_REPOS)
  reads, for each repo on that board, the board's other repos and the spec
  repo: a feature there spans them, so a run in one must read the rest. A
  builder's stage also reads BUILD_READS' entries for the repos on its
  team's boards: the repos each card repo builds against, which its make
  fetches and a plan for it has to read. A reviewer's stage declares none;
- a stage template that runs gh says to call it as
  `GH_TOKEN=$("$AGENCY_BINARY" github-token) gh ...`: Agency gives a stage
  run's gh no token and an empty config, so a plain gh has no credential;
- each agent.env points AGENCY_TOOLS_ROOT, AGENCY_PYTHON_BINARY and
  AGENCY_CONTRACTS_DIR at the release scripts/sync_agency_tools.sh installs,
  so every daemon runs the agency-tools and contracts the box runs;
- the tools outside agency_tools.board.* a stage holds are pinned per role
  and stage (only a reviewer's stages hold any: the GitHub reads,
  scarlett.checkout and scarlett.astra_review her credential-free Codex shell
  cannot do itself); only her code-review stage holds scarlett.post_review,
  and only a reviewer's workspace names it or scarlett-review, the hook it
  runs to post her status with her App key, so a builder never runs it; a
  reviewer's workspace never names make-verified, so she never runs a PR's
  code;
- one routing.internal rule per stage, each running at most one job per card
  (singleFlightKey '{{ repo }}#{{ issue }}', fail closed, a lock TTL that
  outlasts runTimeoutSecs plus queue wait);
- every daemon has a Redis database (REDIS_URL) and a PORT of its own, and
  its AGENCY_API_BASE_URL and AGENCY_LISTENER_URL are that port on loopback;
- no board name, project or repo is under two builders; each builder's boards
  name exactly one reviewer, no reviewer serves two builders, and
  AGENCY_AGENT_URLS in both their agent.env files is exactly the two of them
  on their ports;
- Code Review dispatches the team's builder as the author and its reviewer as
  the reviewer, whose status counts only from the sc0red-scarlett App;
- each board.sweep step names a board in its builder's boards.json (the one
  config the sweep and the card tools read), every board there is swept, and
  a board with a Hotfix stage names a production_branch for each repo;
- every column a board sweep dispatches maps to a stage that has a rule, and
  Ready for Development is never a stage column (an approved plan lands there;
  the sweep only claims them out of it);
- every template exists and opens with an `## Intent` block, and every
  {{system-doc:...}} directive resolves; a shared/ one only in the vendored
  workspaces/shared/, which holds exactly the docs the templates cite, and no
  workspace has its own shared/ that the runtime would load instead;
- with --shared, each vendored doc is byte-identical to engineering-standards'
  shared/ (the copy is never edited here).

Usage:
    check_workspace.py --root <repo root> [--shared <engineering-standards/shared>]
    check_workspace.py --self-test
    check_workspace.py --cited-shared

Exit 0 = clean; exit 1 = findings, one per line.
"""

import argparse
import copy
import json
import os
import re
import shutil
import sys
import tempfile

import yaml

BOARD = "agency_tools.board."
ALWAYS_STOP = "agency_tools.predicate.always_stop"
SWEEP = "agency_tools.board.sweep"
# The board config the sweep and the card tools read, in a builder's workspace.
BOARDS_FILE = "boards.json"
HOTFIX_COLUMN = "Hotfix"

# An agent's role, declared once in its agent.env. Every table below is keyed
# by role, and workspaces/roles/<role>/ holds what the role's agents share.
ROLE_KEY = "AGENCY_AGENT_ROLE"
BUILDER, REVIEWER = "builder", "reviewer"
ROLES_DIR = "roles"

# The pinned allowlist per (role, stage). Changing a stage's authority means
# changing this table in the same PR, where review sees it.
ALLOWLIST = {
    (BUILDER, "triage-winston"): {"read", "rate_value", "block"},
    (BUILDER, "triage-neurobloom"): {"read", "rate_value", "block"},
    (BUILDER, "plan"): {"read", "submit_plan", "propose_split", "block"},
    (BUILDER, "build"): {"read", "open_for_review", "block"},
    (BUILDER, "code-review"): {"read", "merged", "block"},
    (BUILDER, "hotfix"): {"read", "open_for_review", "block"},
    (REVIEWER, "plan-review"): {"read", "post_verdict", "block"},
    (REVIEWER, "code-review"): {"read", "block"},
}

RUNNER = {BUILDER: "claude-cli", REVIEWER: "codex"}
# The schedule is the safety net: a stage run's end starts the board check.
BOARD_CHECK_CRON = "*/15 * * * *"
# A stage run's end, sent back to the daemon that ran it: the event, the
# routing group (and provider, and subscription) that receives it, its one
# rule, and the secret both ends of the loopback read the bearer from.
RUN_END = "run-end"
RUN_END_RULE = "board-check-on-run-end"
RUN_END_SUBSCRIPTION = {
    "name": RUN_END,
    "eventTypes": ["job.run_completed"],
    "targetPath": "/hooks/internal/run-end",
    "bearerSecretKey": "AGENCY_INTERNAL_EVENT_TOKEN",
}
RUN_END_PROVIDER = {
    "name": RUN_END,
    "routePath": RUN_END_SUBSCRIPTION["targetPath"],
    "signatureStrategy": "bearer",
    "hmacSecretKey": RUN_END_SUBSCRIPTION["bearerSecretKey"],
}
# The internal task a reviewer's run-end rule dispatches to her builder, and
# the tools the run-end rules call in preRun: a builder queues the sweep, a
# reviewer dispatches the task.
BOARD_CHECK_TASK = "board-check"
RUN_ASYNC = "agency_tools.scheduled_tasks.run_async"
DISPATCH_TASK = "agency_tools.runtime.dispatch_task"
# board.sweep's default; a stage's stall window must outlast its run timeout
# plus time queued behind a full slot.
DEFAULT_STALL_MINUTES = 240
QUEUE_WAIT_SECS = 1800
# Every stage rule runs at most one job per card (board.open_for_review's
# registration relies on one writer per card).
SINGLE_FLIGHT_KEY = "{{ repo }}#{{ issue }}"
CLAIM_COLUMNS = {"Ready for Development"}
# Code Review: the team's builder authors, its reviewer reviews; her status
# counts only from the reviewers' App. Every team's reviewer acts as that one
# App and posts that one status.
REVIEWED_COLUMN = "Code Review"
REVIEW_STAGE = "code-review"
STATUS_APP = "sc0red-scarlett"
STATUS = "scarlett/review"
#: The secrets a stage rule's githubRunToken mints its run's token with: the
#: names the board tools read, which each daemon binds to its own App
#: (sc0red-patch for a builder, sc0red-scarlett for a reviewer), so a run's
#: token is its own agent's.
RUN_TOKEN_SECRETS = {"appIdSecret": "BOARD_GITHUB_APP_ID", "appKeySecret": "BOARD_GITHUB_APP_PRIVATE_KEY"}
# No run token may move a card.
FORBIDDEN_PERMISSIONS = {"organization_projects", "repository_projects"}
# A reviewer pushes nothing; a builder posts no status, so scarlett/review/<base>
# comes only from a reviewer's own run.
READ_ONLY_PERMISSIONS = {
    REVIEWER: {"contents": "a reviewer pushes nothing"},
    BUILDER: {"statuses": f"only a reviewer posts {STATUS}"},
}
# The tool that posts the reviewer's status with her App key (agency-tools'
# scarlett.post_review, which runs the gate's scarlett-review hook). Only a
# reviewer's workspace may name either.
POST_REVIEW = "agency_tools.scarlett.post_review"
REVIEW_POSTER = "scarlett-review"
REVIEW_POSTERS = (REVIEW_POSTER, "scarlett_post_review", "scarlett.post_review")
# The tools outside agency_tools.board.* a stage may hold, pinned per stage.
# A reviewer's Codex shell has no network and no credential, so she reads
# GitHub, clones code and runs Astra only through these.
NON_BOARD_TOOLS = {
    (REVIEWER, "plan-review"): {
        "agency_tools.github.issue_view",
        "agency_tools.github.issue_create",
        "agency_tools.scarlett.checkout",
    },
    (REVIEWER, "code-review"): {
        "agency_tools.github.issue_view",
        "agency_tools.github.pr_view",
        "agency_tools.github.pr_check_runs",
        "agency_tools.github.job_steps",
        "agency_tools.github.commit_statuses",
        "agency_tools.github.pr_comment",
        "agency_tools.scarlett.checkout",
        "agency_tools.scarlett.astra_review",
        POST_REVIEW,
    },
}
# A reviewer runs as the user that can read her App key, so she never executes
# a PR's code: her workspace never names the make recorder.
MAKE_RECORDER = "make-verified"
#: The repos a card repo builds against (githubRunToken `reads:`, card repo to
#: the repos it reads). Every builder's stage declares the entries for the
#: repos on its team's boards: make fetches them, and a plan that reaches into
#: one has to read it (12/15, winston-agency#2385 blocked in Planning on "the
#: claim does not cover SC0RED/Agency"). agency-tools' make needs
#: SC0RED/Agency's contracts/. Agency's resolves and installs its agency-tools
#: partner (test-tools) and fetches winston-agency's contract gate
#: (test-runtime-assets); without them every Agency card blocked on make
#: (12/04, Agency#1103). winston-agency's make (scripts/ci_deps.py) fetches
#: Agency development and agency-tools main; without them every Winston card
#: blocked on make (12/07, winston-agency#2129).
BUILD_READS = {
    "SC0RED/Agency": ["SC0RED/agency-tools", "SC0RED/winston-agency"],
    "SC0RED/agency-tools": ["SC0RED/Agency"],
    "SC0RED/winston-agency": ["SC0RED/Agency", "SC0RED/agency-tools"],
}
#: A board's spec repo, for a product whose features span its repos: the spec
#: says what the backend and the app each build, so a builder's run for a card
#: in any repo on the board reads the board's other repos and the spec repo
#: (githubRunToken `reads:`). The spec repo is on no board: no run writes it.
SPEC_REPOS = {"neurobloom": "neurobloom-lilly/openspec_neuro"}
SHARED_PREFIX = "shared/"
# Every daemon runs the Agency, agency-tools and contracts the box runs, as
# scripts/sync_agency_tools.sh installs them on this Mac (never a dev checkout).
RUNTIME_CURRENT = "/Volumes/SSD/agency-runtime/current"
RUNTIME_ENV = {
    "AGENCY_TOOLS_ROOT": f"{RUNTIME_CURRENT}/agency-tools",
    "AGENCY_PYTHON_BINARY": f"{RUNTIME_CURRENT}/agency-tools/.venv/bin/python",
    "AGENCY_CONTRACTS_DIR": f"{RUNTIME_CURRENT}/contracts",
    "AGENCY_MCP_SERVER_SCRIPT": f"{RUNTIME_CURRENT}/agency/scripts/agency_mcp_server.py",
}
SYSTEM_DOC = re.compile(r"\{\{\s*system-doc:\s*([^}\s]+)\s*\}\}")


def tool_names(refs):
    return [ref.get("module.python", "") if isinstance(ref, dict) else str(ref) for ref in refs or []]


def stage_of(rule):
    condition = rule.get("condition") or {}
    equals = condition.get("equals") or {}
    if equals.get("field") == "taskType":
        return equals.get("value")
    return None


def read_env(path):
    values = {}
    if not os.path.exists(path):
        return values
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def agent_env(root, agent):
    return read_env(os.path.join(root, "workspaces", agent, "agent.env"))


def agent_roles(root, findings):
    """Each agent's role: the directories under workspaces/ that hold an
    agent.env, by the AGENCY_AGENT_ROLE it declares."""
    roles = {}
    workspaces = os.path.join(root, "workspaces")
    for agent in sorted(os.listdir(workspaces)):
        if not os.path.isfile(os.path.join(workspaces, agent, "agent.env")):
            continue
        role = agent_env(root, agent).get(ROLE_KEY)
        if role in RUNNER:
            roles[agent] = role
        else:
            findings.append(f"{agent}: agent.env {ROLE_KEY} is {role!r}, expected one of {sorted(RUNNER)}")
    return roles


def workspace_dirs(root, agent, role):
    """The directories the install lays into an agent's workspace, the one
    that wins first: its own, then its role's."""
    return (os.path.join(root, "workspaces", agent), os.path.join(root, "workspaces", ROLES_DIR, role))


def workspace_file(ws, relative):
    """The file the staged workspace holds at a relative path, or None."""
    for directory in ws:
        path = os.path.join(directory, relative or "")
        if os.path.isfile(path):
            return path
    return None


#: How a stage run calls gh: its claim buys the token on each call (Agency's
#: `agency github-token`). Agency gives gh no GH_TOKEN and an empty config,
#: so a plain `gh` there has no credential.
RUN_TOKEN_GH = 'GH_TOKEN=$("$AGENCY_BINARY" github-token) gh'
GH_COMMAND = re.compile(r"`gh\s")


def check_run_token_gh(agent, ws, rule_name, template, findings):
    """A stage template that runs gh tells the run to call it with its run token."""
    path = workspace_file(ws, template)
    if path is None:
        return
    text = open(path, encoding="utf-8").read()
    if GH_COMMAND.search(text) and RUN_TOKEN_GH not in text:
        findings.append(f"{agent}/{rule_name}: {template} runs gh but never says to call it as `{RUN_TOKEN_GH} ...`")


def spec_reads(boards):
    """Each repo on a board with a spec repo, to the board's other repos and
    the spec repo."""
    reads = {}
    for name in set(boards) & set(SPEC_REPOS):
        repos = board_repos({name: boards[name]})
        reads.update({repo: (repos - {repo}) | {SPEC_REPOS[name]} for repo in repos})
    return reads


def check_reads(agent, role, rule, boards, findings):
    """A stage's run reads exactly: for a builder, what a card on a board with
    a spec repo spans, and what each repo on its team's boards builds against;
    for a reviewer, nothing."""
    expected = {}
    if role == BUILDER:
        expected = spec_reads(boards)
        for repo in board_repos(boards) & set(BUILD_READS):
            expected[repo] = expected.get(repo, set()) | set(BUILD_READS[repo])
    reads = (rule.get("githubRunToken") or {}).get("reads") or {}
    if {repo: sorted(read) for repo, read in reads.items()} != {repo: sorted(read) for repo, read in expected.items()}:
        findings.append(f"{agent}/{rule.get('name', '?')}: githubRunToken reads is {reads!r}, "
                        f"expected {({repo: sorted(read) for repo, read in expected.items()})!r}")


def check_template(agent, ws, rule_name, template, cited, findings):
    path = workspace_file(ws, template)
    if path is None:
        findings.append(f"{agent}/{rule_name}: messageTemplate {template!r} does not exist")
        return
    text = open(path, encoding="utf-8").read()
    if not text.lstrip().startswith("## Intent"):
        findings.append(f"{agent}/{rule_name}: {template} does not open with an `## Intent` block")
    # systemDocRoots is [..]: a directive resolves in the workspace, then
    # beside it (workspaces/shared/ for a shared/ path). A shared/ doc must
    # resolve only in the vendored copy: a workspace-local one would load
    # first and skip the drift check (check_vendored rejects it).
    beside = os.path.dirname(ws[0])
    for doc in SYSTEM_DOC.findall(text):
        cited.add(doc)
        if doc.startswith(SHARED_PREFIX):
            if not os.path.isfile(os.path.join(beside, doc)):
                findings.append(f"{agent}/{rule_name}: {{{{system-doc:{doc}}}}} is not vendored in workspaces/{doc}")
        elif not (workspace_file(ws, doc) or os.path.isfile(os.path.join(beside, doc))):
            findings.append(f"{agent}/{rule_name}: {{{{system-doc:{doc}}}}} resolves neither in the workspace "
                            f"nor in workspaces/{doc}")


def check_agent(agent, role, ws, boards, cited, findings):
    """One agent's rules and daemon settings, by its role. `boards` are its
    team's boards. Returns its stages' run timeouts."""
    config_path = os.path.join(ws[0], "agency.yaml")
    if not os.path.isfile(config_path):
        findings.append(f"{agent}: {config_path} missing")
        return {}
    config = yaml.safe_load(open(config_path, encoding="utf-8")) or {}
    runner = (config.get("runner") or {}).get("type")
    if runner != RUNNER[role]:
        findings.append(f"{agent}: runner.type is {runner!r}, expected {RUNNER[role]!r}")
    model = (config.get("runner") or {}).get("model")
    if not (isinstance(model, str) and model.strip()):
        findings.append(f"{agent}: runner.model must name the model, got {model!r}")
    if not config.get("requireIntent"):
        findings.append(f"{agent}: requireIntent must be true")
    if config.get("systemDocRoots") != [".."]:
        findings.append(f"{agent}: systemDocRoots must be ['..'] (engineering-standards' loading contract), "
                        f"got {config.get('systemDocRoots')!r}")

    routing = config.get("routing") or {}
    stages = {}
    board_checks = list((routing.get(RUN_END) or {}).get("rules") or [])
    for group, body in routing.items():
        if group in ("schedule", RUN_END):
            continue
        for rule in (body or {}).get("rules") or []:
            name = rule.get("name", "?")
            if group != "internal":
                findings.append(f"{agent}/{name}: stage rules belong in routing.internal, not routing.{group}")
                continue
            stage = stage_of(rule)
            if stage == BOARD_CHECK_TASK:
                board_checks.append(rule)  # not a stage; check_run_end pins it
                continue
            if stage is None:
                findings.append(f"{agent}/{name}: condition must be equals taskType")
                continue
            timeout = rule.get("runTimeoutSecs")
            if stage in stages:
                findings.append(f"{agent}/{name}: a second rule for stage {stage!r}; one rule per stage")
            stages[stage] = timeout if isinstance(timeout, int) else None
            if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
                findings.append(f"{agent}/{name}: runTimeoutSecs must be a positive integer, got {timeout!r}")
            check_single_flight(agent, name, rule, stages[stage], findings)
            check_run_token(agent, role, name, rule, findings)
            check_reads(agent, role, rule, boards, findings)
            pinned = ALLOWLIST.get((role, stage))
            granted = tool_names(rule.get("tools"))
            outside = [t for t in granted if not t.startswith(BOARD)]
            extras = NON_BOARD_TOOLS.get((role, stage), set())
            if set(outside) != extras:
                findings.append(f"{agent}/{name}: tools outside {BOARD}* are {sorted(outside)}; "
                                f"the pinned set is {sorted(extras)}")
            if pinned is None:
                findings.append(f"{agent}/{name}: stage {stage!r} has no pinned allowlist for a {role} in "
                                f"check_workspace.py")
            else:
                actual = {t[len(BOARD):] for t in granted if t.startswith(BOARD)}
                if actual != pinned or len(granted) != len(set(granted)):
                    findings.append(
                        f"{agent}/{name}: allowlist {sorted(actual)} differs from the pinned {sorted(pinned)}")
            if rule.get("preRun") or rule.get("preRunTools"):
                findings.append(f"{agent}/{name}: stage rules take no preRun")
            check_template(agent, ws, name, rule.get("messageTemplate"), cited, findings)
            check_run_token_gh(agent, ws, name, rule.get("messageTemplate"), findings)

    schedule_rules = ((routing.get("schedule") or {}).get("rules")) or []
    for rule in schedule_rules + board_checks:
        name = rule.get("name", "?")
        steps = rule.get("preRun") or []
        if not steps or steps[-1].get("tool") != ALWAYS_STOP:
            findings.append(f"{agent}/{name}: preRun must end in {ALWAYS_STOP}")
        if rule.get("tools"):
            findings.append(f"{agent}/{name}: grants tools to an LLM run that must never happen")
        declared = set(tool_names(rule.get("preRunTools")))
        for step in steps:
            if step.get("tool") not in declared:
                findings.append(f"{agent}/{name}: preRun step {step.get('name')!r} calls an undeclared tool")
        check_template(agent, ws, name, rule.get("messageTemplate"), cited, findings)
    for rule in schedule_rules:
        for tool in tool_names(rule.get("preRunTools")):
            if tool != ALWAYS_STOP and not tool.startswith(BOARD):
                findings.append(f"{agent}/{rule.get('name', '?')}: preRun tool {tool} is outside {BOARD}*")

    if role == BUILDER:
        board_check = [r for r in schedule_rules if r.get("name") == "board-check"]
        if not board_check:
            findings.append(f"{agent}: no board-check schedule rule")
        else:
            rule = board_check[0]
            if rule.get("cron") != BOARD_CHECK_CRON:
                findings.append(f"{agent}/board-check: cron is {rule.get('cron')!r}, expected {BOARD_CHECK_CRON!r}")
            if not any(step.get("tool") == SWEEP for step in rule.get("preRun") or []):
                findings.append(f"{agent}/board-check: preRun never calls {SWEEP}")
    elif schedule_rules:
        findings.append(f"{agent}: has schedule rules; only a builder runs the board check")

    env = read_env(os.path.join(ws[0], "agent.env"))
    if not env.get("BOARD_NOTIFY_LOGIN"):
        findings.append(f"{agent}: agent.env has no BOARD_NOTIFY_LOGIN, so a block would mention nobody")
    if env.get("AGENCY_AGENT_ID") != agent:
        findings.append(f"{agent}: agent.env AGENCY_AGENT_ID is {env.get('AGENCY_AGENT_ID')!r}, expected {agent!r}")
    for key, want in RUNTIME_ENV.items():
        if env.get(key) != want:
            findings.append(f"{agent}: agent.env {key} is {env.get(key)!r}, expected {want!r} "
                            "(the release scripts/sync_agency_tools.sh installs)")
    redis = env.get("REDIS_URL") or ""
    if redis_database(redis) is None:
        findings.append(f"{agent}: agent.env REDIS_URL must be redis://127.0.0.1:6379/<db> (db 0-15, no "
                        f"leading zeros), the agent's own database, got {redis!r}; the single-flight "
                        f"locks live there")
    for key in ("AGENCY_API_BASE_URL", "AGENCY_LISTENER_URL"):
        if env.get(key) != daemon_url(env):
            findings.append(f"{agent}: agent.env {key} is {env.get(key)!r}, expected {daemon_url(env)!r} "
                            f"(its PORT on loopback)")
    check_review_poster(agent, role, ws, findings)
    check_board_apps(agent, ws, config, findings)
    return stages


def daemon_url(env):
    """Where the daemon an agent.env configures listens: its PORT on loopback."""
    return f"http://127.0.0.1:{env.get('PORT')}"


def agent_urls(env):
    """The agent → URL map an agent.env's AGENCY_AGENT_URLS holds (JSON, in
    the single quotes the launcher's bash needs), or None when it is not JSON."""
    try:
        return json.loads((env.get("AGENCY_AGENT_URLS") or "").strip("'"))
    except ValueError:
        return None


#: Every daemon uses the Mac's one local Redis, spelled one way, so two
#: agents' URLs name the same database exactly when their db numbers match.
REDIS_URL_FORM = re.compile(r"redis://127\.0\.0\.1:6379/(0|[1-9][0-9]?)")


def redis_database(url):
    """The database number of a canonical ``redis://127.0.0.1:6379/<db>``
    URL (no leading zeros, 0-15), or None for any other spelling: another
    spelling of the same server (``localhost``, ``127.1``, ``/01``) would
    hide two agents sharing one database."""
    match = REDIS_URL_FORM.fullmatch(url or "")
    if not match or int(match.group(1)) > 15:
        return None
    return int(match.group(1))


def check_single_flight(agent, name, rule, timeout, findings):
    """One job per card per stage: a second dispatch for the card coalesces
    behind the live run, the lock outlasts the run and its queue wait, and a
    dispatch the gate cannot check is held, never run beside a live one."""
    key = rule.get("singleFlightKey")
    if key != SINGLE_FLIGHT_KEY:
        findings.append(f"{agent}/{name}: singleFlightKey must be {SINGLE_FLIGHT_KEY!r} (one job per card), "
                        f"got {key!r}")
    if rule.get("singleFlightFailClosed") is not True:
        findings.append(f"{agent}/{name}: singleFlightFailClosed must be true, so a dispatch the gate cannot "
                        f"check is held instead of run beside a live one")
    ttl = rule.get("singleFlightTtlSecs")
    floor = (timeout or 0) + QUEUE_WAIT_SECS
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < floor:
        findings.append(f"{agent}/{name}: singleFlightTtlSecs {ttl!r} must be at least runTimeoutSecs plus "
                        f"{QUEUE_WAIT_SECS}s of queue wait ({floor}), or the lock lapses under a live run")


def check_run_token(agent, role, name, rule, findings):
    """A stage run's GitHub access is its rule's githubRunToken: a token
    minted per run for the card's repo, as the agent's own App, with no
    permission that could move a card (or, for a reviewer, push)."""
    where = f"{agent}/{name}"
    token = rule.get("githubRunToken")
    if not isinstance(token, dict):
        findings.append(f"{where}: no githubRunToken, so the run has no GitHub access of its own")
        return
    for key, want in RUN_TOKEN_SECRETS.items():
        if token.get(key) != want:
            findings.append(f"{where}: githubRunToken {key} is {token.get(key)!r}, expected {want!r} "
                            f"(the daemon binds it to {agent}'s own App)")
    raw = token.get("permissions")
    if not raw:
        findings.append(f"{where}: githubRunToken has no permissions, so the run token's scope is unstated")
        return
    permissions = {}
    for item in raw.split(","):
        permission, _, level = item.strip().partition(":")
        if level not in ("read", "write"):
            findings.append(f"{where}: githubRunToken permission {item.strip()!r} is not name:read|write")
            continue
        permissions[permission] = level
    for permission in sorted(set(permissions) & FORBIDDEN_PERMISSIONS):
        findings.append(f"{where}: run token has {permission}; only the board tools may move a card")
    for permission, reason in sorted(READ_ONLY_PERMISSIONS[role].items()):
        if permissions.get(permission) == "write":
            findings.append(f"{where}: run token has {permission}:write; {reason}")


def check_review_poster(agent, role, ws, findings):
    """Only a reviewer's workspace names the tool that posts her status: a
    builder never runs it, so a builder never needs her App key. A reviewer's
    never names the make recorder, since running a PR's make would run its
    code as her."""
    if role == REVIEWER:
        forbidden, reason = (MAKE_RECORDER,), "a reviewer never runs a PR's code"
    else:
        forbidden, reason = REVIEW_POSTERS, "only a reviewer posts her status"
    for directory in ws:
        for dirpath, _, files in os.walk(directory):
            for file in sorted(files):
                path = os.path.join(dirpath, file)
                try:
                    text = open(path, encoding="utf-8").read()
                except (UnicodeDecodeError, OSError):
                    continue
                for name in forbidden:
                    if name in text:
                        findings.append(
                            f"{agent}: {os.path.relpath(path, os.path.dirname(ws[0]))} names {name}; {reason}")


#: The settings that name the Apps whose plan and verdict comments count
#: (agency-tools board._no_build). A board tool reads them from its
#: environment, which holds only what its routing group declares.
BOARD_APP_SETTINGS = ("BOARD_BUILDER_APP_ID", "BOARD_REVIEWER_APP_ID")
BINDINGS_FILE = "op-bindings.json"


def check_board_apps(agent, ws, config, findings):
    """Every routing group hands its tools both App settings, and the agent
    binds both: unset, a plan review is refused and no plan builds nothing."""
    for group, routes in (config.get("routing") or {}).items():
        missing = [name for name in BOARD_APP_SETTINGS if name not in (routes.get("envSecrets") or [])]
        if missing:
            findings.append(f"{agent}: routing.{group}.envSecrets lacks {', '.join(missing)}; "
                            f"the board tools read them from the environment")
    path = workspace_file(ws, BINDINGS_FILE)
    bound = json.load(open(path, encoding="utf-8")) if path else {}
    unbound = [name for name in BOARD_APP_SETTINGS if not bound.get(name)]
    if unbound:
        findings.append(f"{agent}: {BINDINGS_FILE} does not bind {', '.join(unbound)}")


def board_config(root, builder):
    """A builder's boards.json: each board's name to its config, the one file
    its sweep and the card tools read."""
    path = os.path.join(root, "workspaces", builder, BOARDS_FILE)
    try:
        boards = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"boards: cannot read workspaces/{builder}/{BOARDS_FILE}: {exc}"
    if not isinstance(boards, dict) or not all(isinstance(b, dict) for b in boards.values()):
        return None, f"boards: workspaces/{builder}/{BOARDS_FILE} must map each board's name to its config"
    return boards, None


def named_agents(boards):
    """Every agent a builder's boards dispatch a stage to."""
    named = set()
    for board in boards.values():
        for entries in (board.get("stages") or {}).values():
            if isinstance(entries, dict):
                named.add(entries.get("agent"))
                if isinstance(entries.get("reviewer"), dict):
                    named.add(entries["reviewer"].get("agent"))
    return named


def board_repos(boards):
    return {entry.get("repo") if isinstance(entry, dict) else entry
            for board in boards.values() for entry in board.get("repos") or []}


def load_teams(root, roles, findings):
    """Each builder's team: the boards in its boards.json (None when it
    cannot be read) and the one reviewer they name (None unless they name
    exactly one)."""
    teams = {}
    for builder in (agent for agent, role in roles.items() if role == BUILDER):
        boards, error = board_config(root, builder)
        reviewer = None
        if error:
            findings.append(error)
        else:
            others = named_agents(boards) - {builder}
            if len(others) == 1 and roles.get(next(iter(others))) == REVIEWER:
                reviewer = next(iter(others))
            else:
                findings.append(f"boards: {builder}'s boards must name exactly one reviewer besides {builder}, "
                                f"got {sorted(map(str, others))}")
        teams[builder] = {"boards": boards, "reviewer": reviewer}
    return teams


def check_agents(root, cited, findings):
    """Every agent's own checks. Returns each agent's role, each builder's
    team, and each agent's stage timeouts."""
    roles = agent_roles(root, findings)
    teams = load_teams(root, roles, findings)
    stages = {}
    for agent, role in roles.items():
        boards = {}
        for builder, team in teams.items():
            if agent in (builder, team["reviewer"]):
                boards.update(team["boards"] or {})
        stages[agent] = check_agent(agent, role, workspace_dirs(root, agent, role), boards, cited, findings)
    return roles, teams, stages


def check_teams(teams, envs, findings):
    """The daemons share one Mac and the teams share nothing else: a Redis
    database and a port per daemon, a board, project and repo under one
    builder only, a reviewer per builder, and each team's two daemons knowing
    exactly each other. `envs` is every agent's agent.env."""
    # Agency's Redis keys (the run-concurrency gate, single-flight locks) are
    # not namespaced by agent: two agents on one database share them.
    redis = {agent: env.get("REDIS_URL") for agent, env in envs.items()}
    databases = [redis_database(url) for url in redis.values()]
    if None not in databases and len(set(databases)) != len(databases):
        findings.append(f"agent.env: REDIS_URL must name a different database per agent, got {redis}")
    ports = {agent: env.get("PORT") for agent, env in envs.items()}
    if len(set(ports.values())) != len(ports):
        findings.append(f"agent.env: PORT must be a different port per agent, got {ports}")
    # Two sweeps over one card would each claim and dispatch it.
    for kind, values in (
        ("board", lambda boards: set(boards)),
        ("project", lambda boards: {str(board.get("project")) for board in boards.values()}),
        ("repo", lambda boards: {str(repo) for repo in board_repos(boards)}),
    ):
        owners = {}
        for builder, team in teams.items():
            for value in values(team["boards"] or {}):
                owners.setdefault(value, []).append(builder)
        for value, builders in sorted(owners.items()):
            if len(builders) > 1:
                findings.append(f"boards: {kind} {value!r} is under two builders ({', '.join(builders)}); "
                                f"each belongs to one team")
    reviewers = [team["reviewer"] for team in teams.values() if team["reviewer"]]
    for reviewer in sorted(set(reviewers)):
        if reviewers.count(reviewer) > 1:
            findings.append(f"boards: {reviewer} serves two builders "
                            f"({', '.join(b for b, t in teams.items() if t['reviewer'] == reviewer)}); "
                            f"each team has a reviewer of its own")
    for builder, team in teams.items():
        if not team["reviewer"]:
            continue
        members = (builder, team["reviewer"])
        want = {agent: daemon_url(envs[agent]) for agent in members}
        for agent in members:
            if agent_urls(envs[agent]) != want:
                findings.append(f"{agent}: agent.env AGENCY_AGENT_URLS is {envs[agent].get('AGENCY_AGENT_URLS')!r}, "
                                f"expected exactly its team on their ports, {want!r}")


def agent_config(root, agent):
    """An agent's agency.yaml, or None when it cannot be read."""
    try:
        with open(os.path.join(root, "workspaces", agent, "agency.yaml"), encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except OSError:
        return None


def sweep_boards(root, builder, boards, findings):
    """Each board.sweep step in a builder's schedule, with the config its
    `board` name resolves to in the builder's boards.json."""
    config = agent_config(root, builder)
    if config is None:
        return []  # check_agent already reported the missing agency.yaml
    swept = []
    for rule in ((config.get("routing") or {}).get("schedule") or {}).get("rules") or []:
        for step in rule.get("preRun") or []:
            if step.get("tool") != SWEEP:
                continue
            name = (step.get("args") or {}).get("board")
            if not isinstance(name, str) or name not in boards:
                findings.append(f"boards/{step.get('name', '?')}: board must name a board in {builder}'s "
                                f"{BOARDS_FILE} ({sorted(boards)}), got {name!r}")
                continue
            swept.append((name, boards[name]))
    for name in sorted(set(boards) - {n for n, _ in swept}):
        findings.append(f"boards/{name}: in {builder}'s {BOARDS_FILE} but no board.sweep step sweeps it")
    return swept


def check_run_end(root, agent, role, builder, findings):
    """A stage run's end starts a board check. `agent` is sent its own
    job.run_completed events, and its one run-end rule matches exactly its
    stage rules, so nothing that is not a stage run starts one. A builder
    queues the sweep of each board its schedule sweeps, in that rule and in
    the `board-check` internal rule; a reviewer dispatches that task to
    `builder`, her team's."""
    config = agent_config(root, agent)
    if config is None:
        return  # check_agent already reported the missing agency.yaml
    for key, want in (("internalEvents", RUN_END_SUBSCRIPTION), ("providers", RUN_END_PROVIDER)):
        if config.get(key) != [want]:
            findings.append(f"{agent}: {key} must be exactly {[want]!r} (its own run-end events, on loopback), "
                            f"got {config.get(key)!r}")
    routing = config.get("routing") or {}
    internal = (routing.get("internal") or {}).get("rules") or []
    asked = [rule for rule in internal if stage_of(rule) == BOARD_CHECK_TASK]
    rules = (routing.get(RUN_END) or {}).get("rules") or []
    if [rule.get("name") for rule in rules] != [RUN_END_RULE]:
        findings.append(f"{agent}: routing.{RUN_END} must hold exactly the rule {RUN_END_RULE}, so a stage "
                        f"run's end starts the board check")
        return
    rule = rules[0]
    where = f"{agent}/{RUN_END_RULE}"
    stage_routes = sorted(f"internal/{r.get('name')}" for r in internal if r not in asked)
    matched = (rule.get("condition") or {}).get("in") or {}
    if set(rule.get("condition") or {}) != {"in"} or matched.get("field") != "route_id" \
            or sorted(map(str, matched.get("values") or [])) != stage_routes:
        findings.append(f"{where}: condition must be route_id in exactly the stage rules {stage_routes}, "
                        f"got {rule.get('condition')!r}")
    calls = [{"tool": step.get("tool"), "args": step.get("args")} for step in (rule.get("preRun") or [])[:-1]]
    if role == REVIEWER:
        tool = DISPATCH_TASK
        want = [{"tool": tool, "args": {"agent": builder, "task_type": BOARD_CHECK_TASK, "context": {}}}]
        if calls != want:
            findings.append(f"{where}: preRun must ask {builder}, her team's builder, for the board check "
                            f"({want!r}), got {calls!r}")
        if asked:
            findings.append(f"{agent}: has a {BOARD_CHECK_TASK} internal rule; only a builder sweeps")
    else:
        tool = RUN_ASYNC
        swept = sorted(str((step.get("args") or {}).get("board"))
                       for swept_rule in (routing.get("schedule") or {}).get("rules") or []
                       for step in swept_rule.get("preRun") or [] if step.get("tool") == SWEEP)
        want = [{"tool": tool, "args": {"tool": SWEEP, "name": f"{BOARD_CHECK_TASK}-{board}",
                                         "params": {"board": board}}} for board in swept]
        if sorted(calls, key=repr) != sorted(want, key=repr):
            findings.append(f"{where}: preRun must queue {SWEEP} for exactly the boards the schedule sweeps "
                            f"({want!r}), got {calls!r}")
        if len(asked) != 1 or any(asked[0].get(key) != rule.get(key) for key in ("preRun", "preRunTools")):
            findings.append(f"{agent}: must have one {BOARD_CHECK_TASK} internal rule whose preRun and "
                            f"preRunTools are {RUN_END_RULE}'s (its reviewer's run-end rule dispatches it)")
    if sorted(tool_names(rule.get("preRunTools"))) != sorted([tool, ALWAYS_STOP]):
        findings.append(f"{where}: preRunTools must be exactly {[tool, ALWAYS_STOP]}, "
                        f"got {tool_names(rule.get('preRunTools'))}")


def check_boards(root, builder, team, stages_by_agent, envs, findings):
    """One team's boards, as its builder's schedule sweeps them."""
    if team["boards"] is None:
        return  # load_teams already reported the unreadable boards.json
    found = []
    boards = sweep_boards(root, builder, team["boards"], found)
    if not boards and not found:
        found.append(f"boards: no board.sweep step of {builder}'s sweeps any board")
    findings.extend(found)
    author = {"agent": builder, "task_type": REVIEW_STAGE}
    expected_reviewer = {"agent": team["reviewer"], "task_type": REVIEW_STAGE, "status_app": STATUS_APP,
                         "status": STATUS}
    for agent in filter(None, (builder, team["reviewer"])):
        slots = [(board.get("slots") or {}).get(agent) for _, board in boards]
        runs = envs[agent].get("MAX_CONCURRENT_RUNS")
        if boards and (not all(type(s) is int and s > 0 for s in slots) or str(sum(slots)) != runs):
            findings.append(f"boards: slots.{agent} over {builder}'s swept boards is {slots!r}; each must be a "
                            f"positive integer and they must sum to MAX_CONCURRENT_RUNS in {agent}'s "
                            f"agent.env ({runs!r})")
    for name, board in boards:
        if HOTFIX_COLUMN in (board.get("stages") or {}):
            for entry in board.get("repos") or []:
                if not isinstance(entry, dict) or not str(entry.get("production_branch") or "").strip():
                    repo = entry.get("repo") if isinstance(entry, dict) else entry
                    findings.append(f"boards/{name}: {repo} names no production_branch, and the board has "
                                    f"a {HOTFIX_COLUMN} stage (its fix must target that branch)")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[0-9]+", str(board.get("project", ""))):
            findings.append(f"boards/{name}: project must be 'owner/number', got {board.get('project')!r}")
        if not board.get("repos"):
            findings.append(f"boards/{name}: lists no repos")
        if REVIEWED_COLUMN not in (board.get("stages") or {}):
            findings.append(f"boards/{name}: no {REVIEWED_COLUMN} stage, so no PR on it gets "
                            f"the reviewer's review")
        for column, entries in (board.get("stages") or {}).items():
            if column in CLAIM_COLUMNS:
                findings.append(f"boards/{name}: {column} is a claim column, never a stage column")
            if not isinstance(entries, dict):
                findings.append(f"boards/{name}/{column}: a stage is one mapping (a second agent is its reviewer:), "
                                f"got {type(entries).__name__}")
                continue
            reviewer = entries.get("reviewer")
            if column == REVIEWED_COLUMN:
                actual = {k: entries.get(k) for k in author}
                if actual != author:
                    findings.append(f"boards/{name}/{column}: the author must be {author}, got {actual}")
                if not isinstance(reviewer, dict) or {k: reviewer.get(k, STATUS if k == "status" else None)
                                                      for k in expected_reviewer} != expected_reviewer:
                    findings.append(f"boards/{name}/{column}: the reviewer must be {expected_reviewer}, "
                                    f"got {reviewer!r}")
            elif reviewer is not None:
                findings.append(f"boards/{name}/{column}: only {REVIEWED_COLUMN} has a reviewer")
            runs = [entries] + ([reviewer] if isinstance(reviewer, dict) else [])
            longest = 0
            for run_entry in runs:
                agent, stage = run_entry.get("agent"), run_entry.get("task_type")
                timeouts = stages_by_agent.get(agent, {})
                if stage not in timeouts:
                    findings.append(f"boards/{name}/{column}: {agent} has no rule for stage {stage!r}")
                    continue
                longest = max(longest, timeouts[stage] or 0)
            stall = entries.get("stall_minutes", DEFAULT_STALL_MINUTES)
            if not isinstance(stall, int) or isinstance(stall, bool) or stall * 60 <= longest + QUEUE_WAIT_SECS:
                findings.append(f"boards/{name}/{column}: stall_minutes {stall!r} must exceed the longest "
                                f"runTimeoutSecs {longest} plus {QUEUE_WAIT_SECS}s of queue wait")


def check_vendored(root, roles, cited, upstream, findings):
    """workspaces/shared/ holds exactly the shared/ docs the templates cite,
    each unedited from engineering-standards (checked when upstream is given).
    No workspace holds its own shared/, in the agent's directory or its
    role's: the runtime would load that copy first, and it is not the one
    compared with engineering-standards."""
    for directory in sorted({d for agent, role in roles.items() for d in workspace_dirs(root, agent, role)}):
        if os.path.lexists(os.path.join(directory, "shared")):
            findings.append(f"shared: {os.path.relpath(directory, root)}/shared/ shadows the vendored "
                            f"workspaces/shared/ at runtime; remove it")
    vendored_dir = os.path.join(root, "workspaces", "shared")
    vendored = set()
    if os.path.isdir(vendored_dir):
        for dirpath, _, files in os.walk(vendored_dir):
            for file in files:
                vendored.add(os.path.relpath(os.path.join(dirpath, file), os.path.join(root, "workspaces")))
    wanted = {doc for doc in cited if doc.startswith(SHARED_PREFIX)}
    for doc in sorted(vendored - wanted):
        findings.append(f"shared: workspaces/{doc} is vendored but no template cites it")
    if upstream is None:
        return
    for doc in sorted(vendored & wanted):
        source = os.path.join(upstream, doc[len(SHARED_PREFIX):])
        if not os.path.isfile(source):
            findings.append(f"shared: workspaces/{doc} is not in {upstream}")
        elif open(source, "rb").read() != open(os.path.join(root, "workspaces", doc), "rb").read():
            findings.append(f"shared: workspaces/{doc} differs from {source}; run `make vendor-shared`")


def run(root, upstream):
    findings = []
    cited = set()
    roles, teams, stages = check_agents(root, cited, findings)
    envs = {agent: agent_env(root, agent) for agent in roles}
    check_teams(teams, envs, findings)
    for builder, team in teams.items():
        check_boards(root, builder, team, stages, envs, findings)
        for agent in filter(None, (builder, team["reviewer"])):
            check_run_end(root, agent, roles[agent], builder, findings)
    check_vendored(root, roles, cited, upstream, findings)
    return findings


# --- self-test -------------------------------------------------------------

def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _edit_env(root, agent, edit):
    path = os.path.join(root, "workspaces", agent, "agent.env")
    _write(path, edit(open(path, encoding="utf-8").read()))


def _mutate(root, agent, change):
    path = os.path.join(root, "workspaces", agent, "agency.yaml")
    config = yaml.safe_load(open(path, encoding="utf-8"))
    change(config)
    _write(path, yaml.safe_dump(config, sort_keys=False))


def _mutate_boards(root, builder, change):
    path = os.path.join(root, "workspaces", builder, BOARDS_FILE)
    boards = json.load(open(path, encoding="utf-8"))
    change(boards)
    _write(path, json.dumps(boards, indent=2))


def self_test(repo_root):
    """Each case breaks one promise in a copy of the real workspaces and
    expects a finding naming it; the unmodified copy must be clean. The cases
    break the first team (its builder and reviewer, whatever their names);
    the cross-team ones set it against the second."""
    def internal(config, stage):
        return next(r for r in config["routing"]["internal"]["rules"] if stage_of(r) == stage)

    def run_end(config):
        return config["routing"][RUN_END]["rules"][0]

    teams = load_teams(repo_root, agent_roles(repo_root, []), [])
    if len(teams) < 2 or not all(team["reviewer"] for team in teams.values()):
        return [f"the workspaces must hold two whole teams for the cross-team cases, got {teams}"]
    (builder, team), (other_builder, other_team) = list(teams.items())[:2]
    reviewer, other_reviewer = team["reviewer"], other_team["reviewer"]
    builder_templates = os.path.join("workspaces", ROLES_DIR, BUILDER, "templates")
    reviewer_templates = os.path.join("workspaces", ROLES_DIR, REVIEWER, "templates")

    def set_env(key, value):
        return lambda text: re.sub(rf"(?m)^{key}=.*$", f"{key}={value}", text)

    # The reads cases: a team whose board has a spec repo, and one without.
    by_spec = {bool(set(t["boards"]) & set(SPEC_REPOS)): (b, t) for b, t in teams.items()}
    if set(by_spec) != {True, False}:
        return [f"the workspaces must hold a team with a spec repo and one without, got {teams}"]
    (spec_builder, spec_team), (plain_builder, plain_team) = by_spec[True], by_spec[False]
    spanned = {repo: sorted(read) for repo, read in spec_reads(spec_team["boards"]).items()}
    spec_repo = next(SPEC_REPOS[name] for name in spec_team["boards"] if name in SPEC_REPOS)
    plain_repos = sorted(board_repos(plain_team["boards"]))

    def set_reads(stage, reads):
        return lambda c: internal(c, stage)["githubRunToken"].__setitem__("reads", reads)

    cases = [
        ("missing timeout", builder, lambda c: internal(c, "build").pop("runTimeoutSecs"), "runTimeoutSecs"),
        ("board apps undeclared", reviewer, lambda c: c["routing"]["internal"].pop("envSecrets"),
         "routing.internal.envSecrets lacks BOARD_BUILDER_APP_ID"),
        ("one board app undeclared", builder, lambda c: c["routing"][RUN_END].__setitem__(
            "envSecrets", ["BOARD_BUILDER_APP_ID"]), "envSecrets lacks BOARD_REVIEWER_APP_ID"),
        ("no single flight", builder, lambda c: internal(c, "hotfix").pop("singleFlightKey"),
         "singleFlightKey must be"),
        ("single flight per repo", reviewer, lambda c: internal(c, "code-review").__setitem__(
            "singleFlightKey", "{{ repo }}"), "singleFlightKey must be"),
        ("single flight fails open", builder, lambda c: internal(c, "build").pop("singleFlightFailClosed"),
         "singleFlightFailClosed must be true"),
        ("single flight lapses", builder, lambda c: internal(c, "build").__setitem__(
            "singleFlightTtlSecs", 600), "singleFlightTtlSecs 600"),
        ("extra board move", builder, lambda c: internal(c, "plan")["tools"].append(
            {"module.python": "agency_tools.board.merged"}), "differs from the pinned"),
        ("non-board tool", reviewer, lambda c: internal(c, "plan-review")["tools"].append(
            {"module.python": "agency_tools.github.projects_move"}), "outside agency_tools.board"),
        ("schedule spawns LLM", builder, lambda c: c["routing"]["schedule"]["rules"][0]["preRun"].pop(),
         "must end in"),
        ("schedule grants tools", builder, lambda c: c["routing"]["schedule"]["rules"][0].__setitem__(
            "tools", [{"module.python": "agency_tools.board.block"}]), "grants tools"),
        ("wrong cadence", builder, lambda c: c["routing"]["schedule"]["rules"][0].__setitem__(
            "cron", "*/30 * * * *"), "cron is"),
        ("wrong runner", reviewer, lambda c: c["runner"].__setitem__("type", "claude-cli"), "runner.type"),
        ("no runner model", reviewer, lambda c: c["runner"].pop("model"), "runner.model must name the model"),
        ("stage outside internal", builder, lambda c: c["routing"].__setitem__(
            "github", {"rules": [copy.deepcopy(internal(c, "build"))]}), "belong in routing.internal"),
        ("missing stage", reviewer, lambda c: c["routing"]["internal"]["rules"].pop(), "has no rule for stage"),
        ("patch posts review", builder, lambda c: internal(c, "code-review")["tools"].append(
            {"module.python": POST_REVIEW}), "only a reviewer posts her status"),
        ("post review off code-review", reviewer, lambda c: internal(c, "plan-review")["tools"].append(
            {"module.python": POST_REVIEW}), "the pinned set is ['agency_tools.github.issue_create'"),
        ("stage without build reads", builder, lambda c: internal(c, "code-review")["githubRunToken"].__setitem__(
            "reads", {"SC0RED/agency-tools": ["SC0RED/Agency"]}), "githubRunToken reads is"),
        # The reads a board's spec repo allows still refuse each neighbour.
        ("plan cannot read the spec", spec_builder, lambda c: internal(c, "plan")["githubRunToken"].pop("reads"),
         f"{spec_builder}/plan: githubRunToken reads is"),
        ("read off the board", spec_builder, set_reads("plan", {
            **spanned, min(spanned): spanned[min(spanned)] + plain_repos[:1]}),
         f"{spec_builder}/plan: githubRunToken reads is"),
        ("card in the spec repo", spec_builder, set_reads("plan", {**spanned, spec_repo: sorted(spanned)}),
         f"{spec_builder}/plan: githubRunToken reads is"),
        ("reviewer reads the board", spec_team["reviewer"], set_reads("plan-review", spanned),
         f"{spec_team['reviewer']}/plan-review: githubRunToken reads is"),
        # A plan reads what its card's repo builds against, and no more of the board.
        ("plan without build reads", plain_builder, lambda c: internal(c, "plan")["githubRunToken"].pop("reads"),
         f"{plain_builder}/plan: githubRunToken reads is"),
        ("plan reads with no spec repo", plain_builder, set_reads("plan", {
            repo: [r for r in plain_repos if r != repo] for repo in plain_repos}),
         f"{plain_builder}/plan: githubRunToken reads is"),
        ("board reads with no spec repo", plain_builder, set_reads("build", {
            repo: [r for r in plain_repos if r != repo] for repo in plain_repos}),
         f"{plain_builder}/build: githubRunToken reads is"),
        ("code-review without post review", reviewer, lambda c: internal(c, "code-review").__setitem__(
            "tools", [t for t in internal(c, "code-review")["tools"] if t.get("module.python") != POST_REVIEW]),
         "'agency_tools.scarlett.post_review']"),
        ("no run-end events", reviewer, lambda c: c.pop("internalEvents"), "internalEvents must be exactly"),
        ("run-end on another path", builder, lambda c: c["providers"][0].__setitem__(
            "routePath", "/hooks/internal/other"), "providers must be exactly"),
        ("no run-end rule", builder, lambda c: c["routing"].pop(RUN_END), f"must hold exactly the rule {RUN_END_RULE}"),
        ("run-end misses a stage", builder, lambda c: run_end(c)["condition"]["in"]["values"].pop(),
         "route_id in exactly the stage rules"),
        ("board check starts a board check", builder, lambda c: run_end(c)["condition"]["in"]["values"].append(
            f"internal/{BOARD_CHECK_TASK}"), "route_id in exactly the stage rules"),
        ("run-end on every event", reviewer, lambda c: run_end(c).pop("condition"),
         "route_id in exactly the stage rules"),
        ("run-end sweeps inline", builder, lambda c: run_end(c)["preRun"][0].update(
            tool=SWEEP, args={"board": "x"}), f"must queue {SWEEP}"),
        ("run-end queues another board", builder, lambda c: run_end(c)["preRun"][0]["args"]["params"].__setitem__(
            "board", "no-such-board"), "exactly the boards the schedule sweeps"),
        ("run-end spawns LLM", builder, lambda c: run_end(c).__setitem__(
            "preRun", run_end(c)["preRun"][:-1]), "must end in"),
        ("run-end grants tools", reviewer, lambda c: run_end(c).__setitem__(
            "tools", [{"module.python": "agency_tools.board.block"}]), "grants tools"),
        ("run-end extra preRun tool", reviewer, lambda c: run_end(c)["preRunTools"].append(
            {"module.python": "agency_tools.board.block"}), "preRunTools must be exactly"),
        ("no board-check task", builder, lambda c: c["routing"]["internal"]["rules"].remove(
            internal(c, BOARD_CHECK_TASK)), f"must have one {BOARD_CHECK_TASK} internal rule"),
        ("board-check task differs", builder, lambda c: internal(c, BOARD_CHECK_TASK).__setitem__(
            "preRun", copy.deepcopy(run_end(c)["preRun"])[1:]), f"must have one {BOARD_CHECK_TASK} internal rule"),
        ("reviewer asks another builder", reviewer, lambda c: run_end(c)["preRun"][0]["args"].__setitem__(
            "agent", other_builder), "her team's builder"),
        # Each refusal the run-end rules sit beside still refuses its neighbour.
        ("stage with preRun", builder, lambda c: internal(c, "build").update(
            preRunTools=run_end(c)["preRunTools"], preRun=run_end(c)["preRun"]), "stage rules take no preRun"),
        ("schedule queues", builder, lambda c: c["routing"]["schedule"]["rules"][0]["preRunTools"].append(
            {"module.python": RUN_ASYNC}), f"preRun tool {RUN_ASYNC} is outside"),
        ("schedule dispatches", builder, lambda c: c["routing"]["schedule"]["rules"][0]["preRunTools"].append(
            {"module.python": DISPATCH_TASK}), f"preRun tool {DISPATCH_TASK} is outside"),
        ("second run-end rule", builder, lambda c: c["routing"][RUN_END]["rules"].append(
            dict(copy.deepcopy(run_end(c)), name="also-on-run-end")), f"must hold exactly the rule {RUN_END_RULE}"),
        ("second provider", reviewer, lambda c: c["providers"].append(
            dict(c["providers"][0], name="github", routePath="/hooks/github")), "providers must be exactly"),
        ("second board-check task", builder, lambda c: c["routing"]["internal"]["rules"].append(
            dict(copy.deepcopy(internal(c, BOARD_CHECK_TASK)), name="board-check-again")),
         f"must have one {BOARD_CHECK_TASK} internal rule"),
        ("reviewer queues", reviewer, lambda c: run_end(c)["preRun"][0].update(
            tool=RUN_ASYNC, args={"tool": SWEEP, "params": {"board": "x"}}), "her team's builder"),
        ("builder dispatches", builder, lambda c: run_end(c)["preRunTools"].__setitem__(
            0, {"module.python": DISPATCH_TASK}), "preRunTools must be exactly"),
        ("reviewer sweeps", reviewer, lambda c: c["routing"]["internal"]["rules"].append(
            {"name": BOARD_CHECK_TASK, "condition": {"equals": {"field": "taskType", "value": BOARD_CHECK_TASK}},
             "messageTemplate": "templates/board-check.md", "preRunTools": run_end(c)["preRunTools"],
             "preRun": run_end(c)["preRun"], "tools": []}), "only a builder sweeps"),
    ]
    failures = []
    # Scratch under the repo (gitignored .validate.*/), never the boot disk.
    with tempfile.TemporaryDirectory(prefix=".validate.selftest.", dir=repo_root) as scratch:
        base = os.path.join(scratch, "base")
        shutil.copytree(os.path.join(repo_root, "workspaces"), os.path.join(base, "workspaces"))
        clean = run(base, None)
        if clean:
            failures.append("unmodified workspaces are not clean: " + "; ".join(clean))
        for label, agent, change, expect in cases:
            root = os.path.join(scratch, label.replace(" ", "-"))
            shutil.copytree(base, root)
            _mutate(root, agent, change)
            found = run(root, None)
            if not any(expect in f for f in found):
                failures.append(f"{label}: expected a finding containing {expect!r}, got {found}")
        # File-level cases.
        root = os.path.join(scratch, "dev-tools-root")
        shutil.copytree(base, root)
        _edit_env(root, reviewer, set_env("AGENCY_TOOLS_ROOT", "/Volumes/SSD/Code/agency-tools"))
        if not any(f.startswith(f"{reviewer}:") and "AGENCY_TOOLS_ROOT" in f for f in run(root, None)):
            failures.append("dev-tools-root: an agent.env AGENCY_TOOLS_ROOT off the synced release not flagged")
        builder_env, reviewer_env = agent_env(base, builder), agent_env(base, reviewer)
        for label, agent, edit, expect in [
            ("concurrency", builder, set_env("MAX_CONCURRENT_RUNS", "4"), "MAX_CONCURRENT_RUNS"),
            ("no-role", builder, lambda text: re.sub(rf"(?m)^{ROLE_KEY}=.*\n", "", text), f"{ROLE_KEY} is None"),
            ("no-redis", builder, lambda text: re.sub(r"(?m)^REDIS_URL=.*\n", "", text), "REDIS_URL must be"),
            # The reviewer on her builder's database, whichever that is.
            ("shared-redis", reviewer, set_env("REDIS_URL", builder_env["REDIS_URL"]),
             "a different database per agent"),
            # The other team's builder on this team's database.
            ("cross-team-redis", other_builder, set_env("REDIS_URL", builder_env["REDIS_URL"]),
             "a different database per agent"),
            *[(f"redis-spelling-{i}", reviewer, set_env("REDIS_URL", url), "REDIS_URL must be")
              for i, url in enumerate(["redis://127.0.0.1:6379/01", "redis://localhost:6379/1",
                                       "redis://127.1:6379/1", "redis://127.0.0.1:65536/2",
                                       "redis://127.0.0.1/2", "redis://127.0.0.1:6379/16"])],
            # The reviewer's daemon moved, whole, onto her builder's port.
            ("duplicate-port", reviewer, lambda text: text.replace(reviewer_env["PORT"], builder_env["PORT"]),
             "a different port per agent"),
            ("port-off-url", reviewer, set_env("PORT", "8899"), "(its PORT on loopback)"),
            # The other team's daemons added to this builder's map.
            ("urls-beyond-team", builder, set_env("AGENCY_AGENT_URLS", "'" + json.dumps({
                **agent_urls(builder_env), **agent_urls(agent_env(base, other_builder))}) + "'"),
             "exactly its team on their ports"),
        ]:
            root = os.path.join(scratch, label)
            shutil.copytree(base, root)
            _edit_env(root, agent, edit)
            found = run(root, None)
            if not any(expect in f for f in found):
                failures.append(f"{label}: expected a finding containing {expect!r}, got {found}")
        def sweep_arg(name):
            return lambda c: c["routing"]["schedule"]["rules"][0]["preRun"][0]["args"].__setitem__("board", name)

        # The board the real schedule sweeps, by whatever name it has.
        swept = sweep_boards(base, builder, team["boards"], [])
        if not swept:
            failures.append("board cases: the unmodified schedule sweeps no board in boards.json")
            swept = [("", {})]
        name = swept[0][0]

        def no_production(boards):
            boards[name]["repos"][0].pop("production_branch")

        def other_reviewer_everywhere(boards):
            for column in boards[name]["stages"].values():
                for entry in (column, column.get("reviewer", {})):
                    if entry.get("agent") == reviewer:
                        entry["agent"] = other_reviewer

        board_cases = [
            # (label, change to the builder's boards.json (all boards), change to its agency.yaml,
            #  expected finding)
            ("claim-column", lambda b: b[name]["stages"].__setitem__(
                "Ready for Development", {"agent": builder, "task_type": "build"}), None, "claim column"),
            ("slots", lambda b: b[name]["slots"].__setitem__(reviewer, 3), None, f"slots.{reviewer}"),
            ("stall", lambda b: b[name]["stages"]["In Development"].__setitem__("stall_minutes", 60),
             None, "stall_minutes"),
            ("reviewer-app", lambda b: b[name]["stages"]["Code Review"]["reviewer"].__setitem__(
                "status_app", "sc0red-patch"), None, "the reviewer must be"),
            # One column sent to the other team's reviewer; then every column.
            ("second-reviewer", lambda b: b[name]["stages"]["Code Review"]["reviewer"].__setitem__(
                "agent", other_reviewer), None, "must name exactly one reviewer"),
            ("other-teams-reviewer", other_reviewer_everywhere, None, f"{other_reviewer} serves two builders"),
            ("stage-list", lambda b: b[name]["stages"].__setitem__(
                "Code Review", [{"agent": builder, "task_type": "code-review"}]), None, "one mapping"),
            ("code-review-stall", lambda b: b[name]["stages"]["Code Review"].__setitem__(
                "stall_minutes", 140), None, "stall_minutes"),
            ("no-code-review", lambda b: b[name]["stages"].pop("Code Review"), None,
             "no Code Review stage"),
            ("hotfix-without-production", no_production, None, "names no production_branch"),
            ("unknown-board", None, sweep_arg("no-such-board"), "board must name a board in"),
            ("inline-board", None, sweep_arg({"project": "neurobloom-lilly/2"}), "board must name a board in"),
            ("unswept-board", lambda b: b.__setitem__("spare", copy.deepcopy(b[name])), None,
             "no board.sweep step sweeps it"),
        ]
        for label, boards_change, config_change, expect in board_cases:
            root = os.path.join(scratch, label)
            shutil.copytree(base, root)
            if boards_change:
                _mutate_boards(root, builder, boards_change)
            if config_change:
                _mutate(root, builder, config_change)
            found = run(root, None)
            if not any(expect in f for f in found):
                failures.append(f"{label}: expected a finding containing {expect!r}, got {found}")
        # One board (its name, project and repos) in both builders' boards.json.
        root = os.path.join(scratch, "board-on-two-teams")
        shutil.copytree(base, root)
        _mutate_boards(root, other_builder, lambda b: b.__setitem__(name, copy.deepcopy(team["boards"][name])))
        found = run(root, None)
        for kind in ("board", "project", "repo"):
            if not any(f.startswith(f"boards: {kind} ") and "is under two builders" in f for f in found):
                failures.append(f"board-on-two-teams: a {kind} under two builders not flagged, got {found}")
        root = os.path.join(scratch, "no-boards-file")
        shutil.copytree(base, root)
        os.remove(os.path.join(root, "workspaces", builder, BOARDS_FILE))
        if not any("cannot read" in f for f in run(root, None)):
            failures.append("no-boards-file: a missing boards.json not flagged")
        root = os.path.join(scratch, "no-builder-config")
        shutil.copytree(base, root)
        os.remove(os.path.join(root, "workspaces", builder, "agency.yaml"))
        try:
            found = run(root, None)
        except OSError as exc:
            failures.append(f"no-builder-config: raised {exc!r} instead of reporting it")
        else:
            if not any(builder in f and "agency.yaml" in f for f in found):
                failures.append(f"no-builder-config: a missing agency.yaml not flagged, got {found}")
        for label, agent, change, expect in [
            ("projects-token", builder,
             lambda token: token.update(permissions="contents:write,organization_projects:write"),
             "organization_projects"),
            ("reviewer-push", reviewer,
             lambda token: token.update(permissions="contents:write,issues:write"), "contents:write"),
            ("builder-statuses", builder,
             lambda token: token.update(permissions=token["permissions"].replace("statuses:read", "statuses:write")),
             "statuses:write"),
            ("other-app", builder, lambda token: token.update(appKeySecret="SCARLETT_APP_KEY"), "appKeySecret"),
            ("no-run-token", reviewer, lambda token: token.clear(), "no GitHub access"),
        ]:
            root = os.path.join(scratch, label)
            shutil.copytree(base, root)

            def first_stage_token(config, change=change):
                rule = config["routing"]["internal"]["rules"][0]
                change(rule["githubRunToken"])
                if not rule["githubRunToken"]:
                    del rule["githubRunToken"]

            _mutate(root, agent, first_stage_token)
            if not any(expect in f for f in run(root, None)):
                failures.append(f"{label}: a stage rule's githubRunToken change not flagged")
        root = os.path.join(scratch, "intent")
        shutil.copytree(base, root)
        _write(os.path.join(root, reviewer_templates, "plan-review.md"), "no intent\n")
        if not any("## Intent" in f for f in run(root, None)):
            failures.append("intent: a template without `## Intent` not flagged")
        root = os.path.join(scratch, "run-token-gh")
        shutil.copytree(base, root)
        path = os.path.join(root, builder_templates, "build.md")
        _write(path, open(path, encoding="utf-8").read().replace(RUN_TOKEN_GH, "gh"))
        if not any("never says to call it" in f for f in run(root, None)):
            failures.append("run-token-gh: a stage template running plain gh not flagged")
        root = os.path.join(scratch, "builder-poster")
        shutil.copytree(base, root)
        path = os.path.join(root, builder_templates, "code-review.md")
        _write(path, open(path, encoding="utf-8").read() + "\nRun ~/.claude/hooks/" + REVIEW_POSTER + ".\n")
        if not any(REVIEW_POSTER in f and f.startswith(f"{builder}:") for f in run(root, None)):
            failures.append(f"builder-poster: a builder template naming {REVIEW_POSTER} not flagged")
        root = os.path.join(scratch, "reviewer-runs-make")
        shutil.copytree(base, root)
        path = os.path.join(root, reviewer_templates, "code-review.md")
        _write(path, open(path, encoding="utf-8").read() + "\nRun ~/.claude/hooks/make-verified.\n")
        if not any("make-verified" in f and f.startswith(f"{reviewer}:") for f in run(root, None)):
            failures.append("reviewer-runs-make: a reviewer template running make-verified not flagged")
        root = os.path.join(scratch, "duplicate-stage")
        shutil.copytree(base, root)
        _mutate(root, builder, lambda c: c["routing"]["internal"]["rules"].append(
            dict(copy.deepcopy(internal(c, "build")), name="build-again")))
        if not any("second rule for stage" in f for f in run(root, None)):
            failures.append("duplicate-stage: two rules for one stage not flagged")
        root = os.path.join(scratch, "local-shadow")
        shutil.copytree(base, root)
        _write(os.path.join(root, "workspaces", builder, "shared", "constitution.md"), "edited\n")
        if not any("shadows the vendored" in f for f in run(root, None)):
            failures.append("local-shadow: a workspace-local shared doc not flagged")
        root = os.path.join(scratch, "role-shadow")
        shutil.copytree(base, root)
        _write(os.path.join(root, "workspaces", ROLES_DIR, REVIEWER, "shared", "constitution.md"), "edited\n")
        if not any("shadows the vendored" in f for f in run(root, None)):
            failures.append("role-shadow: a role-local shared doc not flagged")
        root = os.path.join(scratch, "unvendored")
        shutil.copytree(base, root)
        os.remove(os.path.join(root, "workspaces", "shared", "constitution.md"))
        if not any("system-doc:shared/constitution.md" in f for f in run(root, None)):
            failures.append("unvendored: a directive with no vendored doc not flagged")
        root = os.path.join(scratch, "stray")
        shutil.copytree(base, root)
        _write(os.path.join(root, "workspaces", "shared", "jira-write-auth.md"), "stray\n")
        if not any("no template cites" in f for f in run(root, None)):
            failures.append("stray: a vendored doc no template cites not flagged")
        upstream = os.path.join(scratch, "upstream")
        shutil.copytree(os.path.join(base, "workspaces", "shared"), upstream)
        if run(base, upstream):
            failures.append("drift: an unedited vendored copy is flagged: " + "; ".join(run(base, upstream)))
        with open(os.path.join(upstream, "shipping.md"), "a", encoding="utf-8") as handle:
            handle.write("\nupstream moved on\n")
        if not any("differs from" in f for f in run(base, upstream)):
            failures.append("drift: a vendored doc that differs from engineering-standards not flagged")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--shared", help="engineering-standards shared/ directory the vendored copy must match")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--cited-shared", action="store_true",
                        help="print the shared/ docs the rule templates cite, one per line (for make vendor-shared)")
    args = parser.parse_args()
    if args.cited_shared:
        cited, found = set(), []
        check_agents(args.root, cited, found)
        # The list is complete only if every workspace and template was read:
        # any finding but "not vendored yet" (what vendoring fixes) refuses.
        blocking = [f for f in found if "is not vendored in" not in f]
        if blocking:
            for finding in blocking:
                print(finding, file=sys.stderr)
            print("--cited-shared: fix these first; the cited list may be incomplete", file=sys.stderr)
            return 1
        for doc in sorted(d for d in cited if d.startswith(SHARED_PREFIX)):
            print(doc[len(SHARED_PREFIX):])
        return 0
    if args.self_test:
        failures = self_test(args.root)
        for failure in failures:
            print(f"self-test: {failure}")
        if failures:
            return 1
        print("check_workspace self-test: OK")
        return 0
    if args.shared and not os.path.isdir(args.shared):
        print(f"--shared {args.shared} is not a directory")
        return 1
    findings = run(args.root, args.shared)
    for finding in findings:
        print(finding)
    if findings:
        return 1
    print("check_workspace: OK — stages, allowlists, timeouts, board check, run-end rules and concurrency "
          "match the design")
    return 0


if __name__ == "__main__":
    sys.exit(main())
