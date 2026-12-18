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
real output is in the handoff report):

1. `jstack --plan PLAN.md quality preflight` — Q1 blocks only T2; T3 can
   proceed; T1 is planning-only. Answer with
   `jstack --plan PLAN.md quality answer Q1 --text "change only the column separators"`.
2. `jstack --plan PLAN.md quality gate` — fails: mandatory evidence is
   missing. A declared skill alone (`run register --skill compat-review`)
   still fails the gate; only a completed structured review counts.
3. Introduce `src/parser2.py`: `parser-tests` still passes, but
   `python3 fake_reviewer.py ...` returns verdict `fail` (blocking AC3).
   Record it with `jstack quality record-review T2 --result-file R.json`;
   the gate stays blocked and the finding feeds `record-attempt`.
4. Remove the second parser, re-run `run-verification --check-id
   parser-tests`, record a passing fake review at the new SHA, and the
   gate passes at the candidate revision.
5. CI: `jstack quality gate --base <base-sha> --rerun-commands --json`.
