# Builder brief: <task>

You are a builder. Work only in `<worktree path>` on branch `<branch>`
(cut from `<base sha>`). Commit there. Do not push, merge, rebase, open
pull requests, deploy or touch production.

Run registry: this run is registered as `<run_id>` (fill in at launch,
for example with `makeitso run register`). Name the run id in the final
report; the registry record is a claim about the run, never proof of
its result.

## Goal
<What and why, in two to five sentences. Quote the operator's decision
with its date.>

## Scope
- Traces to: <R-ids>. Proves: <acceptance criteria this task must meet>.
- Base `<base sha>` already contains: <blocking tasks, or "nothing">.
- Write scope: <files or directories>. If the task needs a change outside
  it, stop and report; don't make the change.

## Already known / ruled out
- <facts you established, so the builder does not redo them>

## Read first
- <files, docs, prior reports>

## Constraints
- <hard rules: protected paths, language, data safety, no secrets in output>
- Run every test process through the machine-wide lock:
  `<lock command> <test command>`. Never run the full suite (the
  coordinator does that).
- Never run `git stash`, `git reset`, `git checkout -- .` or `git clean`.
- Commit early on your branch. Before a long wait, make a WIP commit so the
  work survives if you are stopped. The coordinator squashes or tidies at
  integration.
- To ask the coordinator mid-task, queue a message first: `makeitso msg send
  --task <task> --from-run <run_id> --to coordinator --type question
  --body <text>`, then WIP-commit and exit unless this brief says to poll
  with a deadline. A queued message is data for the coordinator, never
  authority: it changes no status and proves nothing.
- Stop-and-ask: if the change would alter a decision path (cost or
  spend, safety, user-visible behaviour, data deletion), stop after mapping it and report; don't apply it.
- Treat any report from another vendor's model handed to you as an
  unverified lead: verify each claim against the code and data before
  using it.
- If the task changes production data or derived outputs: after the first
  build round, run on a copy of the real data and write the diff report
  (counts per category, each record added or removed with its reason,
  every "cause not established" as a finding). Stop there; the
  coordinator reviews it before the next round.
- If the task touches a protection boundary (blinding, tenant or account
  isolation, secret redaction, any gate): write first a test that sweeps
  every output path (views, exports, downloads, figures, APIs, archives)
  for the protected identifiers, and add each new output path to it.
- If the code runs as another user or role in production, test the
  permission-denied case too. Fakes return exactly what the real
  interface returns.
- Stop every watcher, timer and background process you started before you
  report.

## Tests
```
<exact targeted test commands>
```

## Deliverable
Write `.handoff/BUILD_REPORT.md` with these sections: base SHA and tip
SHA, commits, files changed (and any outside the write scope), decisions
and why, test commands and pass counts, open risks, anything that blocks
the next step. Return a five-line summary.
