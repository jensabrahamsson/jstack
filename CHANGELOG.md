# Changelog

## 1.0.0 - 2026-12-06

First stable release. Claude Code, Codex and Gemini (agy) are supported
targets.

### Added
- Skills: `delegated-autonomy` (mandate, durable context, decisions, SHA
  binding, coordinator and sub-agents, gates, memory hygiene), `delivery-graph`
  (task graph, integration branch, recovery) and `openai-usage` (token usage
  and list-price cost with explicit coverage).
- `jstack` CLI (`delivery-graph/jstack`): `validate`, `ready`, `check`,
  `status`, `start`, `transition`, `render`, `set-tip`, `record-review`,
  `record-verification`, `record-attempt`, `heartbeat`, `session`.
- Durable heartbeats and session lock (details below).
- Optional safety hook `delegated-autonomy/hooks/guard.py`: a Claude Code
  PreToolUse hook for Bash that blocks a short list of forbidden commands.
  Opt-in; jstack works without it.
- Standard-library test suites for all three areas, run by `sh run_tests.sh`.

### Heartbeats and session lock

- `jstack heartbeat install|status|uninstall` (delivery-graph): durable
  heartbeats via a launchd job (macOS) or systemd user timer (Linux), with
  a per-repo atomic-mkdir lock, `--dry-run`, mandate-expiry self-uninstall,
  optional `--caffeinate`, and a `heartbeat` record in the jstack-graph that
  `jstack status` reports.
- `jstack session start|stop|status`: coordinator session lock that makes
  heartbeat ticks skip while a session is live.
- delegated-autonomy: heartbeat docs say to use `jstack heartbeat install`,
  when a session cron is acceptable, and the resume rule.
- Heartbeat hardening: claude runs under `dontAsk` with a deny-list and
  user-only settings, read-only absolute-path jstack rules, agy uses `-p`,
  `--plan` accepted after the subcommand, expiry check inside the wrapper,
  rollback on failed bootstrap, reinstall updates, one heartbeat per plan.
- Heartbeat round 2: Bash sandbox via generated `--settings`, `Edit(./**)`
  with `//`-absolute deny rules, no git commit/add or built-in-git allow rules,
  pinned read-only copy of the jstack code, expiry baked into the wrapper (the
  stricter of wrapper and heartbeat.json wins), stdin from /dev/null, and a
  manual live probe in `delivery-graph/tests/manual/live_probe.py`.
- Heartbeat round 3: a 1.0 tick is observe-and-record only (template, prompt
  and SKILL.md agree); an "advance work" mode is a possible future opt-in, not
  in 1.0. Sandbox also denies writes to a linked worktree's shared `.git`.
  The manual live probe is rewritten with one `claude -p` per attack and
  positive controls (default dry-run, `--live` to call claude).
- Heartbeat round 5: codex is read-only (reply appended to the log) and refused
  without `--allow-unenforced-sandbox` because its sandbox did not enforce in a
  live probe; `status` shows EXPIRED from the stricter of baked and config
  expiry; `uninstall --purge`; Linux install checks bubblewrap and socat; the
  live probe gained `--agent=codex|agy`.
