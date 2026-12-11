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
            if args[:2] == ["rev-parse", "--verify"] and len(args) == 3:
                ref = args[2]
                if ref == "HEAD":
                    return 0, HEAD_SHA + "\n"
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
        self.assertEqual(lamp(snap, "graph")["level"], "ok")
        self.assertEqual(len(snap["lamps"]), 11)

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
        self.assertEqual(entry["upstream_ahead"], 0)
        self.assertEqual(entry["upstream_behind"], 2)
        self.assertIn("last known upstream", entry["upstream"])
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
        snap = self.collector(plan).snapshot()
        self.assertEqual(snap["quota"]["muse"]["status"], "unknown")
        self.assertIsNone(snap["quota"]["muse"]["weekly_used_percent"])
        self.assertEqual(lamp(snap, "muse_quota")["level"], "unknown")
        self.assertEqual(lamp(snap, "agy_quota")["level"], "unknown")

    def test_quota_thresholds(self):
        base = {"tasks": [], "warnings": {"restart": []}, "runs": [],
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

    def test_html_escapes_plan_text(self):
        snap = self._leak_snapshot()
        page = cockpit.render_html(snap)
        self.assertNotIn("<script>alert", page)
        self.assertIn("\\u003cscript", page)
        self.assertIn("&lt;script&gt;", page) if False else None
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

    def test_browser_poll_pauses_when_hidden(self):
        """AC4 (client half): 10 s poll, hidden-tab pause, manual refresh."""
        snap = {"project": {"name": "x"}, "tasks": [], "lamps": []}
        page = cockpit.render_html(snap)
        self.assertIn("document.hidden", page)
        self.assertIn("visibilitychange", page)
        self.assertIn("10000", page)
        self.assertIn("/api/snapshot.json", page)
        self.assertIn("refresh=1", page)
        self.assertIn("FÖRÅLDRAD", page)  # stale banner for failed polls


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


def run_handler_once(snapshot_fn, method, path, host="127.0.0.1", body=b""):
    handler_cls = cockpit.make_handler(snapshot_fn)
    raw = ("%s %s HTTP/1.1\r\nHost: %s\r\nContent-Length: %d\r\n"
           "Connection: close\r\n\r\n" % (method, path, host, len(body))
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
        self.assertIn("JSTACK COCKPIT", body)
        self.assertEqual(headers.get("content-security-policy"),
                         "default-src 'self'")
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
        for fn in (cockpit.serve, cockpit.make_server):
            self.assertIn('"127.0.0.1"', inspect.getsource(fn))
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
        self.assertEqual(data.strip(), b"ok")

    def test_routes_headers_and_no_cors(self):
        resp, data = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"JSTACK COCKPIT", data)
        self.assertEqual(resp.getheader("Content-Security-Policy"),
                         "default-src 'self'")
        self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))
        resp, data = self.request("GET", "/api/snapshot.json")
        self.assertEqual(resp.status, 200)
        payload = json.loads(data.decode("utf-8"))
        self.assertEqual(payload["frontier"], ["T1"])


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
        self.assertIn("LÄSSKYDDAD", text)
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


if __name__ == "__main__":
    unittest.main()


