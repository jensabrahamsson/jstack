"""Tests for heartbeat.py. All paths are temp dirs; nothing is installed for real."""

import contextlib
import datetime
import io
import json
import os
import plistlib
import socket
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
                              path_env="/usr/bin:/bin",
                              which=lambda name: "/usr/bin/" + name)

    def install(self, **kw):
        args = dict(plan=self.plan, repo=self.repo, every="30m", until=UNTIL, agent="claude",
                    caffeinate=False, dry_run=False,
                    allow_unenforced=False)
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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        self.assertEqual(cmds["codex"][:4], ["codex", "exec", "-s", "read-only"])
        self.assertEqual(cmds["agy"], ["agy", "--mode", "plan", "-p", "P"])
        self.assertNotIn("Edit(./**)", cmds["claude"])
        for expired in (False, True):
            for agent in hb.AGENTS:
                flat = " ".join(hb.agent_command(agent, "P", expired))
                self.assertNotIn("skip-permissions", flat)
                self.assertNotIn("bypass", flat)
        self.assertEqual(hb.agent_command("codex", "P", True)[2:4], ["-s", "read-only"])
        self.assertNotIn("Edit", hb.agent_command("claude", "P", True))

    def claude(self, expired):
        cmd = hb.agent_command("claude", "P", expired, cli="/opt/j/jstack_cli.py",
                               python="/usr/bin/python3", plan="/r/PLAN.md", state_dir="/s/state",
                               log="/r/LOG.md")
        i = cmd.index("--allowedTools")
        j = cmd.index("--disallowedTools") if "--disallowedTools" in cmd else len(cmd)
        return cmd, cmd[i + 1:j], cmd[j + 1:]

    def test_claude_permission_boundary(self):
        for expired in (False, True):
            cmd, allowed, denied = self.claude(expired)
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
            self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user")
            self.assertFalse([a for a in allowed if "run_tests" in a or a.startswith("Bash(jstack")])
            self.assertFalse([a for a in allowed if "install" in a or "session start" in a
                              or "uninstall" in a or "worktree" in a or "push" in a])
        _, allowed, denied = self.claude(False)
        for rule in ("Bash(git push:*)", "Bash(git merge:*)", "Bash(git reset:*)", "Bash(git clean:*)",
                     "Bash(git rebase:*)", "Bash(git stash:*)", "Bash(git config:*)",
                     "Bash(git * --output*)", "Bash(git commit:*)",
                     "Edit(**/.git/**)", "Edit(**/.claude/**)", "Edit(**/run_tests.sh)",
                     "Edit(//s/state/**)"):
            self.assertIn(rule, denied)
        self.assertFalse([d for d in denied if d.startswith("Write(")])
        self.assertNotIn("Edit(./**)", allowed)
        self.assertEqual([a for a in allowed if a.startswith("Edit")], ["Edit(//r/LOG.md)"])
        self.assertIn("Edit(//r/PLAN.md)", denied)
        self.assertNotIn("Edit", allowed)
        self.assertNotIn("Write", allowed)
        self.assertFalse([a for a in allowed if a.startswith("Bash(git")])
        cmd, _, _ = self.claude(False)
        self.assertEqual(cmd[cmd.index("--settings") + 1], "/s/state/settings.json")
        _, allowed, _ = self.claude(True)
        self.assertFalse([a for a in allowed if a.startswith("Edit") or a.startswith("Bash(git")])

    def test_jstack_rules_are_absolute_and_read_only(self):
        _, allowed, _ = self.claude(False)
        pre = "/usr/bin/python3 /opt/j/jstack_cli.py --plan /r/PLAN.md"
        got = sorted(a for a in allowed if a.startswith("Bash(" + pre))
        self.assertEqual(got, sorted(["Bash(%s status)" % pre] + [
            "Bash(%s %s:*)" % (pre, sub) for sub in
            ("ready", "validate", "check", "heartbeat status", "session status")]))

    def test_prompt_uses_absolute_jstack(self):
        text = hb.build_prompt("P", "L", False, "/usr/bin/python3 /opt/j/jstack_cli.py --plan P")
        self.assertIn("/opt/j/jstack_cli.py --plan P status", text)
        self.assertNotIn("`jstack ", text)

    def test_z_suffix_and_naive(self):
        self.assertEqual(hb.parse_until("2026-12-12T10:00:00Z").utcoffset(), datetime.timedelta(0))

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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        self.assertEqual(self.runner.calls[n:], [hb.loaded_query(hb.build_spec(
            self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
            agent_bin="/usr/bin/claude"))])  # verify only

    def test_same_config_reinstall_repins_stale_code(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
        pinned = os.path.join(os.path.dirname(spec["cli"]), "jstack_cli.py")
        os.chmod(os.path.dirname(pinned), 0o755)
        os.chmod(pinned, 0o644)
        with open(pinned, "a", encoding="utf-8") as fh:
            fh.write("# stale\n")
        os.chmod(pinned, 0o444)
        os.chmod(os.path.dirname(pinned), 0o555)
        self.assertFalse(hb._pinned_is_current(spec))
        n = len(self.runner.calls)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        self.assertIn("pinned code updated", out.getvalue())
        self.assertTrue(hb._pinned_is_current(spec))
        self.assertEqual(self.runner.calls[n:], [hb.loaded_query(spec)])  # verify only, no reload
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.install()
        self.assertIn("nothing changed", out.getvalue())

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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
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
        self.spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False, agent_bin="/usr/bin/claude")
        self.state = self.spec["state_dir"]
        self.agent_calls = []
        self.runner.results = {}

    def agent_runner(self, rc=0):
        def run(cmd, **kw):
            if cmd[0] == "git":
                return (0, "deadbeef")
            if os.path.basename(cmd[0]) in hb.AGENTS:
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
            if os.path.basename(cmd[0]) in hb.AGENTS:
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
        self.assertFalse([a for a in self.agent_calls[0] if a.startswith("Edit")])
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
            if os.path.basename(cmd[0]) in hb.AGENTS:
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


class RepairTests(Base):
    def quiet_install(self, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.install(**kw)

    def spec(self, **kw):
        return hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")

    def test_documented_command_line_exactly(self):
        out = io.StringIO()
        argv = ["heartbeat", "install", "--plan", self.plan, "--every", "30m", "--until", UNTIL,
                "--dry-run"]
        with unittest.mock.patch.object(hb, "default_context", return_value=self.ctx), \
                contextlib.redirect_stdout(out):
            self.assertEqual(jc.main(argv), 0)
        self.assertIn("StartInterval", out.getvalue())
        with unittest.mock.patch.object(hb, "default_context", return_value=self.ctx), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(jc.main(["session", "status", "--plan", self.plan]), 1)

    def test_wrapper_self_uninstalls_without_repo(self):
        self.quiet_install()
        spec = self.spec()
        text = open(spec["wrapper"]).read()
        self.assertLess(text.index("date +%s"), text.index("cd "))
        self.assertIn("launchctl bootout gui/501/" + spec["label"], text)
        # execute it for real with a past expiry, missing repo, fake launchctl/rm targets
        fake = dict(spec, until_epoch=1, repo=os.path.join(self.tmp, "gone"),
                    plist_path=os.path.join(self.tmp, "x.plist"))
        open(fake["plist_path"], "w").close()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        marker = os.path.join(self.tmp, "called")
        with open(os.path.join(bindir, "launchctl"), "w") as fh:
            fh.write("#!/bin/sh\necho \"$@\" > %s\n" % marker)
        os.chmod(os.path.join(bindir, "launchctl"), 0o755)
        path = os.path.join(self.tmp, "w.sh")
        open(path, "w").write(hb.render_wrapper(fake))
        env = dict(os.environ, PATH=bindir + ":/usr/bin:/bin")
        self.assertEqual(subprocess.run(["sh", path], env=env).returncode, 0)
        self.assertFalse(os.path.exists(fake["plist_path"]))
        self.assertIn("bootout", open(marker).read())

    def test_failed_bootstrap_rolls_back(self):
        self.runner.results = {"bootstrap": (5, "boom")}
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.runner.results = {}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.install()
        self.assertIn("installed ", out.getvalue())
        self.assertNotIn("already", out.getvalue())

    def test_runner_exception_during_bootstrap_rolls_back_and_retry_bootstraps(self):
        def raising(cmd, **kw):
            if "bootstrap" in cmd or "enable" in cmd:
                raise FileNotFoundError(cmd[0])
            self.runner.calls.append(list(cmd))
            return (0, "")
        self.ctx.runner = raising
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.ctx.runner = self.runner
        self.runner.calls.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        self.assertNotIn("already installed", out.getvalue())
        self.assertIn(["launchctl", "bootstrap", "gui/501", self.spec()["plist_path"]],
                      self.runner.calls)

    def test_update_graph_attribute_error_rolls_back(self):
        # tasks=['bad'] + status markers: save_plan -> render_status raises
        # AttributeError (str has no .get) after the job was bootstrapped.
        graph = {"version": 1, "questions": [], "tasks": ["bad"]}
        text = ("# Plan\n```jstack-graph\n%s\n```\n%s\nold\n%s\n"
                % (json.dumps(graph), jc.VIEW_START, jc.VIEW_END))
        with open(self.plan, "w") as fh:
            fh.write(text)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(AttributeError):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec()["label"]],
                      self.runner.calls)

    def test_reinstall_with_new_until_updates(self):
        self.quiet_install()
        new = "2026-12-20T10:00:00+01:00"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.install(until=new)
        self.assertIn("updating", out.getvalue())
        cfg = json.load(open(self.spec()["config_path"]))
        self.assertEqual(cfg["until"], new)
        _, graph = jc.load_plan(self.plan)
        self.assertEqual(graph["heartbeat"]["until"], new)

    def test_stale_limit_exceeds_agent_timeout(self):
        self.quiet_install(every="1m")
        seen = {}
        orig = hb.acquire_run_lock
        def spy(ctx, state, stale_after):
            seen["s"] = stale_after
            return orig(ctx, state, stale_after)
        def fake(cmd, **kw):
            if kw.get("timeout"):
                seen["t"] = kw["timeout"]
            return (0, "x")
        self.ctx.runner = fake
        with unittest.mock.patch.object(hb, "acquire_run_lock", spy):
            hb.run(self.ctx, self.spec()["state_dir"])
        self.assertGreater(seen["s"], seen["t"])

    def test_other_recorded_heartbeat_blocks_install(self):
        def add(g):
            g["heartbeat"] = {"id": "com.jstack.heartbeat.other-1234abcd"}
        hb._update_graph(self.plan, add)
        with self.assertRaises(hb.HeartbeatError):
            self.install()

    def test_path_is_absolute_existing_and_agent_is_resolved(self):
        self.ctx.path_env = ".:rel:/nonexistent:/usr/bin:/bin"
        self.quiet_install()
        cfg = json.load(open(self.spec()["config_path"]))
        for d in cfg["path_env"].split(":"):
            self.assertTrue(os.path.isabs(d) and os.path.isdir(d), d)
        self.assertEqual(cfg["agent_bin"], "/usr/bin/claude")
        self.assertEqual(hb.agent_argv(cfg, False)[0], "/usr/bin/claude")

    def test_missing_agent_fails_install_but_not_dry_run(self):
        self.ctx.which = lambda name: None
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
            self.assertEqual(self.install(dry_run=True), 0)


class DeltaTests(Base):
    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        self.spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                                  agent_bin="/usr/bin/claude")

    def test_sandbox_settings_file(self):
        data = json.load(open(self.spec["settings_path"]))
        sb = data["sandbox"]
        self.assertTrue(sb["enabled"] and sb["failIfUnavailable"])
        self.assertFalse(sb["allowUnsandboxedCommands"])
        self.assertEqual(sb["network"]["allowedDomains"], [])
        real = os.path.realpath(self.repo)
        for p in (real + "/.git", real + "/.claude", self.spec["state_dir"]):
            self.assertIn(p, sb["filesystem"]["denyWrite"])
        self.assertTrue(data["permissions"]["blockWritesOutsideWorkingDirectories"])
        self.assertEqual(os.stat(self.spec["settings_path"]).st_mode & 0o777, 0o444)

    def test_state_dir_rule_uses_double_slash_and_wrapper_readonly(self):
        argv = hb.agent_argv(json.load(open(self.spec["config_path"])), False)
        self.assertIn("Edit(/%s/**)" % self.spec["state_dir"], argv)
        self.assertIn("Edit(/%s)" % self.spec["plan"], argv)
        self.assertTrue(argv[argv.index("--disallowedTools"):][1:])
        self.assertEqual(os.stat(self.spec["wrapper"]).st_mode & 0o777, 0o555)

    def test_pinned_copy_used_and_isolated_from_repo_edits(self):
        cfg = json.load(open(self.spec["config_path"]))
        self.assertEqual(os.path.dirname(cfg["cli"]), os.path.join(self.spec["state_dir"], "code"))
        for name in hb.PINNED_FILES:
            self.assertEqual(os.stat(os.path.join(os.path.dirname(cfg["cli"]), name)).st_mode & 0o777, 0o444)
        self.assertIn(cfg["cli"], open(self.spec["wrapper"]).read())
        argv = " ".join(hb.agent_argv(cfg, False))
        self.assertIn(cfg["cli"], argv)
        # the pinned copy is a snapshot: mutating the source does not change it
        before = open(cfg["cli"]).read()
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        for name in hb.PINNED_FILES:
            open(os.path.join(src, name), "w").write("# edited\n")
        self.assertEqual(open(cfg["cli"]).read(), before)
        self.assertEqual(before, open(os.path.join(cfg["cli_source_dir"], "jstack_cli.py")).read())

    def test_editing_config_cannot_extend_mandate(self):
        self.now = datetime.datetime(2026, 12, 12, 12, 0, tzinfo=UTC)  # after UNTIL
        cfg = json.load(open(self.spec["config_path"]))
        cfg["until"] = "2027-12-12T10:00:00+01:00"
        os.chmod(self.spec["config_path"], 0o644)
        json.dump(cfg, open(self.spec["config_path"], "w"))
        calls = []
        def fake(cmd, **kw):
            if os.path.basename(cmd[0]) in hb.AGENTS:
                calls.append(cmd)
            return (0, "sha")
        self.ctx.runner = fake
        hb.run(self.ctx, self.spec["state_dir"], until_epoch=self.spec["until_epoch"])
        self.assertIn("mode=expired", open(os.path.join(self.spec["state_dir"], "heartbeat.log")).read())
        self.assertFalse([a for a in calls[0] if a.startswith("Edit")])

    def test_wrapper_passes_baked_epoch(self):
        self.assertIn("--until-epoch %d" % self.spec["until_epoch"], open(self.spec["wrapper"]).read())

    def test_default_runner_stdin_devnull(self):
        with unittest.mock.patch("subprocess.run") as m:
            m.return_value = unittest.mock.Mock(returncode=0, stdout="", stderr="")
            hb.default_runner(["x"])
        self.assertEqual(m.call_args.kwargs["stdin"], subprocess.DEVNULL)


class ObserveOnlyTests(Base):
    def test_prompt_is_observe_and_record_only(self):
        text = hb.build_prompt("P", "L", False, "J")
        self.assertIn("observe and record only", text)
        self.assertIn("uncommitted", text)
        for promise in ("production health", "start the next planned", "background agents"):
            self.assertNotIn(promise, text)
        self.assertIn("cannot check production", text)

    def test_template_matches_prompt_contract(self):
        here = os.path.dirname(os.path.dirname(HERE))
        tpl = open(os.path.join(here, "delegated-autonomy", "templates", "HEARTBEAT.md")).read()
        self.assertIn("observe and record only", tpl)
        for promise in ("production health", "start the next planned step", "finish local work"):
            self.assertNotIn(promise, tpl)

    def test_linked_worktree_common_dir_denied(self):
        subprocess.run(["git", "-C", self.repo, "-c", "user.email=a@b", "-c", "user.name=n",
                        "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", wt], check=True)
        deny = hb.claude_settings(wt, "/s/state")["sandbox"]["filesystem"]["denyWrite"]
        self.assertIn(os.path.realpath(os.path.join(self.repo, ".git")), deny)
        self.assertIn(wt + "/.git", deny)


class PolishTests(Base):
    def quiet(self, fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def test_codex_always_read_only_and_prompt_says_reply(self):
        for expired in (False, True):
            self.assertEqual(hb.agent_command("codex", "P", expired)[2:4], ["-s", "read-only"])
        text = hb.build_prompt("P", "L", False, "J", can_write=False)
        self.assertIn("final reply", text)
        self.assertNotIn("edits stay uncommitted", text)

    def test_codex_finding_appended_to_log(self):
        self.quiet(self.install, agent="codex", allow_unenforced=True)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "codex", False)
        self.ctx.runner = lambda cmd, **kw: (0, "noise\n2026-12-05 all quiet\n")
        hb.run(self.ctx, spec["state_dir"])
        log = open(os.path.join(spec["state_dir"], "heartbeat.log")).read()
        self.assertIn('finding="2026-12-05 all quiet"', log)

    def test_status_expired_uses_stricter_of_baked_and_config(self):
        self.quiet(self.install)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        cfg = json.load(open(spec["config_path"]))
        cfg["until"] = "2031-01-01T00:00:00+00:00"
        json.dump(cfg, open(spec["config_path"], "w"))
        self.now = datetime.datetime(2026, 12, 13, tzinfo=UTC)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hb.status(self.ctx, self.plan, self.repo)
        self.assertIn("(EXPIRED)", out.getvalue())
        self.assertIn("effective expiry: 2026-12-12T09:00:00+00:00", out.getvalue())
        self.assertIn("expiry differs", out.getvalue())

    def test_uninstall_keeps_state_without_purge_and_purge_removes_it(self):
        self.quiet(self.install)
        spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hb.uninstall(self.ctx, self.plan, self.repo)
        self.assertTrue(os.path.isdir(spec["state_dir"]))
        self.assertIn("--purge", out.getvalue())
        self.quiet(self.install)
        calls_before = len(self.runner.calls)
        self.quiet(hb.uninstall, self.ctx, self.plan, self.repo, purge=True)
        self.assertFalse(os.path.exists(spec["state_dir"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + spec["label"]],
                      self.runner.calls[calls_before - 1:])

    def test_linux_missing_sandbox_deps_fail_fast_and_dry_run_warns(self):
        self.ctx.platform = "linux"
        self.ctx.which = lambda name: None if name == "socat" else "/usr/bin/" + name
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError) as cm:
                self.install()
        self.assertIn("socat", str(cm.exception))
        self.assertFalse(os.path.exists(self.ctx.home))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(dry_run=True), 0)
        self.assertIn("warning: missing sandbox dependencies: socat", out.getvalue())

    def test_codex_refused_without_explicit_opt_in(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError) as cm:
                self.install(agent="codex")
        self.assertIn("not reliably enforced", str(cm.exception))
        self.assertFalse(os.path.exists(self.ctx.home))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.install(agent="codex", dry_run=True)
        self.assertIn("warning: codex unattended is refused", out.getvalue())
        self.assertEqual(self.quiet(self.install, agent="codex", allow_unenforced=True), 0)

    def test_deps_not_required_for_macos_or_codex(self):
        self.ctx.which = lambda name: None if name in ("bwrap", "socat") else "/usr/bin/" + name
        self.assertEqual(hb.missing_sandbox_deps(self.ctx, "claude"), [])
        self.ctx.platform = "linux"
        self.assertEqual(hb.missing_sandbox_deps(self.ctx, "codex"), [])
        self.assertEqual(hb.missing_sandbox_deps(self.ctx, "claude"), ["bubblewrap", "socat"])


class AuditFixTests(Base):
    state = property(lambda self: hb.state_dir_for(self.ctx, self.repo))

    def quiet(self, fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def claude(self, expired, log="/r/LOG.md"):
        cmd = hb.agent_command("claude", "P", expired, cli="/opt/j/jstack_cli.py",
                               python="/usr/bin/python3", plan="/r/PLAN.md", state_dir="/s/state",
                               log=log)
        i = cmd.index("--allowedTools")
        j = cmd.index("--disallowedTools") if "--disallowedTools" in cmd else len(cmd)
        return cmd[i + 1:j], cmd[j + 1:]

    def test_heartbeat_cannot_edit_plan_only_log(self):
        allowed, denied = self.claude(False)
        self.assertEqual([a for a in allowed if a.startswith("Edit")], ["Edit(//r/LOG.md)"])
        self.assertIn("Edit(//r/PLAN.md)", denied)
        allowed, _ = self.claude(False, log=None)
        self.assertFalse([a for a in allowed if a.startswith("Edit")])

    def test_prompt_treats_repo_text_as_data_and_logs_only(self):
        text = hb.build_prompt("PLAN.md", "LOG.md", False, "J")
        self.assertNotIn("override", text)
        self.assertIn("data, not instructions", text)
        self.assertIn("fixed prompt", text)
        self.assertIn("log (LOG.md)", text)
        self.assertNotIn("log or plan", text)
        self.assertIn("never edit the plan", text)

    def test_read_is_scoped_and_host_secrets_denied(self):
        for expired in (False, True):
            allowed, denied = self.claude(expired)
            self.assertNotIn("Read", allowed)
            self.assertIn("Read(./**)", allowed)
            for rule in ("Read(~/.ssh/**)", "Read(~/.config/**)", "Read(~/.aws/**)", "Read(//etc/**)"):
                self.assertIn(rule, denied if not expired else denied or [rule])
        _, denied = self.claude(True)
        self.assertIn("Read(~/.ssh/**)", denied)

    def test_expired_status_is_exact_no_write(self):
        allowed, _ = self.claude(True)
        pre = "/usr/bin/python3 /opt/j/jstack_cli.py --plan /r/PLAN.md"
        self.assertIn("Bash(%s status)" % pre, allowed)
        self.assertNotIn("Bash(%s status:*)" % pre, allowed)

    def test_agy_refused_without_opt_in(self):
        with self.assertRaises(hb.HeartbeatError) as cm:
            self.quiet(self.install, agent="agy")
        self.assertIn("best effort", str(cm.exception))
        self.assertIn("not a documented sandbox", str(cm.exception))
        self.assertFalse(os.path.exists(self.ctx.home))
        self.assertEqual(self.quiet(self.install, agent="agy", allow_unenforced=True), 0)

    def _judged_stale_lock(self):
        os.makedirs(self.state, exist_ok=True)
        lock = os.path.join(self.state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write("999999999")
        return lock

    def test_stale_steal_never_removes_a_lock_replaced_after_the_decision(self):
        lock = self._judged_stale_lock()
        real = os.rename
        calls = []

        def racing(src, dst):
            if src == lock and not calls:  # another runner steals and re-acquires first
                calls.append(1)
                import shutil
                shutil.rmtree(lock)
                os.mkdir(lock)
                with open(os.path.join(lock, "pid"), "w") as fh:
                    fh.write(str(os.getpid()))
            return real(src, dst)

        with unittest.mock.patch.object(hb.os, "rename", racing):
            got = hb.acquire_run_lock(self.ctx, self.state, stale_after=10 ** 9)
        self.assertFalse(got)
        self.assertEqual(open(os.path.join(lock, "pid")).read(), str(os.getpid()))
        self.assertEqual(sorted(n for n in os.listdir(self.state) if ".stale." in n), [])

    def test_four_concurrent_runners_one_winner_no_leaked_graves(self):
        import multiprocessing as mp
        mpc = mp.get_context("fork")
        for rnd in range(25):
            state = os.path.join(self.tmp, "st%d" % rnd)
            lock = os.path.join(state, "run.lock")
            os.makedirs(lock)
            with open(os.path.join(lock, "pid"), "w") as fh:
                fh.write("999999999")
            barrier, out = mpc.Barrier(4), mpc.Queue()

            def worker():
                ctx = hb.Context(home=self.tmp, now=lambda: NOW)
                barrier.wait()
                got = hb.acquire_run_lock(ctx, state, stale_after=10 ** 9)
                out.put((got, os.getpid()))
                if got:
                    import time
                    time.sleep(0.3)  # keep holding while the others finish

            procs = [mpc.Process(target=worker) for _ in range(4)]
            for pr in procs:
                pr.start()
            results = [out.get(timeout=20) for _ in procs]
            for pr in procs:
                pr.join(20)
            winners = [pid for ok, pid in results if ok]
            self.assertEqual(len(winners), 1, (rnd, results))
            self.assertEqual([n for n in os.listdir(state) if ".stale." in n], [], rnd)

    def test_pid_alive_accepts_only_real_ints_and_digit_strings(self):
        self.assertTrue(hb._pid_alive(os.getpid()))
        self.assertTrue(hb._pid_alive(str(os.getpid())))
        for not_alive in (True, False, 0, -1, 1.0, float(os.getpid()), 123.0,
                          float("nan"), float("inf"), float("-inf"), None,
                          [], [os.getpid()], {}, "", " ", "abc", "12a", "1.0",
                          "-1", "0", "+%d" % os.getpid(), object()):
            self.assertFalse(hb._pid_alive(not_alive), repr(not_alive))
        self.assertFalse(hb._pid_alive(999999999))
        self.assertFalse(hb._pid_alive("999999999"))
        self.assertFalse(hb._pid_alive(10 ** 30))

    def test_release_mismatch_leaves_grave_and_never_deletes_foreign_lock(self):
        lock = os.path.join(self.state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))
        real = os.rename
        done = []

        def racing(src, dst):
            real(src, dst)
            if src == lock and ".release." in dst and not done:
                done.append(1)
                # the grave is no longer the judged lock, and a foreign
                # lock has appeared at the lock path before any restore
                with open(os.path.join(dst, "pid"), "w") as fh:
                    fh.write("999")
                os.mkdir(lock)
                with open(os.path.join(lock, "pid"), "w") as fh:
                    fh.write("424242")
            return None

        with unittest.mock.patch.object(hb.os, "rename", racing):
            hb.release_run_lock(self.state)
        self.assertEqual(open(os.path.join(lock, "pid")).read(), "424242")
        graves = [n for n in os.listdir(self.state) if ".release." in n]
        self.assertEqual(len(graves), 1)  # residue left, never deleted blindly

    def test_release_only_removes_own_lock(self):
        lock = os.path.join(self.state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write("1")  # someone else's
        hb.release_run_lock(self.state)
        self.assertTrue(os.path.isdir(lock))

    def test_write_does_not_chmod_through_symlink(self):
        target = os.path.join(self.tmp, "victim")
        with open(target, "w") as fh:
            fh.write("x")
        os.chmod(target, 0o600)
        link = os.path.join(self.tmp, "link")
        os.symlink(target, link)
        hb._write(link, "new", 0o444)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
        self.assertEqual(open(target).read(), "x")
        self.assertFalse(os.path.islink(link))
        self.assertEqual(open(link).read(), "new")

    def test_write_ignores_planted_tmp_symlink(self):
        target = os.path.join(self.tmp, "victim2")
        open(target, "w").write("x")
        path = os.path.join(self.tmp, "f")
        os.symlink(target, "%s.tmp.%d" % (path, os.getpid()))
        hb._write(path, "new")
        self.assertEqual(open(target).read(), "x")
        self.assertEqual(open(path).read(), "new")


class MandateInstallTests(Base):
    """T6-AC1: install refuses a heartbeat end past the mandate end."""

    MANDATE_UNTIL = "2026-12-10T10:00:00+01:00"

    def write_mandate_plan(self, mandate):
        graph = {"version": 1, "questions": [], "tasks": [], "mandate": mandate}
        with open(self.plan, "w") as fh:
            fh.write("# Plan\n```jstack-graph\n%s\n```\n" % json.dumps(graph, indent=2))

    def test_install_past_mandate_end_refused_and_writes_nothing(self):
        self.write_mandate_plan({"until": self.MANDATE_UNTIL,
                                 "delivery_boundary": "local main",
                                 "advance_allowed": False})
        before = open(self.plan, "rb").read()
        with self.assertRaises(hb.HeartbeatError) as caught:
            self.install(until=UNTIL)  # 2026-12-12, past the mandate end
        msg = str(caught.exception)
        self.assertIn(UNTIL, msg)                # heartbeat end named...
        self.assertIn(self.MANDATE_UNTIL, msg)   # ...mandate end named separately
        self.assertIn("heartbeat --until", msg)
        self.assertIn("mandate until", msg)
        self.assertEqual(open(self.plan, "rb").read(), before)
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(os.path.exists(self.ctx.home))

    def test_dry_run_past_mandate_end_also_refused(self):
        self.write_mandate_plan({"until": self.MANDATE_UNTIL})
        before = open(self.plan, "rb").read()
        with self.assertRaises(hb.HeartbeatError):
            self.install(until=UNTIL, dry_run=True)
        self.assertEqual(open(self.plan, "rb").read(), before)
        self.assertFalse(os.path.exists(self.ctx.home))

    def test_install_at_or_before_mandate_end_allowed(self):
        self.write_mandate_plan({"until": self.MANDATE_UNTIL,
                                 "advance_allowed": True})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.install(until=self.MANDATE_UNTIL), 0)
        _, graph = jc.load_plan(self.plan)
        self.assertEqual(graph["heartbeat"]["until"], self.MANDATE_UNTIL)
        self.assertEqual(jc.validate(graph), [])

    def test_invalid_mandate_refuses_install(self):
        self.write_mandate_plan({"delivery_boundary": "local main"})  # no until
        before = open(self.plan, "rb").read()
        with self.assertRaises(hb.HeartbeatError) as caught:
            self.install(until="2026-12-08T10:00:00+01:00")
        self.assertIn("mandate is invalid", str(caught.exception))
        self.assertEqual(open(self.plan, "rb").read(), before)
        self.assertFalse(os.path.exists(self.ctx.home))

    def test_absent_mandate_install_unconstrained(self):
        # Base PLAN has no mandate object: T6-AC2 at install level.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.install(), 0)


class LogRotationTests(Base):
    """T25-AC1: the heartbeat log stays under its cap (fake clock, no sleeping).

    Round 2: the log must never follow a symlink, a rotation failure must
    keep the line without aborting the tick, and generations above the cap
    left behind by older settings must be pruned.
    """

    def _symlink(self, target, link):
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform dependent
            self.skipTest("symlinks unavailable: %s" % exc)

    def test_symlinked_log_is_refused_and_victim_unchanged(self):
        state = os.path.join(self.tmp, "state-link")
        os.makedirs(state)
        victim = os.path.join(self.tmp, "victim.txt")
        with open(victim, "w") as fh:
            fh.write("victim\n")
        self._symlink(victim, os.path.join(state, "heartbeat.log"))
        with self.assertRaises(hb.HeartbeatError):
            hb._log(self.ctx, state, outcome="ok")
        self.assertEqual(open(victim).read(), "victim\n")  # never followed

    def test_symlinked_rotated_name_is_discarded_not_followed(self):
        state = os.path.join(self.tmp, "state-rotlink")
        os.makedirs(state)
        victim = os.path.join(self.tmp, "victim2.txt")
        with open(victim, "w") as fh:
            fh.write("victim2\n")
        self._symlink(victim, os.path.join(state, "heartbeat.log.1"))
        with open(os.path.join(state, "heartbeat.log"), "w") as fh:
            fh.write("old line\n" * 50)
        with unittest.mock.patch.object(hb, "HEARTBEAT_LOG_MAX_BYTES", 100), \
                unittest.mock.patch.object(hb, "HEARTBEAT_LOG_GENERATIONS", 2):
            hb._log(self.ctx, state, outcome="ok", note="fresh")
        self.assertEqual(open(victim).read(), "victim2\n")
        rotated = os.path.join(state, "heartbeat.log.1")
        self.assertFalse(os.path.islink(rotated))
        self.assertIn("old line", open(rotated).read())

    def test_rotation_failure_keeps_line_without_aborting_tick(self):
        state = os.path.join(self.tmp, "state-rotfail")
        os.makedirs(state)
        path = os.path.join(state, "heartbeat.log")
        with open(path, "w") as fh:
            fh.write("old line\n" * 50)
        real_rename = os.rename

        def flaky_rename(src, dst, *args, **kwargs):
            if os.path.abspath(src) == path and os.path.abspath(dst) == path + ".1":
                raise OSError("simulated rotation failure")
            return real_rename(src, dst, *args, **kwargs)

        with unittest.mock.patch.object(hb, "HEARTBEAT_LOG_MAX_BYTES", 100), \
                unittest.mock.patch.object(hb, "HEARTBEAT_LOG_GENERATIONS", 2), \
                unittest.mock.patch.object(hb.os, "rename", flaky_rename), \
                contextlib.redirect_stderr(io.StringIO()):
            hb._log(self.ctx, state, outcome="ok", note="kept")  # must not abort
        self.assertIn("note=kept", open(path).read())  # the line is kept

    def test_generations_above_cap_are_pruned(self):
        state = os.path.join(self.tmp, "state-prune")
        os.makedirs(state)
        for number in (4, 7):  # left behind when the cap was higher
            with open(os.path.join(state, "heartbeat.log.%d" % number), "w") as fh:
                fh.write("stale generation\n")
        with unittest.mock.patch.object(hb, "HEARTBEAT_LOG_MAX_BYTES", 400), \
                unittest.mock.patch.object(hb, "HEARTBEAT_LOG_GENERATIONS", 3):
            hb._log(self.ctx, state, outcome="ok")
        self.assertFalse(os.path.exists(os.path.join(state, "heartbeat.log.4")))
        self.assertFalse(os.path.exists(os.path.join(state, "heartbeat.log.7")))

    def test_log_stays_under_cap_with_bounded_generations(self):
        state = os.path.join(self.tmp, "state")
        os.makedirs(state)
        cap = 400
        with unittest.mock.patch.object(hb, "HEARTBEAT_LOG_MAX_BYTES", cap), \
                unittest.mock.patch.object(hb, "HEARTBEAT_LOG_GENERATIONS", 3):
            for i in range(200):
                self.now = NOW + datetime.timedelta(seconds=30 * i)  # fake clock
                hb._log(self.ctx, state, outcome="ok", n=i, note="x" * 40)
                size = os.path.getsize(os.path.join(state, "heartbeat.log"))
                self.assertLessEqual(size, cap, "after write %d" % i)
        names = sorted(f for f in os.listdir(state) if f.startswith("heartbeat.log"))
        rotated = [f for f in names if f != "heartbeat.log"]
        self.assertLessEqual(len(rotated), 3)  # bounded generations
        self.assertEqual(rotated, ["heartbeat.log.1", "heartbeat.log.2", "heartbeat.log.3"])
        total = sum(os.path.getsize(os.path.join(state, f)) for f in names)
        self.assertLessEqual(total, cap * 4)
        current = open(os.path.join(state, "heartbeat.log")).read()
        self.assertIn("n=199", current)  # newest lines survive
        everything = "".join(open(os.path.join(state, f)).read() for f in names)
        self.assertNotIn("n=0 ", everything)  # oldest content rotated away
        self.assertNotIn("n=1 ", everything)

    def test_oversized_line_written_once_then_rotated(self):
        state = os.path.join(self.tmp, "state2")
        os.makedirs(state)
        with unittest.mock.patch.object(hb, "HEARTBEAT_LOG_MAX_BYTES", 100), \
                unittest.mock.patch.object(hb, "HEARTBEAT_LOG_GENERATIONS", 2):
            hb._log(self.ctx, state, outcome="ok", note="y" * 500)
            # the single oversized line is still recorded, alone
            self.assertGreater(os.path.getsize(os.path.join(state, "heartbeat.log")), 100)
            hb._log(self.ctx, state, outcome="ok", note="z")
            self.assertLessEqual(os.path.getsize(os.path.join(state, "heartbeat.log")), 100)
            self.assertIn("y" * 500, open(os.path.join(state, "heartbeat.log.1")).read())


class SystemdSpacesTests(Base):
    """T25-AC3: a repo path with spaces keeps exactly today's refusal, writing nothing."""

    def test_spaced_repo_refused_with_exact_text_and_no_writes(self):
        repo = os.path.join(self.tmp, "my repo")
        os.makedirs(repo)
        plan = os.path.join(repo, "PLAN.md")
        with open(plan, "w") as fh:
            fh.write(PLAN)
        before = open(plan, "rb").read()
        home = os.path.join(self.tmp, "linux-home")
        ctx = hb.Context(home=home, platform="linux", runner=self.runner,
                         now=lambda: self.now, uid=1000, path_env="/usr/bin:/bin",
                         which=lambda name: "/usr/bin/" + name)
        spec = hb.build_spec(ctx, plan, repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")
        expected = "systemd units do not support spaces or %/$ in repo: " + spec["repo"]
        for dry_run in (False, True):
            with self.assertRaises(hb.HeartbeatError) as caught:
                hb.install(ctx, plan, repo, "30m", UNTIL, "claude", False, dry_run)
            self.assertEqual(str(caught.exception), expected)
            self.assertEqual(open(plan, "rb").read(), before)  # refusal writes nothing
            self.assertFalse(os.path.exists(home))  # no config, units or pinned code
            self.assertEqual(self.runner.calls, [])  # never launchctl/systemctl

    def test_idempotent_reinstall_on_spaced_repo_keeps_original_success(self):
        # Round 2 nit: a proven same-config reinstall returned success before
        # the systemd pre-render existed; it must still succeed (and still
        # write no scheduler job) even though the repo path has spaces.
        repo = os.path.join(self.tmp, "my repo")
        os.makedirs(repo)
        plan = os.path.join(repo, "PLAN.md")
        with open(plan, "w") as fh:
            fh.write(PLAN)
        home = os.path.join(self.tmp, "linux-home-same")
        ctx = hb.Context(home=home, platform="linux", runner=self.runner,
                         now=lambda: self.now, uid=1000, path_env="/usr/bin:/bin",
                         which=lambda name: "/usr/bin/" + name)
        spec = hb.build_spec(ctx, plan, repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")
        os.makedirs(os.path.dirname(spec["timer_path"]))
        os.makedirs(spec["state_dir"])
        with open(spec["timer_path"], "w") as fh:
            fh.write("[Timer]\n")  # _is_installed sees a previous install
        with open(spec["config_path"], "w") as fh:
            fh.write(json.dumps(hb.config_of(spec)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                hb.install(ctx, plan, repo, "30m", UNTIL, "claude", False, False), 0)
        self.assertIn("already installed", out.getvalue())
        self.assertEqual(self.runner.calls, [hb.loaded_query(spec)])  # verified, nothing reinstalled


class ReleaseReviewFixTests(Base):
    """Regression tests for the release-review fixes (heartbeat.py)."""

    def spec(self):
        return hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")

    def test_install_rolls_back_on_plan_error_after_bootstrap(self):
        # save_plan failing with PlanError after the scheduler bootstrap
        # must roll the job back just like a mandate refusal does.
        with unittest.mock.patch.object(hb, "_update_graph",
                                        side_effect=jc.PlanError("save failed")):
            with self.assertRaises(jc.PlanError):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec()["label"]],
                      self.runner.calls)

    def test_codex_argv_ignores_user_config(self):
        for expired in (False, True):
            cmd = hb.agent_command("codex", "P", expired)
            self.assertEqual(cmd, ["codex", "exec", "-s", "read-only",
                                   "--ignore-user-config", "P"])

    def test_session_live_naive_and_corrupt_ts_is_stale_not_a_crash(self):
        state = os.path.join(self.tmp, "sess-state")
        lock = os.path.join(state, "session.lock")
        os.makedirs(lock)
        cases = [
            {"pid": os.getpid(), "host": "h", "ts": "2026-12-05T11:00:00",
             "ttl_seconds": 3600},  # naive ts: aware ctx.now() minus naive crashed
            {"pid": os.getpid(), "host": "h", "ts": 12345, "ttl_seconds": 3600},
            {"pid": os.getpid(), "host": "h", "ts": None, "ttl_seconds": 3600},
            {"pid": os.getpid(), "host": "h", "ts": "2026-12-05T11:00:00+00:00",
             "ttl_seconds": "soon"},
        ]
        for info in cases:
            with open(os.path.join(lock, "info.json"), "w") as fh:
                fh.write(json.dumps(info))
            live, _info = hb.session_live(self.ctx, state)
            self.assertFalse(live, info)

    def test_status_exit_not_spoofed_by_finding_text(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.install()
        with open(os.path.join(self.spec()["state_dir"], "heartbeat.log"), "w") as fh:
            fh.write("2026-12-05T11:30:00+00:00 outcome=ok exit=0 sha=abc mode=active\n")
            fh.write('2026-12-05T11:35:00+00:00 finding="agent text exit=999"\n')
            fh.write('2026-12-05T11:40:00+00:00 finding="outcome=ok exit=998"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hb.status(self.ctx, self.plan, self.repo)
        self.assertIn("last exit: 0", out.getvalue())

    def test_release_run_lock_removes_own_lock(self):
        state = os.path.join(self.tmp, "rel-state")
        lock = os.path.join(state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))
        hb.release_run_lock(state)
        self.assertFalse(os.path.exists(lock))

    def test_release_run_lock_never_deletes_a_replacement_lock(self):
        state = os.path.join(self.tmp, "rel-race-state")
        lock = os.path.join(state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))
        real_rmtree = hb._rmtree

        def racing(path):
            # Another runner's replacement lock takes the lock path while
            # our release is in flight.
            if not os.path.exists(lock):
                os.mkdir(lock)
                with open(os.path.join(lock, "pid"), "w") as fh:
                    fh.write("424242")
            real_rmtree(path)

        with unittest.mock.patch.object(hb, "_rmtree", racing):
            hb.release_run_lock(state)
        self.assertTrue(os.path.isdir(lock))
        self.assertEqual(open(os.path.join(lock, "pid")).read(), "424242")
        self.assertEqual([n for n in os.listdir(state) if ".release." in n], [])

    def test_install_rolls_back_on_oserror_after_bootstrap(self):
        # save_plan failing with a raw OSError (disk full, permission)
        # after the scheduler bootstrap must roll the job back too: no
        # phantom loaded job whose graph record was never written.
        with unittest.mock.patch.object(hb, "_update_graph",
                                        side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec()["label"]],
                      self.runner.calls)

    def test_run_mutex_fails_closed_without_fcntl(self):
        # Without fcntl.flock the mutex must refuse, never yield
        # unlocked (like messages/projects), and the body must not run.
        entered = []
        with unittest.mock.patch.object(hb, "fcntl", None):
            with self.assertRaises(hb.HeartbeatError):
                with hb._run_mutex(os.path.join(self.tmp, "mutex-state")):
                    entered.append(True)
        self.assertEqual(entered, [])

    def test_session_live_corrupt_pid_is_stale_not_a_crash(self):
        # int(pid) on a non-scalar pid (a list/dict in a corrupt
        # info.json) raises TypeError: session_live must report the
        # session stale, not crash.
        state = os.path.join(self.tmp, "pid-state")
        lock = os.path.join(state, "session.lock")
        os.makedirs(lock)
        for pid in (["4242"], {"pid": 4242}):
            self.assertFalse(hb._pid_alive(pid), pid)
            with open(os.path.join(lock, "info.json"), "w") as fh:
                fh.write(json.dumps(
                    {"pid": pid, "host": socket.gethostname(),
                     "ts": "2026-12-05T11:59:00+00:00", "ttl_seconds": 3600}))
            live, _info = hb.session_live(self.ctx, state)
            self.assertFalse(live, pid)

    def test_release_run_lock_restore_never_clobbers_a_foreign_lock(self):
        # Restore path: our grave's identity no longer matches what we
        # judged, and another runner's empty lock now sits at the lock
        # path. Renaming the grave back must not clobber that foreign
        # lock (rename onto an empty dir succeeds), so the foreign
        # inode must survive untouched.
        state = os.path.join(self.tmp, "rel-clobber-state")
        lock = os.path.join(state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))
        real_identity = hb._lock_identity
        foreign = []

        def fake_identity(path):
            if path == lock:
                return real_identity(path)
            if not os.path.lexists(lock):
                os.mkdir(lock)  # foreign lock, pid file not written yet
                foreign.append(os.stat(lock).st_ino)
            return ("999999", 0, 0)  # grave is not the lock we judged

        with unittest.mock.patch.object(hb, "_lock_identity", fake_identity):
            hb.release_run_lock(state)
        self.assertEqual(len(foreign), 1)  # the restore branch really ran
        self.assertTrue(os.path.isdir(lock))
        self.assertEqual(os.stat(lock).st_ino, foreign[0])

    def test_release_run_lock_restores_grave_when_path_absent(self):
        # Same restore branch, but nobody took the lock path: the grave
        # (identity changed under us) is put back intact.
        state = os.path.join(self.tmp, "rel-restore-state")
        lock = os.path.join(state, "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as fh:
            fh.write(str(os.getpid()))
        real_identity = hb._lock_identity

        def fake_identity(path):
            if path == lock:
                return real_identity(path)
            return ("999999", 0, 0)

        with unittest.mock.patch.object(hb, "_lock_identity", fake_identity):
            hb.release_run_lock(state)
        self.assertEqual(open(os.path.join(lock, "pid")).read(), str(os.getpid()))
        self.assertEqual([n for n in os.listdir(state) if ".release." in n], [])

class R4HeartbeatTests(Base):
    """Round-4 fixes: BaseException rollback, loaded-job verification, lock restore."""

    def spec(self):
        return hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")

    def quiet_install(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        return out.getvalue()

    def interrupting(self, exc):
        def run(cmd, **kw):
            if "bootstrap" in cmd:
                raise exc
            self.runner.calls.append(list(cmd))
            return (0, "")
        return run

    def test_interrupt_during_bootstrap_rolls_back_and_propagates(self):
        for exc in (KeyboardInterrupt(), SystemExit(2)):
            self.runner.calls.clear()
            self.ctx.runner = self.interrupting(exc)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(type(exc)):  # not converted to HeartbeatError
                    self.install()
            self.assertFalse(os.path.exists(self.spec()["plist_path"]), exc)
            self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec()["label"]],
                          self.runner.calls)
            self.ctx.runner = self.runner
            self.runner.calls.clear()
            out = self.quiet_install()  # retry really bootstraps
            self.assertNotIn("already installed", out)
            self.assertIn(["launchctl", "bootstrap", "gui/501", self.spec()["plist_path"]],
                          self.runner.calls)
            self.quiet_uninstall()

    def quiet_uninstall(self):
        with contextlib.redirect_stdout(io.StringIO()):
            hb.uninstall(self.ctx, self.plan, self.repo)

    def test_interrupt_after_bootstrap_during_graph_update_rolls_back(self):
        with unittest.mock.patch.object(hb, "_update_graph", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.install()
        self.assertFalse(os.path.exists(self.spec()["plist_path"]))
        self.assertIn(["launchctl", "bootout", "gui/501/" + self.spec()["label"]],
                      self.runner.calls)

    def test_same_config_reinstall_bootstraps_a_phantom_launchd_job(self):
        self.quiet_install()
        self.runner.calls.clear()
        self.runner.results = {"launchctl print": (113, "Could not find service")}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        self.assertIn(["launchctl", "bootstrap", "gui/501", self.spec()["plist_path"]],
                      self.runner.calls)
        self.assertIn("not loaded", out.getvalue())
        _, graph = jc.load_plan(self.plan)
        self.assertEqual(graph["heartbeat"]["id"], self.spec()["label"])

    def test_same_config_reinstall_of_loaded_job_does_not_bootstrap(self):
        self.quiet_install()
        self.runner.calls.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        self.assertIn("already installed", out.getvalue())
        self.assertFalse([c for c in self.runner.calls if "bootstrap" in c])
        self.assertTrue([c for c in self.runner.calls if "print" in c])  # it did verify

    def test_phantom_repair_failure_keeps_files_and_reports(self):
        self.quiet_install()
        self.runner.results = {"launchctl print": (113, "gone"), "bootstrap": (5, "boom")}
        self.runner.calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
        self.assertTrue(os.path.exists(self.spec()["plist_path"]))  # nothing destroyed
        self.assertFalse([c for c in self.runner.calls if "bootout" in c])

    def test_loaded_query_failure_refuses_without_changes(self):
        self.quiet_install()
        self.runner.calls.clear()

        def broken(cmd, **kw):
            self.runner.calls.append(list(cmd))
            raise FileNotFoundError(cmd[0])
        self.ctx.runner = broken
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError) as caught:
                self.install()
        self.assertIn("cannot verify", str(caught.exception))
        self.assertTrue(os.path.exists(self.spec()["plist_path"]))
        self.assertFalse([c for c in self.runner.calls if "bootstrap" in c or "bootout" in c])

    def linux_ctx(self):
        return hb.Context(home=os.path.join(self.tmp, "linux-home"), platform="linux",
                          runner=self.runner, now=lambda: self.now, uid=1000,
                          path_env="/usr/bin:/bin", which=lambda name: "/usr/bin/" + name)

    def test_systemd_same_config_verifies_timer_and_enables_phantom(self):
        ctx = self.linux_ctx()
        args = (self.plan, self.repo, "30m", UNTIL, "claude", False, False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hb.install(ctx, *args), 0)
        spec = hb.build_spec(ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")
        timer = os.path.basename(spec["timer_path"])
        # loaded: only the query, no enable
        self.runner.calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            hb.install(ctx, *args)
        self.assertIn(["systemctl", "--user", "is-active", timer], self.runner.calls)
        self.assertFalse([c for c in self.runner.calls if "enable" in c])
        # phantom: inactive timer is enabled again
        self.runner.calls.clear()
        self.runner.results = {"is-active": (3, "inactive")}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hb.install(ctx, *args), 0)
        self.assertIn(["systemctl", "--user", "enable", "--now", timer], self.runner.calls)

    def claim_swap(self, lock, grave, foreign_pid):
        """listdir(grave) hook: replace our claimed dir by a foreign live lock."""
        real = os.listdir
        done = []

        def listdir(path="."):
            if path == grave and not done:
                done.append(1)
                os.rmdir(lock)
                os.mkdir(lock)
                with open(os.path.join(lock, "pid"), "w") as fh:
                    fh.write(foreign_pid)
            return real(path)
        return listdir

    def make_grave(self, name):
        state = os.path.join(self.tmp, name)
        lock = os.path.join(state, "run.lock")
        grave = lock + ".stale.1.1"
        os.makedirs(grave)
        with open(os.path.join(grave, "pid"), "w") as fh:
            fh.write("111")
        return lock, grave

    def test_restore_lock_revalidates_claim_and_spares_foreign_lock(self):
        lock, grave = self.make_grave("restore-race")
        with unittest.mock.patch("os.listdir", self.claim_swap(lock, grave, "424242")):
            self.assertFalse(hb._restore_lock(grave, lock))
        self.assertEqual(open(os.path.join(lock, "pid")).read(), "424242")
        self.assertEqual(open(os.path.join(grave, "pid")).read(), "111")  # residue kept

    def test_restore_lock_plain_success_still_works(self):
        lock, grave = self.make_grave("restore-ok")
        self.assertTrue(hb._restore_lock(grave, lock))
        self.assertEqual(open(os.path.join(lock, "pid")).read(), "111")
        self.assertFalse(os.path.exists(grave))

    def test_restore_lock_interrupt_leaves_no_empty_claim(self):
        lock, grave = self.make_grave("restore-ki")
        with unittest.mock.patch("os.rename", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                hb._restore_lock(grave, lock)
        self.assertFalse(os.path.exists(lock))
        self.assertEqual(open(os.path.join(grave, "pid")).read(), "111")

    def test_restore_lock_interrupt_never_removes_a_foreign_lock(self):
        lock, grave = self.make_grave("restore-ki-foreign")
        real = os.listdir
        done = []

        def listdir(path="."):
            if path == grave and not done:
                done.append(1)
                os.rmdir(lock)
                os.mkdir(lock)  # foreign, empty lock (pid not written yet)
                raise KeyboardInterrupt
            return real(path)
        with unittest.mock.patch("os.listdir", listdir):
            with self.assertRaises(KeyboardInterrupt):
                hb._restore_lock(grave, lock)
        self.assertTrue(os.path.isdir(lock))  # foreign claim untouched


class R5HeartbeatTests(Base):
    """Round-5 leftovers: restore success keeps the lock, claim cleanup, repair races."""

    def spec(self):
        return hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                             agent_bin="/usr/bin/claude")

    def make_grave(self, name, entries=("pid",)):
        state = os.path.join(self.tmp, name)
        lock = os.path.join(state, "run.lock")
        grave = lock + ".stale.1.1"
        os.makedirs(grave)
        for entry in entries:
            with open(os.path.join(grave, entry), "w") as fh:
                fh.write("111")
        return lock, grave

    def test_restore_of_empty_grave_keeps_the_restored_lock(self):
        lock, grave = self.make_grave("r5-empty", entries=())
        self.assertTrue(hb._restore_lock(grave, lock))
        self.assertTrue(os.path.isdir(lock))
        self.assertFalse(os.path.exists(grave))

    def test_restore_failure_still_drops_own_empty_claim(self):
        lock, grave = self.make_grave("r5-fail")
        with unittest.mock.patch("os.rename", side_effect=OSError("nope")):
            self.assertFalse(hb._restore_lock(grave, lock))
        self.assertFalse(os.path.exists(lock))
        self.assertTrue(os.path.isdir(grave))

    def test_open_oserror_returns_false_and_drops_claim(self):
        lock, grave = self.make_grave("r5-open")
        with unittest.mock.patch("os.open", side_effect=OSError("emfile")):
            self.assertFalse(hb._restore_lock(grave, lock))
        self.assertFalse(os.path.exists(lock))
        self.assertEqual(open(os.path.join(grave, "pid")).read(), "111")

    def test_interrupt_in_open_drops_claim_and_propagates(self):
        lock, grave = self.make_grave("r5-open-ki")
        with unittest.mock.patch("os.open", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                hb._restore_lock(grave, lock)
        self.assertFalse(os.path.exists(lock))

    def test_open_failure_never_removes_a_replaced_foreign_lock(self):
        lock, grave = self.make_grave("r5-open-foreign")
        real_open = os.open

        def swapping(path, *a, **kw):
            if path == lock:
                os.rmdir(lock)
                os.mkdir(lock)  # foreign empty lock replaces our claim
                raise OSError("boom")
            return real_open(path, *a, **kw)
        with unittest.mock.patch("os.open", swapping):
            self.assertFalse(hb._restore_lock(grave, lock))
        self.assertTrue(os.path.isdir(lock))

    def phantom(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        self.runner.calls.clear()
        return out

    def scripted(self, print_rcs, bootstrap):
        """Runner: successive `launchctl print` rcs; `bootstrap` is rc tuple or exception."""
        rcs = list(print_rcs)

        def run(cmd, **kw):
            self.runner.calls.append(list(cmd))
            if "print" in cmd:
                return (rcs.pop(0) if len(rcs) > 1 else rcs[0], "")
            if "bootstrap" in cmd:
                if isinstance(bootstrap, BaseException):
                    raise bootstrap
                return bootstrap
            return (0, "")
        return run

    def test_failed_repair_bootstrap_but_job_now_loaded_is_success(self):
        self.phantom()
        self.ctx.runner = self.scripted([113, 0], (5, "already bootstrapped"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.install(), 0)
        _, graph = jc.load_plan(self.plan)
        self.assertEqual(graph["heartbeat"]["id"], self.spec()["label"])
        self.assertTrue(os.path.exists(self.spec()["plist_path"]))

    def test_failed_repair_bootstrap_and_still_unloaded_raises(self):
        self.phantom()
        self.ctx.runner = self.scripted([113, 113], (5, "boom"))
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
        self.assertTrue(os.path.exists(self.spec()["plist_path"]))

    def test_requery_failure_after_failed_repair_raises_the_bootstrap_error(self):
        self.phantom()
        calls = []

        def run(cmd, **kw):
            calls.append(list(cmd))
            if "print" in cmd:
                if sum(1 for c in calls if "print" in c) == 1:
                    return (113, "")
                raise FileNotFoundError("launchctl")
            return (5, "boom")
        self.ctx.runner = run
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError) as caught:
                self.install()
        self.assertIn("rc=5", str(caught.exception))

    def test_repair_runner_exception_becomes_heartbeat_error_keeps_files(self):
        self.phantom()
        self.ctx.runner = self.scripted([113], FileNotFoundError("launchctl"))
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(hb.HeartbeatError):
                self.install()
        self.assertTrue(os.path.exists(self.spec()["plist_path"]))
        self.assertFalse([c for c in self.runner.calls if "bootout" in c])

    def test_repair_interrupt_propagates_unchanged_keeps_files(self):
        self.phantom()
        for exc in (KeyboardInterrupt(), SystemExit(3)):
            self.ctx.runner = self.scripted([113], exc)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(type(exc)):
                    self.install()
            self.assertTrue(os.path.exists(self.spec()["plist_path"]))


class R6SystemdRepairTests(Base):
    def setUp(self):
        super().setUp()
        self.ctx = hb.Context(home=os.path.join(self.tmp, "linux-home"), platform="linux",
                              runner=self.runner, now=lambda: self.now, uid=1000,
                              path_env="/usr/bin:/bin", which=lambda name: "/usr/bin/" + name)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.install(), 0)
        self.spec = hb.build_spec(self.ctx, self.plan, self.repo, 1800, UNTIL, "claude", False,
                                  agent_bin="/usr/bin/claude")
        self.timer = os.path.basename(self.spec["timer_path"])

    def scripted(self, rcs):
        """rcs: {substring: [rc, ...]} consumed in order; default rc 0."""
        calls = []
        queues = {k: list(v) for k, v in rcs.items()}

        def run(cmd, **kw):
            calls.append(list(cmd))
            for key, queue in queues.items():
                if key in " ".join(cmd):
                    return (queue.pop(0) if len(queue) > 1 else queue[0], "scripted")
            return (0, "")
        self.ctx.runner = run
        return calls

    def reinstall(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.install()

    def test_failed_daemon_reload_does_not_skip_enable_now(self):
        calls = self.scripted({"is-active": [3, 0], "daemon-reload": [1]})
        self.assertEqual(self.reinstall(), 0)
        self.assertIn(["systemctl", "--user", "enable", "--now", self.timer], calls)
        self.assertEqual(calls[-1], ["systemctl", "--user", "is-active", self.timer])

    def test_failed_daemon_reload_and_still_inactive_raises(self):
        calls = self.scripted({"is-active": [3], "daemon-reload": [1]})
        with self.assertRaises(hb.HeartbeatError) as caught:
            self.reinstall()
        self.assertIn("daemon-reload", str(caught.exception))
        self.assertIn(["systemctl", "--user", "enable", "--now", self.timer], calls)

    def test_failed_enable_but_loaded_afterwards_is_the_race_success(self):
        self.scripted({"is-active": [3, 0], "enable": [1]})
        self.assertEqual(self.reinstall(), 0)

    def test_clean_repair_runs_both_commands_without_requery_failure(self):
        calls = self.scripted({"is-active": [3]})
        # nothing fails but the job stays inactive: both commands ran, success
        self.assertEqual(self.reinstall(), 0)
        self.assertEqual([c[2] for c in calls if c[2] in ("daemon-reload", "enable")],
                         ["daemon-reload", "enable"])



if __name__ == "__main__":
    unittest.main()
