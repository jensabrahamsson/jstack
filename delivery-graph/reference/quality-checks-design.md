# Project-configurable quality checks — design note

Status: implemented in `delivery-graph/quality.py` plus CLI wiring in
`jstack_cli.py`. Projects without a policy behave exactly as before this
change (all pre-existing tests pass unchanged).

## 1. Existing execution path (before this change)

The plan file holds one fenced `jstack-graph` JSON block. It is the single
source of truth; the rendered status view is generated from it.

- **Mandate.** Optional top-level `mandate` object (`until` with timezone,
  `delivery_boundary`, `advance_allowed`) validated by `mandate_errors` and
  reported by `mandate_info`/`mandate_line`. An expired mandate is surfaced
  in status/heartbeat; it is separate from heartbeat expiry.
- **Questions.** Top-level `questions: [{id, answered}]`. A question id in a
  task's `blocked_by` is satisfied only when `answered` is true
  (`blocker_satisfied`). This is the existing question model reused below.
- **Readiness.** `ready_tasks` returns tasks in `blocked`/`ready` whose
  every `blocked_by` entry (task in `integrated|verified|done`, or answered
  question) is satisfied. Parallelism is capped by scope overlap:
  `start_guard_errors` refuses a start whose scope (or declared shared
  `artifacts`) overlaps an in-flight task.
- **Start/dispatch.** `start` records branch/base/worktree under the plan
  lock and moves to `in_progress`. `dispatch --dry-run` only prints, per
  ready task, the `start --create` command, the compiled agent argv (via
  `agents.py` profiles, provider-independent) and heavy-lock lines; it
  starts nothing and writes nothing.
- **Review/integration.** `review -> integrated` needs a passing
  `record-review` at the current branch head and proof the reviewed SHA is
  in the integration branch. `integrated -> verified` needs passing
  verifications at `candidate_sha` (the combined candidate). `verified ->
  done` needs a landed record and, when a candidate is recorded, tree
  equality or landing-revision verification (`done_landing_tree_errors`).
  A combined candidate can therefore fail even when each branch passed.
- **Candidate verification.** `run-verification` runs an argv (never a
  shell string) itself in the task worktree behind the machine lock and
  the plan lock, with a cleaned environment, and writes a `cli-run`
  record: exit code, times, `output_sha256`, tail. It refuses on a dirty
  or moved worktree. `record-verification` writes an `attested` record by
  hand. `verification_errors` binds evidence to a revision and criteria.

### Declared vs loaded vs attempted vs completed review

`run register --skill NAME` only records `skills_declared` in the run
registry (`runs.py`). Four distinct states must not be conflated:

1. **Declared skill** — a name in a run record (`skills_declared`). A
   claim made before the agent starts; never proof anything loaded.
2. **Loaded skill** — the agent actually loaded it. makeitso cannot prove
   this generically; at best a run report asserts it. Still not a result.
3. **Attempted review** — a reviewer run was started (a run record for the
   review role, a brief generated). Exit code 0 of the reviewer process
   proves only that it exited.
4. **Completed review with a valid result** — a structured result
   (verdict, findings tied to criteria, reviewed SHA, skill name+version,
   runner identity) recorded against the task at a specific revision.
   Only this state can satisfy a mandatory check. A timeout, a malformed
   result, or a blocking finding is a completed *attempt* with a non-pass
   outcome, never a pass.

The same distinction applies to deterministic checks: an attested
(`record-verification`) pass is an assertion; a `cli-run` record is
evidence the CLI executed the command at that revision.

## 2. Design

### Policy source and precedence

Opt-in, version-controlled file `.jstack/quality.json` at the repository
root (schema v1, see `delivery-graph/reference/quality-policy.schema.md`
and the complete example under `delivery-graph/examples/`). Resolution
order, highest first:

1. Explicit `--policy PATH` on the command.
2. `JSTACK_QUALITY_POLICY` environment variable (path).
3. `--policy-base SHA`: the file as committed at that SHA (`git show`),
   used by CI so a pull request cannot weaken its own policy — the trusted
   copy is the base branch's.
4. The working-tree file `.jstack/quality.json`.

Absent file = project never opted in: every new rule is a no-op and old
behavior is preserved. If the graph sets `quality.require_policy: true`
or a command passes `--require-policy`, absence is a distinct blocker
("required policy missing"), never silently read as "no policy". Invalid
or conflicting configuration fails closed (blocker) for opted-in projects
and is reported, never guessed at. Approval is never inferred from a
draft document or prose: only the validated policy object counts.

The policy carries `version`, an optional `required` flag, versioned
`sources` (requirements/plan/decisions paths), scope authorization
(`authorization` defaults and per-task overrides interact with a task's
`authorized_scope`), and `checks`. Each check: `id`, `kind`
(`command`|`review`), `mandatory`, `stage` (`task`|`candidate`),
`criteria`, `applies_to` (`tasks`/`globs`), and either `command` (argv
list) or `skill` (`name@version`) plus optional `runner` allowlist and
`timeout_seconds`.

Run-specific additions live only in the graph (`quality.run_checks`, or
per-task via `makeitso quality add-run-check`) and are never written to the
policy file. Whether an addition is run-scoped or proposed as policy is
the operator's explicit choice; nothing is persisted silently:
`add-run-check --propose-policy` writes the check to
`.jstack/quality.proposed.json` instead, preflight lists pending
proposals, and only an operator edit of the policy puts one in effect.

### Preflight (read-only preview + interactive conversation)

`makeitso quality preflight` prints, from the actual plan and resolved
policy: understood goal (task titles/criteria), applicable requirements
and decisions, what is authorized now vs blocked, which checks are
mandatory/advisory and when they run, and missing inputs/reviewers.
It writes nothing and starts no agents. `--json` gives the same data
machine-readably. Unanswered graph questions are listed; required ones
block only their dependent tasks, optional ones never block and never
wait in non-interactive/CI runs (exit 0). `--interactive` (TTY only)
asks focused questions with a recommended option; answers bind via
`makeitso quality answer QID --text ...`; every answer path (also
`--answer QID=text` on preflight and `--interactive`) records the bound
task's input hash and the task-plus-policy hash, and `ready`, `start`,
`transition` and preflight reopen the question when either changed, so
resume never re-asks otherwise.

### Enforcement

- `start` guards: unanswered required questions already block via
  `blocked_by` (an answer whose bound task inputs changed is stale and
  counts as unanswered); quality adds a refusal for an invalid
  `authorized_scope`. Planning-only scope is **not** enforced at `start`
  (there is no diff yet): it is enforced when evidence is evaluated, that
  is at `integrated` and later transitions and in the gate, where a task
  or PR whose diff leaves the planning paths is blocked. A plan
  `authorized_scope` can only narrow the policy's scope, never widen it.
  Independent tasks are unaffected.
- Dispatch output lists the applicable checks per task (builder brief
  lines) so requirements and constraints travel with the brief.
- Deterministic checks run through the existing `run-verification`:
  `--check-id ID` runs exactly the policy's argv for that check (a
  different argv is refused; the argv may be omitted) and stamps
  `check_id`, the policy hash and the source hashes. Mandatory command
  evidence must be `cli-run`, passing, with the policy argv, at the
  reviewed/candidate revision, covering the check's criteria, bound to
  the current policy hash and the sha256 of every `sources` file.
  Attested records do not satisfy a mandatory check locally; CI reruns
  the command instead of trusting any record. Which checks apply to a
  task is decided by matching `applies_to.globs` against the task's
  actual diff (`base_sha..` reviewed revision, plus `base_sha..`
  candidate for candidate-stage checks), not its declared `scope`. Every
  diff listing is `git -c core.quotePath=false diff --name-only -z
  --no-renames`, so both sides of a rename and non-ASCII paths match.
- Independent reviews run through existing agent profiles (coordinator
  invokes; makeitso compiles and refuses). Results are recorded with
  `makeitso quality record-review TASK --result-file F`: a structured JSON
  result (verdict, findings with criterion + severity, reviewed SHA,
  skill+version, run id, reviewer/runner). The run id must name a
  `reviewer` run of the same task in the run registry (so never the
  builder run) that finished with exit 0, declared the required skill
  `name@version` and reviewed exactly the result's SHA (`run register
  --head`), and it may back only one review. The record is bound to the
  policy hash and the sources hashes, and every gated transition and the
  local gate re-check it against the registry, so a review hand-edited
  into the plan fails. Finding severities are a fixed list (`blocker`,
  `major` block; `minor`, `advisory`, `info` do not; anything else is
  malformed and fails closed). Malformed files are refused
  (nothing recorded, gate stays blocked); `fail`/`timeout` results are
  recorded as non-pass evidence feeding the bounded repair loop
  (`record-attempt`), and checks re-run after corrections.
- `review -> integrated` additionally requires every mandatory task-stage
  check to have valid passing evidence at the reviewed SHA;
  `integrated -> verified` requires candidate-stage evidence at
  `candidate_sha`; `verified -> done` re-checks at the landing/candidate.
  Evidence bound to an old revision, old policy hash, or old skill
  version is stale and rejected. Advisory failures stay visible in
  preflight/gate output without blocking.

### CI gate and trust boundary

Core principle: in CI nothing the change itself can write is trusted. A
pull request controls `PLAN.md`, every verification and review recorded
in it, `.jstack/quality.json` at HEAD and any result file in the checkout.

`makeitso quality gate --ci --base BASE --evidence-dir DIR [--json]
[--require-policy] [--no-rerun | --rerun-only]` (CI mode is also implied
by the `$CI` environment variable alone) trusts only:

- the **base revision's policy** (`--base` is mandatory; without it the
  gate exits 2 with a machine-readable error). The head policy is only
  compared against it: dropping, downgrading or changing a mandatory
  check (kind, stage, command, skill, runner, `applies_to`, covered
  criteria), widening authorization or `planning_paths`, turning
  `required` off or dropping a source is itself a blocker;
- the **real diff** `BASE..HEAD`. Checks are selected from the changed
  paths, independent of plan tasks; an empty or missing task list never
  means "nothing applies", and changes made outside makeitso are covered.
  Plan task ids cannot narrow a check. Authorization is the policy
  ceiling (plan `authorized_scope` is ignored);
- **commands CI reruns itself**: every applicable mandatory command check
  is rerun at the checked-out HEAD; plan-recorded command evidence is
  ignored. `--candidate` must equal HEAD or the gate exits 2;
- **review results from `--evidence-dir`**, filled by a trusted reviewer
  job through `makeitso quality bind-evidence --result-file F --base BASE
  --out-dir DIR`. Each result must bind the reviewed SHA == HEAD, the
  base SHA, the base policy sha256, the skill name+version, the covered
  criteria, a runner identity inside the check's `runner`/`runners`
  allowlist (a mandatory review without an allowlist is a policy
  blocker in CI), a `run_id`, and the sha256 of every policy `sources`
  file at HEAD. Any mismatch is stale and a blocker. A review recorded
  only in the plan is "untrusted (plan-recorded)" and never counts.

**Local evidence is attestation-level; CI is the trust boundary.**
Everything above that is recorded in the plan or the run registry
(`cli-run` records, reviews, run records) is written by whoever can
write those files. Locally, a builder can register its own reviewer run
(`run register --role reviewer ... --head SHA`, then `run finish`) and
record the review from it. A local review therefore shows that a
reviewer run was recorded for this revision, not that an independent
reviewer approved the change. The local checks catch mistakes, stale
evidence and hand-edited records that do not match the registry. CI
never reads them: CI is the trust boundary.

**A rerun proves less than it seems.** CI reruns the change's own
command with the change's own test code: a pass proves only that this
command exits 0 in this tree. A change can edit the tests or add a
module that shadows the runner (`unittest/`, `sitecustomize.py`, a
`.pth` file). Policies therefore run commands isolated (`python3 -I`,
so the checkout is not on `sys.path`) and list such paths in
`protected_paths`: in CI a change touching one is a blocker unless a
mandatory review whose `applies_to` covers it passed. That review, not
the rerun, is the guard. `protected_paths` is not the whole list: the
rerun also executes every module the command imports, so unprotected
code under test can end the run with exit 0 (for example `os._exit(0)`
in a module, before any test runs). A mandatory review's `applies_to`
must therefore cover every path the rerun command imports or executes,
not only the `protected_paths` entries.

**CI authorization comes from the plan committed at BASE.** CI maps the
task ids of the plan as committed at `--base` through the policy's
`authorization.tasks`; the change's own plan, including its
`authorized_scope`, is ignored. makeitso's usual agent-owned plan,
`ops/PLAN.md`, is git-ignored, so it is usually absent at BASE and CI
then uses the policy's `default_scope` only. That fails closed, by
design.

**The CI checkout must be fresh.** The CI dirty-tree check runs
`git status --porcelain --untracked-files=all`, which does not list
git-ignored files, and the PR controls `.gitignore`. A reused workspace
can hold ignored files from an earlier run that the gate never sees.
Gate a fresh clone of the revision, not a reused workspace.

**Run the CI gate on a case-sensitive file system.** On macOS's default
case-insensitive file system a committed `Tests/x.py` is written into
the existing `tests/` directory, while the diff and the glob still say
`Tests/x.py`, so `tests/**` does not match it. Run CI on Linux or another
case-sensitive file system.

**Evidence is unsigned.** Being outside the work tree is not the same as
being unwritable: whoever can write the evidence dir can pass the gate.
`bind-evidence` binds a result to revisions and hashes but does not
authenticate its author. The store must be writable only by the trusted
reviewer job, and that job must never execute the change's code. `--base`
must be the protected branch tip (not an old merge-base), or an older,
weaker policy is trusted. CI must rerun every mandatory command check
the base policy selects; nothing recorded in the plan substitutes.

**Recommended layout: two required jobs.**

1. `quality gate --ci --rerun-only --base BASE`: runs the change's code
   (reruns the mandatory commands). It has no access to the evidence
   store, no secrets and a disposable checkout.
2. `quality gate --ci --no-rerun --base BASE --evidence-dir DIR`:
   evaluates the diff, policy and evidence and **never executes the
   change's code**.

Both are required status checks. The combined mode (neither flag) reruns
commands and reads evidence in one process, so it refuses (exit 2) when
the evidence dir is writable by the gate's user: it needs a read-only
mount (note that root can always write). It also snapshots HEAD, the
diff, all refs (including `refs/replace`) and the evidence listing
before the reruns and blocks with "workspace or evidence changed during
rerun" if any differ afterwards. That is defence in depth only; the
split is the recommended layout, because code that runs next to the
evidence store can still read it, or leave a process behind. Signed
evidence (a reviewer-job key the gate verifies) is future work.

Every CI mode refuses (exit 2) a dirty work tree, untracked files
included, before anything runs. Task-specific authorization comes from
the plan as committed at `--base` (or the policy's default scope when
there is none); tasks a change adds to its own plan never widen it.

In CI mode a missing plan file is an empty graph, so repositories
without makeitso can use the gate (the policy still comes from `--base`).

The gate also validates the plan graph and blocks on errors. Non-CI
`gate` keeps the plan-based flow for local use (candidate defaults to
HEAD) and warns that a policy read from the work tree is not trusted
unless `--base` is given.

What cannot be proven: that an AI reviewer actually read the diff or was
independent. The evidence store narrows this to "a trusted job claimed
it, bound to this exact revision, policy and requirements".

Required repository setup (otherwise the gate is advisory):

1. The gate job is a **required status check** on the protected branch;
   no bypass, no force-push.
2. `.jstack/quality.json`, the workflow files and the makeitso copy the job
   runs are protected by **CODEOWNERS / owner review**.
3. The job runs the **makeitso and policy from the protected base**, not
   from the PR checkout, with the PR checked out only as the tree under
   test at HEAD (use `--base` for the policy).
4. The **evidence dir** is produced by a trusted job (for example a CI
   artifact from the reviewer job), writable only by it, and mounted
   outside the work tree.
5. **No secrets** reach PR-triggered jobs that run untrusted code;
   reviewer/verification identities are separate from merge credentials.
6. **Test what merges.** Run the gate on the merge commit, or require
   branches to be up to date with the base before merging; otherwise
   two changes that each passed can merge into an untested combination.
7. **Approvals follow the code.** Dismiss stale approvals when new
   commits are pushed, or require approval of the most recent push.
8. **The gate workflow comes from the base.** A `pull_request` workflow
   runs the workflow file of the pull request itself, which the change
   can edit. Run the gate from a workflow defined on the base branch
   (for example `pull_request_target` that checks out the pull request
   head only as data, or a separate trusted workflow), and never give
   secrets to a job that executes the change's code.

## 3. Commands added

| Command | Effect |
|---|---|
| `quality policy show` | Resolved policy, hash, source, errors (read-only) |
| `quality preflight` | Summary + open questions (read-only; `--interactive` asks) |
| `quality answer QID --text T` | Bind an answer to run/task (plan write) |
| `quality add-run-check TASK ...` | Run-scoped check in the graph only; `--propose-policy` writes `.jstack/quality.proposed.json` instead |
| `quality record-review TASK --result-file F` | Record a structured review result |
| `quality gate` | Local pass/fail, or `--ci --base B --evidence-dir D` trusted CI gate (exit 1 blockers, 2 usage) |
| `quality bind-evidence` | Trusted reviewer job: bind a result to base/HEAD/policy/sources into the evidence dir |
| `run-verification --check-id ID` | Run the policy argv of check ID and stamp the binding on cli-run evidence |
| `run register --head SHA --skill name@version` | Reviewer run bound to the reviewed commit and skill version |

Core stays provider-independent: reviewers are reached only through the
existing `agents.py` profiles; the deterministic fake reviewer in the
example/tests needs no provider at all.

## External enforcer tools

A command check may declare how to read an external tool's result
(`result`: `exit_codes`, `format: "json"`, `require`; schema in
`quality-policy.schema.md`). Parsing and evaluation live in
`enforcer.py` (stdlib, no domain rules). A successful exit alone proves
nothing: the check passes only if the exit code maps to `pass` and each
required rule has exactly one `pass` assessment. `run-verification
--check-id` evaluates stdout (stderr kept apart, 1 MiB cap) and records
the mapped outcome, per-rule results and output hash; the evidence
check re-validates the stored evaluation against the policy's own
`require` list, and CI reruns evaluate the same way. The required rule
list is policy data reviewed at base; a change that edits it is
reported as weakening. Everything unparseable fails closed.

## Shared candidate verification

The coordinator builds a combined commit and runs one candidate-stage
command for all applicable tasks. The expected set includes every
integrated or verified task targeting the graph integration branch
(default `main`). A task override targeting another branch is excluded.
Every expected tip and every recorded review must be an ancestor of
the candidate. The integration branch head must contain the candidate.
Narrowing coverage never relaxes those checks.

The machine lock encloses two short plan transactions. First resolve
the checkout, effective check, expected set, coverage and context key.
Release the plan lock while running. Under a new plan lock, read the
latest plan and repeat the proof. Reject changed inputs, including
covered status, without writing. Preserve concurrent notes and unrelated
fields by appending to the latest graph. A command failure or timeout
with unchanged inputs appends a failure and exits 1. A refusal appends
nothing. Do not retry blindly after a failed containment check.

The newest usable shared verdict for a task and check controls that
pair. A failure names its cv-N and blocks every covered task even if a
task pass exists. A later successful run can clear it. A pass contributes
only that task's covered criteria. A repaired tip or review invalidates
only that task at the same candidate. Moving the candidate invalidates
all earlier runs. A matching pass skips execution unless `--again` is
requested. The schema describes the other invalidation inputs.

Local evidence remains an attestation. CI ignores every shared record,
takes policy from the protected base and reruns the relevant commands.
CI captures stdout and stderr separately in temporary files and reads
at most the parser limit plus one byte of stdout. A descendant retaining
a file descriptor cannot keep the parent waiting for a pipe to close.

## Readiness, scheduling and review priority

Before implementation, an optional [readiness rule](quality-policy.schema.md#implementation-readiness)
checks the independently verified handoff. The scheduler, start commands,
preflight, transition gates and Cockpit use the same local check. A
protected CI evidence job repeats the check independently. Keep the
trusted inputs outside the command runner's reach.

`quality next --wave --json` adds three fields to the original plan.

- `start_wave` collects compatible ready tasks in task-id order. The
  planner simulates the actual start guards against in-flight and already
  selected tasks, including branch, scope and artifact conflicts.
- `deferred` explains each excluded start. Recompute the wave after every
  change. A plan preview cannot reserve resources.
- `checks` lists each distinct command once. The existing per-task actions
  remain available. A shared candidate command can serve multiple tasks.

`quality advance` runs locally. It moves eligible blocked tasks to ready
under a plan lock. With `--run-checks` it can also run mandatory project
policy commands in a trusted checkout. It rechecks graph, policy and
revision under the normal verification locks. It stops on the first failure
or refusal, at the step limit (default 10, range 1 to 100), or when no
automatic action remains. Each completed step is durable. A later refusal
leaves earlier successful steps intact. It never schedules a background job,
launches agents, signs a decision, merges or deploys. Exit 1 can mean work
remains even after successful execution. Read the resulting schedule.

| Failure class | Coordinator response |
|---|---|
| code | Diagnose the task command failure within the repair budget. |
| review | Return blocking findings to the builder within budget. |
| infrastructure | Inspect runner timeouts, reviewer errors or invalid/missing tool results. Retry after correction without spending a code repair. |
| integration | Inspect the shared failure and isolate the failing combination before assigning a repair. |
| readiness | Refer missing evidence or authorization to the operator. |

The classifier uses structured evidence. A plain nonzero task exit cannot
distinguish a broken tool from broken code. Configure the result contract
to identify missing or invalid tool inputs. Cockpit orders review by three
points per current failed mandatory check, one per historical failed
verification (including covered shared failures), two per repair and one
per failed review round. Ties use task id. Zero is low, 1–2 normal and
3 or more high. This is an explanation of observed work, never an approval.
