"""Tests for `jstack quality next` (schedule.py): planning only, real temp git repo."""

import hashlib
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import test_quality as tq  # noqa: E402
from test_quality import (SHA_A, cli_run, graph, policy, review_rec, task,  # noqa: E402
                          with_sources, write_plan)
import jstack_cli as jc  # noqa: E402
import quality as q  # noqa: E402
import schedule  # noqa: E402


def pol():
    p = policy()
    p["checks"] = [
        {"id": "unit", "kind": "command", "mandatory": True, "stage": "task",
         "criteria": ["AC1", "AC2"], "command": ["python3", "-m", "unittest"]},
        {"id": "rev", "kind": "review", "mandatory": True, "stage": "task",
         "criteria": ["AC1", "AC2"], "skill": "compat-review@1"},
        {"id": "cand", "kind": "command", "mandatory": True, "stage": "candidate",
         "criteria": ["AC1"], "command": ["python3", "-m", "unittest"]},
    ]
    return p


class Next(tq.TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = pol()
        os.makedirs(os.path.join(self.repo, "docs"))
        for rel in ("REQUIREMENTS.md", "docs/arch.md"):
            with open(os.path.join(self.repo, rel), "w") as fh:
                fh.write("x\n")
        self.write_policy_file(self.pol)
        self.commit_all("init")
        self.plan = os.path.join(self.repo, "PLAN.md")

    def read_plan(self):
        with open(self.plan) as fh:
            return fh.read()

    def run_next(self, g, *extra):
        write_plan(self.repo, g)
        before = self.read_plan()
        code, out = tq.run_cli(*["--plan", self.plan, "--repo", self.repo, "quality", "next",
                                "--json"] + list(extra))
        self.assertEqual(self.read_plan(), before, "plan must not be written")
        return code, json.loads(out)

    def acts(self, data, tid):
        return {a["kind"]: a for e in data["tasks"] if e["task"] == tid for a in e["actions"]}

    def evidence(self):
        return (with_sources(cli_run("unit", SHA_A, self.pol), self.repo, self.pol, SHA_A),
                with_sources(review_rec("rev", SHA_A, self.pol), self.repo, self.pol))

    def test_stale_multipass_evidence_schedules_a_run_not_repair(self):
        self.pol['checks'] = [dict(self.pol['checks'][0], required_passes=2)]
        self.write_policy_file(self.pol)
        head = self.commit_all("multi-pass policy")
        record = with_sources(cli_run("unit", SHA_A, self.pol, run_id="run-1"),
                              self.repo, self.pol, head)
        t = task("T1", status="in_progress", tip_sha=head, verifications=[record])
        _, data = self.run_next(graph(t))
        actions = self.acts(data, "T1")
        self.assertIn("run_check", actions)
        self.assertEqual("stale", actions["run_check"]["state"])
        self.assertNotIn("repair", actions)

    def test_missing_command_and_review(self):
        code, data = self.run_next(graph(task("T1", status="in_progress", tip_sha=SHA_A)))
        self.assertEqual(code, 1)
        acts = {a["check"]: a for e in data["tasks"] for a in e["actions"]}
        self.assertEqual(acts["unit"]["kind"], "run_check")
        self.assertIn("run-verification T1", acts["unit"]["command"])
        self.assertIn("--check-id unit", acts["unit"]["command"])
        self.assertEqual(acts["rev"]["kind"], "run_review")
        self.assertEqual(len(acts["rev"]["commands"]), 3)
        self.assertIn("--skill compat-review@1", acts["rev"]["commands"][0]["command"])

    def test_failed_check_is_repair_with_budget(self):
        t = task("T1", status="in_progress", tip_sha=SHA_A,
                 verifications=[with_sources(cli_run("unit", SHA_A, self.pol, result="fail",
                                                     exit_code=1), self.repo, self.pol)])
        _, data = self.run_next(graph(t))
        rep = self.acts(data, "T1")["repair"]
        self.assertEqual(rep["budget"]["attempts_left"], 3)
        self.assertFalse(rep["budget"]["exhausted"])

    def test_budget_exhausted_escalates(self):
        att = [{"failure_signature": "s%d" % i, "diagnosis": "d", "result": "fail"}
               for i in range(3)]
        t = task("T1", status="in_progress", tip_sha=SHA_A,
                 repair={"max_attempts": 3, "attempts": att},
                 verifications=[with_sources(cli_run("unit", SHA_A, self.pol, result="fail",
                                                     exit_code=1), self.repo, self.pol)])
        code, data = self.run_next(graph(t))
        acts = self.acts(data, "T1")
        self.assertNotIn("repair", acts)
        self.assertEqual(acts["escalate"]["to"], "operator")
        self.assertEqual(data["operator"], ["T1"])
        self.assertEqual(code, 1)

    def test_decision_is_not_a_defect_and_does_not_block_others(self):
        g = graph(task("T1", status="blocked", blocked_by=["Q1"]),
                  task("T2", status="ready"),
                  questions=[{"id": "Q1", "text": "which format?", "answered": False}])
        _, data = self.run_next(g)
        self.assertEqual(self.acts(data, "T1")["answer_question"]["question"], "Q1")
        self.assertIn("quality answer Q1", self.acts(data, "T1")["answer_question"]["command"])
        self.assertIn("start", self.acts(data, "T2"))
        self.assertEqual(data["parallel"], ["T1", "T2"])
        self.assertNotIn("repair", self.acts(data, "T1"))

    def test_waiting_on_task_dependency(self):
        g = graph(task("T1", status="in_progress"), task("T2", status="blocked", blocked_by=["T1"]))
        _, data = self.run_next(g)
        self.assertEqual(self.acts(data, "T1")["wait"]["reason"], "builder has not recorded a tip yet")
        self.assertEqual(self.acts(data, "T2")["wait"]["waiting_on"], ["T1"])
        self.assertEqual(data["parallel"], [])

    def test_all_satisfied_offers_transition_then_nothing(self):
        cmd, rev = self.evidence()
        t = task("T1", status="in_progress", tip_sha=SHA_A, verifications=[cmd],
                 quality_reviews=[rev])
        tq_run = tq.stub_lookup("T1")
        orig = q.registry_lookup
        q.registry_lookup = lambda repo: tq_run
        self.addCleanup(setattr, q, "registry_lookup", orig)
        code, data = self.run_next(graph(t))
        self.assertEqual(self.acts(data, "T1")["transition"]["argv"][-2:], ["T1", "review"])
        code, data = self.run_next(graph(task("T1", status="done")))
        self.assertEqual(code, 0)
        self.assertFalse(data["remaining"])

    def _review_task(self):
        # No policy-specific checks. The ordinary task review is still mandatory.
        os.remove(os.path.join(self.repo, ".jstack", "quality.json"))
        rev = self.commit_all("no policy")
        return task("T1", status="review", tip_sha=rev, branch="main",
                    verifications=[cli_run("unit", rev, self.pol)])

    def test_missing_and_stale_task_reviews_never_offer_integration(self):
        import cockpit
        t = self._review_task()
        for prior in (None, "pass", "fail"):
            t["review"] = ({"sha": SHA_A, "verdict": prior, "reviewer": "r"} if prior else None)
            _, data = self.run_next(graph(t))
            acts = self.acts(data, "T1")
            self.assertEqual(list(acts), ["run_review"])
            self.assertEqual(acts["run_review"]["revision"], t["tip_sha"])
            self.assertNotIn("argv", acts["run_review"])
            view = cockpit.collect_schedule(graph(t), self.repo)
            self.assertEqual(view["actions"]["T1"][0]["kind"], "run_review")

    def test_moved_branch_requires_recording_current_tip(self):
        t = self._review_task()
        tq.git(self.repo, "checkout", "-qb", "work")
        tq.git(self.repo, "commit", "-qm", "move", "--allow-empty")
        current = tq.git(self.repo, "rev-parse", "HEAD")
        t.update(branch="work", review={"sha": current, "verdict": "pass", "reviewer": "r"})
        _, data = self.run_next(graph(t))
        actions = self.acts(data, "T1")
        self.assertEqual(["wait"], list(actions))
        self.assertIn(current, actions["wait"]["reason"])
        self.assertIn("record", actions["wait"]["reason"])

    def test_failed_current_review_uses_repair_budget(self):
        t = self._review_task()
        t["review"] = {"sha": t["tip_sha"], "verdict": "fail", "reviewer": "r"}
        _, data = self.run_next(graph(t))
        self.assertIn("repair", self.acts(data, "T1"))
        t["repair"] = {"max_attempts": 1, "attempts": [
            {"failure_signature": "scope", "diagnosis": "missing behavior", "result": "fail"}]}
        _, data = self.run_next(graph(t))
        self.assertIn("escalate", self.acts(data, "T1"))

    def test_only_offer_integrated_when_the_transition_guard_agrees(self):
        t = self._review_task()
        t["review"] = {"sha": t["tip_sha"], "verdict": "pass", "reviewer": "r"}
        _, data = self.run_next(graph(t))
        self.assertEqual(self.acts(data, "T1")["transition"]["argv"][-1], "integrated")
        incomplete = dict(t, verifications=[])
        _, data = self.run_next(graph(incomplete))
        self.assertNotIn("transition", self.acts(data, "T1"))
        tq.git(self.repo, "checkout", "-qb", "work")
        tq.git(self.repo, "commit", "-qm", "move", "--allow-empty")
        t["branch"] = "work"
        _, data = self.run_next(graph(t))
        self.assertNotIn("transition", self.acts(data, "T1"))
        rev = tq.git(self.repo, "rev-parse", "HEAD")
        t.update(tip_sha=rev, review=dict(t["review"], sha=rev),
                 verifications=[cli_run("unit", rev, self.pol)])
        _, data = self.run_next(graph(t))
        self.assertNotIn("transition", self.acts(data, "T1"))

    def test_candidate_verification_for_integrated(self):
        _, data = self.run_next(graph(task("T1", status="integrated", tip_sha=SHA_A),
                                      candidate_sha=SHA_A))
        act = self.acts(data, "T1")["candidate_verification"]
        self.assertEqual(act["check"], "cand")
        self.assertIn("--candidate-worktree", act["command"])

    def test_json_shape_and_task_filter(self):
        g = graph(task("T1", status="ready"), task("T2", status="ready"))
        _, data = self.run_next(g, "--task", "T2")
        self.assertEqual(sorted(data), ["operator", "parallel", "policy_state", "remaining",
                                        "tasks", "version"])
        self.assertEqual([e["task"] for e in data["tasks"]], ["T2"])
        code, _ = tq.run_cli(*["--plan", self.plan, "--repo", self.repo, "quality", "next",
                              "--task", "nope"])
        self.assertEqual(code, 2)

    def test_build_without_tasks_list_is_empty(self):
        # A graph with no tasks list (missing, null or not a list at
        # all) schedules nothing instead of raising KeyError/TypeError.
        for g in ({}, {"tasks": None}, {"tasks": "nope"}, {"tasks": 5},
                  {"tasks": {"T1": {}}}):
            data = schedule.build(g, None, None, self.plan, self.repo,
                                  lambda dep, task: True)
            self.assertEqual(data["tasks"], [], g)
            self.assertEqual(data["parallel"], [], g)
            self.assertEqual(data["start_wave"], [], g)
            self.assertFalse(data["remaining"], g)

    def test_missing_plan_exit_2(self):
        code, _ = tq.run_cli(*["--plan", os.path.join(self.repo, "none.md"), "quality", "next"])
        self.assertEqual(code, 2)

    def test_text_output(self):
        write_plan(self.repo, graph(task("T1", status="ready")))
        code, out = tq.run_cli(*["--plan", self.plan, "--repo", self.repo, "quality", "next"])
        self.assertEqual(code, 1)
        self.assertIn("T1 (ready): start", out)


if __name__ == "__main__":
    unittest.main()
