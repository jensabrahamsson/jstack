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
