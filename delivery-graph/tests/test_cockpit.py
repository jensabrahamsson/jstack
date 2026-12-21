"""Tests for cockpit.py (read-only cockpit v1, single project).

Run: python3 -m unittest discover -s delivery-graph/tests

All vendor and git subprocesses go through a scripted fake runner
and a fake clock, except the real-git fixtures (a temporary repo)
and the ephemeral loopback server. Nothing binds a fixed port, no
real agent or usage command runs, and the operator's real heartbeat
state is never touched: HOME is always a temporary directory.
"""

import contextlib
import datetime
import hashlib
import http.client
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import cockpit  # noqa: E402
import jstack_cli as jc  # noqa: E402
import runs  # noqa: E402

NOW = datetime.datetime(2026, 12, 11, 10, 0, 0, tzinfo=datetime.timezone.utc)
HEAD_SHA = "b" * 40
TIP_SHA = "c" * 40
REVIEW_SHA = "d" * 40
BASE_SHA = "a" * 40
SECRET = "SENTINEL-SECRET-7f3a9e-never-render"


def task(tid, **kw):
    base = {
        "id": tid, "title": "Task %s" % tid, "traces_to": ["R1"],
        "acceptance_criteria": ["%s-AC1" % tid], "blocked_by": [],
        "scope": ["src/%s/" % tid.lower()], "status": "blocked",
        "branch": None, "base_sha": None, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "max_seconds": 3600, "attempts": []},
        "landed": None,
    }
    base.update(kw)
    return base


def make_graph(*tasks, **kw):
    graph = {"version": 1, "questions": [], "tasks": list(tasks)}
    graph.update(kw)
    return graph


def write_plan(directory, graph):
    path = os.path.join(directory, "PLAN.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# Test plan\n\n```jstack-graph\n%s\n```\n"
                     % json.dumps(graph, indent=2))
    return path


_PAGE_RUNNER_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const [scriptPath, expr] = process.argv.slice(2);
const SCRIPT = fs.readFileSync(scriptPath, "utf8");
function makeEl(id) {
  const el = {
    id, _html: "", dataset: {}, style: {}, value: "", textContent: "",
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, setAttribute() {}, focus() {}, scrollTo() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return el._html; },
    set(v) { el._html = v; },
  });
  return el;
}
const els = {};
const document = {
  hidden: false,
  activeElement: null,
  getElementById: (id) => els[id] || (els[id] = makeEl(id)),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
  body: makeEl("body"),
};
const ctx = {
  document,
  window: { scrollTo() {}, addEventListener() {} },
  location: {},
  console, Math, JSON, Number, String, Array, Object, Promise, Error, isNaN, Date,
  setTimeout: () => 0, clearTimeout: () => {},
  setInterval: () => 0, clearInterval: () => {},
  fetch: () => new Promise(() => {}),
};
vm.createContext(ctx);
vm.runInContext(SCRIPT, ctx);
process.stdout.write(String(vm.runInContext(expr, ctx)));
"""


def render_page_js(snapshot, expression):
    """Run the rendered page script under node; return the rendered
    output of `expression` (actual HTML/strings, not JS source text)."""
    import subprocess as _sp
    page = cockpit.render_html(snapshot, static=True)
    start = page.index("<script nonce=")
    end = page.rindex("</script>")
    script = page[page.index(">", start) + 1:end]
    with tempfile.TemporaryDirectory() as tmp:
        script_path = os.path.join(tmp, "page.js")
        runner_path = os.path.join(tmp, "runner.js")
        with open(script_path, "w") as handle:
            handle.write(script)
        with open(runner_path, "w") as handle:
            handle.write(_PAGE_RUNNER_JS)
        result = _sp.run([shutil.which("node"), runner_path, script_path,
                          expression],
                         capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


def run_record(**kw):
    rec = {
        "v": 1,
        "run_id": runs.new_run_id(kw.get("task", "T1"), "builder", 1),
        "task": "T1", "attempt": 1, "role": "builder", "vendor": "muse",
        "model_requested": "muse-ember-1.1", "model_observed": None,
        "effort": "medium", "profile": None, "vendor_session_id": "sess-1",
        "pid": 4242, "worktree": "/tmp/wt-t1", "branch": "feat/t1",
        "base_sha": BASE_SHA,
        "started_at": "2026-12-11T09:00:00+00:00", "ended_at": None,
        "exit_code": None, "status": "running",
        "last_seen_at": "2026-12-11T09:59:00+00:00",
        "brief": None, "report": None, "skills_declared": ["delivery-graph"],
        "context_files_declared": [], "argv0": "/usr/bin/muse",
        "parent_run": None,
    }
    rec.update(kw)
    return rec


class FakeClock:
    def __init__(self, start=NOW):
        self.moment = start

    def __call__(self):
        return self.moment

    def advance(self, seconds):
        self.moment += datetime.timedelta(seconds=seconds)


class FakeRunner:
    """Scripted runner: records every argv, answers git and quota."""

    def __init__(self, muse_rc=1, agy_rc=1, scheduler_rc=0):
        self.calls = []
        self.muse_rc = muse_rc
        self.agy_rc = agy_rc
        self.scheduler_rc = scheduler_rc
        self.muse_payload = {"allowance": {
            "window": {"usedPercent": 10.0, "resetsAt": "2026-12-11T12:00:00+00:00"},
            "weekly": {"usedPercent": 20.0, "resetsAt": "2026-12-18T12:00:00+00:00"}}}
        self.agy_payload = {"buckets": [
            {"name": "gemini", "remaining_fraction": 0.5,
             "reset_time": "2026-12-12T00:00:00+00:00"}]}
        self.branch_heads = {}
        self.upstreams = {}
        self.worktree_text = ""
        self.dirty_by_path = {}
        self.own_counts = {}
        self.left_right = {}
        self.ancestors = set()
        self.commits = set()
        self.cherry = {}
        self.git_head_rc = 0
        self.head_time = "1794374400"

    def __call__(self, cmd, timeout=None):
        self.calls.append(list(cmd))
        if cmd[:3] == ["muse", "usage", "--json"]:
            if self.muse_rc == 0:
                return 0, json.dumps(self.muse_payload)
            return self.muse_rc, ""
        if cmd[:3] == ["agy", "usage", "--json"]:
            if self.agy_rc == 0:
                return 0, json.dumps(self.agy_payload)
            return self.agy_rc, ""
        if cmd and cmd[0] in ("launchctl", "systemctl"):
            return self.scheduler_rc, ""
        if cmd[:2] == ["git", "-C"] and len(cmd) >= 4:
            repo, args = cmd[2], cmd[3:]
            if args and args[0] == "--no-optional-locks":
                args = args[1:]
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return 0, repo + "\n"
            if args[:2] == ["rev-parse", "--git-common-dir"]:
                return 0, os.path.join(repo, ".git") + "\n"
            if args[:2] == ["cat-file", "-e"] and len(args) == 3:
                return (0, "") if args[2][:-len("^{commit}")] in self.commits else (1, "")
            if args[:1] == ["cherry"] and len(args) == 3:
                if (args[1], args[2]) in self.cherry:
                    return 0, self.cherry[(args[1], args[2])]
                return 1, ""
            if args[:2] == ["rev-parse", "--verify"] and len(args) == 3:
                ref = args[2]
                if ref == "HEAD":
                    return (self.git_head_rc,
                            HEAD_SHA + "\n" if self.git_head_rc == 0 else "")
                if ref.endswith("@{upstream}"):
                    branch = ref[:-len("@{upstream}")]
                    if branch in self.upstreams:
                        return 0, self.upstreams[branch] + "\n"
                    return 1, ""
                if ref in self.branch_heads and self.branch_heads[ref]:
                    return 0, self.branch_heads[ref] + "\n"
                return 1, ""
            if args[:2] == ["worktree", "list"]:
                return (0, self.worktree_text) if self.worktree_text else (1, "")
            if args[:2] == ["status", "--porcelain"]:
                return 0, self.dirty_by_path.get(repo, "")
            if args[:2] == ["log", "-1"]:
                return 0, self.head_time + "\n"
            if args[:2] == ["rev-list", "--count"] and len(args) == 3:
                return 0, str(self.own_counts.get(args[2], 1)) + "\n"
            if args[:3] == ["rev-list", "--left-right", "--count"] and len(args) == 4:
                spec = args[3]
                return 0, self.left_right.get(spec, "0\t0\n") + \
                    ("" if self.left_right.get(spec, "").endswith("\n") else "\n")
            if args[:2] == ["merge-base", "--is-ancestor"] and len(args) == 4:
                return (0, "") if (args[2], args[3]) in self.ancestors else (1, "")
        return 1, ""

    def count(self, *prefix):
        return sum(1 for c in self.calls if tuple(c[:len(prefix)]) == prefix)

    def git_calls(self):
        return [c for c in self.calls if c and c[0] == "git"]


def porcelain(entries):
    """entries: (path, head, branch-or-None) -> porcelain text."""
    blocks = []
    for path, head, branch in entries:
        lines = ["worktree %s" % path, "HEAD %s" % head]
        lines.append("branch refs/heads/%s" % branch if branch else "detached")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n\n"


def lamp(snapshot, lamp_id):
    return next(l for l in snapshot["lamps"] if l["id"] == lamp_id)


def all_keys(obj):
    keys = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            keys.add(key)
            keys.update(all_keys(value))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(all_keys(item))
    return keys


class CockpitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cockpit-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        self.runs_dir = os.path.join(self.tmp, "runs")
        os.makedirs(self.repo)
        os.makedirs(self.home)
        os.makedirs(self.runs_dir)
        self.clock = FakeClock()
        self.runner = FakeRunner()

    def collector(self, plan, **kw):
        kw.setdefault("repo", self.repo)
        kw.setdefault("runs_dir", self.runs_dir)
        kw.setdefault("home", self.home)
        kw.setdefault("runner", self.runner)
        kw.setdefault("now", self.clock)
        return cockpit.Collector(plan, **kw)

    def write_heartbeat(self, lines=None, cfg_until="2026-12-20T10:00:00+00:00"):
        import cockpit as _c
        state = os.path.join(self.home, ".local", "share", "jstack",
                             "heartbeat", _c._slug_for(self.repo))
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "heartbeat.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "com.jstack.heartbeat.x", "interval_seconds": 1800,
                       "until": cfg_until, "agent": "claude"}, fh)
        with open(os.path.join(state, "heartbeat.log"), "w", encoding="utf-8") as fh:
            for line in lines or [
                    "2026-12-11T09:30:00+00:00 outcome=ok exit=0 sha=%s mode=active" % HEAD_SHA,
                    "2026-12-11T10:00:00+00:00 outcome=ok exit=0 sha=%s mode=active" % HEAD_SHA]:
                fh.write(line + "\n")
        with open(os.path.join(state, "last-run.out"), "w", encoding="utf-8") as fh:
            fh.write("raw agent output with %s\n" % SECRET)
        return state


def git_cli(repo, *args):
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
        capture_output=True, text=True)
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


class TestSnapshotMatchesStatus(CockpitCase):
    def test_snapshot_matches_render_frontier(self):
        """AC1: snapshot frontier/lamps match `status` on the same plan."""
        real_repo = os.path.join(self.tmp, "realrepo")
        os.makedirs(real_repo)
        git_cli(real_repo, "init", "-q", "-b", "main")
        with open(os.path.join(real_repo, "f.txt"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        git_cli(real_repo, "add", "f.txt")
        git_cli(real_repo, "commit", "-q", "-m", "base")
        graph = make_graph(
            task("T1", status="ready"),
            task("T2", status="blocked", blocked_by=["T1"]),
            task("T3", status="blocked", blocked_by=["T2"]))
        plan = write_plan(real_repo, graph)
        _text, loaded = jc.load_plan(plan)
        expected_frontier = jc.ready_tasks(loaded)
        rendered = jc.render_status(loaded)
        self.assertIn("Ready (frontier): T1", rendered)
        snap = cockpit.collect_snapshot(
            plan, repo=real_repo, runs_dir=self.runs_dir, home=self.home,
            runner=FakeRunner(), now=self.clock)
        self.assertEqual(snap["frontier"], expected_frontier)
        self.assertEqual(snap["frontier"], ["T1"])
        self.assertEqual(snap["tasks"][1]["blocked_by"], ["T1"])
        self.assertEqual(lamp(snap, "graph")["level"], "green")
        # No runs in use, so no muse/agy quota lamps: 11 - 2 = 9.
        self.assertEqual(len(snap["lamps"]), 9)

    def test_git_frontier_when_git_unknown(self):
        """No git answers: tips are unknown (None), never fabricated."""
        graph = make_graph(task("T1", status="ready", branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(snap["frontier"], ["T1"])
        self.assertIsNone(snap["tasks"][0]["real_tip"])
        self.assertEqual(lamp(snap, "agents")["level"], "unknown")


class TestGitCollection(CockpitCase):
    def test_git_ahead_behind_and_dirty_counts(self):
        graph = make_graph(task(
            "T1", status="in_progress", branch="feat/t1", base_sha=BASE_SHA,
            tip_sha=TIP_SHA, worktree="/tmp/wt-t1"))
        wt_path = "/tmp/wt-t1"
        self.runner.branch_heads = {"feat/t1": TIP_SHA, "main": HEAD_SHA}
        self.runner.worktree_text = porcelain([
            (self.repo, HEAD_SHA, "main"), (wt_path, TIP_SHA, "feat/t1")])
        self.runner.dirty_by_path = {
            wt_path: " M a.py\n?? b.py\n", self.repo: ""}
        self.runner.own_counts = {"%s..feat/t1" % BASE_SHA: 3}
        self.runner.left_right = {"main...feat/t1": "1\t3\n",
                                  "feat/t1...feat/t1@{upstream}": "2\t0\n"}
        self.runner.upstreams = {"feat/t1": "e" * 40}
        got = cockpit.collect_git(graph, self.repo, runner=self.runner, now=self.clock)
        self.assertTrue(got["available"])
        self.assertEqual(got["repo_head"], HEAD_SHA)
        entry = next(w for w in got["worktrees"] if w["path"] == wt_path)
        self.assertEqual(entry["uncommitted"], 2)
        self.assertEqual(entry["ahead_integration"], 3)
        self.assertEqual(entry["behind_integration"], 1)
        self.assertEqual(entry["own_commits"], 3)
        # rev-list --left-right "feat/t1...feat/t1@{upstream}" prints
        # (only in feat/t1, only in upstream): "2\t0" is ahead=2.
        self.assertEqual(entry["upstream_ahead"], 2)
        self.assertEqual(entry["upstream_behind"], 0)
        self.assertIn("2 ahead / 0 behind", entry["upstream"])
        self.assertIn("last known upstream", entry["upstream"])
        # git status must not refresh/write the index.
        self.assertIn(["git", "-C", wt_path, "--no-optional-locks",
                       "status", "--porcelain"], self.runner.calls)
        self.assertEqual(got["tasks"]["T1"]["real_tip"], TIP_SHA)
        # Never fetch, never a shell, sequential argv only.
        for call in self.runner.git_calls():
            self.assertNotIn("fetch", call)
            self.assertEqual(call[1], "-C")

    def test_stale_review_light_is_red(self):
        graph = make_graph(task(
            "T1", status="review", branch="feat/t1", tip_sha=TIP_SHA,
            review={"sha": REVIEW_SHA, "verdict": "pass", "reviewer": "rev"}))
        self.runner.branch_heads = {"feat/t1": TIP_SHA}
        self.runner.worktree_text = porcelain([("/tmp/wt-t1", TIP_SHA, "feat/t1")])
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(lamp(snap, "review")["level"], "red")
        self.assertIn("T1", lamp(snap, "review")["detail"])
        text = snap["tasks"][0]["gate"]
        self.assertTrue(text.startswith("RED"), text)
        self.assertTrue(any(b["level"] == "red" for b in snap["blockers"]))

    def test_invalid_graph_light_is_red(self):
        graph = make_graph(
            task("T1", status="ready"), task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(lamp(snap, "graph")["level"], "red")
        self.assertTrue(snap["validation_errors"])

    def test_restart_warning_light_is_red(self):
        """in_progress with a branch git cannot find mirrors `status`."""
        graph = make_graph(task(
            "T1", status="in_progress", branch="feat/gone",
            worktree="/tmp/wt-gone"))
        self.runner.worktree_text = porcelain([(self.repo, HEAD_SHA, "main")])
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(lamp(snap, "restart")["level"], "red")
        self.assertTrue(any("feat/gone" in w for w in snap["warnings"]["restart"]))


class TestLampsAndAgents(CockpitCase):
    def test_dead_pid_for_in_progress_is_red(self):
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1",
                                worktree="/tmp/wt-t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record())
        snap = self.collector(plan, pid_alive=lambda pid: False).snapshot()
        self.assertEqual(lamp(snap, "agents")["level"], "red")
        self.assertEqual(snap["runs"][0]["liveness"], "dead")
        self.assertEqual(snap["runs"][0]["status"], "lost")

    def test_unknown_pid_is_amber_not_dead(self):
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(pid=None))
        snap = self.collector(plan).snapshot()
        self.assertEqual(snap["runs"][0]["liveness"], "unknown")
        self.assertEqual(lamp(snap, "agents")["level"], "amber")
        self.assertNotIn("dead", snap["runs"][0]["liveness_detail"])

    def test_two_live_runs_one_task_is_red(self):
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(run_id="T1-builder-a1-aaaaaaaa"))
        runs.write_run(self.runs_dir, run_record(
            run_id="T1-builder-a2-bbbbbbbb", attempt=2))
        snap = self.collector(plan, pid_alive=lambda pid: True).snapshot()
        self.assertEqual(lamp(snap, "agents")["level"], "red")

    def test_quota_failure_is_unknown_not_red(self):
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record())
        runs.write_run(self.runs_dir, run_record(
            vendor="agy", attempt=2,
            run_id=runs.new_run_id("T1", "builder", 2)))
        snap = self.collector(plan).snapshot()
        self.assertEqual(snap["quota"]["muse"]["status"], "unknown")
        self.assertIsNone(snap["quota"]["muse"]["weekly_used_percent"])
        self.assertEqual(lamp(snap, "muse_quota")["level"], "unknown")
        self.assertEqual(lamp(snap, "agy_quota")["level"], "unknown")

    def test_quota_thresholds(self):
        base = {"tasks": [], "warnings": {"restart": []},
                "runs": [{"vendor": "muse"}, {"vendor": "agy"}],
                "worktrees": [], "heartbeat": {}, "questions": [],
                "mandate": {}, "validation_errors": [],
                "quota": {"muse": {"status": "ok", "weekly_used_percent": 96.0,
                                   "window_used_percent": 10.0},
                          "agy": {"status": "ok", "min_remaining_fraction": 0.5}}}
        lamps = {l["id"]: l for l in cockpit.warning_lights(base)}
        self.assertEqual(lamps["muse_quota"]["level"], "red")
        base["quota"]["muse"]["weekly_used_percent"] = 85.0
        base["quota"]["agy"]["min_remaining_fraction"] = 0.0
        lamps = {l["id"]: l for l in cockpit.warning_lights(base)}
        self.assertEqual(lamps["muse_quota"]["level"], "amber")
        self.assertEqual(lamps["agy_quota"]["level"], "red")
        self.assertEqual(lamps["mandate"]["level"], "unknown")
        self.assertEqual(lamps["autopilot"]["level"], "unknown")
        # Minor 5 (weekly-only choice): a hot short window with a
        # cool week is green; a missing weekly value is unknown.
        base["quota"]["muse"]["weekly_used_percent"] = 10.0
        base["quota"]["muse"]["window_used_percent"] = 96.0
        lamps = {l["id"]: l for l in cockpit.warning_lights(base)}
        self.assertEqual(lamps["muse_quota"]["level"], "green")
        base["quota"]["muse"]["weekly_used_percent"] = None
        lamps = {l["id"]: l for l in cockpit.warning_lights(base)}
        self.assertEqual(lamps["muse_quota"]["level"], "unknown")
        # Minor 4: any mandate object alone never turns the lamp green.
        base["mandate"] = {"machine_readable": True,
                           "mandate_until": "2999-01-01T00:00:00+00:00"}
        lamps = {l["id"]: l for l in cockpit.warning_lights(base)}
        self.assertEqual(lamps["mandate"]["level"], "unknown")

    def test_quota_lamps_only_for_vendors_in_use(self):
        # Meters and lamps exist only for used subscription vendors:
        # a codex-only (API) project gets no muse/agy quota lamps.
        base = {"tasks": [], "warnings": {"restart": []},
                "runs": [{"vendor": "codex", "liveness": "dead"}],
                "worktrees": [], "heartbeat": {}, "questions": [],
                "mandate": {}, "validation_errors": [],
                "quota": {"muse": {"status": "ok", "weekly_used_percent": 96.0,
                                   "window_used_percent": 10.0},
                          "agy": {"status": "ok", "min_remaining_fraction": 0.0}}}
        ids = [l["id"] for l in cockpit.warning_lights(base)]
        self.assertNotIn("muse_quota", ids)
        self.assertNotIn("agy_quota", ids)
        base["runs"] = [{"vendor": "muse", "liveness": "live"}]
        ids = [l["id"] for l in cockpit.warning_lights(base)]
        self.assertIn("muse_quota", ids)
        self.assertNotIn("agy_quota", ids)

    def test_quota_lamps_absent_when_no_runs_in_use(self):
        # Strict rule: with no runs at all (overview / zero-run
        # project) there is no quota lamp, even when quota data was
        # collected for the account.
        base = {"tasks": [], "warnings": {"restart": []}, "runs": [],
                "worktrees": [], "heartbeat": {}, "questions": [],
                "mandate": {}, "validation_errors": [],
                "quota": {"muse": {"status": "ok", "weekly_used_percent": 96.0,
                                   "window_used_percent": 10.0},
                          "agy": {"status": "ok", "min_remaining_fraction": 0.0}}}
        ids = [l["id"] for l in cockpit.warning_lights(base)]
        self.assertNotIn("muse_quota", ids)
        self.assertNotIn("agy_quota", ids)
        base["runs"] = [{"vendor": "agy", "liveness": "dead"}]
        ids = [l["id"] for l in cockpit.warning_lights(base)]
        self.assertNotIn("muse_quota", ids)
        self.assertIn("agy_quota", ids)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_quota_panel_shows_cost_not_gauges_for_api_vendors(self):
        # Used API vendor (no subscription quota returned): no gauges,
        # cost is the headline meter with its source named.
        snap = {"project": {"name": "x"}, "tasks": [], "frontier": [],
                "lamps": [], "generated_at": NOW.isoformat(),
                "poll_seconds": 300,
                "runs": [{"vendor": "codex", "model_requested": "gpt-x"}],
                "quota": {"muse": {"status": "ok", "window_used_percent": 5.0,
                                   "weekly_used_percent": 5.0},
                          "agy": {"status": "ok", "min_remaining_fraction": 0.5,
                                  "buckets": []}}}
        rendered = render_page_js(snap, "panelQuota(SNAPSHOT)")
        self.assertNotIn("Muse account", rendered)
        self.assertNotIn("Agy quota · tightest", rendered)
        self.assertNotIn("Claude quota", rendered)
        self.assertNotIn("Codex quota", rendered)
        self.assertIn("Cost (API billing)", rendered)
        self.assertIn("openai-usage", rendered)
        # Used subscription vendor: its gauge returns, cost stays for codex.
        snap["runs"] = [{"vendor": "muse"}, {"vendor": "codex"}]
        rendered = render_page_js(snap, "panelQuota(SNAPSHOT)")
        self.assertIn("Muse account · window", rendered)
        self.assertIn("Cost (API billing)", rendered)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_quota_gauges_absent_without_runs_in_use(self):
        # Overview snapshots carry no runs key and a zero-run project
        # has none either: strict rule shows no gauge for any vendor,
        # so the overview falls back to its no-data note.
        snap = {"project": {"name": "x"}, "tasks": [], "frontier": [],
                "lamps": [], "generated_at": NOW.isoformat(),
                "poll_seconds": 300,
                "quota": {"muse": {"status": "ok", "window_used_percent": 5.0,
                                   "weekly_used_percent": 5.0},
                          "agy": {"status": "ok", "min_remaining_fraction": 0.5,
                                  "buckets": []}}}
        self.assertEqual(render_page_js(snap, "quotaGauges(SNAPSHOT)"), "")
        snap["runs"] = []
        self.assertEqual(render_page_js(snap, "quotaGauges(SNAPSHOT)"), "")
        overview = dict(snap, mode="overview", projects=[], registry={},
                        errors=[], quota_shared_note="shared note")
        del overview["runs"]
        rendered = render_page_js(
            overview,
            "(renderOverview(SNAPSHOT), document.getElementById('app').innerHTML)")
        self.assertIn("No subscription quota data for any account.", rendered)
        self.assertNotIn("Muse account · window", rendered)
        # Control: a used subscription vendor brings its gauge back.
        snap["runs"] = [{"vendor": "muse"}]
        rendered = render_page_js(snap, "quotaGauges(SNAPSHOT)")
        self.assertIn("Muse account · window", rendered)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_used_subscription_vendor_with_unknown_quota_is_not_api_cost(self):
        # Used muse/agy whose quota collection failed (status != ok,
        # no percents) is subscription-with-unknown-quota, not API:
        # no cost row for it, and the panel says its quota is unknown.
        snap = {"project": {"name": "x"}, "tasks": [], "frontier": [],
                "lamps": [], "generated_at": NOW.isoformat(),
                "poll_seconds": 300,
                "runs": [{"vendor": "muse"}],
                "quota": {"muse": {"status": "unknown",
                                   "window_used_percent": None,
                                   "weekly_used_percent": None},
                          "agy": {"status": "unknown",
                                  "min_remaining_fraction": None,
                                  "buckets": []}}}
        rendered = render_page_js(snap, "panelQuota(SNAPSHOT)")
        self.assertIn("Muse quota unknown", rendered)
        self.assertNotIn("muse cost", rendered)
        self.assertNotIn("Cost (API billing)", rendered)
        snap["runs"] = [{"vendor": "agy"}]
        rendered = render_page_js(snap, "panelQuota(SNAPSHOT)")
        self.assertIn("Agy quota unknown", rendered)
        self.assertNotIn("agy cost", rendered)
        # An API vendor alongside still gets its own cost row.
        snap["runs"] = [{"vendor": "muse"}, {"vendor": "codex"}]
        rendered = render_page_js(snap, "panelQuota(SNAPSHOT)")
        self.assertIn("Muse quota unknown", rendered)
        self.assertNotIn("muse cost", rendered)
        self.assertIn("codex cost", rendered)

    def test_autopilot_red_when_expired_or_not_loaded(self):
        self.write_heartbeat(cfg_until="2026-12-11T09:00:00+00:00")
        self.runner.scheduler_rc = 0
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertTrue(snap["heartbeat"]["installed"])
        self.assertTrue(snap["heartbeat"]["expired"])
        self.assertEqual(lamp(snap, "autopilot")["level"], "red")
        self.assertEqual(snap["heartbeat"]["effective_until"],
                         "2026-12-11T09:00:00+00:00")


class TestUnknownStates(CockpitCase):
    """Major 3 / Minor 6: unknown must never render green."""

    def test_plan_load_failure_lamps_not_green(self):
        plan = os.path.join(self.tmp, "BROKEN.md")
        with open(plan, "w", encoding="utf-8") as fh:
            fh.write("# Broken plan\n\nno jstack-graph block here\n")
        snap = self.collector(plan).snapshot()
        self.assertTrue(snap["plan_error"])
        self.assertEqual(lamp(snap, "graph")["level"], "red")
        for lamp_id in ("restart", "review", "worktrees", "questions"):
            self.assertEqual(lamp(snap, lamp_id)["level"], "unknown", lamp_id)

    def test_agents_lamp_unknown_when_plan_fails_with_live_run(self):
        """Minor 3: a live run cannot make agents green when the
        plan (and so task truth) failed to load."""
        plan = os.path.join(self.tmp, "BROKEN.md")
        with open(plan, "w", encoding="utf-8") as fh:
            fh.write("# Broken plan\n\nno jstack-graph block here\n")
        runs.write_run(self.runs_dir, run_record())
        snap = self.collector(plan, pid_alive=lambda pid: True).snapshot()
        self.assertTrue(snap["plan_error"])
        self.assertEqual(snap["runs"][0]["liveness"], "live")
        self.assertEqual(lamp(snap, "agents")["level"], "unknown")

    def test_missing_git_lamps_unknown(self):
        self.runner.git_head_rc = 1
        graph = make_graph(task(
            "T1", status="review", branch="feat/t1", tip_sha=TIP_SHA,
            review={"sha": TIP_SHA, "verdict": "pass", "reviewer": "rev"}))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertFalse(snap["git_available"])
        for lamp_id in ("restart", "review", "worktrees"):
            self.assertEqual(lamp(snap, lamp_id)["level"], "unknown", lamp_id)

    def test_dirty_unowned_worktree_raises_worktrees_lamp(self):
        """Minor 6: a dirty worktree with no owning task still counts."""
        self.runner.worktree_text = porcelain([
            (self.repo, HEAD_SHA, "main"), ("/tmp/other", HEAD_SHA, "feat/other")])
        self.runner.dirty_by_path = {"/tmp/other": " M x.py\n", self.repo: ""}
        graph = make_graph(task("T1", status="ready", branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(lamp(snap, "worktrees")["level"], "amber")

    def test_branch_without_worktree_has_merged_and_upstream(self):
        """Minor 6: known branch heads get git state without a worktree."""
        self.runner.branch_heads = {"feat/t1": TIP_SHA, "main": HEAD_SHA}
        self.runner.worktree_text = porcelain([(self.repo, HEAD_SHA, "main")])
        self.runner.upstreams = {"feat/t1": "e" * 40}
        self.runner.left_right = {"main...feat/t1": "1\t2\n",
                                  "feat/t1...feat/t1@{upstream}": "3\t1\n"}
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1",
                                base_sha=BASE_SHA, tip_sha=TIP_SHA))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        info = snap["tasks"][0]
        self.assertEqual(info["real_tip"], TIP_SHA)
        self.assertEqual(info["upstream_ahead"], 3)
        self.assertEqual(info["upstream_behind"], 1)
        self.assertIs(info["merged"], False)
        self.assertTrue(info["merged_reason"])

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_review_chip_unknown_when_tip_unknown(self):
        """Major 3 (chip): no real tip means the review chip is unknown.

        Asserts the rendered panelGraph output, not a JS source literal
        that would be present in the page even if never rendered."""
        snap = {"project": {"name": "x"}, "tasks": [
            {"id": "T1", "title": "t", "status": "review", "blocked_by": [],
             "branch": "feat/t1", "real_tip": None,
             "review": {"sha": REVIEW_SHA, "verdict": "pass"},
             "gate": "unknown - not run by the cockpit"}],
            "frontier": [], "lamps": [], "runs": [],
            "generated_at": NOW.isoformat(), "poll_seconds": 300}
        rendered = render_page_js(snap, "panelGraph(SNAPSHOT)")
        self.assertIn("real tip unknown", rendered)
        self.assertIn('class="chip unknown"', rendered)
        self.assertNotIn("covers the tip", rendered)

    def test_gate_text_non_string_sha_degrades_to_unknown(self):
        # A non-string review SHA or real tip must never raise TypeError
        # from slicing; the gate degrades to unknown instead of ok/red.
        for bad_sha in (1234567, ["d" * 40], {"sha": "d" * 40}):
            text = cockpit._gate_text(
                {"status": "review",
                 "review": {"sha": bad_sha, "verdict": "pass"},
                 "verifications": [], "acceptance_criteria": ["T1-AC1"]},
                {"real_tip": TIP_SHA})
            self.assertTrue(text.startswith("unknown"), (bad_sha, text))
        text = cockpit._gate_text(
            {"status": "review",
             "review": {"sha": REVIEW_SHA, "verdict": "pass"},
             "verifications": [], "acceptance_criteria": ["T1-AC1"]},
            {"real_tip": 987654})
        self.assertTrue(text.startswith("unknown"), text)
        # String SHAs still gate as before: stale review is RED.
        text = cockpit._gate_text(
            {"status": "review",
             "review": {"sha": REVIEW_SHA, "verdict": "pass"},
             "verifications": []},
            {"real_tip": TIP_SHA})
        self.assertTrue(text.startswith("RED stale review"), text)

    def test_restart_warnings_non_string_base_sha(self):
        graph = make_graph(task("T1", status="ready", branch="feat/t1",
                                base_sha=12345678))
        git = {"available": True, "branch_heads": {"feat/t1": TIP_SHA},
               "worktrees": [], "tasks": {"T1": {}}}
        warnings = cockpit._restart_warnings(graph, git, self.repo)
        self.assertTrue(any("feat/t1" in w for w in warnings), warnings)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_chip_and_lamp_level_cannot_break_out_of_class(self):
        # A hostile/unknown level must fall back to "unknown" in the
        # class attribute instead of being interpolated raw.
        snap = {"project": {"name": "x"}, "tasks": [], "lamps": [],
                "frontier": [], "runs": [],
                "generated_at": NOW.isoformat(), "poll_seconds": 300}
        expr = ("chip('bad\" onmouseover=\"alert(1)', 'hi') + "
                "lampHtml({level: 'bad\" onmouseover=\"alert(2)', "
                "label: 'Lamp', detail: 'detail'})")
        rendered = render_page_js(snap, expr)
        self.assertIn('class="chip unknown"', rendered)
        self.assertIn('class="lamp unknown"', rendered)
        self.assertNotIn("onmouseover", rendered)
        self.assertIn(">hi</span>", rendered)


class TestHeartbeatExpiry(CockpitCase):
    def test_expiry_crossing_with_unchanged_files(self):
        """Major 4: expiry recomputes from the cache as time passes."""
        state = self.write_heartbeat(cfg_until="2026-12-11T10:30:00+00:00")
        session_dir = os.path.join(state, "session.lock")
        os.makedirs(session_dir, exist_ok=True)
        with open(os.path.join(session_dir, "info.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"ts": "2026-12-11T09:31:00+00:00",
                       "ttl_seconds": 3600, "pid": os.getpid()}, fh)
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        col = self.collector(plan)
        snap = col.snapshot()
        self.assertFalse(snap["heartbeat"]["expired"])
        self.assertTrue(snap["heartbeat"]["session_live"])
        self.assertEqual(lamp(snap, "autopilot")["level"], "green")
        # Files stop changing when the heartbeat expires; time does not.
        self.clock.advance(32 * 60)
        snap = col.snapshot()
        self.assertTrue(snap["heartbeat"]["expired"])
        self.assertFalse(snap["heartbeat"]["session_live"])
        self.assertEqual(lamp(snap, "autopilot")["level"], "red")


class TestQuotaCacheContract(CockpitCase):
    def test_collect_quota_honours_dict_cache(self):
        """Minor 3 (honour-the-cache choice): a dict cache is used."""
        self.runner.muse_rc = 0
        self.runner.agy_rc = 0
        cache = {}
        first = cockpit.collect_quota(runner=self.runner, cache=cache,
                                      now=self.clock)
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        second = cockpit.collect_quota(runner=self.runner, cache=cache,
                                       now=self.clock)
        self.assertEqual(second, first)
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        self.clock.advance(301)
        cockpit.collect_quota(runner=self.runner, cache=cache, now=self.clock)
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 2)


class TestNoLeaks(CockpitCase):
    def _leak_snapshot(self):
        brief = os.path.join(self.tmp, "brief.md")
        with open(brief, "w", encoding="utf-8") as fh:
            fh.write("brief body %s\n" % SECRET)
        digest = hashlib.sha256(pathlib.Path(brief).read_bytes()).hexdigest()
        graph = make_graph(task(
            "T1", status="in_progress", branch="feat/t1",
            title="<script>alert(1)</script> title"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(
            brief={"path": brief, "sha256": digest, "bytes": 42},
            report={"path": "/tmp/report-%s.md" % SECRET},
            context_files_declared=[{"path": "src/x.py", "sha256": digest,
                                     "bytes": 7}]))
        with open(os.path.join(self.runs_dir, "broken.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{not json")
        self.write_heartbeat(lines=[
            "2026-12-11T09:30:00+00:00 outcome=ok exit=0 sha=%s mode=active" % HEAD_SHA,
            '2026-12-11T09:31:00+00:00 finding="%s"' % SECRET])
        return self.collector(plan, pid_alive=lambda pid: True).snapshot()

    def test_page_has_no_inline_style_attributes(self):
        """Minor 1: a CSP nonce permits a style element, never a
        style attribute, so all page styling lives in classes in
        the nonce'd stylesheet (dynamic values included)."""
        snap = self._leak_snapshot()
        page = cockpit.render_html(snap)
        for blob in (page, cockpit._PAGE_JS, cockpit._PAGE_CSS):
            self.assertNotIn('style="', blob)
            self.assertNotIn("style='", blob)
            self.assertNotIn("setAttribute('style'", blob)
            self.assertNotIn('setAttribute("style"', blob)
        # The dynamic tick heights and timeline colours survive as
        # classes in the nonce'd stylesheet.
        self.assertIn(".sched .tick.bad{height:26px", cockpit._PAGE_CSS)
        self.assertIn("dot-'+(e.kind===", cockpit._PAGE_JS)

    def test_html_escapes_plan_text(self):
        snap = self._leak_snapshot()
        page = cockpit.render_html(snap)
        self.assertNotIn("<script>alert", page)
        self.assertIn("\\u003cscript", page)
        # The client's esc() is the second line of defence.
        self.assertIn('"&amp;"', cockpit._PAGE_JS)
        self.assertIn("&lt;", cockpit._PAGE_JS)

    def test_secret_sentinel_in_brief_never_rendered(self):
        snap = self._leak_snapshot()
        page = cockpit.render_html(snap)
        blob = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(SECRET, page)
        self.assertNotIn("brief.md", blob)
        self.assertEqual(snap["runs_corrupt"], 1)
        # Declared context keeps only path, bytes and 12 hash chars.
        declared = snap["runs"][0]["context_declared"][0]
        self.assertEqual(sorted(declared), ["bytes", "path", "sha256_12"])
        self.assertEqual(len(declared["sha256_12"]), 12)
        # last-run.out contributed size and time only.
        self.assertIn("bytes", snap["heartbeat"]["last_run_out"])

    def test_snapshot_json_has_no_content_fields(self):
        snap = self._leak_snapshot()
        keys = all_keys(snap)
        for forbidden in ("brief_text", "prompt", "env", "token"):
            self.assertNotIn(forbidden, keys)
        self.assertTrue(keys.isdisjoint(cockpit.FORBIDDEN_KEYS),
                        keys & cockpit.FORBIDDEN_KEYS)
        # Never claims an agent is sandboxed or isolated.
        self.assertIsNone(snap["runs"][0]["sandbox_claim"])
        self.assertIsNone(snap["runs"][0]["context_observed"])
        blob = json.dumps(snap).lower()
        self.assertNotIn('"sandboxed": true', blob)

    def test_no_future_version_promises_in_snapshot_or_html(self):
        # 2.0.0 ships what earlier drafts deferred: user-facing text must
        # not promise that a feature "arrives in v2" or "comes first in v2".
        snap = self._leak_snapshot()
        blob = json.dumps(snap)
        self.assertNotIn("in v2", blob)
        self.assertNotIn("cockpit v2", blob)
        self.assertIn("Not observed", snap["runs"][0]["context_observed_note"])
        html = cockpit.render_html(snap)
        self.assertNotIn("in v2", html)
        self.assertNotIn("come first in v2", html)
        self.assertNotIn("in v1", html)


class TestCadence(CockpitCase):
    def test_git_and_quota_cache_cadence_with_fake_clock(self):
        """R4/AC4: git at most every 45 s (or manual), quota every 5 min."""
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        self.runner.branch_heads = {"feat/t1": TIP_SHA}
        self.runner.worktree_text = porcelain([("/tmp/wt", TIP_SHA, "feat/t1")])
        self.runner.muse_rc = 0
        self.runner.agy_rc = 0
        plan = write_plan(self.tmp, graph)
        col = self.collector(plan)
        col.snapshot()
        git0 = self.runner.count("git", "-C", self.repo, "rev-parse", "--verify", "HEAD")
        quota0 = self.runner.count("muse", "usage", "--json")
        self.assertEqual(git0, 1)
        self.assertEqual(quota0, 1)
        self.clock.advance(10)
        snap = col.snapshot()
        self.assertEqual(self.runner.count(
            "git", "-C", self.repo, "rev-parse", "--verify", "HEAD"), 1)
        self.assertEqual(snap["sources"]["git"]["age_seconds"], 10)
        self.clock.advance(34)  # 44 s total: still cached
        col.snapshot()
        self.assertEqual(self.runner.count(
            "git", "-C", self.repo, "rev-parse", "--verify", "HEAD"), 1)
        self.clock.advance(2)  # 46 s: git refreshed, quota not
        col.snapshot()
        self.assertEqual(self.runner.count(
            "git", "-C", self.repo, "rev-parse", "--verify", "HEAD"), 2)
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        col.snapshot(refresh=True)  # manual refresh bypasses the git TTL
        self.assertEqual(self.runner.count(
            "git", "-C", self.repo, "rev-parse", "--verify", "HEAD"), 3)
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        self.clock.advance(300)
        col.snapshot()
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 2)

    def test_plan_and_registry_reread_on_mtime_change(self):
        graph = make_graph(task("T1", status="ready", title="before"))
        plan = write_plan(self.tmp, graph)
        col = self.collector(plan)
        self.assertEqual(col.snapshot()["tasks"][0]["title"], "before")
        graph2 = make_graph(task("T1", status="ready", title="after-change"))
        write_plan(self.tmp, graph2)
        st = os.stat(plan)
        os.utime(plan, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.assertEqual(col.snapshot()["tasks"][0]["title"], "after-change")
        runs.write_run(self.runs_dir, run_record())
        snap = col.snapshot()
        self.assertEqual(len(snap["runs"]), 1)

    def test_no_parallel_git_burst_under_concurrency(self):
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        self.runner.branch_heads = {"feat/t1": TIP_SHA}
        self.runner.worktree_text = porcelain([("/tmp/wt", TIP_SHA, "feat/t1")])
        plan = write_plan(self.tmp, graph)
        col = self.collector(plan)
        threads = [threading.Thread(target=col.snapshot) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.runner.count(
            "git", "-C", self.repo, "rev-parse", "--verify", "HEAD"), 1)

    def test_default_repo_and_runs_dir_resolved_once_via_runner(self):
        """Major 5: with repo/runs_dir omitted, resolution goes through
        the runner exactly once in __init__, never per poll."""
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        self.runner.branch_heads = {"feat/t1": TIP_SHA}
        self.runner.worktree_text = porcelain([("/tmp/wt", TIP_SHA, "feat/t1")])
        plan = write_plan(self.tmp, graph)
        col = cockpit.Collector(plan, home=self.home, runner=self.runner,
                                now=self.clock)
        self.assertEqual(col.repo, self.tmp)
        self.assertEqual(col.runs_dir,
                         os.path.join(os.path.realpath(
                             os.path.join(self.tmp, ".git")), "jstack", "runs"))
        for _ in range(3):
            col.snapshot()
            self.clock.advance(10)
        self.assertEqual(self.runner.count(
            "git", "-C", self.tmp, "rev-parse", "--show-toplevel"), 1)
        self.assertEqual(self.runner.count(
            "git", "-C", self.tmp, "rev-parse", "--git-common-dir"), 1)
        # And the cached git collection itself ran only once (30 s < TTL).
        self.assertEqual(self.runner.count(
            "git", "-C", self.tmp, "rev-parse", "--verify", "HEAD"), 1)

    def test_browser_poll_pauses_when_hidden(self):
        """Poll: snapshot-driven interval, hidden-tab pause, manual refresh.

        The page timer must read poll_seconds from the snapshot (the
        single source of truth) with only the 120 s default as a
        missing-value fallback; no second hard-coded interval."""
        snap = {"project": {"name": "x"}, "tasks": [], "lamps": [],
                "poll_seconds": 120}
        page = cockpit.render_html(snap)
        self.assertIn("document.hidden", page)
        self.assertIn("visibilitychange", page)
        self.assertIn("SNAPSHOT.poll_seconds", page)
        self.assertNotIn("POLL_MS", page)
        self.assertNotIn("10000", page)
        # One request in flight; next poll scheduled after settle.
        self.assertIn("fetchInFlight", page)
        self.assertIn("schedulePoll(pollMs())", page)
        # Returning to a fresh tab waits the remaining time.
        self.assertIn("pollMs() - elapsed", page)
        self.assertIn("/api/snapshot.json", page)
        self.assertIn("refresh=1", page)
        self.assertIn("STALE SNAPSHOT", page)  # stale banner for failed polls
        # Nit 2: the 1 s runtime ticker must pause on a stale snapshot.
        self.assertIn("snapshotStale", page)
        self.assertIn("if(snapshotStale) return", page)


class _FakeSock:
    """One-request socket stand-in so handler logic is testable
    without a real bind (some sandboxes forbid loopback binds)."""

    def __init__(self, raw):
        self._raw = io.BytesIO(raw)
        self._out = io.BytesIO()

    def makefile(self, mode, *args, **kw):
        return self._out if "b" in mode and "r" not in mode else self._raw

    def sendall(self, data):
        self._out.write(data)

    def settimeout(self, value):
        pass

    def setsockopt(self, *args):
        pass


def run_handler_once(snapshot_fn, method, path, host="127.0.0.1", body=b"",
                     extra_headers=None):
    handler_cls = cockpit.make_handler(snapshot_fn)
    extra = "".join("%s: %s\r\n" % (k, v)
                    for k, v in (extra_headers or {}).items())
    raw = ("%s %s HTTP/1.1\r\nHost: %s\r\nContent-Length: %d\r\n"
           "Connection: close\r\n%s\r\n" % (method, path, host, len(body), extra)
           ).encode("utf-8") + body
    sock = _FakeSock(raw)
    # BaseHTTPRequestHandler(request, client_address, server) runs the
    # request during construction via handle().
    handler_cls(sock, ("127.0.0.1", 54321), _StubServer())
    out = sock._out.getvalue().decode("utf-8", "replace")
    head, _sep, payload = out.partition("\r\n\r\n")
    lines = head.split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        if ": " in line:
            key, value = line.split(": ", 1)
            headers[key.lower()] = value
    return status, headers, payload


class _StubServer:
    server_address = ("127.0.0.1", 7654)
    daemon_threads = True


class TestHandlerLogic(CockpitCase):
    """Handler verdicts (AC2) proven without a socket bind."""

    def _snapshot_fn(self, refresh=False):
        return {"v": 1, "frontier": ["T1"], "read_only": True,
                "project": {"name": "proj"}, "tasks": [], "lamps": []}

    def assert_csp_nonce(self, headers, body):
        """Blocker: the CSP must permit the page's own inline code.

        The nonce in script-src/style-src must match the nonce
        attributes on both inline tags in the served page.
        """
        import re as _re
        csp = headers.get("content-security-policy", "")
        self.assertTrue(csp.startswith("default-src 'self'"), csp)
        script_nonce = _re.search(r"script-src 'self' 'nonce-([^']+)'", csp)
        style_nonce = _re.search(r"style-src 'self' 'nonce-([^']+)'", csp)
        self.assertIsNotNone(script_nonce, csp)
        self.assertIsNotNone(style_nonce, csp)
        nonce = script_nonce.group(1)
        self.assertEqual(style_nonce.group(1), nonce)
        self.assertIn('<script nonce="%s">' % nonce, body)
        self.assertIn('<style nonce="%s">' % nonce, body)
        return nonce

    def test_csp_nonce_is_per_response(self):
        _s1, h1, _b1 = run_handler_once(self._snapshot_fn, "GET", "/")
        _s2, h2, _b2 = run_handler_once(self._snapshot_fn, "GET", "/")
        self.assertNotEqual(h1.get("content-security-policy"),
                            h2.get("content-security-policy"))

    def test_arbitrary_methods_are_405(self):
        """Minor 1: unmapped methods get 405, never the default 501."""
        for method in ("PROPFIND", "BREW", "MKCOL", "FOOBAR"):
            status, headers, _body = run_handler_once(
                self._snapshot_fn, method, "/api/snapshot.json")
            self.assertEqual(status, 405, method)
            self.assertEqual(headers.get("allow"), "GET, HEAD", method)

    def test_refresh_ignored_cross_origin(self):
        """Minor 2: cross-site or foreign-Origin refresh is ignored."""
        seen = []

        def recording_fn(refresh=False):
            seen.append(refresh)
            return self._snapshot_fn()

        run_handler_once(recording_fn, "GET", "/api/snapshot.json?refresh=1",
                         extra_headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(seen, [False])
        seen.clear()
        run_handler_once(recording_fn, "GET", "/api/snapshot.json?refresh=1",
                         extra_headers={"Origin": "https://evil.example.com"})
        self.assertEqual(seen, [False])
        seen.clear()
        run_handler_once(recording_fn, "GET", "/api/snapshot.json?refresh=1",
                         extra_headers={"Origin": "http://127.0.0.1:7654"})
        self.assertEqual(seen, [True])
        seen.clear()
        run_handler_once(recording_fn, "GET", "/api/snapshot.json?refresh=1")
        self.assertEqual(seen, [True])

    def test_snapshot_failure_is_generic_500(self):
        """Minor 7: exception text never reaches the client."""
        def boom(refresh=False):
            raise RuntimeError("detail %s /home/secret/path" % SECRET)

        status, _headers, body = run_handler_once(boom, "GET", "/api/snapshot.json")
        self.assertEqual(status, 500)
        self.assertNotIn(SECRET, body)
        self.assertNotIn("/home/secret/path", body)
        self.assertIn("snapshot failed", body)

    def test_handler_rejects_post_and_bad_host(self):
        status, headers, _body = run_handler_once(
            self._snapshot_fn, "POST", "/api/snapshot.json", body=b"{}")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("allow"), "GET, HEAD")
        status, _h, _b = run_handler_once(self._snapshot_fn, "PUT", "/")
        self.assertEqual(status, 405)
        status, _h, _b = run_handler_once(
            self._snapshot_fn, "GET", "/", host="evil.example.com")
        self.assertEqual(status, 400)
        status, _h, _b = run_handler_once(
            self._snapshot_fn, "GET", "/", host="localhost:7654")
        self.assertEqual(status, 200)

    def test_handler_unknown_path_is_404(self):
        for path in ("/nope", "/api/other", "/../PLAN.md", "/static/x.css"):
            status, _h, _b = run_handler_once(self._snapshot_fn, "GET", path)
            self.assertEqual(status, 404, path)
        status, _h, body = run_handler_once(self._snapshot_fn, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body.strip(), "ok")

    def test_routes_headers_and_no_cors(self):
        status, headers, body = run_handler_once(self._snapshot_fn, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("MAKEITSO COCKPIT", body)
        self.assert_csp_nonce(headers, body)
        self.assertNotIn("access-control-allow-origin", headers)
        status, _h, body = run_handler_once(self._snapshot_fn, "HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, "")
        status, headers, body = run_handler_once(
            self._snapshot_fn, "GET", "/api/snapshot.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        self.assertEqual(json.loads(body)["frontier"], ["T1"])

    def test_serve_binds_literal_loopback_in_source(self):
        import inspect
        for fn in (cockpit.serve, cockpit.make_server, cockpit._bind_server):
            self.assertTrue(
                '"127.0.0.1"' in inspect.getsource(fn)
                or "_bind_server" in inspect.getsource(fn),
                fn.__name__)
        source = pathlib.Path(SKILL, "cockpit.py").read_text(encoding="utf-8")
        self.assertNotIn('"0.0.0.0"', source)
        self.assertNotIn("'0.0.0.0'", source)


class TestServer(CockpitCase):
    """Real ephemeral-port tests; skipped only where the sandbox
    itself forbids binding loopback sockets."""

    def setUp(self):
        super().setUp()
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        self.plan = plan
        try:
            server, _collector = cockpit.make_server(
                plan, repo=self.repo, runs_dir=self.runs_dir, home=self.home,
                runner=self.runner, now=self.clock, port=0)
        except PermissionError:
            self.skipTest("loopback bind not permitted in this environment")
        self.server = server
        self.port = server.server_address[1]
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

    def request(self, method, path, host=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if host is not None:
            headers["Host"] = host
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def test_server_binds_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_handler_rejects_post_and_bad_host(self):
        resp, _data = self.request("POST", "/api/snapshot.json", body="{}")
        self.assertEqual(resp.status, 405)
        resp, _data = self.request("GET", "/", host="evil.example.com")
        self.assertEqual(resp.status, 400)

    def test_handler_unknown_path_is_404(self):
        resp, _data = self.request("GET", "/nope")
        self.assertEqual(resp.status, 404)
        resp, data = self.request("GET", "/healthz")
        self.assertEqual(resp.status, 200)
        identity = json.loads(data.decode("utf-8"))
        self.assertEqual(identity["service"], "jstack-cockpit")
        self.assertEqual(identity["mode"], "single")
        self.assertIn("plan_path", identity)

    def test_routes_headers_and_no_cors(self):
        resp, data = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"MAKEITSO COCKPIT", data)
        # Blocker: CSP nonce in the header must match both inline tags.
        headers = {k.lower(): v for k, v in resp.getheaders()}
        TestHandlerLogic("test_routes_headers_and_no_cors").assert_csp_nonce(
            headers, data.decode("utf-8", "replace"))
        self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))
        resp, _data = self.request("PROPFIND", "/api/snapshot.json")
        self.assertEqual(resp.status, 405)
        resp, data = self.request("GET", "/api/snapshot.json")
        self.assertEqual(resp.status, 200)
        payload = json.loads(data.decode("utf-8"))
        self.assertEqual(payload["frontier"], ["T1"])


class TestMergedEquivalenceRealGit(CockpitCase):
    """Major 2: cockpit merged verdicts equal jstack_cli.is_merged
    on real repositories, including both review probe cases."""

    def _repo_with_base(self, name):
        repo = os.path.join(self.tmp, name)
        os.makedirs(repo)
        git_cli(repo, "init", "-q", "-b", "main")
        with open(os.path.join(repo, "base.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        git_cli(repo, "add", "base.txt")
        git_cli(repo, "commit", "-q", "-m", "base")
        return repo, git_cli(repo, "rev-parse", "HEAD")

    def _commit_file(self, repo, name, text, message):
        with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
            fh.write(text)
        git_cli(repo, "add", name)
        git_cli(repo, "commit", "-q", "-m", message)
        return git_cli(repo, "rev-parse", "HEAD")

    def _assert_equivalent(self, repo, task_data):
        graph = make_graph(task_data)
        cli_merged, cli_reason = jc.is_merged(task_data, repo, "main")
        got = cockpit.collect_git(graph, repo)  # default (real) runner
        info = got["tasks"][task_data["id"]]
        self.assertEqual(info["merged"], cli_merged,
                         "cockpit=%r (%s) cli=%r (%s)"
                         % (info["merged"], info["merged_reason"],
                            cli_merged, cli_reason))
        return cli_merged, info

    def test_fresh_branch_at_base_is_not_merged(self):
        """Review probe 1: branch at base, main advanced past it."""
        repo, base = self._repo_with_base("probe-fresh")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        git_cli(repo, "checkout", "-q", "main")
        self._commit_file(repo, "main.txt", "main\n", "main advances")
        merged, info = self._assert_equivalent(repo, task(
            "T1", status="in_progress", branch="feat/t1", base_sha=base))
        self.assertFalse(merged)
        self.assertIn("zero own commits beyond base", info["merged_reason"])

    def test_review_sha_equal_to_base_is_not_merged(self):
        """Review probe 2: review.sha == base_sha must not count."""
        repo, base = self._repo_with_base("probe-review-base")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        tip = self._commit_file(repo, "feat.txt", "feat\n", "feat work")
        git_cli(repo, "checkout", "-q", "main")
        self._commit_file(repo, "main.txt", "main\n", "main advances")
        merged, _info = self._assert_equivalent(repo, task(
            "T1", status="review", branch="feat/t1", base_sha=base,
            tip_sha=tip,
            review={"sha": base, "verdict": "pass", "reviewer": "rev"}))
        self.assertFalse(merged)

    def test_ancestor_branch_is_merged(self):
        repo, base = self._repo_with_base("valid-ancestor")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        self._commit_file(repo, "feat.txt", "feat\n", "feat work")
        git_cli(repo, "checkout", "-q", "main")
        git_cli(repo, "merge", "-q", "--ff-only", "feat/t1")
        self._commit_file(repo, "main.txt", "main\n", "main on top")
        merged, info = self._assert_equivalent(repo, task(
            "T1", status="in_progress", branch="feat/t1", base_sha=base))
        self.assertTrue(merged, info["merged_reason"])

    def test_landed_record_valid_and_tip_guard(self):
        repo, base = self._repo_with_base("landed")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        tip = self._commit_file(repo, "feat.txt", "feat\n", "feat work")
        git_cli(repo, "checkout", "-q", "main")
        git_cli(repo, "-c", "user.name=t", "-c", "user.email=t@t",
                "merge", "-q", "--no-ff", "-m", "land feat", "feat/t1")
        landing = git_cli(repo, "rev-parse", "HEAD")
        merged, _info = self._assert_equivalent(repo, task(
            "T1", status="integrated", branch="feat/t1", base_sha=base,
            landed={"tip_sha": tip, "landing_sha": landing}))
        self.assertTrue(merged)
        # Guard: landed tip tied to base is not the task's own work.
        merged, info = self._assert_equivalent(repo, task(
            "T1", status="integrated", branch="feat/t1", base_sha=base,
            landed={"tip_sha": base, "landing_sha": landing}))
        self.assertFalse(merged)
        self.assertIn("own work", info["merged_reason"])

    def test_reviewed_commit_merged(self):
        repo, base = self._repo_with_base("reviewed")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        tip = self._commit_file(repo, "feat.txt", "feat\n", "feat work")
        git_cli(repo, "checkout", "-q", "main")
        git_cli(repo, "-c", "user.name=t", "-c", "user.email=t@t",
                "merge", "-q", "--no-ff", "-m", "land feat", "feat/t1")
        merged, _info = self._assert_equivalent(repo, task(
            "T1", status="integrated", branch="feat/t1", base_sha=base,
            tip_sha=tip,
            review={"sha": tip, "verdict": "pass", "reviewer": "rev"}))
        self.assertTrue(merged)

    def test_cherry_equivalent_patch_is_merged(self):
        repo, base = self._repo_with_base("cherry")
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        self._commit_file(repo, "feat.txt", "same\n", "feat work")
        git_cli(repo, "checkout", "-q", "main")
        self._commit_file(repo, "feat.txt", "same\n", "same change on main")
        merged, info = self._assert_equivalent(repo, task(
            "T1", status="in_progress", branch="feat/t1", base_sha=base))
        self.assertTrue(merged, info["merged_reason"])

    def test_upstream_counts_against_real_git(self):
        """Major 1 on real git: 2 local commits are ahead, 0 behind."""
        bare = os.path.join(self.tmp, "origin.git")
        os.makedirs(bare)
        subprocess.run(["git", "init", "-q", "--bare", bare],
                       check=True, capture_output=True, text=True)
        repo, _base = self._repo_with_base("upstream")
        git_cli(repo, "remote", "add", "origin", bare)
        git_cli(repo, "checkout", "-q", "-b", "feat/t1")
        self._commit_file(repo, "feat.txt", "one\n", "pushed work")
        git_cli(repo, "push", "-q", "-u", "origin", "feat/t1")
        self._commit_file(repo, "feat.txt", "two\n", "local one")
        self._commit_file(repo, "feat.txt", "three\n", "local two")
        graph = make_graph(task("T1", status="in_progress",
                                branch="feat/t1", base_sha=_base))
        got = cockpit.collect_git(graph, repo)  # default (real) runner
        self.assertTrue(got["available"])
        info = got["tasks"]["T1"]
        self.assertEqual(info["upstream_ahead"], 2)
        self.assertEqual(info["upstream_behind"], 0)
        self.assertIn("2 ahead / 0 behind", info["upstream"])


class TestWritesNothing(CockpitCase):
    def test_snapshot_writes_nothing(self):
        """AC3 half: plan and registry bytes are untouched by reads."""
        graph = make_graph(task("T1", status="in_progress", branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record())

        def digest_tree(path):
            out = {}
            for root, _dirs, files in os.walk(path):
                for name in files:
                    full = os.path.join(root, name)
                    with open(full, "rb") as fh:
                        out[os.path.relpath(full, path)] = hashlib.sha256(
                            fh.read()).hexdigest()
            return out

        plan_bytes = pathlib.Path(plan).read_bytes()
        before = digest_tree(self.runs_dir)
        col = self.collector(plan)
        snap = col.snapshot()
        cockpit.render_html(snap)
        col.snapshot(refresh=True)
        self.assertEqual(pathlib.Path(plan).read_bytes(), plan_bytes)
        self.assertEqual(digest_tree(self.runs_dir), before)
        leftovers = [n for n in os.listdir(self.tmp) if n.startswith(".cockpit-")]
        self.assertEqual(leftovers, [])


class TestCliAndPinnedCopy(CockpitCase):
    def test_cockpit_help_and_default_port(self):
        self.assertEqual(cockpit.DEFAULT_PORT, 7654)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as caught:
                jc.main(["cockpit", "--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("7654", out.getvalue())

    def test_html_export_produces_file(self):
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        before = pathlib.Path(plan).read_bytes()
        out_path = os.path.join(self.tmp, "COCKPIT.html")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(["--plan", plan, "--repo", self.repo,
                            "cockpit", "--html", out_path,
                            "--runs-dir", self.runs_dir])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(out_path))
        self.assertIn(out_path, out.getvalue())
        text = pathlib.Path(out_path).read_text(encoding="utf-8")
        self.assertIn("READ-ONLY", text)
        self.assertIn("generated_at", text)
        self.assertEqual(pathlib.Path(plan).read_bytes(), before)

    def test_pinned_heartbeat_copy_still_imports(self):
        """AC5: a directory with only jstack_cli.py + heartbeat.py validates."""
        pin = os.path.join(self.tmp, "pin")
        os.makedirs(pin)
        for name in ("jstack_cli.py", "heartbeat.py"):
            shutil.copy(os.path.join(SKILL, name), os.path.join(pin, name))
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(pin, graph)
        proc = subprocess.run(
            [sys.executable, os.path.join(pin, "jstack_cli.py"),
             "--plan", plan, "validate"],
            capture_output=True, text=True, cwd=pin, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("valid", proc.stdout)


class TestMultiProject(CockpitCase):
    """T3: one machine-wide server, registry projects, shared quota."""

    def setUp(self):
        super().setUp()
        import projects as projects_mod
        self._projects = projects_mod
        self.registry = projects_mod.registry_path(home=self.home)

    def register(self, name, graph):
        repo = os.path.join(self.tmp, name)
        os.makedirs(repo, exist_ok=True)
        plan = write_plan(repo, graph)
        entry = self._projects.register_project(plan, home=self.home)
        return entry, plan, repo

    def multi(self):
        return cockpit.MultiCollector(home=self.home, runner=self.runner,
                                      now=self.clock)

    def healthy_and_broken(self):
        entry, _plan, _repo = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        data = json.loads(pathlib.Path(self.registry).read_text(encoding="utf-8"))
        data["projects"].append({"id": "broken-one"})  # no plan path
        pathlib.Path(self.registry).write_text(json.dumps(data), encoding="utf-8")
        return entry

    def test_overview_shows_worst_lamp_per_project(self):
        """AC1: one server shows two test projects, worst lamp each."""
        alpha, _p, _r = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        # bravo's graph is invalid (unknown blocker), so its graph lamp
        # is red and red must win its card.
        bravo, _p2, _r2 = self.register(
            "bravo", make_graph(task("T9", status="blocked",
                                       blocked_by=["missing-task"])))
        overview = self.multi().overview()
        self.assertEqual(overview["mode"], "overview")
        by_id = {c["id"]: c for c in overview["projects"]}
        self.assertEqual(set(by_id), {alpha["id"], bravo["id"]})
        self.assertEqual(by_id[bravo["id"]]["worst_level"], "red")
        self.assertEqual(by_id[bravo["id"]]["worst_word"], "RED")
        # alpha is valid and quiet: no red or amber lamp can fire, and
        # the unknown lamps (mandate, agents) keep it off green.
        self.assertEqual(by_id[alpha["id"]]["worst_level"], "unknown")
        for card in by_id.values():
            self.assertEqual(card["counts"]["total_tasks"], 1)
            # No runs in use, so no muse/agy quota lamps: 11 - 2 = 9.
            self.assertEqual(len(card["lamps"]), 9)

    def test_quota_fetched_once_for_all_projects(self):
        """AC3: within the quota cache, both projects share one fetch."""
        self.runner.muse_rc = 0
        self.runner.agy_rc = 0
        alpha, _p, _r = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        bravo, _p2, _r2 = self.register(
            "bravo", make_graph(task("T2", status="ready")))
        multi = self.multi()
        multi.overview()
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        self.assertGreaterEqual(self.runner.count("agy", "usage", "--json"), 1)
        # Both project snapshots carry the same account quota, and a
        # second overview inside the cache runs no vendor command.
        multi.overview()
        multi.snapshot_project(alpha["id"])
        multi.snapshot_project(bravo["id"])
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 1)
        self.clock.advance(cockpit.QUOTA_TTL_SECONDS + 1)
        multi.overview()
        self.assertEqual(self.runner.count("muse", "usage", "--json"), 2)

    def test_children_share_quota_cache_and_git_lock(self):
        self.register("alpha", make_graph(task("T1", status="ready")))
        self.register("bravo", make_graph(task("T2", status="ready")))
        multi = self.multi()
        multi.overview()
        children = list(multi._collectors.values())
        self.assertEqual(len(children), 2)
        for child in children:
            self.assertIs(child._quota_cache, multi._quota_cache)
            self.assertIs(child._quota_lock, multi._quota_lock)
            self.assertIs(child._git_lock, multi._git_lock)

    def test_broken_entry_is_unknown_card_and_others_answer(self):
        """AC4: a broken registry entry gives an UNKNOWN card; the
        healthy project still answers, and its page still opens."""
        entry = self.healthy_and_broken()
        multi = self.multi()
        overview = multi.overview()
        by_id = {c["id"]: c for c in overview["projects"]}
        self.assertEqual(by_id["broken-one"]["worst_word"], "UNKNOWN")
        self.assertTrue(by_id["broken-one"]["broken"])
        self.assertFalse(by_id[entry["id"]]["broken"])
        snap = multi.snapshot_project("broken-one")
        self.assertIsNotNone(snap)
        graph_lamp = [l for l in snap["lamps"] if l["id"] == "graph"]
        self.assertEqual(len(graph_lamp), 1)
        self.assertEqual(graph_lamp[0]["level"], "unknown")
        healthy = multi.snapshot_project(entry["id"])
        self.assertEqual(healthy["frontier"], ["T1"])

    def test_project_selection_by_registry_id_only(self):
        entry, _p, _r = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        multi = self.multi()
        self.assertIsNotNone(multi.snapshot_project(entry["id"]))
        for bad in ("no-such-id", "../PLAN.md", "..", "a/b", "",
                    entry["id"] + "/api"):
            self.assertIsNone(multi.snapshot_project(bad), bad)

    def test_registry_reload_picks_up_new_project(self):
        self.register("alpha", make_graph(task("T1", status="ready")))
        multi = self.multi()
        self.assertEqual(len(multi.overview()["projects"]), 1)
        bravo, _p, _r = self.register(
            "bravo", make_graph(task("T2", status="ready")))
        overview = multi.overview()
        self.assertIn(bravo["id"], [c["id"] for c in overview["projects"]])

    def test_worst_lamp_ranking(self):
        def lvl(name):
            return {"id": name, "level": name, "label": name, "detail": ""}
        self.assertEqual(cockpit.worst_lamp([]), ("unknown", "UNKNOWN"))
        self.assertEqual(cockpit.worst_lamp([lvl("green")]), ("green", "OK"))
        self.assertEqual(cockpit.worst_lamp([lvl("green"), lvl("unknown")]),
                         ("unknown", "UNKNOWN"))
        self.assertEqual(cockpit.worst_lamp([lvl("unknown"), lvl("amber")]),
                         ("amber", "AMBER"))
        self.assertEqual(cockpit.worst_lamp([lvl("amber"), lvl("red")]),
                         ("red", "RED"))

    def test_overview_html_cards_no_inline_styles(self):
        entry = self.healthy_and_broken()
        overview = self.multi().overview()
        page = cockpit.render_html(overview,
                                   snapshot_url="/api/overview.json")
        self.assertIn("Control tower", page)
        self.assertIn("alpha", page)
        self.assertIn("UNKNOWN", page)
        self.assertIn("worst lamp", page)
        for blob in (page, cockpit._PAGE_JS, cockpit._PAGE_CSS):
            self.assertNotIn('style="', blob)
            self.assertNotIn("style='", blob)
            self.assertNotIn("setAttribute('style'", blob)
            self.assertNotIn('setAttribute("style"', blob)
        self.assertIn("/api/overview.json", page)

    def test_project_page_has_switcher_and_poll_url(self):
        entry, _p, _r = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        bravo, _p2, _r2 = self.register(
            "bravo", make_graph(task("T2", status="ready")))
        snap = self.multi().snapshot_project(entry["id"])
        self.assertEqual(snap["mode"], "multi")
        self.assertEqual(snap["project_id"], entry["id"])
        self.assertEqual({s["id"] for s in snap["project_switcher"]},
                         {entry["id"], bravo["id"]})
        url = "/p/%s/api/snapshot.json" % entry["id"]
        page = cockpit.render_html(snap, snapshot_url=url)
        self.assertIn(url, page)
        self.assertIn('id="pswitch"', page)
        self.assertIn('href="/"', page)

    def test_multi_handler_routes(self):
        """Overview, project page/API, unknown id 404, POST 405, and
        the CSP nonce still matching both inline tags (fake socket)."""
        entry = self.healthy_and_broken()
        multi = self.multi()

        def run_once(method, path, host="127.0.0.1", body=b""):
            handler_cls = cockpit.make_handler(
                multi.snapshot, overview_fn=multi.overview,
                project_fn=multi.snapshot_project)
            raw = ("%s %s HTTP/1.1\r\nHost: %s\r\nContent-Length: %d\r\n"
                   "Connection: close\r\n\r\n"
                   % (method, path, host, len(body))).encode() + body
            sock = _FakeSock(raw)
            handler_cls(sock, ("127.0.0.1", 54321), _StubServer())
            out = sock._out.getvalue().decode("utf-8", "replace")
            head, _sep, payload = out.partition("\r\n\r\n")
            status = int(head.splitlines()[0].split()[1])
            headers = {}
            for line in head.splitlines()[1:]:
                if ": " in line:
                    key, value = line.split(": ", 1)
                    headers[key.lower()] = value
            return status, headers, payload

        status, headers, body = run_once("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Control tower", body)
        TestHandlerLogic("test_routes_headers_and_no_cors").assert_csp_nonce(
            headers, body)
        self.assertNotIn("access-control-allow-origin", headers)
        status, _h, body = run_once("GET", "/api/overview.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mode"], "overview")
        status, _h, body = run_once("GET", "/api/snapshot.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mode"], "overview")
        status, _h, body = run_once("GET", "/p/%s/" % entry["id"])
        self.assertEqual(status, 200)
        self.assertIn('id="pswitch"', body)
        status, _h, body = run_once(
            "GET", "/p/%s/api/snapshot.json" % entry["id"])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["project_id"], entry["id"])
        for path in ("/p/no-such-id/", "/p/no-such-id/api/snapshot.json",
                     "/p/../", "/p/%s/extra" % entry["id"], "/api/other"):
            status, _h, _b = run_once("GET", path)
            self.assertEqual(status, 404, path)
        status, _h, _b = run_once("POST", "/p/%s/" % entry["id"], body=b"{}")
        self.assertEqual(status, 405)
        status, _h, _b = run_once("GET", "/", host="evil.example.com")
        self.assertEqual(status, 400)
        status, _h, _b = run_once("GET", "/healthz")
        self.assertEqual(status, 200)

    def test_cockpit_help_shows_multi_options(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as caught:
                jc.main(["cockpit", "--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--all", out.getvalue())
        self.assertIn("--registry", out.getvalue())
        self.assertIn("implies --all", out.getvalue())

    def test_broken_duplicate_does_not_poison_healthy_project(self):
        entry, _plan, _repo = self.register(
            "alpha", make_graph(task("T1", status="ready")))
        data = json.loads(pathlib.Path(self.registry).read_text(encoding="utf-8"))
        healthy = data["projects"][0]
        data["projects"] = [{"id": entry["id"]}, healthy]
        pathlib.Path(self.registry).write_text(json.dumps(data), encoding="utf-8")
        multi = self.multi()
        overview = multi.overview()
        by_id = {}
        for card in overview["projects"]:
            by_id.setdefault(card["id"], []).append(card)
        self.assertEqual(len(by_id[entry["id"]]), 1)
        self.assertFalse(by_id[entry["id"]][0]["broken"])
        self.assertEqual(by_id[entry["id"]][0]["counts"]["total_tasks"], 1)
        snap = multi.snapshot_project(entry["id"])
        self.assertIsNotNone(snap)
        self.assertEqual(snap["frontier"], ["T1"])

    def _embedded_snapshot(self, page):
        import re
        match = re.search(r"let SNAPSHOT = (.*);\n", page)
        self.assertIsNotNone(match)
        return json.loads(match.group(1))

    def test_placeholder_token_in_task_title_survives_render(self):
        title = "call __SNAPSHOT_URL__ and __STATIC__ now"
        entry, _plan, _repo = self.register(
            "alpha", make_graph(task("T1", title=title, status="ready")))
        snap = self.multi().snapshot_project(entry["id"])
        url = "/p/%s/api/snapshot.json" % entry["id"]
        page = cockpit.render_html(snap, snapshot_url=url)
        self.assertIn('const SNAPSHOT_URL = "%s";' % url, page)
        self.assertIn("const STATIC_EXPORT = false;", page)
        embedded = self._embedded_snapshot(page)
        self.assertEqual(embedded["tasks"][0]["title"], title)

    def test_placeholder_token_in_project_name_survives_render(self):
        repo = os.path.join(self.tmp, "alpha")
        os.makedirs(repo, exist_ok=True)
        plan = write_plan(repo, make_graph(task("T1", status="ready")))
        name = "__SNAPSHOT_URL__ __STATIC__ proj"
        self._projects.register_project(plan, home=self.home, name=name)
        overview = self.multi().overview()
        page = cockpit.render_html(overview,
                                   snapshot_url="/api/overview.json")
        self.assertIn('const SNAPSHOT_URL = "/api/overview.json";', page)
        self.assertIn("const STATIC_EXPORT = false;", page)
        embedded = self._embedded_snapshot(page)
        self.assertEqual(embedded["projects"][0]["name"], name)

    def test_cockpit_all_html_export_is_overview(self):
        self.register("alpha", make_graph(task("T1", status="ready")))
        out_path = os.path.join(self.tmp, "OVERVIEW.html")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            with contextlib.redirect_stdout(out):
                code = jc.main(["cockpit", "--all", "--registry",
                                self.registry, "--html", out_path])
        self.assertEqual(code, 0, out.getvalue())
        text = pathlib.Path(out_path).read_text(encoding="utf-8")
        self.assertIn("Control tower", text)
        self.assertIn("alpha", text)


class TestAgyObservedContext(CockpitCase):
    """T16: agy adapter feeds verified instruments only, fail-closed."""

    def _agy_setup(self, user_version=1):
        import test_agy_adapter as fixture
        agy_dir = os.path.join(self.tmp, "agy")
        db_path = os.path.join(agy_dir, fixture.CONV_ID + ".db")
        fixture.build_conversation_db(db_path, user_version=user_version)
        graph = make_graph(task("T1", status="in_progress",
                                  branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(
            vendor="agy", vendor_session_id=fixture.CONV_ID,
            model_observed=None))
        return fixture, agy_dir, plan

    def test_agy_instruments_in_snapshot_without_canary(self):
        fixture, agy_dir, plan = self._agy_setup()
        snap = self.collector(plan, agy_dir=agy_dir).snapshot()
        run = snap["runs"][0]
        self.assertEqual(run["vendor"], "agy")
        self.assertEqual(run["model_observed"], "gemini-test-1")
        obs = run["agy"]
        self.assertEqual(obs["status"], "ok")
        self.assertEqual(obs["workspace"], "/tmp/ws")
        self.assertEqual(obs["cwd"], "/tmp/ws/sub")
        self.assertEqual(obs["conversation_status"], "done")
        self.assertEqual(obs["tool_calls"]["read_file"], 1)
        self.assertEqual(obs["files_read"], ["/tmp/ws/a.md"])
        self.assertEqual(obs["files_edited"], ["/tmp/ws/b.ts"])
        self.assertEqual(obs["skills_loaded"],
                         ["skill-alpha", "skill-beta"])
        # Loaded is not invoked: the observed-skills field stays
        # unknown and the adapter reports invoked skills as unknown.
        self.assertIsNone(run["skills_observed"])
        self.assertIsNone(obs["skills_invoked"])
        self.assertEqual(obs["token_usage"]["input_tokens"], 150)
        blob = json.dumps(snap, ensure_ascii=False)
        page = cockpit.render_html(snap)
        self.assertNotIn(fixture.CANARY, blob)
        self.assertNotIn(fixture.CANARY, page)
        self.assertIn("gemini-test-1", blob)
        self.assertIn("Agy observed context", page)
        self.assertNotIn('style="', page)

    def test_schema_mismatch_is_unknown_and_page_still_renders(self):
        fixture, agy_dir, plan = self._agy_setup(user_version=2)
        snap = self.collector(plan, agy_dir=agy_dir).snapshot()
        obs = snap["runs"][0]["agy"]
        self.assertEqual(obs["status"], "unknown")
        self.assertIsNone(obs["model"])
        self.assertIsNone(obs["token_usage"])
        page = cockpit.render_html(snap)
        self.assertIn("Agy observed context", page)
        self.assertNotIn(fixture.CANARY, json.dumps(snap))

    def test_missing_conversation_file_is_unknown(self):
        graph = make_graph(task("T1", status="in_progress",
                                  branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(vendor="agy"))
        snap = self.collector(
            plan, agy_dir=os.path.join(self.tmp, "no-agy")).snapshot()
        self.assertEqual(snap["runs"][0]["agy"]["status"], "unknown")

    def test_missing_file_lookup_is_cached_for_one_ttl(self):
        graph = make_graph(task("T1", status="in_progress",
                                  branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record(vendor="agy"))
        import agy_adapter as adapter_mod
        real_find = adapter_mod.find_conversation
        calls = []

        def counting(sid, agy_dir=None, home=None):
            calls.append(sid)
            return real_find(sid, agy_dir=agy_dir, home=home)

        col = self.collector(plan, agy_dir=os.path.join(self.tmp, "none"))
        with mock.patch.object(adapter_mod, "find_conversation", counting):
            col.snapshot()
            col.snapshot()
            self.assertEqual(len(calls), 1)
            self.clock.advance(46)
            col.snapshot()
            self.assertEqual(len(calls), 2)

    def test_non_agy_run_has_no_agy_observation(self):
        graph = make_graph(task("T1", status="in_progress",
                                  branch="feat/t1"))
        plan = write_plan(self.tmp, graph)
        runs.write_run(self.runs_dir, run_record())  # vendor muse
        snap = self.collector(plan).snapshot()
        self.assertIsNone(snap["runs"][0]["agy"])

    def test_conversation_parsed_once_until_signature_changes(self):
        fixture, agy_dir, plan = self._agy_setup()
        import agy_adapter as adapter_mod
        real_read = adapter_mod.read_conversation
        calls = []

        def counting(path, expect_id=None):
            calls.append(path)
            return real_read(path, expect_id=expect_id)

        col = self.collector(plan, agy_dir=agy_dir)
        with mock.patch.object(adapter_mod, "read_conversation", counting):
            col.snapshot()
            col.snapshot()
            self.assertEqual(len(calls), 1)
            db_path = os.path.join(agy_dir, fixture.CONV_ID + ".db")
            st = os.stat(db_path)
            os.utime(db_path, ns=(st.st_atime_ns,
                                  st.st_mtime_ns + 1_000_000_000))
            col.snapshot()
            self.assertEqual(len(calls), 2)
            col.snapshot(refresh=True)
            self.assertEqual(len(calls), 3)

    def test_fifo_conversation_is_unknown_and_snapshot_answers(self):
        fixture, agy_dir, plan = self._agy_setup()
        db_path = os.path.join(agy_dir, fixture.CONV_ID + ".db")
        os.unlink(db_path)
        os.mkfifo(db_path)
        col = self.collector(plan, agy_dir=agy_dir)
        holder = {}

        def collect():
            holder["snap"] = col.snapshot()

        worker = threading.Thread(target=collect, daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(),
                         "snapshot blocked on a FIFO conversation")
        snap = holder["snap"]
        self.assertEqual(snap["runs"][0]["agy"]["status"], "unknown")
        self.assertIn("unknown", cockpit.render_html(snap))

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_unknown_file_lists_render_unknown_not_none(self):
        fixture, agy_dir, plan = self._agy_setup()
        import sqlite3 as _s3
        db_path = os.path.join(agy_dir, fixture.CONV_ID + ".db")
        conn = _s3.connect(db_path)
        conn.execute("UPDATE steps SET metadata=?", (b"\xff\xff\xff",))
        conn.execute("DELETE FROM executor_metadata")
        conn.commit()
        conn.close()
        snap = self.collector(plan, agy_dir=agy_dir).snapshot()
        obs = snap["runs"][0]["agy"]
        self.assertEqual(obs["status"], "ok")
        self.assertIsNone(obs["files_read"])
        self.assertIsNone(obs["skills_loaded"])
        # Assert the rendered agySection output for this run, not JS
        # source literals that sit in the page whether rendered or not.
        rendered = render_page_js(snap, "agySection(SNAPSHOT.runs[0])")
        self.assertEqual(rendered.count('<p class="mono">unknown</p>'), 2)
        self.assertIn('<p class="muted">unknown</p>', rendered)
        self.assertNotIn("null", rendered)

    def test_inner_id_path_lookup_cached_per_run(self):
        fixture, agy_dir, plan = self._agy_setup()
        db_path = os.path.join(agy_dir, fixture.CONV_ID + ".db")
        os.rename(db_path, os.path.join(agy_dir, "renamed.db"))
        for name in ("decoy-1.db", "decoy-2.db"):
            fixture.build_conversation_db(
                os.path.join(agy_dir, name),
                conv_id="decoy-" + name)
        import agy_adapter as adapter_mod
        real_find = adapter_mod.find_conversation
        calls = []

        def counting(sid, agy_dir=None, home=None):
            calls.append(sid)
            return real_find(sid, agy_dir=agy_dir, home=home)

        col = self.collector(plan, agy_dir=agy_dir)
        with mock.patch.object(adapter_mod, "find_conversation", counting):
            col.snapshot()
            col.snapshot()
            self.assertEqual(len(calls), 1)
            col.snapshot(refresh=True)
            self.assertEqual(len(calls), 2)


class TestPollIntervalAndOpen(CockpitCase):
    """Single-action open: poll interval, verified reuse, port
    fallback, browser failure, stop. Fakes only: no fixed port, no
    real browser, no real child process."""

    def _identity(self, **kw):
        base = {"ok": True, "service": "jstack-cockpit", "v": 1,
                "mode": "single", "poll_seconds": 120, "pid": 4242,
                "plan_path": None, "registry": None, "projects": []}
        base.update(kw)
        return base

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_page_script_is_syntactically_valid(self):
        """The rendered page script must parse (a missing `+` in
        the agents panel once made the whole script unparseable)."""
        import subprocess as _sp
        snap = {"project": {"name": "x"}, "tasks": [], "lamps": [],
                "poll_seconds": 300, "generated_at": NOW.isoformat()}
        page = cockpit.render_html(snap)
        start = page.index("<script nonce=")
        end = page.rindex("</script>")
        script = page[page.index(">", start) + 1:end]
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False) as handle:
            handle.write(script)
            path = handle.name
        self.addCleanup(os.unlink, path)
        result = _sp.run([shutil.which("node"), "--check", path],
                         capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _run_page_harness(self, static, poll_seconds):
        import subprocess as _sp
        plan = write_plan(self.tmp, make_graph(task("T1", status="ready")))
        snap = self.collector(plan, poll_seconds=poll_seconds).snapshot()
        page = cockpit.render_html(snap, static=static)
        start = page.index("<script nonce=")
        end = page.rindex("</script>")
        script = page[page.index(">", start) + 1:end]
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False) as handle:
            handle.write(script)
            path = handle.name
        self.addCleanup(os.unlink, path)
        harness = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "cockpit_page_harness.js")
        result = _sp.run([shutil.which("node"), harness, path,
                          "1" if static else "0", str(poll_seconds)],
                         capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_page_refresh_behavior_120(self):
        self._run_page_harness(False, 120)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_page_refresh_behavior_300(self):
        self._run_page_harness(False, 300)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_static_export_never_polls(self):
        self._run_page_harness(True, 120)

    def test_ensure_terminates_child_when_wait_fails(self):
        plan = write_plan(self.tmp, make_graph(task("T1")))
        calls = []

        class FakeProc:
            pid = 6161

            def terminate(self):
                calls.append("terminate")

            def wait(self, timeout=None):
                calls.append(("wait", timeout))
                raise RuntimeError("still running")

            def kill(self):
                calls.append("kill")

        def fake_wait(pid, home=None, fetch_fn=None):
            raise TimeoutError("never answered")

        cockpit._save_state([{"pid": 6161, "port": 1}, {"pid": 7, "port": 2}],
                            home=self.home)
        with self.assertRaises(TimeoutError):
            cockpit.ensure_cockpit_open(
                plan_path=plan, home=self.home, fetch_fn=lambda p: None,
                spawn_fn=lambda **kw: FakeProc(), wait_fn=fake_wait)
        self.assertEqual(calls, ["terminate", ("wait", 2), "kill"])
        pids = [e["pid"] for e in cockpit._load_state(home=self.home)["servers"]]
        self.assertEqual(pids, [7])

    def test_poll_defaults_and_validation(self):
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        snap = self.collector(plan).snapshot()
        self.assertEqual(snap["poll_seconds"], 120)
        snap300 = self.collector(plan, poll_seconds=300).snapshot()
        self.assertEqual(snap300["poll_seconds"], 300)
        # Git/quota lifetimes stay separate from the poll cadence.
        self.assertEqual(snap300["git_ttl_seconds"], cockpit.GIT_TTL_SECONDS)
        self.assertEqual(snap300["quota_ttl_seconds"],
                         cockpit.QUOTA_TTL_SECONDS)
        for bad in (0, -1, 86401, 1.5, "120", None, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                cockpit.validate_poll_seconds(bad)
        with self.assertRaises(ValueError):
            cockpit.Collector(plan, poll_seconds=0)

    def test_poll_agrees_across_modes_and_page(self):
        graph = make_graph(task("T1", status="ready"))
        plan = write_plan(self.tmp, graph)
        multi = cockpit.MultiCollector(
            registry=os.path.join(self.tmp, "no-projects.json"),
            home=self.home, runner=self.runner, now=self.clock,
            poll_seconds=300)
        self.assertEqual(multi.overview()["poll_seconds"], 300)
        broken = cockpit._broken_project_snapshot(
            {"id": "x-1", "name": "x"}, {}, NOW, poll_seconds=300)
        self.assertEqual(broken["poll_seconds"], 300)
        page = cockpit.render_html({"poll_seconds": 300, "tasks": [],
                                    "lamps": [], "project": {"name": "x"}})
        self.assertIn('"poll_seconds":300', page)
        self.assertIn("SNAPSHOT.poll_seconds", page)
        static = cockpit.render_html({"poll_seconds": 300}, static=True)
        self.assertIn("const STATIC_EXPORT = true", static)

    def test_cli_poll_validation(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                jc.main(["cockpit", "--poll-seconds", "0"])
        self.assertEqual(caught.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                jc.main(["cockpit", "--poll-seconds", "abc"])

    def test_reuse_suffix_identity_rules(self):
        plan = os.path.join(self.tmp, "PLAN.md")
        other = os.path.join(self.tmp, "other", "PLAN.md")
        single = self._identity(plan_path=os.path.realpath(plan))
        self.assertEqual(cockpit.reuse_suffix(single, plan_path=plan), "/")
        self.assertIsNone(cockpit.reuse_suffix(single, plan_path=other))
        self.assertIsNone(cockpit.reuse_suffix(single, all_mode=True,
                                               registry_path="/tmp/r.json"))
        registry = os.path.join(self.tmp, "projects.json")
        multi = self._identity(
            mode="multi", registry=os.path.realpath(registry),
            projects=[{"id": "demo-1a2b3c4d",
                       "plan_path": os.path.realpath(plan)}])
        self.assertEqual(cockpit.reuse_suffix(multi, plan_path=plan),
                         "/p/demo-1a2b3c4d/")
        self.assertIsNone(cockpit.reuse_suffix(multi, plan_path=other))
        self.assertEqual(cockpit.reuse_suffix(
            multi, all_mode=True, registry_path=registry), "/")
        self.assertIsNone(cockpit.reuse_suffix(
            multi, all_mode=True, registry_path="/tmp/elsewhere.json"))
        self.assertIsNone(cockpit.reuse_suffix(
            {"service": "something-else"}, plan_path=plan))
        self.assertIsNone(cockpit.reuse_suffix(None, plan_path=plan))

    def test_healthz_serves_identity_json(self):
        handler_cls = cockpit.make_handler(
            lambda refresh=False: {"v": 1},
            identity_fn=lambda: self._identity(
                plan_path="/tmp/demo/PLAN.md", poll_seconds=300))
        raw = (b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Connection: close\r\n\r\n")
        sock = _FakeSock(raw)
        handler_cls(sock, ("127.0.0.1", 54321), _StubServer())
        body = sock._out.getvalue().decode("utf-8")
        self.assertIn('"service": "jstack-cockpit"', body)
        self.assertIn('"poll_seconds": 300', body)

    def test_ensure_reuses_without_spawning(self):
        plan = write_plan(self.tmp, make_graph(task("T1")))
        ident = self._identity(plan_path=os.path.realpath(plan))
        spawns = []

        def fake_spawn(**kw):
            spawns.append(kw)
            raise AssertionError("must not spawn when reusing")

        result = cockpit.ensure_cockpit_open(
            plan_path=plan, home=self.home,
            fetch_fn=lambda port: ident if port == 7654 else None,
            spawn_fn=fake_spawn, poll_seconds=300)
        self.assertTrue(result["reused"])
        self.assertEqual(result["url"], "http://127.0.0.1:7654/")
        self.assertEqual(result["pid"], 4242)
        self.assertEqual(result["poll_seconds"], 120)  # server's own
        self.assertEqual(spawns, [])

    def test_reuse_note_only_when_poll_is_requested(self):
        plan = write_plan(self.tmp, make_graph(task("T1")))
        ident = self._identity(plan_path=os.path.realpath(plan),
                               poll_seconds=120)

        def fake_spawn(**kw):
            raise AssertionError("must not spawn when reusing")

        def run(poll):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = cockpit.ensure_cockpit_open(
                    plan_path=plan, home=self.home,
                    fetch_fn=lambda port: ident if port == 7654 else None,
                    spawn_fn=fake_spawn, poll_seconds=poll)
            self.assertTrue(result["reused"])
            return out.getvalue()

        self.assertEqual(run(None), "")  # not asked: no note
        self.assertIn("polls every 120 s", run(300))  # asked, differs
        self.assertEqual(run(120), "")  # asked, equal: no note

    def test_ensure_spawns_once_then_reuses(self):
        plan = write_plan(self.tmp, make_graph(task("T1")))
        state = {"ident": None}
        spawns = []

        class FakeProc:
            pid = 5151

        def fake_fetch(port):
            return state["ident"]

        def fake_spawn(**kw):
            spawns.append(kw)
            state["ident"] = self._identity(
                pid=5151, plan_path=os.path.realpath(plan))
            return FakeProc()

        def fake_wait(pid, home=None, fetch_fn=None):
            return 50123, state["ident"]

        first = cockpit.ensure_cockpit_open(
            plan_path=plan, home=self.home, fetch_fn=fake_fetch,
            spawn_fn=fake_spawn, wait_fn=fake_wait)
        self.assertFalse(first["reused"])
        self.assertEqual(first["url"], "http://127.0.0.1:50123/")
        second = cockpit.ensure_cockpit_open(
            plan_path=plan, home=self.home, fetch_fn=fake_fetch,
            spawn_fn=fake_spawn, wait_fn=fake_wait)
        self.assertTrue(second["reused"])
        self.assertEqual(len(spawns), 1)
        self.assertEqual(spawns[0]["poll_seconds"], 120)

    def test_bind_fallback_leaves_other_service_alone(self):
        handler = cockpit.make_handler(lambda refresh=False: {"v": 1})
        try:
            first = cockpit._bind_server(0, handler)
        except PermissionError:
            self.skipTest("loopback bind not permitted in this environment")
        self.addCleanup(first.server_close)
        taken = first.server_address[1]
        with self.assertRaises(OSError):
            cockpit._bind_server(taken, handler)
        second = cockpit._bind_server(taken, handler,
                                      fallback_ephemeral=True)
        self.addCleanup(second.server_close)
        self.assertNotEqual(second.server_address[1], taken)
        self.assertEqual(second.server_address[0], "127.0.0.1")

    def test_browser_launch_failure_is_reported_not_fatal(self):
        def boom(url):
            raise RuntimeError("no browser here")

        launched, error = cockpit._open_in_browser("http://127.0.0.1:7654/",
                                                   opener=boom)
        self.assertFalse(launched)
        self.assertIn("no browser here", error)
        launched, _error = cockpit._open_in_browser(
            "http://127.0.0.1:7654/", opener=lambda url: False)
        self.assertFalse(launched)
        opened = []
        launched, _error = cockpit._open_in_browser(
            "http://127.0.0.1:7654/",
            opener=lambda url: opened.append(url) or True)
        self.assertTrue(launched)
        self.assertEqual(opened, ["http://127.0.0.1:7654/"])

    def test_dispatch_open_prints_url_before_browser(self):
        plan = write_plan(self.tmp, make_graph(task("T1")))
        args = type("A", (), {
            "all": False, "registry": None, "html": None, "open": True,
            "stop": False, "port": 7654, "poll_seconds": 300,
            "runs_dir": None, "ephemeral_fallback": False,
        })()
        fake_result = {"url": "http://127.0.0.1:7654/", "port": 7654,
                       "suffix": "/", "reused": False, "pid": 5151,
                       "poll_seconds": 300}
        out = io.StringIO()
        with mock.patch.object(cockpit, "ensure_cockpit_open",
                               return_value=fake_result) as ensure, \
                mock.patch.object(cockpit, "_open_in_browser",
                                  return_value=(False, "boom")), \
                contextlib.redirect_stdout(out):
            rc = cockpit.dispatch_cockpit(args, plan, self.repo)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("http://127.0.0.1:7654/", text)
        self.assertIn("warning", text)
        self.assertEqual(ensure.call_args.kwargs["poll_seconds"], 300)

    def test_stop_proves_identity_before_signalling(self):
        entries = [
            {"pid": 111, "pid_start": "start-a", "port": 7654},
            {"pid": 222, "pid_start": "start-b", "port": 7655},
            {"pid": 333, "pid_start": "start-c", "port": 7656},
        ]
        cockpit._save_state(entries, home=self.home)
        killed = []
        result = cockpit.stop_cockpits(
            home=self.home,
            pid_alive_fn=lambda pid: pid != 333,
            process_start_fn=lambda pid: "start-a" if pid == 111 else "moved",
            fetch_fn=lambda port: self._identity(pid=222) if port == 7655 else None,
            kill_fn=lambda pid, sig: killed.append(pid))
        self.assertEqual(sorted(killed), [111, 222])
        self.assertEqual([e["pid"] for e in result["stopped"]], [111, 222])
        self.assertEqual([e["pid"] for e in result["pruned"]], [333])
        self.assertEqual(result["refused"], [])
        self.assertEqual(cockpit._load_state(home=self.home)["servers"], [])

    def test_stop_refuses_unproven_live_pid(self):
        cockpit._save_state(
            [{"pid": 999, "pid_start": "recorded", "port": 7654}],
            home=self.home)
        killed = []
        result = cockpit.stop_cockpits(
            home=self.home, pid_alive_fn=lambda pid: True,
            process_start_fn=lambda pid: "different",
            fetch_fn=lambda port: None,
            kill_fn=lambda pid, sig: killed.append(pid))
        self.assertEqual(killed, [])
        self.assertEqual([e["pid"] for e in result["refused"]], [999])


SWEDISH_LETTERS = "\u00e5\u00e4\u00f6\u00c5\u00c4\u00d6"  # the six Swedish letters


def swedish_letter_hits(text):
    """Up to ten excerpts around each Swedish letter in `text`."""
    return [text[max(0, i - 40):i + 20]
            for i, ch in enumerate(text) if ch in SWEDISH_LETTERS][:10]


class TestEnglishInterface(CockpitCase):
    """The cockpit UI is English only. No Swedish letter may reach any
    page the cockpit serves or exports: the single-project page, the
    --all overview and both static --html exports."""

    def setUp(self):
        super().setUp()
        import projects as projects_mod
        self._projects = projects_mod
        self.registry = projects_mod.registry_path(home=self.home)

    def rich_graph(self):
        return make_graph(
            task("T1", status="in_progress", branch="feat/t1",
                 worktree=os.path.join(self.tmp, "wt-t1"),
                 review={"sha": REVIEW_SHA, "verdict": "pass",
                         "reviewer": "reviewer"},
                 verifications=[{"command": "make test", "result": "pass",
                                 "revision": TIP_SHA,
                                 "criteria": ["T1-AC1"],
                                 "environment": "local",
                                 "attested": True, "exit_code": 0}]),
            task("T2", status="review", blocked_by=["T1"]),
            task("T3", status="blocked", blocked_by=["T2"]),
            questions=[{"id": "Q1", "text": "Which port?",
                        "answered": False}],
            reserved=[{"id": "R1", "task": "T2", "title": "Land T2",
                       "sha": TIP_SHA,
                       "proposed_command": "jstack land T2"}],
            mandate={"until": "2026-12-20T10:00:00+00:00",
                     "delivery_boundary": "local main",
                     "advance_allowed": False})

    def register(self, name, graph):
        repo = os.path.join(self.tmp, name)
        os.makedirs(repo, exist_ok=True)
        plan = write_plan(repo, graph)
        return self._projects.register_project(plan, home=self.home), plan

    def single_snapshot(self):
        plan = write_plan(self.repo, self.rich_graph())
        self.write_heartbeat()
        runs.write_run(self.runs_dir, run_record(task="T1", status="running"))
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            return plan, self.collector(plan).snapshot()

    def overview(self):
        self.register("alpha", self.rich_graph())
        self.register("bravo", make_graph(task("T9", status="ready")))
        data = json.loads(pathlib.Path(self.registry).read_text(encoding="utf-8"))
        data["projects"].append({"id": "broken-one"})  # malformed entry
        pathlib.Path(self.registry).write_text(json.dumps(data), encoding="utf-8")
        return cockpit.MultiCollector(home=self.home, runner=self.runner,
                                      now=self.clock).overview()

    def test_single_project_page_has_no_swedish_letters(self):
        _plan, snap = self.single_snapshot()
        page = cockpit.render_html(snap)
        self.assertIn('<html lang="en">', page)
        self.assertEqual(swedish_letter_hits(page), [],
                         "single-project page")

    def test_overview_page_has_no_swedish_letters(self):
        page = cockpit.render_html(self.overview(),
                                   snapshot_url="/api/overview.json")
        self.assertEqual(swedish_letter_hits(page), [], "--all overview page")

    def test_static_single_html_export_has_no_swedish_letters(self):
        plan, _snap = self.single_snapshot()
        out_path = os.path.join(self.tmp, "COCKPIT.html")
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            with contextlib.redirect_stdout(io.StringIO()):
                code = jc.main(["--plan", plan, "--repo", self.repo,
                                "cockpit", "--html", out_path,
                                "--runs-dir", self.runs_dir])
        self.assertEqual(code, 0)
        text = pathlib.Path(out_path).read_text(encoding="utf-8")
        self.assertEqual(swedish_letter_hits(text), [],
                         "static --html single-project export")

    def test_static_all_html_export_has_no_swedish_letters(self):
        self.overview()
        out_path = os.path.join(self.tmp, "OVERVIEW.html")
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            with contextlib.redirect_stdout(io.StringIO()):
                code = jc.main(["cockpit", "--all", "--registry",
                                self.registry, "--html", out_path])
        self.assertEqual(code, 0)
        text = pathlib.Path(out_path).read_text(encoding="utf-8")
        self.assertEqual(swedish_letter_hits(text), [],
                         "static --html --all export")


if __name__ == "__main__":
    unittest.main()
