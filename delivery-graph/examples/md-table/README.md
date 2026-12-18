# Fictional Markdown table formatter — quality-checks demo

A self-contained invented example. `src/mdtable.py` formats Markdown
tables reusing the existing parser in `src/table_parser.py`; fenced code
blocks are preserved and formatting is idempotent. Acceptance criteria:
AC1 preserve fenced blocks, AC2 identical output when formatting twice,
AC3 reuse the existing parser (no second parser), AC4 documented command.

`.jstack/quality.json` is the complete example policy: mandatory
`parser-tests` (command) and `compat-review` (review skill
`compat-review@1`) for T2, advisory `docs-review` for T3, and mandatory
candidate-stage `candidate-tests`. `PLAN.md` carries T1 (planning-only),
T2 (implementation, blocked by required question Q1 about spaces inside
cells), and T3 (independent documentation task). `fake_reviewer.py` is a
deterministic reviewer with no AI provider: it fails with a blocking AC3
finding when the diff introduces a second parser.

Walkthrough (run in a copy of this directory inside a git repository;
`BASE` is the commit holding the example, `J` is `jstack --plan PLAN.md`):

1. `J quality preflight` — Q1 blocks only T2; T3 can proceed; T1 is
   planning-only. Answer with
   `J quality answer Q1 --text "change only the column separators"`.
2. `J quality gate` — fails: mandatory evidence is missing for T2
   (`parser-tests`, `compat-review`, `candidate-tests`) and an advisory
   notes the policy is read from the work tree, not a trusted base. A
   declared skill alone (`run register --skill compat-review`) still
   fails; only a completed structured review with a finished run counts.
3. Introduce `src/parser2.py` and commit: `parser-tests` still passes,
   but a reviewer run (`J run register --task T2 --role reviewer --vendor
   local --model fake --base BASE --worktree . --branch main --skill
   compat-review`, then `J run finish RUN_ID --exit-code 0`) of
   `python3 fake_reviewer.py --repo . --base BASE --head HEAD --run-id
   RUN_ID --out R.json` returns verdict `fail` (blocking AC3). Record it
   with `J quality record-review T2 --result-file R.json`; the gate says
   `review for compat-review failed` and the finding feeds
   `record-attempt`.
4. Remove the second parser, commit, record a passing fake review for
   the new HEAD (new run id), and run `run-verification --check-id
   parser-tests` for the deterministic evidence.
5. CI (trusted; nothing recorded in the plan counts). The reviewer job
   writes bound evidence outside the checkout, then the gate reruns the
   commands and reads only that directory:
   `jstack quality bind-evidence --result-file R.json --base BASE --out-dir /ci/evidence`
   then
   `jstack quality gate --ci --base BASE --evidence-dir /ci/evidence --json`
   (better: two required jobs, `--rerun-only` for the change's code and
   `--no-rerun --evidence-dir` for the evidence; see the design note)
   (exit 0 with `rerun` results for `parser-tests` and `candidate-tests`;
   exit 2 without `--base`; exit 1 if the evidence is missing or stale).
