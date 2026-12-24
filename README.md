# Makeitso

**You own the requirements. Agents do the rest.**

Makeitso turns your requirements into tasks for coding agents. Every task
names the requirement it serves, and is checked by independent review and
tests on an exact commit. It is for developers who already use Claude Code,
Codex or Gemini (`agy`) and want to hand off larger work without losing
track of why each change was made. You still make the decisions you reserve,
such as spending money, changing production or adding scope.

How it works: you write the requirements. Your coordinating agent follows
the Makeitso skills to split them into tasks, run builders in separate
worktrees and have a different agent review each result. A read-only
Cockpit shows who is running and what needs your attention.

To set it up, go to [Install](#install). To look around first, try the demo
below.

## Try it without an agent

With Python 3.10+ and Git, run these commands from the repository root.
The core uses the Python standard library. The demo writes a self-contained
HTML file with fictional data and no network calls.

```sh
python3 delivery-graph/makeitso version
python3 delivery-graph/examples/cockpit_demo.py > cockpit-demo.html
```

Open `cockpit-demo.html` in a browser. Select an agent, filter the schedule
to **Attention**, then open **Quality** to inspect review priorities.
The demo illustrates the interface. Use the [formatter walkthrough](delivery-graph/examples/md-table/README.md)
to exercise the real gates, or run `./run_tests.sh` for the regression suite.

## Use your existing harness

| What you want to do | What you need |
|---|---|
| Inspect a plan, calculate dependencies, verify a candidate or export Cockpit | Python and Git. No agent binary or hosted service is required. |
| Use your current agent as coordinator | Give it the skill instructions and access to the CLI. Keep the existing plan and repository when switching tools. |
| Compile host-specific commands | `makeitso agent profiles` lists the combinations for Claude Code, Codex, Muse and agy, but labels every pair unproven because it has not live-probed them yet; treat each compiled boundary as a request, not proof. Permissions differ by host. |
| Connect a read-only client | Use `makeitso mcp` over stdio. Writes go through the CLI. |
| Add another harness | Invoke the CLI and consume JSON. An adapter is needed for native launch flags, permissions, hooks and telemetry. |

The MIT license covers Makeitso. Model use, agent subscriptions and CI
compute may have separate costs. The core does not require a replacement
harness. A portable plan does not guarantee equivalent sandboxing.

## Coordinate a project

Set `J` to the absolute path of this checkout's `delivery-graph/makeitso`.
The project is called Makeitso and its command is `makeitso`. In a
project with an existing plan, use the following read-only commands.

```sh
"$J" --plan ops/PLAN.md quality preflight --json
"$J" --plan ops/PLAN.md quality next --wave --json
"$J" --plan ops/PLAN.md cockpit --html cockpit.html
```

1. **Authorize the work.** A project can require an independently verified
   [readiness report](delivery-graph/reference/quality-policy.schema.md#implementation-readiness)
   for requirements, solution selection and human authorization. Missing
   decisions or changed artifacts hold the affected tasks.
2. **Schedule independent work.** Read `start_wave`, `deferred`, `operator`
   and the unique `checks`. The coordinator launches agents. Local
   `quality advance` moves eligible blocked tasks to ready. Add
   `--run-checks --max-steps 5` only in a trusted checkout to execute
   mandatory project commands. It replans after each step.
3. **Verify the combination.** Run the suggested
   `run-verification --candidate --candidate-worktree PATH --check-id ID`
   once. Inspect `status` for coverage and freshness per task. CI always
   performs its own checks against protected inputs.
4. **Triage exceptions.** Code and review failures use the repair budget.
   Runner problems and integration failures require diagnosis first.
   Cockpit ranks human review by recorded failures, repairs and review
   rounds. The ranking never grants approval.

`quality next` returns 1 while actions remain and 2 for a usage or plan
error. A quiet schedule alone grants no permission to land or deploy.
See the [2.0.0](TESTING-2.0.0.md) test plan and the [rc2](TESTING-2.0.0-rc2.md) and [rc3](TESTING-2.0.0-rc3.md) test plans.

---

## What a day looks like

You write one line, from your phone:

> *Until Monday 10:00: finish the parser rewrite. Don't merge to main —
> leave me a verified candidate.*

The agent then does the following:

1. Records the mandate, with exact end time, goals, free actions,
   reserved decisions, stop rules and AI routing, in its plan, log and
   memory. If you left out stop rules or which AI providers may build and
   review, it asks once and proposes a default.
2. Spins up builder agents in isolated git worktrees and has a second
   model review each branch.
3. Runs the test suite locally, one heavy job at a time, so the machine
   doesn't run out of memory.
4. Integrates the reviewed branches and verifies the combined candidate
   with dry runs and checks, binding every step to an exact commit SHA.
   Merging to main stays reserved for you, as the mandate says.
5. Asks you one question when it reaches a real decision, with a
   recommendation and the numbers behind it, and keeps working on
   everything else while it waits.
6. Picks up exactly where it left off after a crash or a context reset,
   because nothing important lives only in the conversation.

You course-correct now and then. That's the job.

---

## Skills

| Skill | Use it when |
|---|---|
| [**delegated-autonomy**](delegated-autonomy/SKILL.md) | You grant an autonomy window, resume after a crash or context reset, or want status on long-running delegated work. |
| [**delivery-graph**](delivery-graph/SKILL.md) | A delegated goal needs several dependent or parallel tasks, or tasks that must land together. `delegated-autonomy` pulls it in; a single task never needs it. |
| [**openai-usage**](openai-usage/SKILL.md) | You want to know what a delegated goal consumed in OpenAI tokens and what that would cost at OpenAI's API list price, or the mandate sets a cost limit on OpenAI runs. OpenAI models only. |

### The core ideas in `delegated-autonomy`

- **Mandate**: an exact window, goals, free actions, reserved
  decisions, stop rules with a safe state, and AI routing (which
  providers build, which review, the fallbacks). A stop rule stops the
  item, not the window. Conditional approvals hold only while every
  condition holds. An approval covers the context it was given in. A false
  premise behind an order means asking, not executing.
- **Durable context** on disk: project instructions, memory (one fact
  per file, with *why*), a timestamped `LOG.md`, and the plan.
  Context is a budget, so verify memories against the live system before
  acting on them.
- **REQUIREMENTS.md, PLAN.md and LOG.md**: what, how and what happened.
  These are roles: if your project already has a plan or ticket file,
  Makeitso maps the role to it instead of adding a second plan. The
  operator owns *what* and *why* (numbered requirements with verifiable
  acceptance criteria). The agent
  owns *how*: a living plan where every task traces to a requirement and
  links to its proof (branch, SHA, test stamp, deploy). "Done" means
  every criterion is verified.
- **Decisions**: every operator decision is recorded right away with
  who, when, the exact words, the evidence and the rollback path.
- **Bind everything to a SHA**: briefs, reviews, test stamps, deploys
  and state transitions all name the exact revision. Undo a change from
  the revision that made it.
- **Coordinator and sub-agents**: one worktree per task, briefs as the
  only context, review by another model, and verification by the
  coordinator.
- **Model routing with three roles**: one model plans, a cheaper model
  builds against fixed contracts, a different model reviews, and the
  builder never reviews its own work. Bounded builds and early reviews
  may run on cheaper or other-vendor models; the final review before
  merge or deploy runs on a top-tier Anthropic model, and never on one
  the operator banned. Another model's report is an unverified lead until it is
  checked against the code and the data.
- **Local models and other agent CLIs**: OpenCode with local models for
  bounded tasks (formatting, docs, simple refactors with tests, log
  triage, first-pass reviews), third-party CLIs behind command
  allow-lists and read-only wrappers, and the same independent review
  for all of their output.
- **Gates**: local tests, a dry run before every apply, postflight
  evidence, and no shortcuts past a refusal.
- **Heartbeats**: a recurring check-in runs one cheap check, follows the
  log rather than its own possibly stale text, and stays to one line when
  nothing changed. Durable ones run from the OS scheduler (see below).
- **Evidence**: collect what only the current state can show before any
  rollback, and prove a source would have recorded X before concluding
  that X never happened.
- **Test the way production runs**: check that the suite really ran, and
  match production's user, privileges, versions and data shapes. A
  fail-closed check that passes for you can block everything for the
  service user.
- **Shared machine**: other sessions share the checkout and the RAM, so
  one heavy job per machine behind a lock, explicit staging, and no stash.
- **Memory that stays current**: rewrite in place, expire what ended, and
  "dream" between windows: a backed-up consolidation pass that merges,
  rewrites and expires memories and rebuilds the index.
- **Communication**: short status, questions answerable in one line, and
  loud reports of what did *not* happen. A deploy waiting on approval
  opens with "NOT deployed" as its first line.

**Durable heartbeats.** `makeitso heartbeat install` writes a launchd job
(macOS) or systemd user timer (Linux) that runs a headless agent (`claude`,
`codex` or `agy`) on an interval. A tick only observes and records:
it appends to the log (never the plan) and cannot commit, test, build, merge or
deploy. It never overlaps a previous tick or a live coordinator session,
and it uninstalls itself after `--until`. It runs a pinned copy of the
Makeitso code; re-run `install` after updating Makeitso and an unchanged
configuration re-pins the copy in place. The security boundary is verified
for `claude` (permission rules plus Bash sandbox), best effort for `agy` and `codex`, which are refused unless you pass
`--allow-unenforced-sandbox` (neither has a documented, enforced sandbox;
codex's did not enforce in a live probe). See
[Heartbeats](delegated-autonomy/SKILL.md#heartbeats-and-recurring-prompts).

**Optional safety hooks.** A Claude Code PreToolUse hook
([`guard.py`](delegated-autonomy/hooks/guard.py)) blocks a short list of
commands the skills already forbid (e.g. `git push`, `git stash`,
`git reset --hard`, `rm -rf` of home). It is a safety net, not a
requirement: everything works without it, and you opt in yourself. See
[Optional safety hooks](delegated-autonomy/SKILL.md#optional-safety-hooks).

Templates are included: [requirements](delegated-autonomy/templates/REQUIREMENTS.md),
a [plan](delegated-autonomy/templates/PLAN.md), a [builder brief](delegated-autonomy/templates/BUILDER_BRIEF.md),
a [log](delegated-autonomy/templates/LOG.md), a
[heartbeat prompt](delegated-autonomy/templates/HEARTBEAT.md), a
[dream prompt](delegated-autonomy/templates/DREAM.md) and a
[memory file](delegated-autonomy/templates/memory-example.md).

### The core ideas in `delivery-graph`

- **Proportionate**: one task or a short chain runs as a sequential
  loop. A graph and an integration branch appear only when the work
  needs them.
- **The graph lives in the existing plan**: `Blocked by`, `Scope` and
  `Evidence` (reviews, verifications and landing records) columns on its
  task table, pointing at existing tickets instead of copying them. An
  open question blocks only the tasks that list it.
- **Parallel only when safe**: no shared files or generated artifacts,
  tests still one at a time behind the machine lock, and no more branches
  than the coordinator can review.
- **Briefs with a base and a scope**: the base SHA contains every
  blocker, the write scope is bounded, and builders never merge or rebase.
- **One verified candidate**: reviewed task tips merge into an
  integration branch, and only the full suite and a combined review on
  the candidate SHA count. Green branches one by one prove nothing about
  the whole, and a green candidate grants no right to merge or deploy.
  Tasks are `verified` on the candidate and `done` only once landed; the
  landing merge carries the candidate's evidence only if its tree is
  identical, and checks that depend on the SHA, history, time or
  environment run again. `done` follows the mandate's delivery boundary:
  local main, pushed or deployed.
- **Recovery**: conflicts, a moved main, a failing candidate, a stopped
  task and a dead builder each have one rule. A stop on one task never
  stops independent tasks.
- **Impacted tests on branches, the full suite on the candidate**:
  branch gates run the tests a change can affect (selected from
  per-test coverage), the full suite proves the combined candidate and
  stamps releases, and a nightly job reruns it and rebuilds the map.
- **Narrow lanes for behaviour change**: new behaviour ships beside the
  old rule with its own flags, approvals and stop rules, and scattered
  exceptions later refactor into data plus a resolver.
- **Machine-checkable graph**: the plan carries one `jstack-graph` JSON
  block as the single source of truth for task status; the human table
  is generated from it. A small standard-library CLI
  ([`jstack_cli.py`](delivery-graph/jstack_cli.py)) validates the graph
  (unique IDs, existing dependencies, no cycles, work areas), computes
  the frontier (`ready`), checks a task against git (`check`: stale
  review, merged-ness and restart warnings), compares saved status with
  git and worktrees on restart (`status`), and is the only way status
  changes (`start`, `transition`; a task may set its own
  `integration_branch`): `review -> integrated` needs a passing review on
  the current branch SHA merged into the integration branch, with
  structured verification covering every criterion at that revision, and
  the in-task repair loop is bounded by an attempt (and optional time)
  budget that demands a new diagnosis when the same failure repeats.
  `dispatch --dry-run` prints the start, agent and lock commands for every
  ready task and flags overlapping scopes, and `start --adopt` records a
  branch that was built before its task was started. Starting agents
  automatically is deliberately not implemented: the coordinator writes
  the briefs and runs the commands.

The CLI is the repo's `delivery-graph/makeitso` entry point. Commands:
`init`, `validate`, `ready`, `dispatch` (`--dry-run`), `check`, `status`, `start`
(`--create`, `--adopt`), `transition`, `render`,
`set-tip`, `record-review`, `record-verification`, `run-verification`,
`record-attempt`, `version`, `run`, `cockpit`, `project`, `lock`, `msg`,
`quality`, `verify-coverage`, `inventory`, `agent`, `mcp`, `heartbeat` (`install`, `status`, `uninstall`, `run`) and
`session` (`start`, `stop`, `status`). Run `python3 delivery-graph/makeitso --help`
for flags. Invoke it by path or put `delivery-graph` on `PATH`.

### The core ideas in `openai-usage`

OpenAI models only. A small, tested, standard-library tool plus rules for
the agent; the [skill](openai-usage/SKILL.md) keeps the two apart.

- **Real data sources only**: the usage objects of the Responses, Chat
  Completions and Agents APIs, and Codex CLI session logs. Each has
  different gaps, and the skill lists them field by field. No common
  source is invented.
- **No double counting**: cached input is part of input and reasoning is
  part of output. One count per response id across resumed, forked and
  repeated logs; cumulative counters become differences.
- **Observed, not configured**: only a response's `model` and
  `service_tier` count as observed. Codex logs give the requested model and
  the configured tier, and the report says so.
- **Reproducible prices**: a pinned copy of OpenAI's price list with its
  source URL, retrieval time and the source page's hash; every report names
  the table's hash. Each call gets its tier, long-context, cached-input and
  cache-write rates.
- **Unknown is not zero**: each call is `exact`, `estimate`, `lower_bound`
  or `unknown`. Sums say "at least" when anything is missing, and the
  coverage section names every run, session and category that is missing.
- **Not a bill**: subscription runs get a hypothetical list-price figure,
  API runs an estimate to reconcile with billing records. A hard cost
  limit that covers unmeasured runs is reported as not monitored.
- **Metadata only**: ids, models, tiers, timestamps and counts. Never
  prompts, code or tool output.

See the [example report](openai-usage/reference/example-report.md).

---

## Install

Claude Code discovers skills at `~/.claude/skills/<name>/SKILL.md`, so
clone the repo once and link each skill into place:

```bash
git clone https://github.com/jensabrahamsson/makeitso.git ~/makeitso
mkdir -p ~/.claude/skills
ln -s ~/makeitso/delegated-autonomy ~/.claude/skills/delegated-autonomy
ln -s ~/makeitso/delivery-graph ~/.claude/skills/delivery-graph
ln -s ~/makeitso/openai-usage ~/.claude/skills/openai-usage
```

`git -C ~/makeitso pull` updates every linked skill. To use a skill in one
project only, copy it into that repository instead:

```bash
mkdir -p your-repo/.claude/skills
cp -R ~/makeitso/delegated-autonomy ~/makeitso/delivery-graph ~/makeitso/openai-usage your-repo/.claude/skills/
```

Set up a project in one step (plan with an empty graph and the mandate
block, log and requirements from the templates; existing files are never
overwritten, and `--dry-run` shows what would be written):

```bash
cd your-repo
~/makeitso/delivery-graph/makeitso --plan ops/PLAN.md init \
  --until YYYY-MM-DDTHH:MM:SS+01:00 --delivery-boundary "merged to local main"
# replace --until with your own end time, including the timezone
# optional: also install the durable heartbeat until --until
# (add --heartbeat 30m --caffeinate to the command above)
echo ops/ >> .gitignore   # plans and logs stay out of the code history
```

If the project already has a plan file, point `--plan` at it and add
`--add-graph` to append an empty graph section instead of a second plan.

Then tell your agent:

> *Work autonomously until Friday 18:00. Plan: 1) ... 2) ... 3) ...
> Real money, production mode changes and anything irreversible need my OK.
> Builds on the small model, reviews on a different vendor.*

The skills are plain Markdown, so Codex and Gemini (`agy`) can read them
from wherever their instructions are loaded. `delivery-graph` needs Python
3.10 or later (run its CLI via `~/.claude/skills/delivery-graph/makeitso` or
add `~/makeitso/delivery-graph` to `PATH`), and `openai-usage` needs Python
3.9 or later; both use only the Python standard library. Run all tests from
the repo root with `sh run_tests.sh` (no dependencies).

**Versioning.** Makeitso follows [semver](https://semver.org); this is 2.1.0.
See [CHANGELOG.md](CHANGELOG.md).

---

## Cockpit

Overview combines registered live agents, a timeline based on actual run
timestamps and a schedule derived from the same planner as `quality next`.
Dots and moving bars indicate liveness only. They do not measure throughput
or percent complete. The progress ring counts tasks marked done. A stale
snapshot freezes activity. Pause motion with the header control or use
the system reduced-motion setting. Open a row for details and press Escape
to return. The other views cover dependencies, all agent runs, quality,
resources and evidence. Static exports keep their capture time.

The cockpit is a read-only page for a project's delivery graph, tasks,
agents, gates, quota and mandate. It is served on loopback (`127.0.0.1`)
only, never takes the plan lock and never writes the plan.

```bash
J=~/makeitso/delivery-graph/makeitso   # the real executable
cd your-repo
$J --plan ops/PLAN.md cockpit --open       # this project: reuse or start, open the browser, print the URL, exit
$J --plan ops/PLAN.md cockpit --open --poll-seconds 300   # slower refresh for occasional monitoring (default 120 s)
$J --plan ops/PLAN.md project register     # once per project, so it appears in the overview
$J cockpit --all --open                    # "Show all projects": one overview of every registered project
$J --plan ops/PLAN.md cockpit --html cockpit.html   # static snapshot file: no server, no polling
$J cockpit --stop                          # stop the detached servers recorded in the state file
```

- In an agent session, "Show Cockpit" means the first command above and
  "Show all projects" the `--all --open` one. The agent gives you the URL.
- `--open` reuses a running cockpit only when its `/healthz` identity proves
  it serves that project or the overview. Otherwise it starts a detached
  server on port 7654 or, when another service holds that port, a free one.
- Detached mode (`--open` and `--stop`) is POSIX-only (macOS and Linux). On
  Windows, run `$J --plan ops/PLAN.md cockpit` in the foreground instead.
- State lives in `~/.local/share/jstack/`: `cockpit.json` (pid and port),
  `cockpit.lock` and `cockpit-server.log`. Set `JSTACK_COCKPIT_STATE_DIR` to
  move it.
- Details and limits: [delivery-graph/SKILL.md](delivery-graph/SKILL.md), section Cockpit.

---

## Plugin packaging: core, host plugins, and the skill path

Packaging is moving toward a plugin, in this order: a vendor-neutral
core first, then one thin plugin per host (Claude Code,
Muse and Codex; agy as a host is still unknown and waits for its
plugin surface to be known), installed locally first. The three paths
below coexist without contradicting each other:

- **The core** is vendor-neutral and standard-library only: the CLI
  (`delivery-graph/makeitso`), the plan graph it validates, the run
  registry (`runs.py`), the machine-wide projects registry
  (`projects.py`), the message queue (`messages.py`), the machine
  lock (`machinelock.py`), the cockpit server and its `--html`
  snapshot (`cockpit.py`), and the read-only MCP server over stdio
  (`mcp_server.py`, also `makeitso mcp`). The core runs with no host
  installed at all: given a plan and a git repository it answers
  `validate`, `status`, `run list`, `msg list`, `cockpit --html`,
  `cockpit --open` (single-action browser open with verified reuse
  of a running cockpit, 120 s default page refresh) and
  MCP reads from a plain Python 3.10+ interpreter (pinned by
  `delivery-graph/tests/test_plugin_core_boundary.py` with an empty
  temporary HOME and a PATH that contains no host binary). Its only
  machine-wide state is the vendor-neutral `~/.local/share/jstack/`
  directory (projects registry, machine lock, heartbeat records) and
  `<git-common-dir>/jstack/` for runs and messages. The core
  never writes to a host's own configuration directory. Two Cockpit
  features touch host data: for registered agy runs it reads agy's
  conversation storage (default `~/.gemini`) through the agy adapter, and
  its quota probes run `muse usage --json` and `agy usage --json` when
  those binaries exist. The vendor tool may then keep its own state (agy
  created `~/.gemini` on its first run).
- **A host plugin** (planned) is a thin per-host package that
  points at this same core by absolute path and adds only what the
  host needs to discover it: the skill texts, host hooks or commands,
  and a read-only MCP registration. The skills stay plain text inside
  the plugin; there is one implementation of every rule, in the core,
  and the MCP server reuses the CLI functions rather than copying
  them. Manifest details per host (file names, fields, install
  commands) are deliberately not fixed here and must not be guessed;
  each host plugin task fixes them against that host's current
  documented help text.
- **The skill path above keeps working unchanged.** Linking or
  copying the three skill directories from a clone of this repo (the
  Install section) is still a complete way to use Makeitso today, with
  or without any plugin: the skills are the same texts a plugin will
  carry, and the CLI the skills call is the core above. A plugin is
  packaging and discovery around the core, not a replacement for the
  skill texts.

Every host starts and versions the core the same way, whatever the
host:

```bash
python3 delivery-graph/makeitso --version        # makeitso 2.1.0
python3 delivery-graph/makeitso version          # core version, then every surface
python3 delivery-graph/makeitso version --json   # machine-readable capabilities
python3 delivery-graph/jstack_cli.py --plan PLAN.md mcp   # read-only MCP over stdio
```

`makeitso version --json` is the machine-readable capabilities surface:
the core version plus every surface below with its owner module and
its own version, and whether it is core or a vendor adapter.

### Every host surface, with owner and version

| Surface | Owner module | Version | Core or adapter |
|---|---|---|---|
| cli | jstack_cli.py | 2.1.0 | core |
| graph | jstack_cli.py | 1 | core |
| run registry | runs.py | 1 | core |
| projects registry | projects.py | 1 | core |
| message queue | messages.py | 1 | core |
| machine lock | machinelock.py | 1 | core |
| cockpit | cockpit.py | 2.1.0 | core |
| quality policy | quality.py | 1 | core |
| mcp server | mcp_server.py | 2.1.0 | core |
| mcp protocol | mcp_server.py | 2024-11-05 | core |
| agent profiles | agents.py | unversioned | adapter |
| heartbeat | heartbeat.py | unversioned | adapter |
| agy adapter | agy_adapter.py | 1 | adapter |
| safety hook | delegated-autonomy/hooks/guard.py | unversioned | adapter |
| openai usage | openai-usage/openai_usage.py | unversioned | adapter |

Rows marked **adapter** are vendor-specific by design and are not
part of the vendor-neutral core: `agents.py` compiles each agent
profile to one vendor's exact headless argv; `agy_adapter.py` reads
agy's local conversation storage (default `~/.gemini`, overridable
with `JSTACK_AGY_DIR`); `heartbeat.py` launches a headless vendor
agent on an OS schedule and generates that vendor's sandbox settings;
`delegated-autonomy/hooks/guard.py` is the optional Claude Code
PreToolUse hook; `openai-usage/openai_usage.py` reads Codex session
logs for OpenAI token accounting. The cockpit's quota instruments
probe `muse usage --json` and `agy usage --json` when those binaries
exist and degrade to unknown when they do not; no core surface needs
them. Adding a host means adding or reusing an adapter row here, not
changing a core row.

---

## Project quality checks (optional)

Projects can opt in with a version-controlled `.jstack/quality.json`
policy (schema: `delivery-graph/reference/quality-policy.schema.md`;
complete fictional example: `delivery-graph/examples/md-table/`).
Makeitso then shows a preflight summary and open questions before the
first dispatch, runs mandatory deterministic checks through
`run-verification --check-id` (exactly the policy's argv), requires
completed structured results from independent reviewer runs (`quality
record-review` — a declared skill is never a pass), and enforces bound
evidence (revision, policy hash, skill version, criteria, reviewer run)
at review, integration, candidate and landing transitions. That local
evidence is attestation-level. `makeitso quality gate --ci --base B
--evidence-dir D` is the CI form and the trust boundary: it trusts only
the base policy and plan, the real diff, commands it reruns and review
evidence from a store the PR cannot write, and changes to
`protected_paths` (such as tests) need a covering passing review. Projects
without a policy behave exactly as before. Repository settings must
require the gate and protect the policy and workflows; see the design
note for the trust boundary and required settings.

## External coverage verification (optional)

`delivery-graph/makeitso verify-coverage --plan PLAN.json --artifact bundle.zip --evidence EVIDENCE_DIR --out NEW_REPORT.json` provides an opt-in gate suitable for a mandatory verification command. The artifact must be a ZIP file. The output must not already exist. Exit zero means every listed check passed and there are no open questions; failures return nonzero and the JSON report identifies requirements, missing or failed checks, open questions, and SHA-256 digests of the plan, artifact and evidence.

The plan is JSON, for example `{"version":1,"requirements":[{"id":"R1","tests":["test 1"],"suite":"s1"}],"open":["Q11"]}`. Supply each suite's independent runner output as `EVIDENCE_DIR/s1/results.json`, for example `{"sha256":"<bundle SHA-256>","checks":[{"name":"test 1","pass":true,"detail":"..."}],"result":"PASS"}`. Every named test must appear exactly once per suite; unknown checks or evidence are rejected. An open question blocks success. Use a fresh evidence directory and a new report path for each run.

The plan and evidence must be supplied by a trusted runner outside the checkout. Digests bind the report to the bytes consumed; they do not prove who produced or approved them. The caller is responsible for runner independence and freshness beyond the artifact hash comparison.

## Works well with

- [**mattpocock/skills**](https://github.com/mattpocock/skills): use
  `grill-me` / `grill-with-docs` to settle the requirements with the agent
  interactively, then hand the result to Makeitso as `REQUIREMENTS.md` and
  let it run. Pocock for *what*, Makeitso for *doing it while you sleep*.
  `delivery-graph` adapts the task graph, frontier, vertical slices and
  integration branch from his
  [`to-tickets`](https://github.com/mattpocock/skills/blob/main/skills/engineering/to-tickets/SKILL.md)
  and
  [`implement-spec`](https://github.com/mattpocock/skills/blob/main/skills/engineering/implement-spec/SKILL.md)
  skills (MIT License, Copyright (c) 2026 Matt Pocock). If his tickets
  already exist, `delivery-graph` uses their IDs and edges as they are.

---

## Origin

Makeitso started with a personal goal: I wanted to keep running my hobby
projects and still be able to rest on evenings and weekends. Agents do the
work while I decide; the rules here keep that safe to leave unattended.

The same approach later carried a real production system run with Claude Code
on multi-week goals: thousands of agent commits a month, autonomous windows
over whole weekends, deploys gated by tests and dry runs, and an operator
who mostly makes decisions. Every rule in it exists because something
broke without it.

The original name, J-stack, was a nod to [pstack](https://github.com/cursor/plugins/tree/main/pstack),
the Cursor and Claude Code plugin by [poteto](https://github.com/poteto)
(entry point `/poteto-mode`). poteto's work was an inspiration. Makeitso is an
independent project and shares no code with pstack.

## Renamed from J-stack

The project was called J-stack until 2.0.0. It is now Makeitso, because
the old name and its `jstack` command collide with the JDK's `jstack` tool.
The `jstack` command still works as an alias until 3.0. Machine identifiers
keep their `jstack` names so plans, policies, locks and heartbeats from 2.0.0
keep working: `JSTACK_*` environment variables, the `jstack-graph` plan block,
`.jstack/quality.json` and `~/.jstack/allow-once`, `~/.local/share/jstack/`,
`*.jstack.lock` files, `com.jstack.heartbeat.*` labels and the `jstack_*` MCP
tool names.

Upgrading: an existing `~/jstack` clone and its skill symlinks keep working
after `git pull`. Printed and proposed commands (dispatch, schedule) now say
`makeitso`, so put `delivery-graph/makeitso` on `PATH` (or a symlink to it)
next to any existing `jstack` one.

## License

[MIT](LICENSE) © 2026 Jens Abrahamsson. Every skill carries
`license: MIT` in its frontmatter. Ideas adapted from
[mattpocock/skills](https://github.com/mattpocock/skills) are credited
above and in the skill that uses them; that repository is also MIT.
