# Heartbeat prompt

Install it with `jstack heartbeat install --plan PLAN.md --every 30m
--until <ISO time with TZ>` (add `--dry-run` to review first). Run
`jstack heartbeat status` before scheduling anything: never install a
second one. The installer builds this prompt with the plan and log paths,
so the prompt cannot go stale when the plan changes; the mandate and the
plan live in `PLAN.md` / `LOG.md` (or the files the project maps those
roles to). A session-scoped cron is acceptable only for short supervised
windows; any window that must survive sleep, crash or terminal close needs
the durable heartbeat. Hold `jstack session start` while you work
interactively so ticks skip instead of colliding.

```
Heartbeat. Read the current mandate block and the "Now" section of the plan
(<plan file>) and the tail of the log (<log file>); they override anything
older, including this prompt. If this prompt is stale, say so once.
1. Cheap check: production health, the event you are waiting for, and
   background agents and jobs (finished, stuck, or died with uncommitted work).
2. If something finished or failed: handle it under the current mandate
   block, log it, and start the next planned step if it is due.
   A stop rule stops that item only. Never start unplanned heavy work.
3. If the mandate has expired: monitor and finish local work only; no merge,
   push or deploy until it is renewed.
4. If nothing changed: reply in one line. Do not repeat the status or the
   open question.
One heavy job per machine, behind the lock.
```
