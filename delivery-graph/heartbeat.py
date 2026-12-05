"""Durable heartbeats for jstack: `jstack heartbeat ...` and `jstack session ...`.

A heartbeat is an OS-scheduler job (launchd on macOS, a systemd user timer
on Linux) that wakes a headless agent on an interval with the HEARTBEAT.md
prompt. It survives terminal close, crash and sleep, unlike a session cron.

Layout (one heartbeat per repo, keyed by a slug):
  <home>/.local/share/jstack/heartbeat/<slug>/
      heartbeat.json   config (no secrets, no prompt body)
      wrapper.sh       tiny POSIX sh the scheduler runs; it execs `run`
      heartbeat.log    one line per tick: timestamp, outcome, SHA
      last-run.out     stdout/stderr of the latest agent run
      run.lock/        atomic-mkdir lock; holds a `pid` file
      session.lock/    coordinator session lock; holds `info.json`
  macOS: <home>/Library/LaunchAgents/<label>.plist
  Linux: <home>/.config/systemd/user/<label>.{service,timer}

The graph's top-level "heartbeat" object records id, scheduler, interval,
expiry and wrapper path, so `jstack status` shows it and a resumed session
never installs a second one. Python 3.10+ standard library only. Nothing
here installs anything unless an operator runs `heartbeat install` without
--dry-run. Credentials are never written: the agent reads its own.
"""

import datetime
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time

AGENTS = ("claude", "codex", "agy")
LABEL_PREFIX = "com.jstack.heartbeat."
MIN_INTERVAL = 60


class HeartbeatError(Exception):
    pass


# --------------------------------------------------------------------------
# Context (everything the OS touches is injectable)
# --------------------------------------------------------------------------

def default_runner(cmd, **kw):
    proc = subprocess.run(cmd, capture_output=True, text=True, **kw)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


class Context:
    def __init__(self, home=None, platform=None, runner=None, now=None, uid=None, path_env=None):
        self.home = home or os.path.expanduser("~")
        self.platform = platform or sys.platform
        self.runner = runner or default_runner
        self.now = now or _utcnow
        self.uid = os.getuid() if uid is None else uid
        self.path_env = path_env if path_env is not None else os.environ.get("PATH", "/usr/bin:/bin")

    @property
    def scheduler(self):
        return "launchd" if self.platform == "darwin" else "systemd"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def parse_interval(text):
    match = re.fullmatch(r"(\d+)([mhd])", text or "")
    if not match or int(match.group(1)) == 0:
        raise HeartbeatError("bad --every %r: use <n>m, <n>h or <n>d (e.g. 30m)" % text)
    seconds = int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds < MIN_INTERVAL:
        raise HeartbeatError("--every must be at least %ds" % MIN_INTERVAL)
    return seconds


def parse_until(text):
    try:
        when = datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise HeartbeatError("bad --until %r: want an ISO time with a UTC offset" % text)
    if when.tzinfo is None:
        raise HeartbeatError("--until %r has no timezone; add an offset such as +01:00 or Z" % text)
    return when


# --------------------------------------------------------------------------
# Agent command templates (data, visible in --dry-run)
# --------------------------------------------------------------------------

CLAUDE_ACTIVE_TOOLS = ["Read", "Glob", "Grep", "Edit", "Write",
                       "Bash(git status:*)", "Bash(git log:*)", "Bash(git diff:*)",
                       "Bash(git add:*)", "Bash(git commit:*)", "Bash(git worktree:*)",
                       "Bash(jstack:*)", "Bash(sh run_tests.sh:*)"]
CLAUDE_EXPIRED_TOOLS = ["Read", "Glob", "Grep",
                        "Bash(git status:*)", "Bash(git log:*)", "Bash(git diff:*)",
                        "Bash(jstack status:*)", "Bash(jstack heartbeat status:*)"]


def agent_command(agent, prompt, expired):
    """Exact argv for one headless run. Never a skip-permissions flag."""
    if agent == "claude":
        tools = CLAUDE_EXPIRED_TOOLS if expired else CLAUDE_ACTIVE_TOOLS
        return ["claude", "-p", prompt, "--allowedTools"] + tools
    if agent == "codex":
        return ["codex", "exec", "-s", "read-only" if expired else "workspace-write", prompt]
    if agent == "agy":
        # plan mode only: agy write mode escaped its sandbox in a probe.
        return ["agy", "--mode", "plan", prompt]
    raise HeartbeatError("unknown agent %r (want one of %s)" % (agent, ", ".join(AGENTS)))


def build_prompt(plan, log, expired):
    text = ("Heartbeat. Read the current mandate block and the \"Now\" section of the plan (%s) "
            "and the tail of the log (%s); they override anything older, including this prompt. "
            "Follow delegated-autonomy templates/HEARTBEAT.md: one cheap check, handle what "
            "finished or failed under the mandate, never start unplanned heavy work, reply in "
            "one line if nothing changed. Run `jstack heartbeat status` before scheduling "
            "anything; never install a second heartbeat." % (plan, log))
    if expired:
        text += (" The mandate has expired: monitor and report only. Do not merge, push, "
                 "deploy or edit files; no merge until the operator renews it.")
    return text


# --------------------------------------------------------------------------
# Spec (paths, label) and rendered artifacts
# --------------------------------------------------------------------------

def slug_for(repo):
    real = os.path.realpath(repo)
    base = re.sub(r"[^a-z0-9]+", "-", os.path.basename(real).lower()).strip("-") or "repo"
    return "%s-%s" % (base, hashlib.sha1(real.encode()).hexdigest()[:8])


def state_dir_for(ctx, repo):
    return os.path.join(ctx.home, ".local", "share", "jstack", "heartbeat", slug_for(repo))


def build_spec(ctx, plan, repo, interval, until, agent, caffeinate, log=None):
    slug = slug_for(repo)
    state = state_dir_for(ctx, repo)
    label = LABEL_PREFIX + slug
    plan = os.path.abspath(plan)
    return {
        "id": label, "label": label, "slug": slug, "scheduler": ctx.scheduler,
        "repo": os.path.realpath(repo), "plan": plan,
        "log": log or os.path.join(os.path.dirname(plan), "LOG.md"),
        "interval_seconds": interval, "until": until, "agent": agent,
        "caffeinate": bool(caffeinate), "state_dir": state,
        "wrapper": os.path.join(state, "wrapper.sh"),
        "config_path": os.path.join(state, "heartbeat.json"),
        "plist_path": os.path.join(ctx.home, "Library", "LaunchAgents", label + ".plist"),
        "service_path": os.path.join(ctx.home, ".config", "systemd", "user", label + ".service"),
        "timer_path": os.path.join(ctx.home, ".config", "systemd", "user", label + ".timer"),
        "path_env": ctx.path_env,
    }


def _xml(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_plist(spec):
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>%(label)s</string>
  <key>ProgramArguments</key>
  <array><string>%(wrapper)s</string></array>
  <key>StartInterval</key><integer>%(interval)d</integer>
  <key>RunAtLoad</key><false/>
  <key>WorkingDirectory</key><string>%(repo)s</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>%(path)s</string></dict>
  <key>StandardOutPath</key><string>%(state)s/launchd.out</string>
  <key>StandardErrorPath</key><string>%(state)s/launchd.out</string>
</dict>
</plist>
""" % {"label": _xml(spec["label"]), "wrapper": _xml(spec["wrapper"]),
       "interval": spec["interval_seconds"], "repo": _xml(spec["repo"]),
       "path": _xml(spec["path_env"]), "state": _xml(spec["state_dir"])}


def render_systemd(spec):
    service = ("[Unit]\nDescription=jstack heartbeat (%(label)s)\n\n[Service]\nType=oneshot\n"
               "WorkingDirectory=%(repo)s\nEnvironment=PATH=%(path)s\nExecStart=%(wrapper)s\n"
               % {"label": spec["label"], "repo": spec["repo"], "path": spec["path_env"],
                  "wrapper": spec["wrapper"]})
    timer = ("[Unit]\nDescription=jstack heartbeat timer (%(label)s)\n\n[Timer]\n"
             "OnActiveSec=%(n)ds\nOnUnitActiveSec=%(n)ds\n\n[Install]\nWantedBy=timers.target\n"
             % {"label": spec["label"], "n": spec["interval_seconds"]})
    return service, timer


def render_wrapper(spec):
    cli = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jstack_cli.py")
    prefix = "caffeinate -i " if spec["caffeinate"] and spec["scheduler"] == "launchd" else ""
    return ("#!/bin/sh\n# Generated by `jstack heartbeat install`. Safe to delete via "
            "`jstack heartbeat uninstall`.\ncd %s || exit 1\nexec %s%s %s heartbeat run "
            "--state-dir %s\n"
            % (shlex.quote(spec["repo"]), prefix, shlex.quote(sys.executable),
               shlex.quote(cli), shlex.quote(spec["state_dir"])))


def config_of(spec):
    keys = ("id", "label", "slug", "scheduler", "repo", "plan", "log", "interval_seconds",
            "until", "agent", "caffeinate", "state_dir", "wrapper", "plist_path",
            "service_path", "timer_path")
    return {k: spec[k] for k in keys}


def scheduler_commands(ctx, spec):
    """(install, uninstall) argv lists for the active scheduler."""
    if ctx.scheduler == "launchd":
        return ([["launchctl", "bootstrap", "gui/%d" % ctx.uid, spec["plist_path"]]],
                [["launchctl", "bootout", "gui/%d/%s" % (ctx.uid, spec["label"])]])
    timer = os.path.basename(spec["timer_path"])
    return ([["systemctl", "--user", "daemon-reload"],
             ["systemctl", "--user", "enable", "--now", timer]],
            [["systemctl", "--user", "disable", "--now", timer]])


# --------------------------------------------------------------------------
# Graph record
# --------------------------------------------------------------------------

def _jc():
    import jstack_cli
    return jstack_cli


def _record_of(spec):
    return {"id": spec["id"], "scheduler": spec["scheduler"],
            "interval": "%ds" % spec["interval_seconds"],
            "interval_seconds": spec["interval_seconds"], "until": spec["until"],
            "wrapper": spec["wrapper"], "agent": spec["agent"], "state_dir": spec["state_dir"]}


def _update_graph(plan, mutate):
    jc = _jc()
    with jc.plan_lock(plan):
        text, graph = jc.load_plan(plan)
        mutate(graph)
        jc.save_plan(plan, text, graph)


def _is_installed(ctx, spec):
    paths = [spec["plist_path"]] if ctx.scheduler == "launchd" else [spec["timer_path"]]
    return all(os.path.exists(p) for p in paths)


# --------------------------------------------------------------------------
# install / uninstall / status
# --------------------------------------------------------------------------

def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _print_dry_run(ctx, spec):
    install_cmds, uninstall_cmds = scheduler_commands(ctx, spec)
    prompt = build_prompt(spec["plan"], spec["log"], False)
    print("# dry run: nothing is written or installed")
    print("scheduler: %s   label: %s   every: %ds   until: %s"
          % (spec["scheduler"], spec["label"], spec["interval_seconds"], spec["until"]))
    print("\n## %s" % (spec["plist_path"] if ctx.scheduler == "launchd" else spec["timer_path"]))
    if ctx.scheduler == "launchd":
        print(render_plist(spec))
    else:
        service, timer = render_systemd(spec)
        print("# %s\n%s\n# %s\n%s" % (spec["service_path"], service, spec["timer_path"], timer))
    print("## %s (mode 755)\n%s" % (spec["wrapper"], render_wrapper(spec)))
    print("## %s\n%s\n" % (spec["config_path"], json.dumps(config_of(spec), indent=2)))
    print("## agent command, before --until:\n%s\n" % shlex.join(agent_command(spec["agent"], prompt, False)))
    print("## agent command, after --until (monitor only, then self-uninstall):\n%s\n"
          % shlex.join(agent_command(spec["agent"], build_prompt(spec["plan"], spec["log"], True), True)))
    print("## scheduler commands on install")
    for cmd in install_cmds:
        print("  " + shlex.join(cmd))
    print("## scheduler commands on uninstall")
    for cmd in uninstall_cmds:
        print("  " + shlex.join(cmd))


def install(ctx, plan, repo, every, until, agent, caffeinate, dry_run, log=None):
    interval = parse_interval(every)
    when = parse_until(until)
    if agent not in AGENTS:
        raise HeartbeatError("unknown agent %r (want one of %s)" % (agent, ", ".join(AGENTS)))
    if when <= ctx.now():
        raise HeartbeatError("--until %s is already in the past" % until)
    _jc().load_plan(plan)  # the plan must exist and hold a graph block
    spec = build_spec(ctx, plan, repo, interval, until, agent, caffeinate, log)
    if dry_run:
        _print_dry_run(ctx, spec)
        return 0
    if _is_installed(ctx, spec):
        print("already installed: %s (run `jstack heartbeat status`; uninstall to change it)"
              % spec["label"])
        try:
            with open(spec["config_path"], encoding="utf-8") as fh:
                old = json.load(fh)
            spec_old = dict(spec, **{k: old[k] for k in ("interval_seconds", "until", "agent")
                                     if k in old})
            _update_graph(plan, lambda g: g.setdefault("heartbeat", _record_of(spec_old)))
        except (OSError, ValueError, _jc().PlanError):
            pass
        return 0
    os.makedirs(spec["state_dir"], exist_ok=True)
    _write(spec["config_path"], json.dumps(config_of(spec), indent=2) + "\n")
    _write(spec["wrapper"], render_wrapper(spec), 0o755)
    if ctx.scheduler == "launchd":
        _write(spec["plist_path"], render_plist(spec))
    else:
        service, timer = render_systemd(spec)
        _write(spec["service_path"], service)
        _write(spec["timer_path"], timer)
    install_cmds, _ = scheduler_commands(ctx, spec)
    for cmd in install_cmds:
        rc, out = ctx.runner(cmd)
        if rc != 0:
            raise HeartbeatError("%s failed (rc=%s): %s" % (shlex.join(cmd), rc, out.strip()))
    _update_graph(plan, lambda g: g.__setitem__("heartbeat", _record_of(spec)))
    print("installed %s (every %ds until %s); wrapper %s" % (spec["label"], interval, until, spec["wrapper"]))
    return 0


def _remove_job(ctx, spec):
    """Remove files first, then ask the scheduler to stop the job (last, so a
    self-uninstalling run finishes its bookkeeping before it may be signalled)."""
    _, uninstall_cmds = scheduler_commands(ctx, spec)
    paths = [spec["plist_path"]] if ctx.scheduler == "launchd" else \
        [spec["service_path"], spec["timer_path"]]
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass
    for cmd in uninstall_cmds:
        ctx.runner(cmd)


def uninstall(ctx, plan, repo):
    spec = build_spec(ctx, plan, repo, MIN_INTERVAL, "", "claude", False)
    was = _is_installed(ctx, spec)
    _remove_job(ctx, spec)
    try:
        _update_graph(plan, lambda g: g.pop("heartbeat", None))
    except _jc().PlanError:
        pass
    print("uninstalled %s" % spec["label"] if was else "no heartbeat was installed (%s)" % spec["label"])
    return 0


def _read_log_tail(state):
    try:
        with open(os.path.join(state, "heartbeat.log"), encoding="utf-8") as fh:
            lines = [l.rstrip("\n") for l in fh if l.strip()]
    except OSError:
        return []
    return lines


def _load_config(state):
    try:
        with open(os.path.join(state, "heartbeat.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def status(ctx, plan, repo):
    spec = build_spec(ctx, plan, repo, MIN_INTERVAL, "", "claude", False)
    if not _is_installed(ctx, spec):
        print("heartbeat: not installed (%s)" % spec["label"])
        return 1
    cfg = _load_config(spec["state_dir"]) or {}
    interval = cfg.get("interval_seconds", MIN_INTERVAL)
    until = cfg.get("until", "?")
    print("heartbeat: %s" % spec["label"])
    print("installed: yes (%s)" % spec["scheduler"])
    rc = ctx.runner(scheduler_status_cmd(ctx, spec))[0]
    print("loaded in scheduler: %s" % ("yes" if rc == 0 else "no"))
    print("every: %ds   until: %s%s" % (interval, until, _expired_note(ctx, until)))
    lines = _read_log_tail(spec["state_dir"])
    if not lines:
        print("last run: none yet\nlast exit: -\nnext fire: within %ds" % interval)
        return 0
    last = lines[-1]
    stamp = last.split(" ", 1)[0]
    exits = [m.group(1) for l in lines for m in [re.search(r"\bexit=(\S+)", l)] if m]
    print("last run: %s" % stamp)
    print("last exit: %s" % (exits[-1] if exits else "-"))
    try:
        nxt = datetime.datetime.fromisoformat(stamp) + datetime.timedelta(seconds=interval)
        print("next fire: %s" % nxt.isoformat())
    except ValueError:
        print("next fire: within %ds" % interval)
    print("last log line: %s" % last)
    return 0


def scheduler_status_cmd(ctx, spec):
    if ctx.scheduler == "launchd":
        return ["launchctl", "print", "gui/%d/%s" % (ctx.uid, spec["label"])]
    return ["systemctl", "--user", "is-active", os.path.basename(spec["timer_path"])]


def _expired_note(ctx, until):
    try:
        return "  (EXPIRED)" if parse_until(until) <= ctx.now() else ""
    except HeartbeatError:
        return ""


def graph_line(graph):
    """One line for `jstack status`, or None."""
    rec = graph.get("heartbeat")
    if not isinstance(rec, dict):
        return None
    return ("heartbeat: %s via %s every %ss until %s (wrapper %s)"
            % (rec.get("id"), rec.get("scheduler"), rec.get("interval_seconds"),
               rec.get("until"), rec.get("wrapper")))


# --------------------------------------------------------------------------
# Locks
# --------------------------------------------------------------------------

def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OverflowError):
        return True if not isinstance(pid, str) or pid.isdigit() else False
    except OSError:
        return False
    return True


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def acquire_run_lock(ctx, state, stale_after):
    """Atomic mkdir lock. True if acquired. Stale = dead pid or older than stale_after."""
    lock = os.path.join(state, "run.lock")
    for _ in range(2):
        try:
            os.mkdir(lock)
        except FileExistsError:
            pid = _read(os.path.join(lock, "pid"))
            try:
                age = ctx.now().timestamp() - os.stat(lock).st_mtime
            except OSError:
                continue  # vanished between mkdir and stat: retry
            dead = bool(pid) and not _pid_alive(pid)
            if not (dead or age > stale_after):
                return False
            grave = "%s.stale.%d.%d" % (lock, os.getpid(), time.monotonic_ns())
            try:
                os.rename(lock, grave)  # only one recoverer wins the rename
            except OSError:
                continue
            _rmtree(grave)
            continue
        with open(os.path.join(lock, "pid"), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    return False


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def release_run_lock(state):
    _rmtree(os.path.join(state, "run.lock"))


def _session_dir(ctx, repo):
    return os.path.join(state_dir_for(ctx, repo), "session.lock")


def session_live(ctx, state):
    """(live, info) for the coordinator session lock under `state`."""
    raw = _read(os.path.join(state, "session.lock", "info.json"))
    if not raw:
        return False, None
    try:
        info = json.loads(raw)
        stamp = datetime.datetime.fromisoformat(info["ts"])
        ttl = float(info.get("ttl_seconds", 3600))
    except (ValueError, KeyError, TypeError):
        return False, None
    if (ctx.now() - stamp).total_seconds() > ttl:
        return False, info
    pid = info.get("pid")
    if pid is not None and info.get("host") == socket.gethostname() and not _pid_alive(pid):
        return False, info
    return True, info


def session_start(ctx, plan, repo, pid=None, ttl=None):
    state = state_dir_for(ctx, repo)
    live, info = session_live(ctx, state)
    if live and info.get("pid") != pid:
        raise HeartbeatError("another coordinator session holds the lock (pid %s since %s)"
                             % (info.get("pid"), info.get("ts")))
    if ttl is None:
        cfg = _load_config(state)
        ttl = 2 * cfg["interval_seconds"] if cfg else 3600
    path = os.path.join(state, "session.lock")
    os.makedirs(path, exist_ok=True)
    _write(os.path.join(path, "info.json"),
           json.dumps({"pid": pid, "host": socket.gethostname(), "ts": ctx.now().isoformat(),
                       "ttl_seconds": ttl}) + "\n", 0o600)
    return 0


def session_stop(ctx, plan, repo):
    _rmtree(_session_dir(ctx, repo))
    return 0


def session_status(ctx, plan, repo):
    live, info = session_live(ctx, state_dir_for(ctx, repo))
    if live:
        print("session: active (pid %s, host %s, refreshed %s, ttl %ss)"
              % (info.get("pid"), info.get("host"), info.get("ts"), info.get("ttl_seconds")))
        return 0
    print("session: no active session" + (" (stale lock present)" if info else ""))
    return 1


# --------------------------------------------------------------------------
# The tick (what the wrapper execs)
# --------------------------------------------------------------------------

def _log(ctx, state, **fields):
    line = " ".join(["%s" % ctx.now().isoformat()] + ["%s=%s" % kv for kv in fields.items()])
    with open(os.path.join(state, "heartbeat.log"), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _head_sha(ctx, repo):
    try:
        rc, out = ctx.runner(["git", "-C", repo, "rev-parse", "HEAD"])
    except OSError:
        return "unknown"
    return out.strip() if rc == 0 and out.strip() else "unknown"


def run(ctx, state):
    cfg = _load_config(state)
    if cfg is None:
        print("error: no heartbeat.json in %s" % state)
        return 1
    interval = cfg["interval_seconds"]
    expired = parse_until(cfg["until"]) <= ctx.now()
    mode = "expired" if expired else "active"
    sha = _head_sha(ctx, cfg["repo"])
    live, _ = session_live(ctx, state)
    if live:
        _log(ctx, state, outcome="skipped", skipped="session-active", sha=sha, mode=mode)
        return 0
    if not acquire_run_lock(ctx, state, stale_after=2 * interval + 60):
        _log(ctx, state, outcome="skipped", skipped="run-active", sha=sha, mode=mode)
        return 0
    try:
        prompt = build_prompt(cfg["plan"], cfg["log"], expired)
        cmd = agent_command(cfg["agent"], prompt, expired)
        try:
            rc, out = ctx.runner(cmd, cwd=cfg["repo"], timeout=max(interval, 300))
            outcome = "ok" if rc == 0 else "failed"
        except FileNotFoundError:
            rc, out, outcome = 127, "agent not found on PATH", "error"
        except subprocess.TimeoutExpired:
            rc, out, outcome = 124, "timed out", "error"
        try:
            _write(os.path.join(state, "last-run.out"), out or "", 0o600)
        except OSError:
            pass
        _log(ctx, state, outcome=outcome, exit=rc, sha=_head_sha(ctx, cfg["repo"]), mode=mode)
    finally:
        release_run_lock(state)
    if expired:
        spec = build_spec(ctx, cfg["plan"], cfg["repo"], interval, cfg["until"], cfg["agent"],
                          cfg.get("caffeinate", False), cfg["log"])
        try:
            _update_graph(cfg["plan"], lambda g: g.pop("heartbeat", None))
        except Exception:
            pass
        _remove_job(ctx, spec)  # bootout/disable last
    return 0


# --------------------------------------------------------------------------
# CLI glue
# --------------------------------------------------------------------------

def add_parsers(sub):
    hb = sub.add_parser("heartbeat", help="durable OS-scheduler heartbeat (launchd/systemd)")
    hsub = hb.add_subparsers(dest="hb_command", required=True)
    ins = hsub.add_parser("install", help="install the heartbeat (idempotent)")
    ins.add_argument("--every", required=True, help="interval, e.g. 30m, 1h")
    ins.add_argument("--until", required=True, help="ISO time with timezone, e.g. 2026-12-12T10:00:00+01:00")
    ins.add_argument("--agent", default="claude", choices=AGENTS)
    ins.add_argument("--log", default=None, help="log file the prompt points to (default LOG.md beside the plan)")
    ins.add_argument("--caffeinate", action="store_true", help="macOS: keep awake during each run")
    ins.add_argument("--dry-run", action="store_true", help="print plist/unit and commands only")
    hsub.add_parser("status", help="installed?, next fire, last run, last exit, last log line")
    hsub.add_parser("uninstall", help="remove the heartbeat")
    run_p = hsub.add_parser("run", help="one tick (called by the wrapper)")
    run_p.add_argument("--state-dir", required=True)
    se = sub.add_parser("session", help="coordinator session lock the heartbeat respects")
    ssub = se.add_subparsers(dest="session_command", required=True)
    st = ssub.add_parser("start", help="take or refresh the lock (call again to refresh)")
    st.add_argument("--pid", type=int, default=None, help="coordinator pid (default: TTL only)")
    st.add_argument("--ttl", type=int, default=None, help="seconds (default 2x heartbeat interval)")
    ssub.add_parser("stop")
    ssub.add_parser("status")


def dispatch(args, repo):
    ctx = default_context()
    try:
        if args.command == "session":
            fn = {"start": lambda: session_start(ctx, args.plan, repo, args.pid, args.ttl),
                  "stop": lambda: session_stop(ctx, args.plan, repo),
                  "status": lambda: session_status(ctx, args.plan, repo)}[args.session_command]
            return fn()
        if args.hb_command == "run":
            return run(ctx, args.state_dir)
        if args.hb_command == "install":
            return install(ctx, args.plan, repo, args.every, args.until, args.agent,
                           args.caffeinate, args.dry_run, args.log)
        if args.hb_command == "uninstall":
            return uninstall(ctx, args.plan, repo)
        return status(ctx, args.plan, repo)
    except (HeartbeatError, _jc().PlanError) as exc:
        print("error: %s" % exc)
        return 1


def default_context():
    return Context()
