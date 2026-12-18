# Testing jstack 2.0.0-rc2

Continue the [rc1 test plan](TESTING-2.0.0-rc1.md). Run `./run_tests.sh`
from this checkout with Python 3 and Git. Use the actual path
`python3 delivery-graph/jstack` to avoid a JDK name collision.
Work only in disposable repositories. Save the original plan bytes and
compare them after every refusal, including parse errors and lock contention.

## 1. Reproduce the combined project

Run `python3 -m unittest discover -s delivery-graph/tests -p test_candidate_writer.py`.
Three branches fork from one base. Merge them into an integration branch,
record their tips and set the combined SHA. Run the command from
`quality next --json` once. Expect one execution, a single cv-1 and
three successful verified transitions without per-task runs. Inspect the
Cockpit snapshot. Change one tip while keeping the candidate fixed.
Only the repaired task goes stale. A new candidate invalidates all three.

## 2. Functional checks and adversarial cases

| Area | Functional case | Try to break it |
|---|---|---|
| Worktree | Use a clean linked checkout and a relative path from outside the repository. | Try a clone, dirty checkout, wrong HEAD, missing tip, divergent policy or task-stage check. Expect refusal. |
| Shared writer | Repeat unchanged, then use `--again`. Expect one skip and one new id. Narrow with `--tasks`. | Omit two expected tips or a review, even on excluded tasks. Expect all missing ancestors in one refusal. Try a candidate outside the integration branch. |
| Two-phase write | Edit another task's notes under the plan lock during a slow run. Expect both edits. | Change candidate, status, check definition, policy or sources. Expect “plan changed during run; rerun” and the concurrent editor's exact bytes. |
| Gate | Force a failing rerun after a pass. Check each covered blocker names the new id. Recover with a success. | Edit the key, expected set, criteria or platform. Verify rejection or staleness. Try a stale task pass beside a current shared failure. |
| Revision binding | Edit a source at HEAD without moving the tested revision. The original task evidence remains usable. | Bind a pass to another revision's source contents. It must go stale. |
| Scheduling | Compare JSON and text, task filters, independent actions and exhausted budgets. | Mix unanswered questions with failed checks. Decisions stay separate from repairs. Verify byte-identical planning and exits 0, 1 and 2. |
| Enforcer | Test a mapped exit and exactly one passing assessment per required rule. | Try duplicate, missing, contradictory, malformed or oversized stdout, noisy stderr and a timed-out child with inherited descriptors. Expect no false pass or hang. |
| Cockpit | Compare mandatory, advisory, revision and retry details against the gate. Inspect English labels and the overview. | Remove policy, corrupt a record and move one task tip. Check that unavailable evidence never appears green. |
| CI | Use a clean checkout and protected base, then compare local and CI outcomes. | Insert a fabricated shared pass, weaken the result contract and fail the real command. CI must still block. |

## 3. Known limits

Free commands can contribute local coverage. Only policy checks satisfy
mandatory command gates. A policy-changing task needs the repository
working tree updated before candidate verification with `--check-id`.
Older copies lacking quality support reject shared records. Environment
fingerprints support deduplication only. Temporary output needs disk space.

## 4. Report

Include commit, OS, Python and Git versions, minimal fictional fixture,
exact argv, expected and actual output and exit, whether plan bytes changed,
impact and reproducer. Redact secrets and distinguish skipped cases.
