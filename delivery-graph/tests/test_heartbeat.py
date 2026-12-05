"""Tests for heartbeat.py. All paths are temp dirs; nothing is installed for real."""

import contextlib
import datetime
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import heartbeat as hb  # noqa: E402
import jstack_cli as jc  # noqa: E402

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
UNTIL = "2026-12-12T10:00:00+01:00"

PLAN = """# Plan
```jstack-graph
{"version": 1, "questions": [], "tasks": []}
```
"""


class Runner:
    """Injected command runner: records calls, returns scripted results."""

    def __init__(self, results=None):
        self.calls, self.results = [], results or {}

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        for key, val in self.results.items():
            if key in " ".join(cmd):
                return val
        return (0, "")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.repo = os.path.join(self.tmp, "my-repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "-C", self.repo, "init", "-q"], check=True)
        self.plan = os.path.join(self.repo, "PLAN.md")
        with open(self.plan, "w") as fh:
            fh.write(PLAN)
        self.runner = Runner()
        self.now = NOW
        self.ctx = hb.Context(home=os.path.join(self.tmp, "home"), platform="darwin",
                              runner=self.runner, now=lambda: self.now, uid=501,
                              path_env="/usr/bin:/bin")

    def install(self, **kw):
        args = dict(plan=self.plan, repo=self.repo, every="30m", until=UNTIL, agent="claude",
                    caffeinate=False, dry_run=False)
        args.update(kw)
        return hb.install(self.ctx, **args)


class ParseTests(unittest.TestCase):
    def test_interval(self):
        self.assertEqual(hb.parse_interval("30m"), 1800)
        self.assertEqual(hb.parse_interval("2h"), 7200)
        self.assertEqual(hb.parse_interval("1d"), 86400)
        for bad in ("", "10", "5s", "abc", "0m"):
            with self.assertRaises(hb.HeartbeatError, msg=bad):
                hb.parse_interval(bad)

    def test_until_requires_timezone(self):
        self.assertEqual(hb.parse_until("2026-12-12T10:00:00+01:00").utcoffset(),
                         datetime.timedelta(hours=1))
        with self.assertRaises(hb.HeartbeatError):
            hb.parse_until("2026-12-12T10:00:00")
        with self.assertRaises(hb.HeartbeatError):
            hb.parse_until("soon")


class GenerationTests(Base):
    def test_plist_generation(self):
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        data = plistlib.loads(hb.render_plist(spec).encode())
        self.assertEqual(data["Label"], spec["label"])
        self.assertTrue(spec["label"].startswith("com.jstack.heartbeat.my-repo-"))
        self.assertEqual(data["StartInterval"], 1800)
        self.assertEqual(data["ProgramArguments"], [spec["wrapper"]])
        self.assertEqual(data["WorkingDirectory"], os.path.realpath(self.repo))
        self.assertEqual(list(data["EnvironmentVariables"]), ["PATH"])

    def test_systemd_generation(self):
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "codex", False)
        service, timer = hb.render_systemd(spec)
        self.assertIn("ExecStart=" + spec["wrapper"], service)
        self.assertIn("OnUnitActiveSec=1800s", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_agent_templates(self):
        cmds = {a: hb.agent_command(a, "P", expired=False) for a in hb.AGENTS}
        self.assertEqual(cmds["claude"][:3], ["claude", "-p", "P"])
        self.assertIn("--allowedTools", cmds["claude"])
        self.assertNotIn("--dangerously-skip-permissions", cmds["claude"])
        self.assertEqual(cmds["codex"][:4], ["codex", "exec", "-s", "workspace-write"])
        self.assertEqual(cmds["agy"][:3], ["agy", "--mode", "plan"])
        for expired in (False, True):
            for agent in hb.AGENTS:
                flat = " ".join(hb.agent_command(agent, "P", expired))
                self.assertNotIn("skip-permissions", flat)
                self.assertNotIn("bypass", flat)
        self.assertEqual(hb.agent_command("codex", "P", True)[2:4], ["-s", "read-only"])
        self.assertNotIn("Edit", hb.agent_command("claude", "P", True))
        self.assertNotIn("push", " ".join(hb.agent_command("claude", "P", False)))

    def test_prompt_expired_mentions_no_merge(self):
        text = hb.build_prompt("PLAN.md", "LOG.md", expired=True)
        self.assertIn("expired", text)
        self.assertIn("no merge", text.lower())


class InstallTests(Base):
    def test_dry_run_writes_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.install(dry_run=True)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("com.jstack.heartbeat.my-repo-", text)
        self.assertIn("StartInterval", text)
        self.assertIn("launchctl bootstrap gui/501", text)
        self.assertIn("--allowedTools", text)
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(os.path.exists(self.ctx.home))
        self.assertEqual(open(self.plan).read(), PLAN)

    def test_install_writes_files_and_records_graph(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.install(), 0)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        self.assertTrue(os.path.isfile(spec["plist_path"]))
        self.assertTrue(os.access(spec["wrapper"], os.X_OK))
        self.assertIn(["launchctl", "bootstrap", "gui/501", spec["plist_path"]], self.runner.calls)
        _, graph = jc.load_plan(self.plan)
        rec = graph["heartbeat"]
        self.assertEqual(rec["scheduler"], "launchd")
        self.assertEqual(rec["interval_seconds"], 1800)
        self.assertEqual(rec["until"], UNTIL)
        self.assertEqual(rec["wrapper"], spec["wrapper"])
        self.assertEqual(rec["id"], spec["label"])
        self.assertEqual(jc.validate(graph), [])
        cfg = json.load(open(os.path.join(spec["state_dir"], "heartbeat.json")))
        self.assertEqual(cfg["agent"], "claude")

    def test_install_twice_is_one_heartbeat(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
            n = len(self.runner.calls)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.install(), 0)
        self.assertIn("already installed", out.getvalue())
        self.assertEqual(len(self.runner.calls), n)

    def test_detects_installed_from_disk_without_graph_record(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        with open(self.plan, "w") as fh:
            fh.write(PLAN)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.install()
        self.assertIn("already installed", out.getvalue())

    def test_rejects_past_until_and_bad_agent(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install(until="2026-12-01T00:00:00+00:00")
            with self.assertRaises(hb.HeartbeatError):
                self.install(agent="gpt")

    def test_no_secrets_in_artifacts(self):
        with unittest.mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-SECRET"}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.install()
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        for root, _, files in os.walk(self.tmp):
            for name in files:
                path = os.path.join(root, name)
                if ".git" + os.sep in path:
                    continue
                self.assertNotIn("sk-SECRET", open(path, errors="ignore").read(), path)

    def test_uninstall(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
            self.assertEqual(hb.uninstall(self.ctx, self.plan, self.repo), 0)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        self.assertFalse(os.path.exists(spec["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + spec["label"]], self.runner.calls)
        _, graph = jc.load_plan(self.plan)
        self.assertNotIn("heartbeat", graph)

    def test_linux_install_uses_systemd_user(self):
        self.ctx.platform = "linux"
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        flat = [" ".join(c) for c in self.runner.calls]
        self.assertTrue(any(c.startswith("systemctl --user enable --now") for c in flat), flat)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        self.assertTrue(os.path.isfile(spec["timer_path"]))
        self.assertTrue(os.path.isfile(spec["service_path"]))


class StatusTests(Base):
    def test_status_not_installed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hb.status(self.ctx, self.plan, self.repo)
        self.assertIn("not installed", out.getvalue())

    def test_status_reports_last_run_and_next(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        with open(os.path.join(spec["state_dir"], "heartbeat.log"), "w") as fh:
            fh.write("2026-12-05T11:30:00+00:00 outcome=ok exit=0 sha=abc mode=active\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hb.status(self.ctx, self.plan, self.repo)
        text = out.getvalue()
        self.assertIn("installed: yes", text)
        self.assertIn("last run: 2026-12-05T11:30:00+00:00", text)
        self.assertIn("last exit: 0", text)
        self.assertIn("next fire: 2026-12-05T12:00:00+00:00", text)
        self.assertIn("outcome=ok", text)

    def test_graph_status_line(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        _, graph = jc.load_plan(self.plan)
        self.assertIn("heartbeat:", jc.render_status(graph))
        self.assertIn("launchd", jc.render_status(graph))


class RunTests(Base):
    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        self.spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        self.state = self.spec["state_dir"]
        self.agent_calls = []
        self.runner.results = {}

    def agent_runner(self, rc=0):
        def run(cmd, **kw):
            if cmd[0] == "git":
                return (0, "deadbeef")
            if cmd[0] in hb.AGENTS:
                self.agent_calls.append(cmd)
                return (rc, "")
            self.runner.calls.append(cmd)
            return (0, "")
        self.ctx.runner = run

    def log_lines(self):
        with open(os.path.join(self.state, "heartbeat.log")) as fh:
            return fh.read().splitlines()

    def test_run_logs_one_line_without_prompt(self):
        self.agent_runner()
        self.assertEqual(hb.run(self.ctx, self.state), 0)
        self.assertEqual(len(self.agent_calls), 1)
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("outcome=ok", lines[0])
        self.assertIn("sha=deadbeef", lines[0])
        self.assertNotIn("Heartbeat.", lines[0])
        self.assertFalse(os.path.exists(os.path.join(self.state, "run.lock")))

    def test_failed_agent_logged(self):
        self.agent_runner(rc=3)
        hb.run(self.ctx, self.state)
        self.assertIn("outcome=failed exit=3", self.log_lines()[0])

    def test_lock_contention_one_exits(self):
        started, release, results = threading.Event(), threading.Event(), []

        def slow(cmd, **kw):
            if cmd[0] in hb.AGENTS:
                self.agent_calls.append(cmd)
                started.set()
                release.wait(5)
            return (0, "sha")
        self.ctx.runner = slow
        first = threading.Thread(target=lambda: results.append(hb.run(self.ctx, self.state)))
        first.start()
        self.assertTrue(started.wait(5))
        hb.run(self.ctx, self.state)
        release.set()
        first.join(5)
        self.assertEqual(len(self.agent_calls), 1)
        self.assertTrue(any("skipped=run-active" in l for l in self.log_lines()))

    def test_stale_lock_dead_pid_recovered(self):
        lock = os.path.join(self.state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write("999999999")
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertEqual(len(self.agent_calls), 1)

    def test_stale_lock_by_age_recovered(self):
        lock = os.path.join(self.state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))  # alive pid, but lock is ancient
        old = NOW.timestamp() - 10 * 86400
        os.utime(lock, (old, old))
        os.utime(os.path.join(lock, "pid"), (old, old))
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertEqual(len(self.agent_calls), 1)

    def test_live_session_lock_skips(self):
        hb.session_start(self.ctx, self.plan, self.repo, pid=os.getpid())
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertEqual(self.agent_calls, [])
        self.assertIn("skipped=session-active", self.log_lines()[0])

    def test_stale_session_lock_ignored(self):
        hb.session_start(self.ctx, self.plan, self.repo, pid=os.getpid())
        self.now = NOW + datetime.timedelta(hours=3)  # > 2x interval
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertEqual(len(self.agent_calls), 1)

    def test_dead_pid_session_lock_ignored(self):
        hb.session_start(self.ctx, self.plan, self.repo, pid=999999999)
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertEqual(len(self.agent_calls), 1)

    def test_session_stop_and_status(self):
        hb.session_start(self.ctx, self.plan, self.repo, pid=os.getpid())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(hb.session_status(self.ctx, self.plan, self.repo), 0)
        self.assertIn("active", out.getvalue())
        hb.session_stop(self.ctx, self.plan, self.repo)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(hb.session_status(self.ctx, self.plan, self.repo), 1)
        self.assertIn("no active session", out.getvalue())

    def test_expired_runs_monitor_only_then_self_uninstalls(self):
        self.now = datetime.datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        self.agent_runner()
        hb.run(self.ctx, self.state)
        flat = " ".join(self.agent_calls[0])
        self.assertIn("expired", flat)
        self.assertNotIn("Edit", self.agent_calls[0])
        self.assertIn("mode=expired", self.log_lines()[0])
        self.assertFalse(os.path.exists(self.spec["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec["label"]],
                      self.runner.calls)

    def test_not_expired_does_not_uninstall(self):
        self.agent_runner()
        hb.run(self.ctx, self.state)
        self.assertTrue(os.path.exists(self.spec["plist_path"]))

    def test_missing_agent_binary_logged(self):
        def run(cmd, **kw):
            if cmd[0] in hb.AGENTS:
                raise FileNotFoundError(cmd[0])
            return (0, "sha")
        self.ctx.runner = run
        hb.run(self.ctx, self.state)
        self.assertIn("outcome=error", self.log_lines()[0])

    def test_wrapper_script_is_posix_sh_and_shell_valid(self):
        text = open(self.spec["wrapper"]).read()
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertIn("heartbeat run", text)
        self.assertNotIn("caffeinate", text)
        subprocess.run(["sh", "-n", self.spec["wrapper"]], check=True)

    def test_caffeinate_opt_in(self):
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", True)
        self.assertIn("caffeinate -i", hb.render_wrapper(spec))


if __name__ == "__main__":
    unittest.main()
