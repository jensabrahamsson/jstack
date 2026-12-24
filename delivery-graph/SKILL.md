---
name: delivery-graph
description: Split a goal into small tasks that trace to requirements, record their real dependencies in the plan, run the ready ones in parallel worktrees when that is safe, and integrate and verify the combined result on one revision. Use when delegated work needs several dependent or parallel tasks, when tasks must land together through an integration branch, or when a multi-task run hits a merge conflict, a moved base, a failed combined check or a crash mid-graph. Not needed for one task or a short sequential chain. Works under delegated-autonomy, which owns the mandate, stop rules, AI routing, gates and communication.
license: MIT
---

# Delivery Graph

A goal larger than one task becomes a graph: tasks, the edges that block
them, and one revision where the result is proven to work as a whole.
This skill covers that graph and nothing else. The `delegated-autonomy`
skill owns the mandate, stop rules, AI routing, gates, the shared machine
and communication; nothing here widens them. Section references (§) point
to it. Without it, get the mandate from the operator before the first
delegation.

## When to use it

| Work | Shape | How it lands |
|---|---|---|
| One task, or a chain where each step needs the previous one | No graph. Sequential loop: build, review, merge, verify, next | One merge per task (§3) |
| Several tasks, some independent, each safe on main alone | `Blocked by` column in the plan; run the ready tasks | One merge per task, main verified after each |
| Tasks that only work together, or that main must not see half-done | Full graph | Integration branch, one verified candidate, then land |

Pick the smallest row that fits. Move down a row only when the work
demands it.

Stay sequential when:

- the tasks touch the same files or the same generated artifacts;
- you can't name each task's write scope yet (explore or spike first);
- the test suite dominates the time: tests queue on the machine lock
  anyway (§4);
- quota or your review capacity is the bottleneck;
- the requirements are still moving.

## 1. Break the goal into tasks

- Start from what the project already has: `REQUIREMENTS.md`, a plan, a
  spec, tickets in a tracker or in local files. Reuse their IDs and
  blocking edges. Don't copy ticket bodies into the plan, and don't open
  tickets in a tracker the project doesn't use. Creating issues on a
  shared tracker is outward-facing: check the mandate first.
- Every task traces to requirement IDs and names the acceptance criteria
  it proves. A task that traces to nothing is scope creep (§2).
- Cut vertical slices: each task is small enough for one fresh context
  and verifiable on its own by a named check. A layer with no check of
  its own is not a task.
- Keep a task to about five acceptance criteria or build steps. Split a
  larger one, and split any task that changes both code and production
  data: land the code first, then run the data as its own task, which
  starts with the real-data dry run (delegated-autonomy §3). A task that
  touches production data says so in its title or brief. `makeitso validate`
  warns above `limits.max_acceptance_criteria` (default 5).
- Put enabling refactors first, as their own tasks.
- A wide mechanical change that can't land green in slices goes expand,
  migrate in batches, contract. Batches that can't stay green alone share
  an integration branch.
- Give every task a **write scope**: the files or directories it may
  change. A builder that needs to edit outside it stops and reports.

## 2. Record the graph in the plan the project already has

The graph is a task table in the file that owns the plan, as mapped in
delegated-autonomy section 2 ("Use the project's existing documents").
That can be `IMPLEMENTATION_PLAN.md`, `TICKETS.md` or the `PLAN.md`
template; never a new graph file next to an existing plan. If tickets live
in one file and the plan in another, put the edges where the tickets are,
reuse their IDs, and let the plan link to them. Add the columns you need:
`Blocked by`, `Scope`, and `Evidence` (reviews, verifications and, once
merged, the `landed` branch tip and landing commit). Template:
[`PLAN.md`](../delegated-autonomy/templates/PLAN.md).

- **Blocked by** lists only real edges: a task whose output this task
  needs, or an open question (`Q1`) whose answer changes this task. A
  preferred order is not an edge.
- An open question blocks only the tasks that list it. Everything else
  keeps moving. Put the question in `REQUIREMENTS.md` with a
  recommendation (§6).
- When a tracker already holds the tickets, it stays the source for
  their content and edges. The plan row points to the ticket ID and adds
  only what the tracker lacks: scope, branch, base, SHA and evidence.

| Status | Meaning |
|---|---|
| `blocked` | Waiting for the tasks or questions in `Blocked by`, or for a new diagnosis after exhausting the repair budget |
| `ready` | Every blocker satisfied; can start |
| `in_progress` | A builder owns it; worktree, branch and base SHA recorded |
| `review` | Builder reported; review bound to its tip SHA |
| `repairing` | In-task repair loop after a failed check or review, bounded by `repair.max_attempts` / `repair.max_seconds` |
| `integrated` | Merged into the integration branch, or into main |
| `verified` | Its acceptance criteria proven on the candidate; not on main yet |
| `done` | Reached the mandate's delivery boundary (local main, pushed or deployed; recorded in the plan or log), with the landing revision's evidence recorded (§5) |
| `stopped` | A stop rule fired; the log says which |

The **frontier** is every `ready` task. Recompute it after each status
change. A blocker is satisfied when its work is merged into the revision
the dependent task starts from, not when its branch looks finished.

### Machine-checkable graph: the `makeitso` CLI

Do not track the rules in this section by hand when a plan carries a
graph. The plan file holds one fenced ` ```jstack-graph ` JSON block
(optional graph-level `limits`, optional `mandate`, tasks, `blocked_by`, `scope`, optional per-task `artifacts`, `status`,
`review.sha`, `review_rounds`, structured `verifications`, `repair` budget
and attempts, `landed`); that block is
the single source of truth. The human task table is generated from it
between `jstack:status` markers and is never hand-edited. Tool:
`jstack_cli.py` in this skill (Python 3.10+, standard library only),
run as `python3 <skill>/jstack_cli.py [--plan PLAN.md] [--repo PATH] <command>`
or via the `makeitso` entry script next to it (`--plan` defaults to
`PLAN.md`; `--repo` defaults to the git repo containing the plan).
Tests: `python3 -m unittest discover -s <skill>/tests` (or `./run_tests.sh`
from the repo root).

In the examples below, `makeitso` means the entry script `delivery-graph/makeitso` in the Makeitso clone (or `~/.claude/skills/delivery-graph/makeitso` when linked).

| Command | What it enforces |
|---|---|
| `makeitso init [--log F] [--requirements F] [--title T] [--until ISO] [--delivery-boundary TEXT] [--add-graph] [--heartbeat EVERY [--agent A] [--caffeinate]] [--dry-run]` | One-step setup from the delegated-autonomy templates (they must sit next to this skill): `--plan` from `templates/PLAN.md` with an empty graph (the template's example tasks removed), the generated view and, with `--until`, the mandate window line and a graph `mandate` object (`until`, optional `delivery_boundary`, `advance_allowed: false`); the log (default `LOG.md` next to the plan) with a first `makeitso init` line; `REQUIREMENTS.md` (default at the repo root). An existing file is never overwritten: it is kept and reported. An existing plan without a graph refuses unless `--add-graph`, which appends an empty graph section. Refuses `--heartbeat` or `--delivery-boundary` without `--until` and an `--until` without a timezone, before writing anything. Warns when the plan or log is not git-ignored. `--heartbeat` then runs `heartbeat install` with the same plan, log and `--until`; `--dry-run` writes nothing |
| `makeitso version [--json]` | Print the core version and every host surface with its owner module and version (the README table). `--json` emits the machine-readable capabilities. Loads no plan, writes nothing. `makeitso --version` prints the core version only |
| `makeitso validate` |
| `makeitso ready` | The frontier: tasks in `blocked`/`ready` whose blockers are `integrated`/`verified`/`done` and whose questions are answered |
| `makeitso check T3` | Validates the graph and checks one task against git: stale review (reviewed SHA vs current branch head), files changed from the recorded `base_sha` to `tip_sha` (or the branch head) outside `scope` plus `artifacts` (same prefix and glob rules as scope overlap; a diff that cannot be read is reported as `unknown`, never invented, and tasks already `integrated`/`verified`/`done` only get a warning), merged-ness for `integrated`/`verified`/`done` tasks by the merged-branch rules (below), and restart warnings for that task (including worktree presence). Exits 1 when files outside scope and artifacts changed before integration, when such a task is not proven merged into its target, when no git repository is available, or when a `done` task has no landed record. Earlier statuses need no merge proof |
| `makeitso status [--write]` | Validates the graph, prints the generated status view (including `MANDATE EXPIRED` when the mandate end has passed, named separately from any heartbeat expiry) and runs restart checks for every task (below). Warns when a task has `review_rounds` >= `limits.max_review_rounds` (default 4): split it or re-examine its design instead of running more fix rounds. `--write` re-renders the view into the plan |
| `makeitso start T3 --branch B --base SHA --worktree PATH [--create\|--adopt]` | Only from `ready`. Validates the graph, checks the worktree is not used by another active task and has no live run in the T1 registry, records where the task runs (base must be a full 40-hex SHA that exists and contains every landed blocker), then moves it to `in_progress` with the start guard (which also refuses a task whose `artifacts` overlap an in-flight task's scope or artifacts, before any branch, worktree or plan write). Without `--create`, the worktree must already be a registered worktree of the repo holding branch `B` at exactly `SHA` (a dirty worktree only warns). With `--create`, `start` runs `git worktree add -b B -- PATH SHA` under the plan lock (refusing an existing path or branch first), writes the plan only after the creation succeeds, and rolls the creation back if the plan write fails: rollback only ever removes a path this call created (never a pre-existing path, never by recursive deletion), and any remainder is reported with a non-zero exit. The plan records the resolved absolute worktree path. Ref-ambiguous branch names (`refs/...`, `heads/...`, `tags/...`, `remotes/...`, `HEAD`) are refused, and a run-registry read failure warns instead of failing silently. Writes nothing on any refusal. With `--adopt`, for a branch already built before the task was started in the graph (a builder or reviewer began first), the worktree must hold branch `B` and its head may be ahead of `SHA`: `SHA` must be an ancestor of the head and every file changed from `SHA` to the head must lie within `scope` plus `artifacts` (a diff that cannot be read refuses); the head is recorded as `tip_sha`, the task moves to `in_progress`, and `transition` takes it to `review`. `--adopt` and `--create` are exclusive. Without either flag, a branch whose head is past `SHA` is refused with a hint to pass `--adopt` |
| `makeitso dispatch --dry-run --vendor V --binary ABS [--profile build] [--allow-commit] [--model M] [--test-command C ...] [--task T ...] [--base SHA] [--worktree-root DIR] [--brief-dir DIR] [--json]` | Plans the next starts without making them. For each ready task (or the named ones; an unknown or unready `--task` refuses) it prints the `start --create` command (branch `<id>-<first three title words>`, worktree under `--worktree-root`, default `<repo>-wt` next to the repo, base defaulting to the head of the delivery branch), whether `start` would accept it now (the same `start_errors` the real command runs, so an overlap or a missing blocker landing shows as `start would refuse`), the compiled agent argv rooted in that worktree (as `agent argv`, refusals shown per task; the prompt names `<brief-dir>/<TASK>.md`, else a placeholder), and the machine-lock `acquire`/`release` lines for heavy gates. Ready tasks whose scopes overlap each other are listed as `serialize: A and B`. Without `--dry-run` it refuses: it never starts an agent, creates a worktree or writes the plan |
| `makeitso transition T3 <status>` | Moves a task to a new status (alongside `start` for `ready -> in_progress`). Refuses illegal moves and moves whose evidence does not hold (below); writes the block and the generated view back |
| `makeitso render [--write]` | Print or write the generated status view |
| `makeitso record-review T3 --sha S --verdict pass\|fail --reviewer R` | Record review evidence (full 40-hex SHA) without editing the JSON block by hand. Each `fail` adds one to the task's `review_rounds` |
| `makeitso record-verification T3 --command C --result pass\|fail --revision S --environment E --criteria AC1,AC2` | Append a hand-written (attested) verification record at an exact revision: the caller's claim, marked `attested: true` / `kind: attested` and shown as attested in `render`/`status` and the cockpit. For external systems the CLI cannot run itself |
| `makeitso run-verification --candidate [--candidate-worktree PATH] --check-id ID [--tasks T1,T2] [--covers T1=AC1,T2=AC1] [--again]` | Verify a shared candidate once and record a cv-N for the selected tasks |
| `makeitso run-verification T3 --candidate-worktree PATH --criteria AC1 --check-id ID` | Record a single task check at the combined SHA |
| `makeitso run-verification T3 --criteria AC1,AC2 [--check-id ID] [--timeout SECONDS] [--lock-timeout SECONDS] [--lock-dir DIR] [--env KEY=VALUE ...] [--environment E] -- CMD ARG...` | Run CMD itself (an argv list after `--`, never a shell string) in the task's recorded worktree behind the machine lock (T4) and the plan lock, with a finite command timeout and a cleaned environment (only `PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL`, `TZ` and explicit `--env` values reach the command; parent secrets never do). The CLI writes the record itself: `result` is `pass` only at exit code 0 (a failed or timed-out run records `fail` and exits 1), `revision` is the worktree `HEAD` at run time, plus `exit_code`, `started_at`/`ended_at`, `output_sha256` of the full combined output, its byte count and a short scrubbed `output_tail` (explicit `--env` values are replaced with `***`; note the command's own output may still contain secrets it read itself, so keep the tail short and treat it as untrusted). Command arguments are stored verbatim in the record (`command` and `argv`), so never pass a secret as a command argument; pass secrets through `--env` instead, whose values are not stored. HEAD and cleanliness are re-checked after the run: if the worktree changed during the run (HEAD moved or the tree became dirty) the record is `fail`, never `pass`. Refuses before writing anything (and before running) on a missing/dirty/non-worktree worktree, an unexecutable command, bad timeouts, or when the machine lock is held (`--lock-timeout` waits first), so two heavy verifications never run at once. Prefer this over `record-verification` whenever the CLI can run the check. With `--check-id ID` it runs exactly the quality policy's argv for that check (omit the argv after `--`; a different argv is refused) and stamps the check id, the policy hash/version and the source hashes, which is the evidence a mandatory command check requires |
| `makeitso quality policy [--policy F \| --policy-base SHA] [--require-policy] [--json]` | Show the resolved project quality policy from `.jstack/quality.json` (v1 schema: `reference/quality-policy.schema.md`), its hash, source and errors. Absent means the project never opted in and every quality rule is a no-op; `--require-policy` (or graph `quality.require_policy`) makes absence a distinct blocker. Read-only |
| `makeitso quality preflight [--task T] [--available-skill S@V ...] [--answer Q=TEXT ...] [--interactive] [--json]` | Read-only preview before first dispatch: understood goal, applicable requirements/decisions, authorized vs blocked work, mandatory/advisory checks and when they run, missing inputs/reviewers, and open questions with recommendations. Required questions block only their dependent tasks; optional ones never stall work and non-interactive/CI runs never wait for input. Answers bind to task/run with a context hash and are not re-asked on resume unless inputs change. Writes nothing (except bound `--answer`/`--interactive` answers) and starts no agents |
| `makeitso quality answer Q1 --text T [--task T3]` | Record a binding preflight answer in the graph (`answered`, text, context hash, timestamp) under the plan lock. A conversational answer cannot override a mandatory policy rule |
| `makeitso quality add-run-check T3 --id ID --kind command\|review [--mandatory] [--stage task\|candidate] --criteria AC1 [--command 'argv ...' \| --skill name@version]` | Add a run-scoped quality check to the plan only. Never writes the policy file and never silently persists a preference as project policy. With `--propose-policy` the check goes to `.jstack/quality.proposed.json` as a pending proposal instead (preflight lists it; it has no effect until an operator edits the policy) |
| `makeitso quality record-review T3 --result-file F` | Record a structured review result (check_id, verdict, status, reviewed SHA, skill `name@version`, reviewer/runner, run id, criteria, findings with severity `blocker`/`major`/`minor`/`advisory`/`info`) as completed-review evidence, stamped with the policy hash/version. The run id must be a `reviewer` run of the same task, finished with exit 0, registered with `--skill name@version` and `--head` equal to the reviewed SHA, and not already backing a review; gated transitions re-check this. Malformed files record nothing; `fail` increments `review_rounds`; a declared/loaded/attempted skill is not a pass — only this completed result counts. Invoke the reviewer through the existing agent profiles |
| `makeitso quality next --wave --json` | Read `start_wave` for compatible starts, `deferred` for conflicts and `checks` for unique commands |
| `makeitso quality advance [--max-steps N] [--run-checks]` | Locally move eligible blocked tasks to ready. Only opt into mandatory command execution in a trusted checkout. Never starts agents |
| `makeitso quality next [--task T] [--json]` | Read-only scheduling: per task, the next required action derived from the policy, the graph and the evidence (`delivery-graph/schedule.py`). Kinds: `run_check` (exact `run-verification --check-id` line), `run_review` (register the reviewer run with `--skill name@version --head SHA`, run it through an agent profile, then `quality record-review`), `repair` (failed check or blocking findings; carries the remaining repair budget), `escalate` (repair budget or review rounds exhausted, or invalid policy: operator), `answer_question` (blocked on a decision, not a code defect), `candidate_verification`, `start`, `transition` (everything satisfied; the move), `wait` (a builder or another task is working). Independent tasks are listed side by side (`parallel`), a task blocked on a decision never blocks others (`operator` lists tasks needing the human). Never executes, starts an agent or writes the plan. Exit 0 nothing required, 1 actions remain, 2 error |
| `makeitso quality gate [--ci] [--base SHA] [--evidence-dir DIR] [--task T] [--candidate SHA] [--policy-base SHA] [--require-policy] [--rerun-commands] [--json]` | Gate: exit 1 with machine-readable blockers when mandatory checks lack valid bound evidence. `--ci` (implied by `$CI` alone; `--no-rerun` / `--rerun-only` split the evidence job from the job that runs the change code) needs `--base`, trusts only the base policy, the real BASE..HEAD diff, commands it reruns itself and review evidence from `--evidence-dir` (outside the work tree; exit 2 otherwise); plan-recorded evidence is ignored. Non-CI mode keeps the plan-based flow and `--rerun-commands`. Works for changes made outside makeitso. `makeitso quality bind-evidence` writes a reviewer result bound to base/HEAD/policy/sources into the evidence dir. CI refuses a dirty work tree and, in the combined mode, a writable evidence dir (exit 2). Advisory failures are listed, not blocking |
| `makeitso record-attempt T3 --failure-signature F --diagnosis D --result pass\|fail [--started-at T --ended-at T]` | Append a repair attempt (ISO timestamps feed `repair.max_seconds`) |
| `makeitso set-tip T3 --sha S` | Record the branch tip SHA (full 40-hex) |
| `makeitso heartbeat install\|status\|uninstall\|run` | Durable OS-scheduler heartbeat (launchd/systemd); ticks observe and record only. `install` takes `--every`, `--until`, optional `--plan`, `--agent claude\|codex\|agy`, `--log`, `--caffeinate`, `--allow-unenforced-sandbox`, `--dry-run`; `run` is called by the wrapper. Install refuses (writing nothing, `--dry-run` included) when `--until` is past the graph mandate's end or the mandate object is invalid; the refusal names heartbeat end and mandate end separately. See delegated-autonomy, Heartbeats |
| `makeitso session start [--pid N] [--ttl SECONDS]`, `session stop`, `session status` | Coordinator session lock that heartbeat ticks respect. `start` takes or refreshes it (`--pid` ties it to the coordinator process, `--ttl` defaults to twice the heartbeat interval); `stop` releases it; `status` says whether a session is active (exit 1 when none) |
| `makeitso run register\|bind\|touch\|finish\|list\|show\|attribution` | Run registry (below): one claim record per agent run in the shared git directory. Never writes the plan, and a registry claim is never proof for a transition |
| `makeitso msg send\|list\|show\|ack` | Message queue (below): one JSON file per message in the shared git directory, sender identified by a registered run. Carries messages, never authority; never writes the plan |
| `makeitso agent argv\|profiles` | Agent profiles (below): compile one profile+vendor pair to its exact argv, or refuse it with exit 1. Writes nothing, never touches the plan, starts no agent |
| `makeitso cockpit [--port 7654] [--runs-dir DIR] [--poll-seconds N]` | Foreground read-only loopback cockpit for this one project (below), until stopped. Binds `127.0.0.1` only, `GET`/`HEAD` only, three paths (`/`, `/api/snapshot.json`, `/healthz`). Never takes the plan lock and never writes the plan. Its state record `~/.local/share/jstack/cockpit.json` (pid, port, mode) lets `--open` and `--stop` find it. `--poll-seconds` sets the browser refresh interval (default 120; 300 for occasional monitoring) |
| `makeitso cockpit --open [--poll-seconds N]` | Single action (below): reuse a verified running cockpit for this project, or start a detached loopback server, open the browser once it responds, print the URL and exit. Serves this project's plan only. Registers nothing, starts no agent, writes no plan. Besides `cockpit.json`, writes `cockpit.lock` and `cockpit-server.log` in the same state directory |
| `makeitso cockpit --all --open` | The same single action for the machine-wide overview of every project in the registry ("Show all projects"). When port 7654 is taken by any other service, including a project cockpit, the OS picks a free port |
| `makeitso cockpit --stop` | Stop cockpit servers recorded in `~/.local/share/jstack/cockpit.json` (only identity-proven pids are signalled) and exit |
| `makeitso cockpit --all [--registry FILE] [--port 7654]` | Machine-wide cockpit: one server on the one port for every project in the registry — air-traffic-control overview at `/` (worst lamp per project), one cockpit per project at `/p/<registry-id>/` with a project switcher, shared account quota fetched once, git serialised across projects. `--html FILE` with `--all` exports the overview page. `--registry FILE` alone also enters machine-wide mode (it implies `--all`) |
| `makeitso project register [PLAN] [--name NAME] [--registry FILE]` | Register a project plan in the machine registry `~/.local/share/jstack/projects.json` (the registry file is the only file written; invalid plan paths are refused with exit 1 and no write) |
| `makeitso project list [--json]` | List registered projects; broken entries are flagged and counted, never fatal |
| `makeitso project unregister ID` | Remove one project by registry id (writes the registry file only; unknown id exits 1) |
| `makeitso lock acquire [--project NAME] (--run-id ID \| --pid N) [--pid-start TEXT] [--label TEXT] [--timeout SECONDS]` | Take the machine-wide heavy-work lock (below): one heavy job per machine, not per repo. Needs a run id or a pid so it can be released later. Waits up to `--timeout` (finite seconds only), then refuses with exit 1 naming the holder |
| `makeitso lock show [--json]` | Show the current lock holder and its honest liveness (`live`/`dead`/`unknown`/`corrupt`); read-only, creates nothing |
| `makeitso lock release (--run-id ID \| --pid N) [--pid-start TEXT]` | Release the lock, only as the recorded holder; for a pid-only holder the recorded start time must match: given with `--pid-start`, or, when omitted, probed from the live `--pid` (so a holder that let acquire probe its start can release by pid alone while alive). A dead or reused pid, or a wrong identity, exits 1 with a hint and removes nothing. The lock directory defaults to `~/.local/share/jstack`; `JSTACK_LOCK_DIR` (or `--lock-dir`) points every party, including sandboxed builders that cannot write under `~/.local`, at one shared writable directory |
| `makeitso cockpit --html FILE` | Static snapshot: one self-contained HTML file, written atomically, then exit. No port, no polling, no state record. `--all --html FILE` exports the overview |
| `makeitso mcp [--role R]` | Read-only MCP server over stdio (below): hand-written JSON-RPC 2.0, standard library only, no network transport. Exposes only the read tools, at every role; the heartbeat never uses it |

**Quality checks (optional project policy).** A project may add
`.jstack/quality.json` (schema v1, `reference/quality-policy.schema.md`;
complete example in `examples/md-table/`). Without it nothing changes.
With it, `quality preflight` shows the resolved plan and open questions
before first dispatch (required questions block only dependent tasks;
answers bind with a context hash and resume does not re-ask), dispatch
prints the applicable-check brief lines, mandatory command evidence must
be `cli-run` made by `run-verification --check-id` with the policy argv,
mandatory review evidence must be a completed structured result recorded
with `quality record-review` naming its reviewer run
(declared/loaded/attempted skills never count), and `review ->
integrated`, `integrated -> verified` and `done` re-check that evidence
against revision, policy hash, skill version and criteria. The local run
registry is a local, self-authored record: matching a record against it
catches mismatched or hand-edited records, but it does not prove that an
independent reviewer ran the skill, and a local reviewer run can be
registered by the same operator who recorded the result. All of this
local evidence is therefore attestation-level only, never proof of an
independent review; CI is the trust boundary.
`quality gate --ci --base B --evidence-dir D` is the CI form (exit 1
blockers, 2 usage; only base policy and plan, real diff, reruns and a
trusted evidence dir are trusted, and `protected_paths` such as tests
need a covering passing review because a rerun runs the change's own
test code); a combined candidate
can fail there even when each branch passed. Run-scoped additions made
with `quality add-run-check` live in the plan only, never in the policy
file. See `reference/quality-checks-design.md` for the existing-path
trace and trust boundary.

### Readiness and coordination

Where configured, require the [trusted readiness report](reference/quality-policy.schema.md#implementation-readiness)
before implementation. Refer missing human decisions to the operator.
When a choice implies specific tests, link their mandatory candidate commands
and rule IDs in `readiness[].required_checks`. Check the project's probe
actually exercises that choice. Use `result.bind_run` if the verifier
supports per-execution identity.
Use the wave output to avoid conflicting starts. Inspect infrastructure
and integration failures before assigning a code repair. In Cockpit,
open Overview for live agents and the run schedule, then Quality for the
review order and the signal counts behind it. The ranking never clears a gate.

### Shared candidate verification

Use `quality next --json` and run each distinct candidate command once.
Use a clean checkout at the candidate SHA (the repository by default).
All integrated and verified tips and reviews on the integration branch
must be included, even when `--tasks` narrows the run. Default coverage
uses the check's criteria. Inspect `status` for cv-N, outcome and freshness
per task. Repeat a passing context only with `--again`. A failure blocks
all covered tasks. Replan after any concurrent change refusal.
A task changing the policy needs the repository working tree updated
before candidate verification with `--check-id`.

**Verify a combined candidate.** Use
`run-verification TASK --candidate-worktree PATH --criteria AC1 --check-id ID`
to run a command in an existing clean checkout of this repository. A
relative PATH resolves from the repository root, as `start --worktree` does,
not from the current directory. An empty value or one starting with `-` is
refused. The checkout must be at the graph's full `candidate_sha` and include
the task's work. Keep the builder's worktree assigned to the task. This option
only selects the checkout for the verification run. The same locks, clean-tree
checks and evidence recording apply. Without the option, verification continues
to use the task worktree.

Run verification with `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR` and
`GIT_INDEX_FILE` unset. The runner refuses these variables in the parent
environment and in `--env`, even when they point to the selected checkout.
This keeps Git's revision lookup consistent with the command's starting
directory. A script can still switch directories itself. Use trusted checks
that run in the selected checkout.

With `--check-id`, the check must be candidate-stage, and the candidate
checkout's quality policy must equal the repository's (a different policy is
refused before anything runs). A free command (argv after `--`) is recorded as
ordinary `cli-run` evidence at the candidate SHA. It satisfies the `verified`
gate but is attestation-level, like any local record, and CI does not trust
it. See the [combined candidate example](examples/md-table/README.md#when-the-integration-commit-differs-from-the-task-tip).

**Review rounds.** `review_rounds` counts failed reviews cumulatively:
each `record-review` with `fail` adds one, and a passing review does
not reset it. It only warns in `status` and never gates a transition,
whereas `repair.attempts` is the enforced repair budget: `record-attempt`
appends to it, and entering `repairing` is refused once it reaches
`repair.max_attempts` or `repair.max_seconds`.

Writes are atomic and locked: each write goes to a temp file in the
same directory and `os.replace`s it over the plan (a crash mid-write
leaves the old file intact), and `start`, `transition`, `record-*`,
`set-tip`, `render --write` and `status --write` re-read the plan under an
advisory `fcntl.flock` on `<plan>.jstack.lock`, so two agents cannot
lose each other's update. On Windows (no `fcntl`) writes stay atomic
but are unlocked.

**Run registry.** `makeitso run` keeps one JSON record per agent run at
`<git-common-dir>/jstack/runs/` (override with `--runs-dir`), so a run
registered in a linked worktree is visible from the main checkout and
nothing lands in code history. A record claims the task, attempt, role,
vendor, requested and observed model, worktree, branch, base SHA, pid,
declared skills (a name or `name@version`), optionally the reviewed head
SHA (`--head`, which `quality record-review` requires), and the brief plus declared context files hashed
(path, bytes, SHA-256; contents, prompts and secrets are never stored,
and secret-like paths such as `.env` or key files are refused). Writes
are atomic under a flock on `.runs.lock` with mode `0600` where the
platform allows; a corrupt file is skipped and counted, never fatal.
`register` creates a `starting` run before the agent starts, `touch`
refreshes `last_seen_at` (and promotes `starting` to `running`),
`bind` records the vendor session id, and `finish` sets the end values
once (repeating it with the same values succeeds). `register` records
no pid unless `--pid` is passed (the agent pid is not known when the
run is registered before the agent starts, and the registering CLI
process exits at once), so a run without a pid reads as liveness
`unknown`, never `lost`. A `starting` or
`running` run whose recorded pid is dead reads as `lost` at reading
time only; the stored file is not rewritten. Liveness is only an
`os.kill` probe plus a sanity check that the recorded start time is
parseable and not in the future: the owning process's start time is
never compared, so a reused pid can still read as `live`, and `live`
is never proof that the original agent process is running. `list [--task T] [--live] [--json]` and
`show <run_id> [--json]` read the registry; `attribution --goal G
[--out F]` emits the openai-usage form (measurable Codex runs keep
their thread id and `source: codex`; every other run is `source: none`
with a note). The registry carries claims, never proof: no `run`
command takes the plan lock or writes the plan, a finished-run claim
moves no task, and declared context is not observed context. The
heartbeat never writes the registry. Unknown task, role or vendor, a
base that is not a full 40-hex SHA, or a refused declared file exits 1
and writes no file.

**Message queue.** `makeitso msg` keeps one immutable JSON file per
message at `<git-common-dir>/jstack/messages/` (override with
`--msg-dir`), so a question sent from a linked worktree is visible from
the main checkout; an ack is a separate `<id>.ack.json` file beside it,
written atomically under a flock on `.messages.lock` with mode `0600`.
The queue carries data and not authority: a message never changes a
task's status, review, tip or verifications by itself — a `done-claim`
is only a claim to the coordinator, and every transition still goes
through the CLI gates above. The sender is identified by its run
registry record, not free text and not a pid: `msg send` requires
`--from-run` naming a registered, unfinished run whose recorded task
and role match the message (`--from-role`, when given, must match too).
Types are `question`, `answer`, `blocked`, `progress` and `done-claim`,
with a fixed sender matrix in code (builders send question, blocked,
progress and done-claim, and only for tasks in `in_progress`, `review`
or `repairing`; reviewers send progress and blocked; experts answer
only, with `--reply-to` naming a queued message; coordinator and
planner send any type). Unknown task, unknown run, role/type mismatch,
a base or tip that is not a full 40-hex SHA, an unknown reply target,
or a body over 16384 UTF-8 bytes exits 1 and writes no file; `question`
and `blocked` also require a non-empty body. Bodies are stored as JSON
strings and shown escaped, never executed and never treated as
instructions. `msg list [--to R] [--task T] [--unacked] [--json]` is the
coordinator's poll at wake and restart; `msg ack <id> --by <role|run>`
is idempotent for the same party and refuses unknown ids; a corrupt
queue file is skipped and counted (`corrupt_files` in JSON, a warning
in text), never fatal. No `msg` command takes the plan lock or changes
the plan file's bytes, and the heartbeat never sends, answers or acks —
it may only count unacked messages as an observation. A builder that
asks a question sends it with `msg send`, then WIP-commits and exits,
unless its brief explicitly says to poll with a deadline; the
coordinator answers in the queue and restarts the builder with the
answer in its brief.

**Read-only MCP server.** `makeitso mcp --role <role>` (or
`python3 delivery-graph/mcp_server.py --plan <plan> --role <role>`)
serves newline-delimited JSON-RPC 2.0 on stdio: `initialize`, `ping`,
`tools/list` and `tools/call`, with notifications ignored (never
answered). It is a thin adapter with no logic of its own: each tool
call runs the equivalent CLI argv through `jstack_cli.main` and
returns its combined stdout plus stderr as MCP text content, so the
MCP text and the CLI text are identical for the same input, and a
failing read returns the same text with `isError: true`. Only read tools exist —
`jstack_validate`, `jstack_ready`, `jstack_status`, `jstack_check`,
`jstack_run_list`, `jstack_run_show`, `jstack_project_list`,
`jstack_msg_list`, `jstack_msg_show` — and no write tool exists at
any role: a write attempt (for example `jstack_transition`) is an
unknown-tool JSON-RPC error (`-32602`) and writes nothing. The role
is fixed at server start from `--role` and is never read from a tool
call (a `role` argument is refused as unknown); the same holds for
the runs directory, message queue directory and projects registry
file, which are operator choices at server start (`--runs-dir`,
`--msg-dir`, `--registry`) and are never accepted as tool arguments
(`runs_dir`, `msg_dir` and `registry` tool arguments are refused as
unknown), so a caller cannot steer a read outside the
operator-chosen scope; an unknown role
falls back to the read role, which changes nothing because the tool
set is read-only either way. There is no network transport, the
heartbeat never uses the server, the server holds no lock between
calls, input lines are bounded (1 MiB), and malformed JSON,
oversized lines, unknown methods and invalid arguments each get a
structured JSON-RPC error (`-32700`/`-32600`/`-32601`/`-32602`)
without crashing. Results never include environment values. To
register it in an MCP client (an operator step; Makeitso installs
nothing), point the client at the server command, for example with
absolute paths: `{"mcpServers": {"makeitso": {"command": "python3",
"args": ["<abs>/delivery-graph/jstack_cli.py", "--plan",
"<abs>/PLAN.md", "mcp", "--role", "read"]}}}`.

**Machine-wide heavy-work lock.** `makeitso lock` serialises heavy
tests, GPU work and similar heavy jobs across every Makeitso project
on the machine — one heavy job at a time on the whole machine, not
per repo. The holder record lives at
`~/.local/share/jstack/heavy-lock.json` (override the directory
with `--lock-dir`): the holder's project, `run_id`, pid, the pid's
process start time where it can be captured, an optional label,
and the acquisition time. Each check-and-take, check-and-release
and stale cleanup runs in one critical section under an advisory
flock on the sibling guard file `.heavy.guard`; waiting happens
outside that guard, and the guard is never nested; a start time
probed outside the guard is only applied inside it when the holder
identity (pid, recorded pid start, acquisition time) is unchanged,
so a holder turnover reusing the same pid is re-probed on the next
round instead of being stolen from. `acquire`
records no pid unless `--pid` is passed, because the acquiring CLI
process exits at once while the heavy job keeps running under
another pid; library callers holding the lock in-process
(`machinelock.heavy_lock`) record their own pid. An acquire needs
a run id or a pid: with neither, nobody could release the lock and
it could never be proven stale, so it is refused before anything
is written. `acquired_at` is stamped at grant time inside the
critical section, not when a queued acquire started waiting. A
non-finite `--timeout` (`nan`, `inf`) is refused instead of
waiting forever. Where `fcntl` is missing, acquire and release
fail closed with a clear error rather than running unguarded;
`show` still works. `show` prints the
same holder line a cockpit can render. A second acquire waits up
to `--timeout` seconds, then refuses with exit 1 naming the holder
(project, run, pid, since when). A holder is replaced only after
it is provably dead: the pid probe says the pid is gone and the
recorded acquisition time is a provable past timestamp, or the
pid is alive but its current process start time provably differs
from the recorded one (pid reuse, so the original holder is gone).
A live holder is never replaced, a holder whose liveness is
`unknown` (no pid recorded, unprovable time or start time) is
never treated as stale, and a corrupt holder record is never
silently overwritten — the operator removes that one file by hand.
Where no start time is recorded or observable, pid reuse is not
excluded and the holder line says so in words; `live` is never
proof that the original process is running. The accepted
`pid_start` format is the raw value this module's probe captures
on the machine: `/proc/<pid>/stat` field 22 on Linux, else
`ps -o lstart=` output; a caller-given `--pid-start` in another
format will read as pid reuse. Release is only as
the holder: the recorded `run_id` when present, otherwise the
recorded pid plus the recorded start time whenever one is
recorded; a reused pid does not inherit the holder's rights.
Release identity is a cooperative check, not a secret: `show
--json` prints every identity field, so it stops accidents and
pid reuse, not a caller who reads the holder record first. No `lock` command
reads or writes any plan file or takes the plan lock, and holding
the lock moves no task. This lock enforces no time-of-day rule:
the operator's no-GPU window (21:30–07:00) is not in the T4 spec
and stays an open question, as do the cockpit lamp for the holder
line and any `nice`/RAM wiring, which belong to the jobs that
acquire the lock rather than to the lock itself.

**Cockpit.** `makeitso cockpit` serves one read-only page for this
project at `http://127.0.0.1:7654/` (override with `--port`; never use
5000-5002). It binds the literal `127.0.0.1`, answers only `GET` and
`HEAD` (anything else is 405), rejects a foreign `Host` with 400,
serves no other path than `/`, `/api/snapshot.json` and `/healthz`
(in machine-wide mode also the overview and per-project paths below),
sets no CORS header, and sends a nonce-based `Content-Security-Policy`
(`default-src 'self'`, the nonce permitting only the page's own inline
style and script) with no external resources and no inline style
attributes. The cockpit is an
instrument panel, never a second source of truth: status still comes
from this CLI's gates, the registry still carries claims and not
proof, and the cockpit can never move a task — its captain lever is
locked and says approval happens in the terminal, and a click changes
nothing. Declared context is not observed context: the page shows
declared skills and declared files (path, bytes, first 12 hash
characters) from the registry, marks observed context as not observed,
and never shows brief, report, log or `last-run.out` contents.

**"Show Cockpit" in one action.** When the operator says "Show Cockpit"
(or "Show all projects"), run exactly one command with the real Makeitso
executable: `delivery-graph/makeitso` in the Makeitso clone (for example
`~/makeitso/delivery-graph/makeitso`), or `~/.claude/skills/delivery-graph/makeitso`
when the skill is linked.

- `cockpit --open` for the current project. The plan is `--plan`, default
  `PLAN.md` in the working directory.
- `cockpit --all --open` for "Show all projects": every project in the
  projects registry (`project register` adds one).
- `cockpit --open --poll-seconds 300` for occasional monitoring. The default
  is 120 seconds.

`--open` reuses a running cockpit only after its `/healthz` identity proves
it serves the requested project or overview. A listening port alone is never
enough; recorded servers are found through `cockpit.json`. Otherwise it starts
a detached loopback server, preferring port 7654, opens the browser only after
the server answers, prints the clickable URL (also when no browser can be
launched) and exits. You stay available for conversation; no background shell
job of yours is needed. If the project is ambiguous (more than one plausible
plan), ask one short question instead of guessing. Never register a project,
start an agent, dispatch work or modify a delivery graph merely to display it.
When a reused server polls at a different interval than the one requested,
`--open` prints a note: stop it with `--stop` and reopen to change the
interval. Stop the server with `<executable> cockpit --stop`; only
identity-proven pids are signalled.

The cockpit is read-only: it takes no plan lock and writes no plan. Its state
lives in `~/.local/share/jstack/` (`cockpit.json`, `cockpit.lock`,
`cockpit-server.log`; `JSTACK_COCKPIT_STATE_DIR` overrides the directory). For
a file instead of a server, use `cockpit --html FILE`.

Starting and stopping detached servers (`--open`, `--stop`) is POSIX-only
(macOS and Linux). On Windows use the foreground `makeitso cockpit`; the
detached mode is not supported there.

Refresh is tiered: the browser polls every 120 seconds by default
(`--poll-seconds`, validated; 300 for occasional monitoring) and
pauses in a hidden tab — on return it fetches once when the snapshot
is stale or the interval has elapsed, otherwise it waits the
remaining time; manual refresh is immediate and restarts the
countdown; only one request is in flight at a time, scheduled again
only after the previous one settles; failures keep the last good
data, show the stale banner and the last successful update time
(the page also shows the effective interval). The snapshot's
`poll_seconds` is the single source of truth for the displayed
interval and the browser timer in both views; the page cadence
never forces the git (45 s) or quota (5 min) cache lifetimes, and
ordinary polls are not forced refreshes. Elapsed-time counters
tick locally in the browser, never by fetching. The server caches the plan, registry and
heartbeat files by mtime signature, git at most every 45 seconds (or
on the manual refresh button), and quota every 5 minutes, with each
source's age shown on the page. Every subprocess has a timeout and
runs at low priority (`nice`); git is collected sequentially and
never fetched. Unknown is its own grey state, never 0 and
never green, and no agent is ever called sandboxed or isolated. The
eleven warning lamps carry shape, colour and word together.
`cockpit --html FILE` writes the same page as a static snapshot.

**Agy observed context (adapter).** For a run registered with vendor
`agy`, the cockpit optionally reads that conversation's local agy
SQLite store through `delivery-graph/agy_adapter.py` (stdlib only,
read-only `mode=ro&immutable=1`, bounded bytes/rows/nesting, no
network) and shows, in the agent drawer, only the instruments the
reverse-engineering report verifies: observed model, workspace and
cwd, start/end times, conversation status derived from the verified
termination reason and last step status, tool call counts, files read
and edited by file tools (a lower bound — `run_command` side effects
are invisible), token usage, and skills *loaded* (shown separately,
never as invoked). Skills *invoked* were not found in agy storage and
stay unknown. The adapter whitelists protobuf fields by number and
extracts only Path/Cwd from tool arguments, so conversation text,
prompts, thinking, tool outputs and file contents can never reach
the snapshot; a test plants a canary in those fields and asserts its
absence from the snapshot, its JSON and the rendered HTML. A schema
or `user_version` mismatch, a malformed blob, or a missing file
yields unknown for the affected instruments and never an error page.
Attribution requires the run's vendor session id to match the
conversation id inside the file. The storage directory defaults to
`~/.gemini` and is overridable with the `JSTACK_AGY_DIR` environment
variable (tests point it at a temp directory). Observations are
cached per conversation by mtime/size signature — unchanged files
are not re-parsed on a poll, and a manual refresh re-parses. Legacy
`.pb` (ProtoStore) files are opaque and always unknown. Declared
context and agy observed context stay separate and labelled.

**Mandate (machine-readable, optional).** A graph may carry a
top-level `mandate` object: `until` (ISO timestamp with timezone,
required when the object is present), `delivery_boundary` (non-empty
string, optional) and `advance_allowed` (boolean, optional). Unknown
fields are refused so a typo cannot pass silently. Plans without the
object validate and behave exactly as before. `makeitso status` prints
`MANDATE EXPIRED` once the mandate end has passed, and `heartbeat
install` refuses a `--until` past the mandate end. The cockpit
mandate lamp and its gauge read this object only: grey `unknown`
when absent or invalid, green when valid, amber within 24 hours of
the end, red when expired. The mandate end and the heartbeat expiry
are shown separately, in text and in value, never filled from each
other.

**Agent profiles.** `makeitso agent argv --profile P --vendor V
--binary <absolute path, required> [--prompt T] [--worktree DIR] [--model M]
[--allow-commit] [--test-command C ...] [--json]` compiles one
(profile, vendor) pair to the exact headless argv in `agents.py`, or
refuses it (exit 1, reason named, nothing written) when the pair's
limits cannot be expressed with flags that vendor's CLI actually
offers. `makeitso agent profiles` prints the whole matrix. The
**caller sets the working directory**: run the compiled argv inside
the worktree (`--json` carries it as `working_directory`) until T13
owns execution; codex also gets `-C <worktree>` explicitly, muse
gets `--workspace`, and agy has no worktree flag at all. A `--state-dir`
must be outside the worktree and never defaults to it (defaulting it
there would deny writes to the whole worktree). A worktree
is not a sandbox: a linked worktree shares the common `.git` and the
process runs as the same OS user, so only the vendor argv below is a
boundary, and only where it is proven. Profiles are fixed in code:
`observe` (the heartbeat's watch-and-report boundary; writes nothing
the gates rely on), `read` (read the worktree, never write files),
`review` (read, plus the named test commands only; never write code
or `.git`), and `build` (write only inside the own worktree; tests
allowed). Every profile declares network off in T7, with one gap
stated next to the claim: **agy network-off is not enforced** — no
agy flag in `agy --help` expresses a network limit, so agy pairs
carry `network_expressed: false` and a warning (muse expresses it
with `--sandbox-network restricted` plus `--disable-web-tools`).
`network_expressed` says only that a flag asks for the limit; nothing
is proven enforced until the T8 probes.
`build` writes
the shared `.git` (commit on the own branch) only with an explicit
`--allow-commit`, and the compiled output then says so in words
(`commit: explicitly allowed`); codex, muse and agy cannot deny
`.git` writes separately, so a no-commit `build` for them is refused
rather than quietly committing. Named test commands under `review`
compile only for claude (a per-command Bash allow rule); the other
vendors have no named-command flag, so `review` with test commands
refuses for them. No profile ever compiles a permission-bypass flag
(`--dangerously-*`, `--yolo`, `--disable-sandbox`,
`--disable-approval`, `danger-full-access`, `bypassPermissions`):
`read` and `observe` can never produce one, and the finished argv is
audited against the banned list for every profile. A prompt starting
with `-` is refused for every vendor (no vendor `--help` proves a
`--` separator), as is a codex prompt starting with a codex
subcommand word. A caller `--settings` is refused for every profile
and every vendor, in file form and inline form alike, an empty
value included (as are
`--log`/`--state-dir` for non-claude vendors): Makeitso generates the
Claude sandbox settings itself and embeds them inline as validated
JSON, never as a path to a file that can change after compilation.
The only settings path a compiled argv may carry is the
heartbeat-proven claude `observe` form's
`<state-dir>/settings.json`, and only after that file has been read
and verified strictly JSON-equal (canonical type-aware dumps on both
sides; duplicate keys refused) to
`heartbeat.claude_settings(worktree, state)`.
Named test commands are allowlist-validated (no `)`, `,`, `:` or `*`
can appear), and git-mutating verbs are detected by basename with
global options skipped, including behind `env`, leading assignments
and `sh -c`. That git-verb check is a convenience, not a boundary:
the Claude sandbox `.git` deny in the generated settings is the
boundary. Rule-metacharacter checks cover the plan, log, state and
worktree paths, the resolved absolute forms of the former three, and
`jstack_python`/`jstack_cli`; a relative `--state-dir` anchors at the
cwd, while relative plan/log paths anchor at the worktree. The vendor binary
must be an absolute `--binary`; it is required, never resolved from
PATH, so argv[0] is never a bare PATH lookup. `--json` also returns
the registry note (`profile`, `argv0`, `argv_origin`): `profile` and
`argv0` are recordable via `makeitso run register --profile/--argv0`,
but **there is no field for `argv_origin` yet — recording it is a
T13 gap**, so the note is returned for T13, not recorded today.
**Enforcement is unproven in T7**: every
pair is labelled `unproven` in code and in this text, and
`live_probed` is false throughout, except claude `observe` compiled
through `heartbeat.agent_command` with an explicit state dir outside
the worktree, no model override, and a `<state-dir>/settings.json`
read back and verified JSON-equal to
`heartbeat.claude_settings(worktree, state_dir)`, which is
byte-identical to the heartbeat argv for the same inputs — still not
a live probe of the profile. A missing, weakened, type-juggled
(numbers `1`/`1.0` where heartbeat has booleans) or duplicate-keyed
settings file makes the row `unproven` and replaces the file path
with generated inline JSON; with no state dir, where the heartbeat
argv carries no `--settings` at all, the generated settings are
embedded inline in its place so the reported sandbox limits are
actually expressed. The `profiles` matrix, whose placeholder state file
does not exist, therefore never prints `heartbeat-proven`. T8 adds the
live probes; until a pair passes them, call it a request, not a
boundary. A profile governs what a process may do while it runs; it
never makes a transition valid — scope, review and verification gates
still decide what counts.

**Projects registry and machine-wide cockpit.** `makeitso project
register|list|unregister` maintains `~/.local/share/jstack/projects.json`
(schema version 1: registry id, display name, absolute plan path,
optional repo, registration time). Registering is idempotent per plan
and writes that one file only; a missing, directory or unreadable plan
path is refused with exit 1 before anything is written, and a corrupt
registry is never silently overwritten. Reading is tolerant: a broken
entry is flagged and counted, never fatal. The registry is discovery
only — the run registry stays per repo, each project's plan and CLI
gates still decide its status, and nothing in the registry carries
proof. `makeitso cockpit --all` serves one machine-wide cockpit on the
one loopback port: `/` is an air-traffic-control overview with one card
per project (worst lamp — red over amber over unknown over green — live
agents, blockers, open questions, reserved decisions, progress, next
heartbeat tick), and clicking a card, or using the project switcher in
a project page, opens that project's cockpit at `/p/<registry-id>/`.
Project selection is by registry id only, never a browser-supplied
path. Quota is per account, so all projects share one quota cache and
the vendor quota commands run once per five-minute window; git runs
serially across projects under one lock on top of each project's own
45-second TTL. A broken entry shows as a grey UNKNOWN card and never
fails the overview or the other projects. All T2 security properties
carry over: literal `127.0.0.1` bind, `GET`/`HEAD` only, strict `Host`,
no CORS, nonce-based CSP with no inline style attributes, read-only,
and the grey unknown state for anything that cannot be proven.

Rules are enforced only where work goes through the CLI: a task starts
with `start <task> ...` (or `transition <task> in_progress`), integrates with
`transition <task> integrated`, and counts as landed with
`transition <task> done`. Editing `status` in the block by hand bypasses
every guard and is not allowed during a run.

**Controlled transitions.** `blocked -> ready -> in_progress -> review
-> integrated -> verified -> done`, with `repairing` as the bounded
in-task loop (`in_progress`/`review -> repairing -> in_progress`),
`review -> in_progress`, `ready`/`in_progress`/`repairing -> blocked`
(e.g. for budget exhaustion), `stopped` from any live state, and
`stopped -> blocked | ready`. Guards beyond the shape: transitioning
into `ready` (`blocked` or `stopped`) requires every blocker to be
satisfied; every transition into `in_progress` (`ready`, `repairing`
and `review` alike) runs the same start guard — satisfied blockers, no
scope overlap with an in-progress task, no shared `artifacts` overlap
with an in-progress task (an artifact declared by either task counts
as scope overlap), and no branch already in
flight; `in_progress -> review` needs a recorded `tip_sha`;
`review -> integrated` needs a passing review whose SHA equals the
current branch head, passing
verifications at that exact revision covering every acceptance
criterion of the task, and proof the reviewed SHA is in the
integration branch (a task's own `integration_branch`, else the graph's, else `main`:
`merge-base --is-ancestor <review.sha> <branch>`, or a `landed`
record whose landing SHA is in that branch) — recording `integrated`
without merging first is refused; `integrated -> verified` needs the
same coverage at the recorded `candidate_sha`, which must contain the task's reviewed SHA; `verified -> done`
needs a `landed` record that git proves is in the delivery branch
(graph field `delivery_branch`, default `main`) via the merged-branch
check, plus the candidate-tree proof below when a candidate is
recorded. In order:

1. **A landed record.**
   - `landing_sha` and `tip_sha` must be full SHAs of real commits, compared case-insensitively. `tip_sha` must not be the base.
   - The landing commit must be an ancestor of the target, and must build on `base_sha` when one is recorded.
   - While the branch exists, its head must equal `tip_sha`. Once the branch is deleted, `tip_sha` must be contained in the landing commit (merge or fast-forward), or the landing must be a squash whose tree equals the tip tree. No candidate tree substitutes for tip containment here. A tip whose tree equals the base tree (an empty task) never matches by tree equality. A deleted-branch squash with a differing tree fails closed, even with a verification at the landing revision, because nothing then ties the landing to this task's tip.
2. **Without a record, the reviewed commit.** It counts when it is in the target and builds on a recorded `base_sha` without being that commit. It must also equal `tip_sha` when one is recorded, and the branch head while the branch exists.
3. **The git heuristics.** These are the last fallback. A branch with no commits beyond `base_sha`, or one equal to the target's head, is never merged by them.

**Candidate tree equality (T11).** When the graph records a
`candidate_sha`, `verified -> done` compares it only when the
candidate is tied to the task: it must contain the recorded tip or
the reviewed SHA as an ancestor (`merge-base --is-ancestor`) and
build on the recorded base. An untied candidate is refused, and a
candidate can never substitute for tip containment in the landed
record above. For a tied candidate, done compares
`candidate_sha^{tree}` with the landing commit's tree (only full
commit SHAs reach git; any unreadable tree fails closed). Equal trees
mean the landing carries exactly the verified candidate, so no new
verification is needed. Differing trees mean the landing
carries a different diff than the candidate (for example only one task
of a multi-task candidate, or a merge that picked up extra main work),
so done additionally needs passing verifications covering every
acceptance criterion at the landing revision itself; `run-verification`
at that revision produces them, and the refusal names both trees'
commits and the missing landing coverage. A plan with no recorded
candidate keeps the pre-T11 behavior: no tree comparison is invented.

Proofs 1 and 2 survive branch deletion and fast-forward. `verified -> done` also needs a git repository. Pushing
or deploying past the delivery branch remains an operator step, never something the CLI does. A green result on
old code, or one covering only part of the requirement, is therefore
detected, not trusted.

**Verification is structured data.** Each record names `command`,
`result`, `revision`, `environment` and the `criteria` it covers. There
is no bare "green": a check counts only for the revision and criteria
recorded on it. Records come in two kinds. A CLI-run record
(`run-verification`, `kind: cli-run`, `attested: false`) was executed
by the CLI itself behind the machine lock; `validate` refuses a
cli-run `pass` whose `exit_code` is not 0. A hand-written record
(`record-verification`, `kind: attested`, `attested: true`; records
written before this distinction existed count as attested) is the
caller's claim for external systems and is shown as attested in the
rendered status and in the cockpit, which labels cli-run records with
their exit code and output hash instead. A record claiming cli-run
that fails full validation (any builder field missing or inconsistent)
is shown as invalid in both places, never as CLI-run. Command
arguments passed to `run-verification` are stored verbatim in the
record, so secrets belong in `--env`, never in argv. Both kinds count for the
review/integrated gates exactly as before. Record evidence with
`record-review`, `record-verification`, `run-verification`,
`record-attempt` and `set-tip` (they validate full 40-hex SHAs and
write under the lock); do not hand-edit the block.

**Bounded repair.** The graph is acyclic; the loop inside a task
(build, test, review, repair) is separate and bounded by
`repair.max_attempts`. `repair.max_seconds` is enforced only when
attempts carry `started_at`/`ended_at` ISO timestamps: the summed
durations over `max_seconds` exhaust the budget, exactly like
`max_attempts`; attempts without timestamps do not count against it.
Entering `repairing`, or retrying (`repairing -> in_progress`), past the
budget is refused; transition the task to `blocked` instead, because a
new diagnosis is required.
When the same `failure_signature` repeats, a retry is refused until the
latest attempt records a different `diagnosis`. A failure in joint
verification does not reopen tasks: brief a new correction task with
its own branch, evidence and budget.

**Restart safety.** `status` and `check` compare saved status with git
and worktrees before the next step: duplicate in-flight branches or
worktrees, an `in_progress` task whose branch does not exist, has no
worktree holding it, or whose recorded worktree directory is missing, a
`blocked` or `ready` task whose branch has commits beyond its recorded
base (or beyond the integration branch) or sits in a worktree with
uncommitted changes, and a branch tip that moved since the plan was written are all
flagged. A branch pre-created for the brief, with no commits and no
dirty worktree, is quiet, so a restart does not start
the same task or delivery twice.

**Dispatch plan, not a scheduler.** `makeitso dispatch --dry-run` prints,
for every ready task, the exact `start --create` command, whether `start`
would accept it now, the agent argv rooted in the new worktree and the
machine-lock lines, and flags ready tasks whose scopes overlap. The
coordinator still writes each brief, chooses the vendor and runs the
printed commands: judgement about what to build, and verification of
what comes back, stays with the coordinator. Starting agents
automatically is deliberately not implemented.

**Work that began before `start`.** When a builder or reviewer started
on a branch before the task was recorded, do not edit the JSON by hand:
`makeitso start T --branch B --base SHA --worktree PATH --adopt` proves
the branch descends from `SHA`, refuses files outside the task's scope,
records the tip and moves the task to `in_progress`.

## 3. Decide what runs in parallel

Start a ready task next to others only when every row holds:

| Check | Parallel when | Otherwise |
|---|---|---|
| Dependencies | Every blocker is merged into its base | Wait |
| Write scope | No overlap with any running task | Serialize, or merge the two tasks |
| Shared artifacts | No lockfile, migration number, generated fixture, snapshot, checksum, changelog or registry that a running task also touches; declare such files in the optional per-task `artifacts` list so `validate` warns and `start` refuses a parallel start on the same artifact | One task owns the artifact, or the coordinator writes it at integration |
| Machine | Its tests can wait behind the machine-wide heavy-work lock (`makeitso lock`) | Fewer builders. Parallel builders still test one at a time |
| Routing and review | The recorded AI routing and quota allow it, and you can review each branch when it reports | Queue it |

Two or three builders at once is a practical ceiling. More branches than
you can review is a queue, not progress.

## 4. Brief each builder

Use the [builder brief](../delegated-autonomy/templates/BUILDER_BRIEF.md)
and fill its Scope section: the criteria the task proves, the write
scope, and the base. The base is the full SHA that contains every
blocker; with an integration branch, its tip after the blockers merged,
never a blocker's own branch.

Builders don't merge, rebase onto a moved base, push or open pull
requests. The coordinator owns every merge (§3).

## 5. Integrate and verify

Without an integration branch, merge each reviewed task into main one at
a time (§3) and run the checks on main after each merge. That stays the
default.

With an integration branch:

1. Cut `int/<goal>` from main at a recorded SHA. Record it in the
   Integration block of the plan.
2. When a task's review passes on its tip SHA, merge that tip into the
   integration branch with a merge commit. Don't rebase or squash a
   reviewed branch: the review is bound to its SHA.
3. Run the task's targeted checks on the new integration tip, mark the
   task `integrated` and recompute the frontier. Select the targeted
   checks from the repository's per-test coverage contexts: run the
   tests the merged change can affect, not the full suite.
4. When every task is integrated, the tip is the **candidate**. Run the
   full suite on it behind the lock, and have a fresh reviewer read the
   combined diff (`git diff main...<candidate sha>`, which leaves out
   anything merged from main) for how the tasks interact. Bind both
   results to the candidate SHA. The full suite is for candidates and
   release stamps; branch gates stay on impacted tests, and a nightly
   scheduled job runs the full suite and rebuilds the coverage map.
5. Any later commit (a fix, a merge from main) makes a new candidate.
   Rerun the checks. Old evidence doesn't carry over.
6. Mark tasks `verified` once the candidate's checks prove their
   criteria. `verified` grants no right to merge, push or deploy.
   Landing the candidate on main is the mandate's merge action, free only
   if the mandate says so.
7. **Land so the evidence carries.** First make the candidate contain the
   current main: if main moved, merge it into the integration branch.
   That is a new candidate (step 5). Then land with a merge commit
   (`git merge --no-ff <candidate>`), not a squash or rebase, so each
   task's recorded landing commit stays in main's history. The landing
   commit is a new SHA, so check its tree before you push:
   `git rev-parse <landing>^{tree}` must equal
   `git rev-parse <candidate>^{tree}`. Identical trees mean identical
   tracked content, so the candidate's suite and review carry over. They
   do not mean an identical run: rerun any check whose result depends on
   the commit SHA or history (version stamps, changelog or history
   linters, signed commits), on time, or on the environment and external
   dependencies (unpinned packages, services, generated artifacts). Record the
   test stamp as "landing `<sha>`, tree identical to candidate `<sha>`",
   and run the project's fast smoke checks on the landing SHA. If the
   trees differ, the landing is untested: don't push it. Sync main into
   the integration branch and verify the new candidate.
8. Mark the tasks `done` and fill `Landed` when the change reaches the
   project's delivery boundary, as the mandate defines it: merged on the
   local main if the mandate allows landing but not pushing, pushed, or
   deployed. Record which one in the plan's Integration block or log (do
   not put free text like `done (local, not pushed)` into the `jstack-graph`
   `status` field, which must be `done`, and do not hand-edit the
   generated table), so nobody reads a local landing as delivered.

Branches that pass one by one are not evidence that the whole works.
Only checks on the candidate count.

### New behaviour lands as a narrow lane

When a task changes behaviour the system already has (a rule, a default,
a decision path), don't edit the global rule in place. Ship the new
behaviour as a narrow lane beside it: its own flags, its own approval
records, and its own server-side stop rules, covering a small slice of
traffic or cases first. Only when the lane's evidence is in, move the
rest over and retire the old path.

After several lanes, the rules file becomes a list of special cases.
Refactor it then into data plus a resolver: the rules live in a table or
config the operator can read, the code resolves them, and the remaining
explicit exceptions are each approved and recorded. A new exception is a
plan change, not a quiet edit.

## 6. When things go wrong

| Event | Do this |
|---|---|
| Merge conflict into the integration branch | Resolve a mechanical conflict in the merge commit and say what you chose. Otherwise brief a fix task based on the integration tip. Add the edge or scope rule the graph was missing |
| Candidate fails while every branch passed | Fix it in its own commit on the integration tip (§3), or brief a fix task. To find the cause, check the merge commits in order, one heavy job at a time |
| Main moved | Keep building on the recorded base. Before the candidate run, merge main into the integration branch in its own commit. Review that merge too if main changed files in any task's scope |
| A blocker changed after a dependent task started | Keep the dependent branch. Merge it into the integration branch and run its checks there; don't ask the builder to rebase |
| A task hits a stop rule | Mark it `stopped`. Its dependents stay `blocked` on it; independent tasks continue (§1). Don't merge it. If it is already merged and causes a failure, revert it on the integration branch in its own commit. Landing without it is a plan change (§2) |
| A builder died or was stopped | Inspect its worktree, commit the WIP, and resume with a brief that names that commit (§2). Don't relaunch from scratch |
| A canary must roll back | Run its terminal verifier first, then roll back. Tearing the canary down destroys its evidence (§5 of delegated-autonomy) |
| Resume after a crash | Rebuild the frontier from the plan file and git, not from memory: run `makeitso status` (which flags duplicate in-flight branches, missing worktrees and moved tips) and `makeitso ready` (which lists the frontier) first, then check which task branches are merged (the `landed` record matches, see [`merged-branch-check.md`](../delegated-autonomy/reference/merged-branch-check.md); a branch that only looks unmerged is kept, never force-deleted), which worktrees hold uncommitted work, which agents are alive. Never start a task the restart checks flag as already in flight |

Clean up task worktrees and branches as §3 says, right after each task
lands; `makeitso status` warns while an integrated task's worktree or branch
is left, and a merged worktree is never reused for another task. Delete the integration
branch only after main holds it.

## Example: three tasks

Goal: users can download a report as CSV. R1: the CSV opens correctly in
a spreadsheet. R2: a 1M-row report exports without a timeout. Main must
not show a half-done export, so the tasks share an integration branch.

| Task | Traces to | Blocked by | Scope | Status |
|---|---|---|---|---|
| T1 CSV writer with quoting and encoding | R1 | - | `src/export/csv*`, its tests | ready |
| T2 Streaming report query | R2 | - | `src/report/query*`, its tests | ready |
| T3 Export endpoint that streams T2 through T1 | R1, R2 | T1, T2, Q1 | `src/api/export*`, its tests | blocked |

Q1: which permission does the endpoint require? It blocks T3 only.

1. Cut `int/csv-export` from main at `<sha-A>`. T1 and T2 have disjoint
   scopes and share no artifacts, so two builders start from `<sha-A>`.
   Both want a changelog line; the coordinator writes it at integration.
   Their tests queue on the machine lock. Ask the operator Q1 meanwhile.
2. T2 reports at `<sha-T2>`. Review it on that SHA, merge it into the
   integration branch, run T2's checks on the new tip. T1 follows the same
   way. The integration tip is now `<sha-C>`.
3. The operator answers Q1, and both blockers are merged, so T3 is ready.
   Brief it with base `<sha-C>` and Q1's answer.
4. Main moves to `<sha-A2>`. Merge it into the integration branch in its
   own commit; it touched no task scope.
5. T3 merges. The full suite on that candidate fails: T2's query closes
   its cursor before T3 finishes writing. Each branch passed alone. Fix it
   in its own commit on the integration branch, have it reviewed, and run
   the full suite on the new candidate `<sha-E>`: green. A fresh review of
   `main...<sha-E>` passes. Record both against `<sha-E>` and mark T1
   to T3 `verified`.
6. Landing `<sha-E>` on main follows the mandate. If merging to main is
   reserved, ask with the evidence and wait. Main has not moved, so
   `git merge --no-ff <sha-E>` gives landing `<sha-L>` with the same tree
   as `<sha-E>`. Run the smoke checks on `<sha-L>`, plus the history-dependent
   checks the project has. The mandate's delivery boundary here is
   "pushed", so push, mark T1 to T3 `done` with `Landed`, then clean up
   the worktrees and branches.

A Q1 answer that never comes stops T3 only. T1 and T2 still land if the
operator approves landing without T3.

## Credit

The task graph, frontier, vertical slices, expand-contract batches and
integration branch are adapted from Matt Pocock's `to-tickets` and
`implement-spec` skills (https://github.com/mattpocock/skills, MIT
License, Copyright (c) 2026 Matt Pocock). The ideas are reworked here;
no text is copied.

## What was already in the repository?

Run `makeitso inventory TASK` to compare the recorded base and tip. The JSON lists the entire base tree and the entries that changed, including modes and paths with matching Git object IDs in the base tree. Keep the report private when repository paths are sensitive. It stays bound to the recorded commits even if a branch moves.

For a controlled generation trial, independently pin an input map before dispatch. Use the same format as the report's `inputs` object, keyed by repository-relative path with `mode`, `type` and `oid` from Git. Run `makeitso inventory TASK --expected-inputs FILE` and check for a successful exit and an empty `input_mismatches` list. Extra, missing or different tracked inputs fail the comparison. Never derive the expected map from the result under review.

A new path can contain old code. Check the starting tree for templates, generators and copied sources. The inventory cannot establish authorship, what the worker read externally, untracked data, intermediate revisions or whether reuse was appropriate. Keep the worker's input restrictions, logs and separate verification evidence with the report. This read-only command cannot approve a task or release.


### Scheduling a task after repair

When checks pass but the task review is missing or belongs to an earlier revision, `quality next` reports `run_review` with the current `revision`. Request a fresh review of that exact commit. No approval command is generated. A failed review for the current tip uses the repair budget. A passing review still requires verification and evidence of integration before the scheduler suggests the move. Cockpit reads the same schedule.

### Opt-in verification design dependency

A graph may declare `"verification_design": {"task": "TV", "consumers": ["T1", "T2"]}`. List every test and implementation task as a consumer; the named design task must be a distinct existing task and a transitive `blocked_by` ancestor of each consumer. Ordinary task dependencies remain in force. Validation rejects malformed or miswired declarations, and readiness, start and scheduling also require the named design task to have status `integrated`, `verified` or `done`, including when an intermediate task was previously completed. Graphs without this field retain their existing behavior. This declaration does not discover omitted consumers or validate a plan file automatically.

For a locally loaded plan, `verification_design.validate_design(plan, required_ids, inputs_sha256)` checks version 1, exact row fields and coverage, allowed layers, common placeholders, and the caller-provided lowercase SHA-256 digest. The caller must load strict JSON, compute the digest from frozen inputs, and supply the authoritative IDs. Each row describes a valid case and a corresponding invalid case that changes one factor, with an observable result and test. The validator cannot establish that descriptions are truthful, that exactly one factor changes, or that arbitrary prose contains no hidden fault information; review and caller controls remain necessary.
