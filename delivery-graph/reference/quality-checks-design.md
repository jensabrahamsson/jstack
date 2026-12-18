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
2. **Loaded skill** — the agent actually loaded it. jstack cannot prove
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
per-task via `jstack quality add-run-check`) and are never written to the
policy file. Whether an addition is run-scoped or proposed as policy is
the operator's explicit choice; nothing is persisted silently.

### Preflight (read-only preview + interactive conversation)

`jstack quality preflight` prints, from the actual plan and resolved
policy: understood goal (task titles/criteria), applicable requirements
and decisions, what is authorized now vs blocked, which checks are
mandatory/advisory and when they run, and missing inputs/reviewers.
It writes nothing and starts no agents. `--json` gives the same data
machine-readably. Unanswered graph questions are listed; required ones
block only their dependent tasks, optional ones never block and never
wait in non-interactive/CI runs (exit 0). `--interactive` (TTY only)
asks focused questions with a recommended option; answers bind via
`jstack quality answer QID --text ...` with a context hash, so resume
never re-asks unless the policy/task inputs materially changed.
`--answer QID=text` on preflight is the scriptable equivalent.

### Enforcement

- `start` guards: unanswered required questions already block via
  `blocked_by`; quality adds refusals for an invalid `authorized_scope`
  and, when a policy is in force, a planning-only task whose diff leaves
  planning paths (see gate). Independent tasks are unaffected.
- Dispatch output lists the applicable checks per task (builder brief
  lines) so requirements and constraints travel with the brief.
- Deterministic checks run through the existing `run-verification`
  (now stamping `check_id` and the policy hash). Mandatory command
  evidence must be `cli-run`, passing, at the reviewed/candidate
  revision, covering the check's criteria, bound to the current policy
  hash. Attested records do not satisfy a mandatory check locally; CI
  reruns the command instead of trusting any record.
- Independent reviews run through existing agent profiles (coordinator
  invokes; jstack compiles and refuses). Results are recorded with
  `jstack quality record-review TASK --result-file F`: a structured JSON
  result (verdict, findings with criterion + severity, reviewed SHA,
  skill+version, run id, reviewer/runner). Malformed files are refused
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

`jstack quality gate [--candidate SHA] [--task T] [--json]
[--require-policy] [--policy-base SHA] [--rerun-commands]` exits 1 with
machine-readable blockers when mandatory checks are unmet, and works on
changes made outside jstack (missing evidence is a blocker, not a pass).
Structural weakening is detected: a head policy that drops or downgrades
a mandatory check present at `--policy-base` is itself a blocker.

Trust boundary: CI can verify that a recorded review *claims* a
revision, skill version, runner and verdict, and that deterministic
commands pass when CI reruns them. CI cannot prove an AI reviewer
actually read the diff or was independent/uncompromised. Therefore:
(1) CI must rerun mandatory deterministic commands itself
(`--rerun-commands` or its own step) and treat recorded AI reviews as
evidence-to-inspect, not proof; (2) repository settings must require the
gate check to pass on the protected branch and forbid bypass/force-push
so a pull request cannot merge without it; (3) privileged credentials
must stay out of jobs that execute untrusted code (untrusted diffs run
with no secrets; review/verification identities are separate). Details
in the schema doc and README.

## 3. Commands added

| Command | Effect |
|---|---|
| `quality policy show` | Resolved policy, hash, source, errors (read-only) |
| `quality preflight` | Summary + open questions (read-only; `--interactive` asks) |
| `quality answer QID --text T` | Bind an answer to run/task (plan write) |
| `quality add-run-check TASK ...` | Run-scoped check in the graph only |
| `quality record-review TASK --result-file F` | Record a structured review result |
| `quality gate` | CI-compatible pass/fail with JSON option |
| `run-verification --check-id ID` | Stamp policy check binding on cli-run evidence |

Core stays provider-independent: reviewers are reached only through the
existing `agents.py` profiles; the deterministic fake reviewer in the
example/tests needs no provider at all.
