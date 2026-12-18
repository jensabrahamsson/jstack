# Testing jstack 2.0.0-rc3

Run `./run_tests.sh` from the repository root. Repeat the
[rc2 regression plan](TESTING-2.0.0-rc2.md), including the three-branch
proof. Use disposable Git repositories and fictional records.

## 1. Readiness

Use `delivery-graph/tests/test_readiness.py` for fixture data. Check
`quality preflight --json`, `ready`, `quality next --wave --json`, direct
`transition ... in_progress`, `start`, the gate and Cockpit. Expect one
blocked task and one independent start. Supply all three verified decisions,
then remove one, change an artifact, change a requirement ID, substitute
a symlink and try an in-tree or writable CI report. A plan claiming approval
must have no effect. Removing readiness from the head policy must block CI.
Also test the actual external publisher separately with revoked, expired and
superseded approvals. These fixtures do not verify signatures.

## 2. Scheduling and quality

Start with two conflicting artifacts and an independent third task. Reverse
the plan order and expect the same start wave. Make a dependency satisfied
and try `quality advance --max-steps 1`. Only one activation may occur.
Use `--run-checks` in a trusted fixture. Confirm one shared run across
three tasks. Change the checkout or policy before execution and expect
refusal. Confirm CI refuses advance. Compare a timeout, invalid tool reply,
failed task, failed review and combined candidate failure. Only code and
review defects enter the repair loop. Check the priority calculation in
[the design](delivery-graph/reference/quality-checks-design.md).

## 3. Cockpit

Generate the offline example with
`python3 delivery-graph/examples/cockpit_demo.py > cockpit-demo.html`.
Try each navigation item, schedule filters, task and agent drawers, keyboard
focus, Escape, narrow screens, Pause motion and system reduced motion.
In a live test, stop a worker, interrupt polling and resume. Motion must stop
on stale data. Unknown liveness must never appear live. Static exports must
make no requests. Inject markup into a title and confirm it displays as text.
Check project switching and the overview separately.

## 4. Limits and report

No built-in host launch, automatic integration bisection, signature issuance
or final human acceptance. The timeline displays up to eight runs with
known timestamps. A pulse shows registered liveness, never proof of progress.
Report exact commit, OS, Python, Git and browser versions, fixture, command,
expected and observed states, exit, plan byte comparison and skipped checks.
Redact sensitive outputs.
