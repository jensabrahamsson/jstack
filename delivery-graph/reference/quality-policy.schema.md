# Project quality policy schema (v1)

Opt-in file: `.jstack/quality.json` at the repository root. No file means
the project never opted in and Makeitso behaves exactly as before. A
complete example lives at `delivery-graph/examples/md-table/.jstack/quality.json`.

## Resolution and precedence

For local commands the order is as follows. The CI gate always reads the
committed policies from the protected base and the candidate. Local
overrides have no effect on that comparison.

1. `--policy PATH` on the command.
2. `JSTACK_QUALITY_POLICY` environment variable (path).
3. `--policy-base SHA`: the file as committed at that SHA. CI should use
   the base branch SHA so a pull request cannot weaken its own policy.
4. Working-tree `.jstack/quality.json`.

Missing file = absent. If the graph sets `quality.require_policy: true`,
the policy sets `required: true`, or a command passes `--require-policy`,
absence is a blocker distinct from "never opted in". Invalid JSON or an
invalid schema fails closed for opted-in projects. Unknown fields are
refused.

## Fields

Top level: `version` (must be `1`), `required` (bool, optional),
`sources` (optional), `authorization` (optional), `protected_paths`
(optional), `checks` (required list).

`sources`: `requirements`, `plan`, `decisions` — a path or list of paths
naming the versioned sources. Preflight lists them, builder briefs name
each with the revision and its sha256, and evidence binds to their
hashes, so a changed source makes earlier evidence stale. Approval is
never inferred from them.

`authorization`: `default_scope` (`planning`|`tests`|`implementation`),
`tasks` (map of task id to scope), `planning_paths` (globs a planning-only
task may change; default `["*.md", "**/*.md", "docs/**"]`). A task's own
`authorized_scope` can only narrow the policy's scope, never widen it
(the policy is the ceiling). Planning-only tasks are blocked when
evidence is evaluated (`integrated` and later, and the gate) if the diff
leaves planning paths; `start` does not enforce it. Independent tasks
are unaffected.

### Tests-only changes

Policies granting `tests` must include `authorization.test_paths`. Existing
tests-only policies need this list before upgrading. Projects with no
tests-only authorization can keep their existing configuration.

```json
{
  "version": 1,
  "authorization": {
    "default_scope": "tests",
    "test_paths": ["tests/test_parser.py", "tests/test_render.py"]
  },
  "checks": []
}
```

These are exact Git paths relative to the repository root. Any subset is
allowed. This example restricts files only. Add mandatory commands to
check behavior. A trusted maintainer chooses the paths and confirms
that each is a test. Use `--require-policy` in CI. An optional missing
policy produces a warning and can still return success.

Local gates inspect committed task and candidate changes. CI checks the
entire base-to-head diff if the base policy grants tests-only work anywhere.
This also applies to mixed task policies. Split implementation and tests
into separately authorized changes when necessary. CI cannot infer which
task wrote a file. A scope declared solely in a candidate plan has no
authority in CI.

The check accepts additions of regular non-executable files and content
changes preserving an existing regular file's mode. It rejects deletions,
renames, mode changes, symlinks, submodules and unreadable diffs before
CI command execution. Removing or widening a trusted list requires a
separate policy review. A file allowlist cannot ensure that tests are
meaningful or safe to execute.

### Protected paths and checks

`protected_paths`: globs for files whose change alters what a rerun of
a command check proves, such as the tests themselves and module names
that can shadow the test runner (`tests/**`, `unittest/**`,
`unittest.py`, `sitecustomize.py`, `usercustomize.py`, `conftest.py`,
`*.pth`). A CI rerun executes the change's own code, so in CI a change
touching a protected path is a blocker unless a mandatory review check
whose `applies_to` covers that path has a valid passing result. Removing
a protected path at the head is policy weakening. `protected_paths` and
`planning_paths` use the same glob forms as `applies_to`: `tests`,
`tests/` and `tests/**` all cover the files below `tests/`. The covering
review must cover every path the rerun imports or executes, not only the
protected ones: unprotected code under test can end the run with exit 0
(for example `os._exit(0)` in a module).

`checks[]`: each has `id`, `kind` (`command`|`review`), `mandatory` (bool),
`stage` (`task`|`candidate`), `criteria` (non-empty list), optional
`applies_to` (`tasks` list and/or `globs` matched against the actual
changed paths; in CI a `tasks` selector cannot narrow a check; absent
applies to every task), optional `timeout_seconds`.

- Command checks carry `command`: an argv list (never a shell string;
  prefer `python3 -I` so the checkout is not on `sys.path`). Evidence is
  a `cli-run` verification made by `run-verification --check-id ID`,
  which runs exactly this argv (omit the argv after `--`; a different
  argv is refused) and stamps `check_id`, the policy hash and the source
  hashes. A record whose `argv` differs from the policy command does not
  count. Attested records never satisfy a mandatory command check; CI
  always reruns commands itself (`quality gate --ci`).
- Task-stage command checks may set `required_passes` to an integer from 1
  through 10 (default 1). Values greater than 1 require that many consecutive
  complete CLI runs with distinct run IDs, each bound to the current revision,
  policy, sources, command and criteria. A failure, timeout or stale run breaks
  the sequence. Run `makeitso run-verification --check-id ID` once per pass;
  the gate reports a blocker until all passes exist. CI reruns the command the
  required number of times. Shared candidate runs cannot replace task runs.
- Command checks may carry an optional `result` block for external
  enforcer tools (see `examples/enforcer-policy-snippet.json`):
  `exit_codes` maps exit codes (as strings) to `pass`|`fail`|`missing`|
  `invalid` (default: 0 pass, anything else fail); `format: "json"`
  makes stdout (stderr is excluded, capped at 1 MiB) a list of
  assessments `{"rule", "status": "pass"|"fail"|"missing", "evidence"?}`
  (or `{"assessments": [...]}`); `require` lists rule ids (needs
  `format`). The check passes only if the exit code maps to `pass` and
  every required rule has exactly one `pass` assessment and no other
  assessment is not `pass`. Missing, duplicate or contradictory
  assessments fail; malformed JSON, an unknown status or oversized
  output is `invalid` (fail). The record stores `enforcer`: mapped
  `outcome`, per-rule `rules`, `required` and `output_sha256`. The
  required rules are read from the policy at base, and changing
  `result` on a mandatory check is policy weakening in CI. Only a
  command check may carry `result`.
- Review checks carry `skill`: `name@version`, and optional `runner` /
  `runners` allowlist. Evidence is a structured result recorded with
  `quality record-review` (see below). A declared skill (`run register
  --skill`), a loaded skill, or an attempted review is not a pass; only
  a completed result with verdict `pass`, no blocker or major finding,
  covering criteria, at the reviewed revision, bound to the current
  policy hash and skill version, and backed by its reviewer run (below)
  satisfies the check.

### Reports with an explicit overall verdict

When a successful exit only indicates that a report was produced, add
`"result": {"format": "json", "require_pass": true, "require": ["C1"]}`
to the command check. A successful report looks like this.

```json
{"verdict":"PASS","blockers":[],"assessments":[{"rule":"C1","status":"pass"}]}
```

The exact verdict, empty blockers array, passing exit mapping and all
required rule assessments must agree. Duplicate JSON keys are invalid.
Without this option an exit-only command still uses its exit code. The
existing JSON assessment format remains available.

For strict checks the stored evaluation must also have a passing exit
outcome, an empty problems list and the same SHA-256 digest of stdout as
the CLI record. A mismatch requires a rerun. This detects inconsistent
records within a plan. It cannot authenticate an edited plan.

For strict checks a later failed CLI run at the same revision blocks a
previous task pass. If shared and individual evidence both exist, resolve
failures in each. Plan evidence is local. CI reruns mandatory commands.

The trusted verifier must bind its input to the expected base, candidate,
approved scope, decision digests, run identity and expiry before emitting
this result. A report that says PASS cannot authenticate itself. Keep
the verifier and approval source outside the change's control.

### Correlating a report with a command

Set `result.bind_run` to `true` on a strict JSON check to reject stale
stdout from an earlier execution, even at the same commit. Each execution
receives `JSTACK_INVOCATION` as JSON with a new `id` (32 lowercase hex
characters), `check` (policy check ID) and `revision` (checked-out commit).
Pass this object to the verifier before it starts. Return the same object
in the report's `invocation` field alongside the verdict and assessments.

This value is public. A wrapper that copies it onto saved output defeats
the check. The trusted runner must verify the underlying evidence. Local
records remain reusable under the usual cache rules. Use `--again` for a
fresh execution. CI requires exactly one result per selected mandatory
command, including when binding is disabled. A separate `--no-rerun`
job delegates those commands to the required `--rerun-only` job.

## Structured review result

```json
{
  "check_id": "compat-review",
  "verdict": "pass",
  "status": "completed",
  "sha": "<full 40-hex reviewed SHA>",
  "skill": "compat-review@1",
  "reviewer": "agent-or-person-id",
  "runner": "runner-id",
  "run_id": "T2-reviewer-a1-0123abcd",
  "criteria": ["AC3"],
  "findings": [{"id": "F1", "criterion": "AC3", "severity": "blocker", "message": "..."}]
}
```

`status` is `completed`, `timeout`, or `error`; a non-completed result
cannot be recorded as `pass`. Finding `severity` is one of a fixed list:

| Severity | Effect |
|---|---|
| `blocker`, `major` | Blocks: a `pass` verdict carrying one is a fail |
| `minor`, `advisory`, `info` | Visible as advisory, never blocking |

Any other severity makes the result malformed: `record-review` refuses
it and the gates fail closed. Malformed files record nothing. Verdict
`fail` increments the task's failed `review_rounds`, feeding the bounded
repair loop (`record-attempt`); affected checks must be re-run after a
correction.

`record-review` (and every gated transition and the local gate, which
re-check recorded reviews) requires `run_id` to name a run in the run
registry that is a `reviewer` run of the same task (never the builder
run), finished with exit 0, declared the required skill `name@version`
(`run register --skill compat-review@1`) and reviewed exactly `sha`
(`run register --head SHA`), and that backs no other review record. This
is attestation-level: it catches mistakes and hand-edited records, but a
builder can register its own reviewer run (`run register --role reviewer`,
then `run finish`) and it passes. CI never relies on it (see below).

## Answers and proposals

Every answer path (`quality answer`, `preflight --answer`,
`preflight --interactive`) records `task_context_sha256` (the bound
task's inputs) and `context_sha256` (task plus policy hash). `ready`,
`start`, `transition` and preflight treat the answer as stale, and the
question as open, when either no longer matches.

`quality add-run-check ... --propose-policy` writes the check to
`.jstack/quality.proposed.json` (`{"version": 1, "proposals": [{"check",
"task", "status", "proposed_at"}]}`) instead of the run, and never
changes `.jstack/quality.json`. Preflight lists pending proposals; a
proposal has no effect until an operator edits the policy.

## Evidence binding and staleness

Every mandatory pass must bind: reviewed/candidate revision, policy
version and `policy_sha256` (hash of the canonical policy JSON), check or
skill version, covered criteria, runner/reviewer identity. Evidence at
an old revision, under an old policy hash, or from an old skill version
is stale and rejected. Advisory failures are reported, never blocking.

## CI gate and trust boundary

`makeitso quality gate --ci --base BASE --evidence-dir DIR [--json]
[--require-policy]` exits 1 with machine-readable blockers when
mandatory checks are unmet and 2 on a usage error (no `--base`,
`--candidate` not HEAD, a dirty work tree including untracked files,
evidence dir inside the work tree, or a writable evidence dir in the
combined mode). CI mode is implied by a non-empty `$CI` alone. It
trusts only the base revision's policy and plan (task-specific
authorization comes from the plan as committed at `BASE`, else the
policy's default scope), the real `BASE..HEAD` diff (both sides of a
rename, unquoted paths; checks are selected from changed paths, never
from plan tasks), commands it reruns itself, and review results in `DIR`
that bind reviewed SHA == HEAD, base SHA, base policy hash, skill,
runner, run id and the hashes of the policy `sources` files (write them
with `makeitso quality bind-evidence`). Everything recorded in the change's
plan is ignored; a plan-only review is reported "untrusted
(plan-recorded)". Head-policy weakening versus the base (checks,
authorization, `required`, `sources`, `protected_paths`) is a blocker.
A rerun proves only that the change's own command exits 0 with the
change's own test code; `protected_paths` plus a covering review is the
guard against a change that edits its tests or shadows the runner, and
that review must cover every path the rerun executes, not only the
protected ones. Locally, review evidence is attestation-level (a builder
can register its own reviewer run). See
`quality-checks-design.md` for the trust boundary and the required
repository settings (required status check, CODEOWNERS on
`.jstack/quality.json` and workflows, Makeitso and policy run from the
protected base, trusted evidence job, no secrets to untrusted jobs).

Known limit of the rerun's bytecode protection: it recognises `python`
(also behind `env`, `nice`, `timeout` and similar wrappers) and injects
`-X pycache_prefix` where `-E`, `-I` or an environment drop would
otherwise bypass it. A nested interpreter behind a shell string such as
`sh -c "python -E ..."`, or behind a wrapper this does not know, is
not analysed: it runs with the plain environment only.

Known limit of the tamper snapshot: an untracked nested Git repository
(a directory with its own `.git` that is not a registered submodule)
appears in the snapshot only as a single directory entry, so changes
inside it are not detected. Registered submodules, including nested ones,
are snapshotted by their own status, HEAD and dirty-file contents.

## Shared candidate records (optional plan field)

`candidate_verifications` is a graph-level list. Each entry is a normal
`cli-run` record with a unique positive `cv-N` id, `context` and
`context_key`. The latter is `sha256:` plus the SHA-256 digest of the
canonical JSON context. Version 1 binds these fields.

- `v`, `candidate_sha`, `check_id`, effective `check_sha256`, exact
  `argv`, `timeout_seconds`, `policy_sha256` and `sources` at the candidate.
- `platform`, `runner`, sorted `env_keys` and `env_sha256` of the selected
  locale and time zone variables. The environment affects deduplication
  only. Reading a record never compares the reader's environment.
- Sorted `expected` triples of task ID, tip SHA and nullable reviewed SHA.
  The `covers` object maps selected expected tasks to sorted criterion IDs.

Example for a check requiring AC1 on both tasks.

```sh
makeitso run-verification --candidate --candidate-worktree ../combined --check-id suite --tasks T1,T2 --covers T1=AC1,T2=AC1
```

All required check criteria must be present. Extra criteria must belong
to that task. The gate checks revision, policy and effective check hashes,
argv, sources, platform, allowed runner, criteria and Git ancestry.
A changed check timeout changes the definition hash. A moved task tip or
review invalidates its own coverage. A new candidate invalidates the run.
A usable failure blocks covered tasks and reports its id. CI ignores plan
records, including successful ones. A context hash is not a signature.

## Implementation readiness

The optional `readiness` array binds an implementation scope to a protected
report. Each rule has a distinct file-safe id, a project, a scope, a full
lowercase specification commit SHA, task ids and required activity names.
The project chooses its own activity vocabulary. Omit the field for the
existing workflow. The following pin is fictional.

```json
{
  "version": 1,
  "readiness": [{
    "id": "formatter",
    "project": "demo",
    "scope": "tables",
    "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "tasks": ["T1", "T2"],
    "activities": ["requirements", "options", "architecture", "test-plan"]
  }],
  "checks": []
}
```

To require a test of the selected design, add a `required_checks` map
to the readiness rule. For example, add
`"required_checks": {"roundtrip": ["retain", "deliver"]}` and include
the following entry in the policy's `checks` array.

```json
{
  "id": "roundtrip", "kind": "command", "stage": "candidate",
  "mandatory": true, "criteria": ["AC1"], "command": ["roundtrip-probe"],
  "result": {"format": "json", "require_pass": true, "bind_run": true,
             "require": ["retain", "deliver"]}
}
```

Here the probe must show that a first record survives and a second one
is delivered. The project translates its approved choice into rule IDs
and owns the probe. The values in the map name `result.require` rules.
The separate `criteria` list names acceptance criteria. Policy validation
rejects missing checks, advisory checks, missing required rules and checks
that could skip a listed task. Omit selectors or include every task in
`applies_to.tasks`. A path filter alone cannot guarantee coverage.
Run-specific additions cannot replace a required policy entry.

A trusted operator or CI publisher verifies the current authorization,
signatures, signer membership, mandate and expiry, then supplies a fresh
report at `$JSTACK_READINESS_DIR/formatter.json`. Set this environment
variable to an absolute directory outside both repositories. Set
`JSTACK_SPECS_REPO` to a separate specification checkout when needed.
The implementation repository is the default. Keep the report store outside
agent control, revoke old reports and mount the store read-only in CI.
Projects cannot select a verifier executable through the readiness policy.

The report must be a UTF-8 JSON object at most 1 MiB with unique keys.
The expected fields are as follows.

| Field | Required value |
|---|---|
| `version`, `project`, `scope`, `revision` | 1 and exact policy values |
| `requirements`, `cases` | Nonempty arrays covering task `traces_to` and `acceptance_criteria` |
| `boundary`, `preflightEligible`, `blockers` | `"ready"`, `true`, `[]` |
| `optionStatus`, `selectedOption` | `"approved"` and the selected option id |
| `decisions` | HD-01 requirements, HD-02 solution choice and HD-03 authorization. Each has `status: "verified"`, a SHA-256 `digest` and `proof` containing `by`, `reference` and `sha256`. |
| `activities` | Each required name maps to `status` of `completed` or `reused`, nonempty `version`, `artifacts` paths and a `sha256` map keyed by those paths. |

See `tests/test_readiness.py` for a complete synthetic packet. The checker
requires the pinned object itself to be a commit in the specification
repository. A tree or annotated tag with identical files is insufficient.
The checker compares each regular nonempty Git blob at that commit and
the artifact in the supplied checkout with its recorded digest. Symlinks and
path traversal are refused. A pending decision, absent activity, stale file or unmatched
scope blocks only the specified tasks locally. CI checks every protected
scope because a change cannot choose its own authorization. The evidence
job uses base task IDs and the protected policy. Changing or removing a base
rule requires separate policy review. Pair `--rerun-only` with `--no-rerun`
to separate command execution from the evidence job.

**Trust limit.** The publisher authenticates human decisions. Makeitso
validates the handoff and artifact hashes. A user who controls the store,
environment or publisher can substitute a report. A saved report alone
cannot establish current human authority. Never grant the change author
write access to the publisher or trust store.
