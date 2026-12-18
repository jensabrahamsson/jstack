# Project quality policy schema (v1)

Opt-in file: `.jstack/quality.json` at the repository root. No file means
the project never opted in and jstack behaves exactly as before. A
complete example lives at `delivery-graph/examples/md-table/.jstack/quality.json`.

## Resolution and precedence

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
`sources` (optional), `authorization` (optional), `checks` (required list).

`sources`: `requirements`, `plan`, `decisions` — a path or list of paths
naming the versioned sources preflight reports. Sources are informational;
approval is never inferred from them.

`authorization`: `default_scope` (`planning`|`tests`|`implementation`),
`tasks` (map of task id to scope), `planning_paths` (globs a planning-only
task may change; default `["*.md", "**/*.md", "docs/**"]`). A task's own
`authorized_scope` field overrides the policy. Planning-only tasks are
blocked at their review gate when the diff leaves planning paths;
independent tasks are unaffected.

`checks[]`: each has `id`, `kind` (`command`|`review`), `mandatory` (bool),
`stage` (`task`|`candidate`), `criteria` (non-empty list), optional
`applies_to` (`tasks` list and/or `globs` matched against task scope;
absent applies to every task), optional `timeout_seconds`.

- Command checks carry `command`: an argv list (never a shell string).
  Evidence is a `cli-run` verification stamped with `check_id` via
  `run-verification --check-id ID`. Attested records never satisfy a
  mandatory command check; CI reruns with `quality gate --rerun-commands`.
- Review checks carry `skill`: `name@version`, and optional `runner` /
  `runners` allowlist. Evidence is a structured result recorded with
  `quality record-review` (see below). A declared skill (`run register
  --skill`), a loaded skill, or an attempted review is not a pass; only
  a completed result with verdict `pass`, no blocking findings, covering
  criteria, at the reviewed revision, bound to the current policy hash
  and skill version satisfies the check.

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
  "run_id": "optional registered run id",
  "criteria": ["AC3"],
  "findings": [{"id": "F1", "criterion": "AC3", "severity": "blocking", "message": "..."}]
}
```

`status` is `completed`, `timeout`, or `error`; a non-completed result
cannot be recorded as `pass`. Malformed files record nothing. Verdict
`fail` increments the task's failed `review_rounds`, feeding the bounded
repair loop (`record-attempt`); affected checks must be re-run after a
correction.

## Evidence binding and staleness

Every mandatory pass must bind: reviewed/candidate revision, policy
version and `policy_sha256` (hash of the canonical policy JSON), check or
skill version, covered criteria, runner/reviewer identity. Evidence at
an old revision, under an old policy hash, or from an old skill version
is stale and rejected. Advisory failures are reported, never blocking.

## CI gate and trust boundary

`jstack quality gate [--candidate SHA] [--base SHA] [--policy-base SHA]
[--require-policy] [--rerun-commands] [--json]` exits 1 with
machine-readable blockers when mandatory checks are unmet, including for
changes made outside jstack (missing evidence is a blocker).
`--base` compares the head policy against the trusted base policy:
removing, downgrading, or changing a mandatory check is itself a blocker.

What CI can verify: evidence claims (revision, skill/policy versions,
criteria, runner) and, with `--rerun-commands`, that deterministic
commands pass now. What CI cannot verify about an AI review: that the
reviewer actually read the diff, was independent, or was not compromised.
Therefore CI must rerun mandatory deterministic commands itself, and
repository settings must: require the gate check on the protected
branch, block merge without a passing result, and forbid bypasses and
force-pushes that skip it. Keep privileged credentials out of jobs that
execute untrusted diffs; verification/review identities stay separate
from merge credentials.
