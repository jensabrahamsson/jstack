"""Read-only scheduling, bounded advancement and human triage."""
import json
import os
from pathlib import Path
from unittest import mock

from test_quality import TempRepo, cli_run, graph, jc, q, review_rec, run_cli, task, write_plan
import cockpit


class Coordination(TempRepo):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, CI="", JSTACK_LOCK_DIR=self.dir)
        env.start()
        self.addCleanup(env.stop)
        self.pol = {"version": 1, "checks": [
            {"id": "test", "kind": "command", "command": ["true"], "stage": "task",
             "criteria": ["AC1"], "mandatory": True}]}
        self.write_policy_file(self.pol)
        self.sha = self.commit_all("policy")
        self.plan = Path(self.dir, "PLAN.md")

    def cli(self, *args):
        return run_cli("--plan", str(self.plan), "--repo", self.repo, "quality", *args)

    def test_wave_preserves_independent_starts_and_reserves_artifacts(self):
        g = graph(task("B", scope=["b"], artifacts=["dist/x"]),
                  task("A", scope=["a"], artifacts=["dist/x"]), task("C", scope=["c"]))
        write_plan(self.dir, g)
        before = self.plan.read_bytes()
        code, out = self.cli("next", "--wave", "--json")
        self.assertEqual(code, 1, out)
        wave = json.loads(out)
        self.assertEqual(wave["start_wave"], ["A", "C"])
        self.assertIn("B", wave["deferred"])
        self.assertEqual(cockpit.collect_schedule(g, self.repo)["start_wave"], ["A", "C"])
        self.assertEqual(before, self.plan.read_bytes())

    def test_bounded_activation_then_opt_in_check(self):
        g = graph(task("A", status="in_progress", worktree=self.repo, scope=["a"], tip_sha=self.sha),
                  task("B", status="blocked", scope=["b"]))
        write_plan(self.dir, g)
        self.assertEqual(self.cli("advance", "--max-steps", "1")[0], 1)
        a, b = jc.load_plan(str(self.plan))[1]["tasks"]
        self.assertEqual(b["status"], "ready")
        self.assertEqual(a["verifications"], [])
        code, out = self.cli("advance", "--run-checks")
        self.assertEqual(code, 1, out)
        self.assertIn("verification cli-run pass", out)
        self.assertEqual(len(jc.load_plan(str(self.plan))[1]["tasks"][0]["verifications"]), 1)

    def test_no_execution_in_ci_or_bad_limit(self):
        write_plan(self.dir, graph(task("A", status="blocked")))
        before = self.plan.read_bytes()
        for limit in ("0", "101"):
            self.assertNotEqual(self.cli("advance", "--max-steps", limit)[0], 0)
        with mock.patch.dict(os.environ, CI="1"):
            self.assertNotEqual(self.cli("advance", "--run-checks")[0], 0)
        self.assertEqual(before, self.plan.read_bytes())

    def test_failure_classes_and_review_priority(self):
        fail = cli_run("test", self.sha, self.pol, result="fail", argv=["true"], exit_code=1)
        timeout = dict(fail, timed_out=True, exit_code=None)
        a = task("A", status="in_progress", tip_sha=self.sha, scope=["a"], verifications=[timeout])
        b = task("B", status="in_progress", tip_sha=self.sha, scope=["b"], verifications=[fail],
                 review_rounds=2)
        g = graph(a, b)
        write_plan(self.dir, g)
        _, out = self.cli("next", "--wave", "--json")
        actions = [e["actions"][0] for e in json.loads(out)["tasks"]]
        self.assertEqual([(a["kind"], a["failure_class"]) for a in actions],
                         [("escalate", "infrastructure"), ("repair", "code")])
        self.assertNotIn("budget", actions[0])
        view = cockpit.collect_quality(g, self.repo)
        self.assertEqual(view["review_order"], ["B", "A"])
        self.assertIn("runner", view["tasks"]["A"]["next"])
        self.assertEqual(view["tasks"]["B"]["risk"]["signals"]["review_rounds"], 2)

    def test_review_timeout_is_not_a_rejected_review(self):
        check = {"id": "r", "kind": "review", "skill": "review@1", "stage": "task",
                 "criteria": ["AC1"], "mandatory": True}
        for status, expected in (("completed", "review"), ("timeout", "infrastructure")):
            t = task("A", quality_reviews=[review_rec("r", self.sha, self.pol,
                                                      verdict="fail", status=status)])
            self.assertEqual(q._failure_class(check, t, self.sha, []), expected)
