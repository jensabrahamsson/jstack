"""Cockpit quality view: read-only, same functions as the gate."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import cockpit  # noqa: E402
import quality as q  # noqa: E402

POLICY = {
    "version": 1,
    "sources": {"requirements": "REQUIREMENTS.md"},
    "checks": [
        {"id": "unit", "kind": "command", "mandatory": True, "stage": "task",
         "criteria": ["AC1"], "command": ["python3", "-m", "unittest"],
         "applies_to": {"tasks": ["T1", "T2", "T3"]}},
        {"id": "rev", "kind": "review", "mandatory": True, "stage": "task",
         "criteria": ["AC1"], "skill": "compat-review@1", "runners": ["r1"],
         "applies_to": {"tasks": ["T4"]}},
        {"id": "docs", "kind": "review", "mandatory": False, "stage": "task",
         "criteria": ["AC1"], "skill": "docs-review@1", "runners": ["r1"],
         "applies_to": {"tasks": ["T1"]}},
    ],
}


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
                          + list(args), capture_output=True, text=True, check=True).stdout.strip()


def task(tid, **kw):
    base = {"id": tid, "title": tid, "traces_to": ["R1"], "acceptance_criteria": ["AC1"],
            "blocked_by": [], "scope": ["src/"], "status": "review", "branch": None,
            "base_sha": None, "tip_sha": None, "worktree": None, "review": None,
            "verifications": [], "repair": {"max_attempts": 3, "attempts": []},
            "landed": None}
    base.update(kw)
    return base


class TestQuality(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cockpit-q-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp
        git(self.repo, "init", "-q")
        os.makedirs(os.path.join(self.repo, ".jstack"))
        with open(os.path.join(self.repo, "REQUIREMENTS.md"), "w") as f:
            f.write("R1\n")
        self.write_policy(POLICY)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.head = git(self.repo, "rev-parse", "HEAD")

    def write_policy(self, pol):
        with open(os.path.join(self.repo, ".jstack", "quality.json"), "w") as f:
            json.dump(pol, f)

    def run_rec(self, pol=POLICY, result="pass"):
        return {"command": "python3 -m unittest", "result": result, "revision": self.head,
                "environment": "cli-run", "criteria": ["AC1"], "attested": False,
                "kind": "cli-run", "argv": ["python3", "-m", "unittest"], "exit_code": 0,
                "timed_out": False, "check_id": "unit",
                "started_at": "2026-12-11T09:00:00+00:00",
                "ended_at": "2026-12-11T09:00:01+00:00", "timeout_seconds": 60,
                "output_sha256": "0" * 64, "output_bytes": 0, "output_tail": "",
                "policy_sha256": q.policy_hash(pol), "policy_version": 1,
                "sources": q.source_hashes(self.repo, pol, "HEAD")}

    def graph(self):
        t = lambda tid, **kw: task(tid, tip_sha=self.head, review={
            "sha": self.head, "verdict": "pass", "reviewer": "x"}, **kw)
        return {"version": 1, "questions": [], "candidate_sha": self.head, "tasks": [
            t("T1", verifications=[self.run_rec()]),
            t("T2", verifications=[self.run_rec(result="fail")], review_rounds=2),
            t("T3", verifications=[dict(self.run_rec(), revision="e" * 40)]),
            t("T4"),
        ]}

    def test_states(self):
        view = cockpit.collect_quality(self.graph(), self.repo)
        states = {tid: {c["check"]: c for c in v["checks"]} for tid, v in view["tasks"].items()}
        self.assertEqual(states["T1"]["unit"]["state"], "pass")
        self.assertFalse(states["T1"]["docs"]["mandatory"])
        self.assertEqual(states["T1"]["docs"]["state"], "missing")
        self.assertEqual(states["T2"]["unit"]["state"], "fail")
        self.assertEqual(view["tasks"]["T2"]["review_rounds"], 2)
        self.assertEqual(view["tasks"]["T2"]["failed_verifications"], 1)
        self.assertEqual(states["T3"]["unit"]["state"], "stale")
        self.assertEqual(states["T4"]["rev"]["state"], "missing")
        self.assertIn("blocked because rev", view["tasks"]["T4"]["summary"])
        self.assertIn("run review rev", view["tasks"]["T4"]["next"])
        self.assertEqual(view["tasks"]["T1"]["summary"], "no quality blocker")

    def test_stale_after_policy_change(self):
        g = self.graph()
        changed = json.loads(json.dumps(POLICY))
        changed["checks"][0]["timeout_seconds"] = 5
        self.write_policy(changed)
        view = cockpit.collect_quality(g, self.repo)
        unit = {c["check"]: c for c in view["tasks"]["T1"]["checks"]}["unit"]
        self.assertEqual(unit["state"], "stale")

    def test_no_policy_unchanged(self):
        os.remove(os.path.join(self.repo, ".jstack", "quality.json"))
        self.assertIsNone(cockpit.collect_quality(self.graph(), self.repo))

    def test_rendered_page(self):
        snap = {"quality": cockpit.collect_quality(self.graph(), self.repo)}
        self.assertEqual(snap["quality"]["counts"]["blocked"] > 0, True)
        page = cockpit.render_html(dict(self._base(), **snap), static=True)
        self.assertIn("panelQuality", page)
        self.assertIn("blocked because rev", page)
        self.assertIn("run review rev", page)

    def _base(self):
        import tempfile as tf
        plan = os.path.join(self.tmp, "PLAN.md")
        with open(plan, "w") as f:
            f.write("# P\n\n```jstack-graph\n%s\n```\n" % json.dumps(self.graph()))
        return cockpit.collect_snapshot(plan, repo=self.repo, runs_dir=os.path.join(self.tmp, "runs"),
                                        home=self.tmp)


if __name__ == "__main__":
    unittest.main()
