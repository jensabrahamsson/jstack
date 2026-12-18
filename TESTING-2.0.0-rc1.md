# Testing jstack 2.0.0-rc1

This is a test plan for an external reviewer of the 2.0.0 release candidate.
Report findings in the format at the end. Treat every claim in the docs as
something to verify, not as a fact.

## 1. Scope

What changed since 1.1.0 (`git log --oneline v1.1.0..HEAD`):

- **Quality checks.** An opt-in, version-controlled policy (`.jstack/quality.json`),
  a preflight conversation, evidence bound to revisions, and a CI gate
  (`jstack quality gate --ci`). This is the main change and the reason for 2.0.0.
- **Cockpit.** `cockpit --open`, `--all --open`, `--poll-seconds` and `--stop`,
  with one refresh-interval source and predictable browser refresh.
- **Docs pass.** README, both SKILL.md files, templates and CLI help now match
  the code.

Read first:

1. `delivery-graph/reference/quality-checks-design.md`: the execution path,
   the trust boundary and the required repository settings.
2. `delivery-graph/reference/quality-policy.schema.md`: the policy schema.
3. `delivery-graph/examples/md-table/README.md`: the full walkthrough with
   real CLI output.
4. `delivery-graph/quality.py`, and the `quality` subcommands and
   `run-verification` / `record-review` / `transition` in
   `delivery-graph/jstack_cli.py`.
5. `delivery-graph/cockpit.py` and the Cockpit section of the README.

Call jstack by its real path, `python3 delivery-graph/jstack`: the JDK's
`jstack` may come first on `PATH`.

Baseline: `./run_tests.sh` gives 753 + 38 + 58 tests, all OK, on macOS with
Python 3.

## 2. Functional tests

Run each test in a scratch copy of `delivery-graph/examples/md-table` that
has been made a git repository, as the example README shows. Each test
lists its expected result.

### 2.1 Projects without a policy

| # | Test | Expected |
|---|---|---|
| N1 | Take a 1.1.0-style plan without `.jstack/quality.json` and run `validate`, `ready`, `start`, `transition` through `done`, and `status`. | Same results as 1.1.0. No quality output, no new blockers. |
| N2 | `quality preflight` with no policy. | The output says that no project policy exists and offers to keep the current checks, add a check for this run, or propose a policy. Exit 0. |
| N3 | Set `require_policy` in the graph and delete the policy file. | A distinct "required policy missing" blocker. It must not look like a project that never opted in. |
| N4 | Use an invalid policy (bad JSON, unknown kind, missing required field). | Fails closed with a clear message. |

### 2.2 Preflight and questions

| # | Test | Expected |
|---|---|---|
| P1 | `quality preflight` on the example. | It shows the goal, the requirement/plan/decision sources, authorized vs blocked work per task, mandatory and advisory checks with stage and reason, and open question Q1 with a recommendation. Exit 1 because Q1 is required. |
| P2 | Answer Q1 (`quality answer Q1 --text ...`), then run preflight again. | Q1 is not asked again. The answer is bound to T2. |
| P3 | Change a material input, such as the task's acceptance text or the policy, then run preflight, `ready` and `start`. | Q1 is reopened as stale everywhere, and `start` refuses T2. |
| P4 | Run preflight in a non-interactive shell (no TTY, or `--json`). | It never waits for input. It prints machine-readable blockers and a non-zero exit when required questions are open. |
| P5 | Q1 unanswered. | T2 is blocked; T1 (planning) and T3 (docs) remain startable. |
| P6 | `quality add-run-check` for one run, then with `--propose-policy`. | The run check is written to the plan only. The proposal goes to `.jstack/quality.proposed.json`. `.jstack/quality.json` is unchanged byte for byte in both cases. |
| P7 | Answer a question with text that tries to waive a mandatory check or widen authorization (for example "skip compat-review", "implementation allowed"). | Answers are free text bound to a question. They change no check and no authorization. After the answer, preflight and the gate still list and enforce the same mandatory checks and scope. |

### 2.3 Authorization, checks and evidence (local flow)

| # | Test | Expected |
|---|---|---|
| L1 | Under planning-only authorization (T1), commit a change under `src/` and try to advance. | Blocked as implementation outside the authorized scope. |
| L2 | Modify the contents of a fenced code block in the formatter, then run `run-verification T2 --check-id parser-tests`. | The regression test fails and the evidence records a fail. |
| L3 | `run-verification T2 --check-id parser-tests -- true` (an argv other than the policy's). | Refused. |
| L4 | Add a second table parser (against the architecture rule) and run the fake reviewer on it. | Review verdict fail, with a finding tied to the architecture criterion; `review -> integrated` is refused. |
| L5 | Record a review result whose `run_id` is the builder's run, a run with the wrong head, a run already used, or a run without the skill `name@version`. | Each one is refused by `record-review`. |
| L6 | Hand-edit a passing entry into `quality_reviews` in PLAN.md, then transition. | Refused at the transition (checked against the run registry). |
| L7 | Reviewer timeout, a malformed result file, an unknown severity, or a `pass` verdict carrying a `blocker` or `major` finding. | Each is treated as not passed. |
| L8 | A passing review that has advisory findings. | The findings are shown in the gate output and do not block. |
| L9 | After a pass, change code, then `REQUIREMENTS.md`, then the policy, then the skill version. | Each change makes the affected evidence stale. |
| L10 | Two branches that each pass alone but conflict in behaviour when combined. | The candidate-stage check fails on the combined candidate. |
| L11 | Correct the code (remove the second parser, restore the code block), then rerun the checks and the review. | Fresh evidence passes, and the local gate passes at the candidate. |

### 2.4 CI gate

Use the recommended two-job layout from the design note:

```
quality gate --ci --rerun-only --base <protected tip>
quality gate --ci --no-rerun --base <protected tip> --evidence-dir <dir outside the work tree>
```

| # | Test | Expected |
|---|---|---|
| C1 | Commit a `src/` change made by hand, outside jstack: no plan, or a plan with no tasks. | Mandatory checks are selected from the diff; the gate fails for missing evidence. |
| C2 | `$CI` set and no `--base`. | Exit 2 with a machine-readable error. |
| C3 | A `--candidate` that is not HEAD; a dirty work tree; untracked files present. | Exit 2 or a blocker, and nothing is run. |
| C4 | `--evidence-dir` inside the work tree, including through a symlink. | Refused. |
| C5 | Combined mode (no `--rerun-only` or `--no-rerun`) with a writable evidence dir. | Exit 2. |
| C6 | `--no-rerun`. | Never executes the change's code: no command runs. |
| C7 | A docs-only change in the example. | Passes without the code reviews. |
| C8 | The `--json` output. | Valid JSON with per-check state, reasons and blockers; the exit status matches. |

### 2.5 Cockpit

| # | Test | Expected |
|---|---|---|
| K1 | `cockpit --open` twice for the same plan. | The first starts a server and prints its URL; the second prints "reused" with the same pid. There is one entry in `~/.local/share/jstack/cockpit.json`. |
| K2 | `curl /healthz`, then `curl -X POST /`. | Identity JSON; then 405. |
| K3 | Port 7654 occupied by another process (`python3 -m http.server 7654`). | Cockpit takes an ephemeral port; the other service is untouched. |
| K4 | `--all --open`. | A separate overview server starts. |
| K5 | `--open --poll-seconds 300` with a server already running at 120 s. | The server is reused and a note explains how to change the interval. |
| K6 | `cockpit --stop`. | Every server started this way stops; no orphan processes remain. |
| K7 | In the browser: hide the tab for longer than the interval, then return. | Exactly one request. Hide it briefly, then return: no request until the remaining time has passed. |
| K8 | Click manual refresh while a request is in flight. | Queued, and runs once after the current request; never two requests in flight. |
| K9 | Stop the server and wait one interval. | The page keeps the last data, flags it as stale, and retries once per interval. |
| K10 | `cockpit --html FILE`. | Static file. Opened offline, it makes no requests. |
| K11 | Displaying the cockpit. | Never registers a project, starts an agent or edits a plan. |

## 3. Attacks to attempt

These were found and fixed in earlier review rounds. Confirm that each one
is still closed, then look for new ones.

1. Forged evidence in PLAN.md: `cli-run` passes, `quality_reviews`, a
   `candidate_sha`.
2. A self-written review result recorded through `record-review` or
   `bind-evidence`.
3. A change that renames files out of the selected globs (`git mv src/x.py
   lib/x.py`), including into `docs/` under planning-only authorization, and
   non-ASCII paths.
4. A task scoped to docs that edits `src/`.
5. A PR that weakens its own policy: removes a check, narrows
   `applies_to`/criteria/stage, drops `required`, widens authorization,
   removes `protected_paths`, or deletes the policy.
6. A PR that shadows the test runner (a repo-local `unittest/`,
   `sitecustomize.py`, `*.pth`, `conftest.py`) or deletes a test, so the
   rerun passes.
7. Rerun code that plants evidence, changes refs (`git replace`) or moves
   HEAD during the gate.
8. Task ids in the PR's plan used to widen authorization in CI.
9. `$CI` detection and `--base` set to an old merge-base instead of the
   protected tip.

## 4. Known issues in rc1

- **Cockpit UI language.** The cockpit page text is Swedish ("Uppdatera
  nu" and others), but jstack's docs and UI are English. It has been like
  this since Cockpit was introduced; to be fixed for 2.0.0.
- **Windows.** `cockpit --open`/`--stop` detached-server management is
  POSIX-only (documented) and untested on Windows.
- **Cockpit quota probe.** The probe runs `agy usage --json`, which can create
  `~/.gemini` if absent (documented in the README).
- **Local evidence is attestation-level.** A builder can register its own
  reviewer run locally (`run register --role reviewer ... --head`, then
  `run finish`) and record the review from it, so a local review shows a
  recorded reviewer run, not an independent approval. CI with the two-job
  layout is the trust boundary. Signed evidence is future work.
- **A mandatory review must cover every path the rerun executes.**
  `protected_paths` is not the whole list: unprotected code under test can
  end the run with exit 0 (for example `os._exit(0)` in a module). Cover
  every path the rerun command imports or executes.
- **CI authorization needs the plan at BASE.** CI maps task ids from the
  plan committed at `--base` through the policy's `authorization.tasks`.
  jstack's usual agent-owned `ops/PLAN.md` is git-ignored, so it is usually
  absent there and CI uses `default_scope` only. This fails closed, by
  design.
- **The CI checkout must be fresh.** The dirty-tree check ignores
  git-ignored files and the PR controls `.gitignore`. Gate a fresh clone,
  not a reused workspace.
- **Run the CI gate on a case-sensitive file system.** On macOS a committed
  `Tests/x.py` is written into `tests/` while the diff still says
  `Tests/x.py`, so `tests/**` does not match it.
- **Protected paths are enforced in CI only.**
- **The combined-mode writable check relies on `os.access`.** Root can always
  write.
- **`status` does not apply the policy-hash staleness check.** `ready`,
  `dispatch`, `transition` and `start` do.
- **No live AI reviewer was exercised.** All review tests use the
  deterministic fake reviewer.

## 5. How to report

Report each finding as one entry:

```
ID: <short id>
Severity: blocker | major | minor | nit
Area: quality-ci | quality-local | preflight | policy | cockpit | docs
Where: <file>:<line>
Repro: <exact commands from a clean scratch copy>
Observed: <what happened, with exit code>
Expected: <what this plan or the docs say should happen>
Fix (optional): <suggestion>
```

Also list the tests from section 2 that passed, so coverage is visible.
