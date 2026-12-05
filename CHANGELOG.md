# Changelog

## Unreleased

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
