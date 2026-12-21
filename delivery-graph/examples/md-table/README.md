# Fictional Markdown table formatter: quality-checks example

A self-contained, invented example for Makeitso's project quality checks.
`src/mdtable.py` formats Markdown tables and reuses the existing parser in
`src/table_parser.py`. The acceptance criteria are in `REQUIREMENTS.md`:
AC1 preserve fenced code blocks, AC2 identical output when formatting
twice, AC3 reuse the existing parser (decision D1 in
`docs/architecture.md`), AC4 a documented command.

- `.jstack/quality.json` is the complete example policy. Checks are
  selected by globs over the changed files: mandatory `parser-tests`
  (command) and `compat-review` (review skill `compat-review@1`, runner
  `fake-runner`) for `src/` and `tests/`, mandatory candidate-stage
  `candidate-tests`, and advisory `docs-review` for `docs/`. Commands run
  as `python3 -I` (isolated: the checkout is not on `sys.path`, so a
  `unittest/` directory in a change cannot shadow the real module).
  `protected_paths` lists the tests and shadowable module names; in CI a
  change touching them needs a passing `compat-review`, whose globs
  cover them.
- `PLAN.md` holds T1 (planning only), T2 (the formatter change, blocked
  by the required question Q1) and T3 (documentation, independent of Q1).
- `fake_reviewer.py` is a deterministic reviewer with no AI provider. It
  fails with a `blocker` finding on AC3 when the diff adds a second
  parser (a file other than `src/table_parser.py` defining `parse_table`
  or `split_cells`, or a file named `*parser2*`).

## Walkthrough (real output)

Run it in a scratch directory with `delivery-graph/makeitso` on your
`PATH` as `makeitso`. The output below is from one run: commit SHAs and run
ids (`T2-reviewer-a1-...`) differ in yours.

```sh
cp -R path/to/delivery-graph/examples/md-table demo && cd demo
git init -q -b main && git add -A && git commit -qm "example base"
BASE=$(git rev-parse HEAD)
```

### 1. Preflight: a question blocks only T2

The preview is read-only. T1 may only plan, T3 can start now, and T2
waits for Q1 (exit 1 because a required question is open).

```text
$ makeitso --plan PLAN.md quality preflight
preflight: T1: Plan the formatter T2: Add table formatting T3: Document the command
policy: ok (version 1, source worktree)
requirements: REQUIREMENTS.md
plan: PLAN.md
decisions: ['docs/architecture.md']
T1 Plan the formatter [ready] authorized=planning implementation-blocked
  advisory [task] docs-review (review): docs-review@1
T2 Add table formatting [blocked] authorized=implementation
  mandatory [task] parser-tests (command): python3 -I -m unittest discover -s tests
  mandatory [task] compat-review (review): compat-review@1
  mandatory [candidate] candidate-tests (command): python3 -I -m unittest discover -s tests
  missing: reviewer availability unknown for compat-review@1
  question Q1 (required, open): May the formatter change spaces inside table cells, or only the column separators?
    recommended: Change only the column separators; preserve cell contents exactly.
T3 Document the command [ready] authorized=implementation
  advisory [task] docs-review (review): docs-review@1
blocker [T2]: required question Q1 unanswered
(exit 1)
```

### 2. Answer, then start T2 in its own worktree

The answer binds to T2 and to the policy hash, so a resumed run does not
ask again unless T2 or the policy changes.

```text
$ makeitso --plan PLAN.md quality answer Q1 --text "Change only the column separators"
Q1: answered (bound to T2)
(exit 0)

$ makeitso --plan PLAN.md transition T2 ready
T2: ready
(exit 0)

$ makeitso --plan PLAN.md start T2 --branch task/t2 --base $BASE --worktree ../demo-t2 --create
T2: in_progress (branch task/t2, base dd0c395c4a8b2c332affa2a61c7f76483b521df7)
(exit 0)
```

### 3. A second parser: the gate and the reviewer block

In `../demo-t2` the builder adds a `--check` mode to `src/mdtable.py`
(a `needs_formatting(text)` helper and a `--check` branch in `__main__`)
and also adds `src/parser2.py`, which defines its own `split_cells`
against D1, then commits it there and records the tip
(`BAD=$(git -C ../demo-t2 rev-parse HEAD)`). Without evidence the gate
fails, and a declared skill alone would not change that:

```text
$ makeitso --plan PLAN.md set-tip T2 --sha $BAD
T2: tip e5ed06767db57034e1cfa91054daec97b6460946
(exit 0)

$ makeitso --plan PLAN.md quality gate --task T2 --base $BASE
quality gate: FAIL (3 blocker(s))
  blocker [T2] parser-tests: no cli-run evidence recorded for check parser-tests
  blocker [T2] compat-review: no completed review recorded for compat-review (skill compat-review@1); a declared or attempted review is not a pass
  blocker [T2] candidate-tests: no cli-run evidence recorded for check candidate-tests
(exit 1)
```

A reviewer run is registered for exactly this head, the reviewer runs,
the run finishes and its structured result is recorded. The review fails
with a blocker finding, so the gate still fails:

```text
$ RID=$(makeitso --plan PLAN.md run register --task T2 --role reviewer --vendor local --model fake-reviewer --skill compat-review@1 --head $BAD | cut -d: -f1)
T2-reviewer-a1-4d2975a0: registered (task T2, role reviewer, vendor local, status starting)
(exit 0)

$ python3 fake_reviewer.py --repo ../demo-t2 --base $BASE --head $BAD --run-id $RID --out ../r1.json
fake reviewer: fail (1 finding(s)) -> ../r1.json
(exit 1)

$ makeitso --plan PLAN.md run finish $RID --exit-code 0
T2-reviewer-a1-4d2975a0: finished (exit_code 0, status exited)
(exit 0)

$ makeitso --plan PLAN.md quality record-review T2 --result-file ../r1.json
T2: quality review compat-review fail @ e5ed06767db57034e1cfa91054daec97b6460946 (skill compat-review@1, runner fake-runner)
(exit 0)

$ makeitso --plan PLAN.md quality gate --task T2 --base $BASE
quality gate: FAIL (3 blocker(s))
  blocker [T2] parser-tests: no cli-run evidence recorded for check parser-tests
  blocker [T2] compat-review: review for compat-review failed
  blocker [T2] candidate-tests: no cli-run evidence recorded for check candidate-tests
(exit 1)
```

### 4. Correction and fresh verification

The builder deletes `src/parser2.py` and commits
(`GOOD=$(git -C ../demo-t2 rev-parse HEAD)`). The command
evidence must come from the policy's own argv, so a different argv is
refused and omitting it runs the policy command. A new reviewer run
reviews `GOOD` (one run backs one review):

```text
$ makeitso --plan PLAN.md set-tip T2 --sha $GOOD
T2: tip 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb
(exit 0)

$ makeitso --plan PLAN.md run-verification T2 --criteria AC1,AC2 --check-id parser-tests -- python3 -m unittest discover -s tests
error: T2: --check-id parser-tests runs exactly the policy command python3 -I -m unittest discover -s tests, not python3 -m unittest discover -s tests; omit the argv after -- to run the policy command
(exit 1)

$ makeitso --plan PLAN.md run-verification T2 --criteria AC1,AC2 --check-id parser-tests
T2: verification cli-run pass @ 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb (exit 0, output sha256 33060fd73862c5e1af97335504d5b45211fce6d229657f556d8deceeadc52ce4)
(exit 0)

$ makeitso --plan PLAN.md run-verification T2 --criteria AC1,AC2 --check-id candidate-tests
T2: verification cli-run pass @ 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb (exit 0, output sha256 33060fd73862c5e1af97335504d5b45211fce6d229657f556d8deceeadc52ce4)
(exit 0)

$ RID2=$(makeitso --plan PLAN.md run register --task T2 --role reviewer --vendor local --model fake-reviewer --skill compat-review@1 --head $GOOD | cut -d: -f1)
T2-reviewer-a1-aed4c55c: registered (task T2, role reviewer, vendor local, status starting)
(exit 0)

$ python3 fake_reviewer.py --repo ../demo-t2 --base $BASE --head $GOOD --run-id $RID2 --out ../r2.json
fake reviewer: pass (0 finding(s)) -> ../r2.json
(exit 0)

$ makeitso --plan PLAN.md run finish $RID2 --exit-code 0
T2-reviewer-a1-aed4c55c: finished (exit_code 0, status exited)
(exit 0)

$ makeitso --plan PLAN.md quality record-review T2 --result-file ../r2.json
T2: quality review compat-review pass @ 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb (skill compat-review@1, runner fake-runner)
(exit 0)

$ makeitso --plan PLAN.md quality gate --task T2 --base $BASE --candidate $GOOD
quality gate: pass (policy ok, candidate 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb)
(exit 0)
```

`--candidate $GOOD` stands in for the combined candidate here; in a real
graph `candidate_sha` is the integration candidate, and the gated
transitions (`review -> integrated`, `integrated -> verified`, `done`)
check the same evidence, including the reviewer run in the registry.

#### When the integration commit differs from the task tip

Suppose two tasks pass on their own branches. Record the combined commit
in the graph's `candidate_sha` and check it out in a clean worktree of the
same repository. If that checkout is at `../demo-candidate` relative to the
repository root, run the candidate check for T2 with

```sh
makeitso --plan PLAN.md run-verification T2 --candidate-worktree ../demo-candidate \
  --criteria AC1,AC2 --check-id candidate-tests
```

Use the existing task ID. The command records the result against the
combined commit and leaves T2's branch and worktree assignment in place.
Repeat for each task that requires this evidence. `--check-id` must name a
candidate-stage check; a task-stage check is refused there. Without
`--check-id`, the argv after `--` is recorded as ordinary `cli-run` evidence at
the combined commit. That evidence satisfies the `verified` gate, but it is
attestation-level and not a policy check, so CI does not trust it. A failed
check on the combined commit can block verification even when both branches
passed.
Keep the plan outside the candidate's tracked files so that writing a
record leaves the checkout clean for the next run.

### 5. CI: nothing recorded in the plan counts

Locally recorded evidence is attestation-level. In CI the gate trusts the
base revision's policy and plan, the real `BASE..HEAD` diff, commands it
reruns itself, and review results in an evidence directory written by a
trusted reviewer job. Here the clean task worktree at `GOOD` stands in
for the CI checkout. The recommended layout is two required jobs: one
reruns the change's code with no access to the evidence, the other reads
the evidence and never runs the change's code. The combined mode is
refused while the evidence directory is writable:

```text
$ makeitso --plan PLAN.md quality bind-evidence --result-file ../r2.json --base $BASE --out-dir ../evidence
bound review evidence for compat-review at 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb -> ../evidence/compat-review-2371f1c3be6c.json
(exit 0)

$ makeitso --plan PLAN.md quality gate --ci --rerun-only --base $BASE
quality gate: pass (policy ok, candidate 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb)
  advisory [-] compat-review: delegated (not evaluated here (--rerun-only); the evidence job must pass)
  rerun parser-tests: pass (exit 0)
  rerun candidate-tests: pass (exit 0)
(exit 0)

$ makeitso --plan PLAN.md quality gate --ci --no-rerun --base $BASE --evidence-dir ../evidence
quality gate: pass (policy ok, candidate 2371f1c3be6c8c250ccbb7e3c5a7f078ae018cdb)
  advisory [-] parser-tests: delegated (not rerun here (--no-rerun); the --rerun-only job must pass)
  advisory [-] candidate-tests: delegated (not rerun here (--no-rerun); the --rerun-only job must pass)
(exit 0)

$ makeitso --plan PLAN.md quality gate --ci --base $BASE --evidence-dir ../evidence
error: combined CI mode reruns the change's code in the job that reads evidence, so the evidence dir ../evidence must be read-only for this process, but it is writable; mount it read-only or use the two-job split (--rerun-only and --no-rerun --evidence-dir)
(exit 2)
```

`--json` prints the same result machine-readably. Without `--base` the CI
gate exits 2; with missing, stale or failed evidence it exits 1. A
documentation-only change (for example a new `docs/usage.md`) selects no
mandatory check and passes, so T3 can land while T2 is blocked.
