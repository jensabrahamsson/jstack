"""Trusted publisher fixtures for the optional pre-implementation gate."""
import hashlib
import json
import os
from pathlib import Path
from unittest import mock

from test_quality import TempRepo, git, graph, jc, q, run_cli, task, write_plan
import cockpit


class Readiness(TempRepo):
    def setUp(self):
        super().setUp()
        self.store = Path(self.dir, "published")
        self.store.mkdir()
        self.path = self.store / "pilot.json"
        self.artifact = Path(self.repo, "design.md")
        self.artifact.write_text("Reviewed design")
        self.pin = self.commit_all("reviewed inputs")
        self.rule = dict(id="pilot", project="demo", scope="feature", revision=self.pin,
                         tasks=["A"], activities=["options", "design"])
        self.policy = {"version": 1, "readiness": [self.rule], "checks": []}
        self.write_policy_file(self.policy)
        self.head = self.commit_all("policy")
        self.g = graph(task("A", scope=["one"]), task("B", scope=["two"]))
        self.plan = Path(write_plan(self.dir, self.g))
        digest = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.report = dict(version=1, project="demo", scope="feature", revision=self.pin,
                           boundary="ready", blockers=[], preflightEligible=True,
                           requirements=["R1"], cases=["AC1", "AC2"],
                           selectedOption="extend", optionStatus="approved",
                           activities={name: dict(status="completed", version="1", artifacts=["design.md"],
                                                  sha256={"design.md": digest})
                                       for name in self.rule["activities"]},
                           decisions={stage: dict(status="verified", digest="1"*64,
                                                  proof=dict(by="operator", reference="approval", sha256="2"*64))
                                      for stage in ("HD-01", "HD-02", "HD-03")})
        env = mock.patch.dict(os.environ, JSTACK_READINESS_DIR=str(self.store),
                              JSTACK_SPECS_REPO=self.repo)
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        return run_cli("--repo", self.repo, "--plan", str(self.plan), *args)

    def publish(self):
        self.path.write_text(json.dumps(self.report))

    def test_global_policy_blocker_agrees_with_task_readiness(self):
        self.publish()
        self.g["quality"] = {"require_policy": True}
        write_plan(self.dir, self.g)
        before = self.plan.read_bytes()
        policy = Path(self.repo, ".jstack", "quality.json")
        for state in ("invalid", "absent"):
            with self.subTest(state=state):
                if state == "invalid":
                    policy.write_text("{")
                else:
                    policy.unlink()
                code, out = self.cli("quality", "preflight", "--json")
                self.assertEqual(1, code, out)
                pre = json.loads(out)
                self.assertEqual(state, pre["policy"]["state"])
                self.assertEqual([False, False], [t["ready"] for t in pre["tasks"]])
                self.assertTrue(all(t["implementation_blocked"] for t in pre["tasks"]))
                self.assertEqual((0, ""), self.cli("ready"))
                self.assertEqual(1, self.cli("transition", "A", "in_progress")[0])
                self.assertEqual(before, self.plan.read_bytes())
        self.write_policy_file(self.policy)
        self.assertEqual((0, "A\nB\n"), self.cli("ready"))

    def test_require_policy_flag_only_affects_that_preflight(self):
        Path(self.repo, ".jstack", "quality.json").unlink()
        for flags, ready in (((), True), (("--require-policy",), False), ((), True)):
            code, out = self.cli("quality", "preflight", "--task", "B", "--json", *flags)
            self.assertEqual(int(not ready), code, out)
            self.assertEqual(ready, bool(json.loads(out)["suggestions"]))
            row, = json.loads(out)["tasks"]
            self.assertEqual(ready, row["ready"])
            self.assertEqual(not ready, row["implementation_blocked"])

    def test_scoped_block_then_release(self):
        before = self.plan.read_bytes()
        code, result = self.cli("quality", "preflight", "--json")
        self.assertEqual(code, 1, result)
        self.assertEqual([x["ready"] for x in json.loads(result)["tasks"]], [False, True])
        self.assertEqual(self.cli("ready"), (0, "B\n"))
        self.assertEqual(self.cli("transition", "A", "in_progress")[0], 1)
        self.assertEqual(self.cli("quality", "gate")[0], 1)
        self.assertEqual(json.loads(self.cli("quality", "next", "--json")[1])["operator"], ["A"])
        self.assertEqual(self.plan.read_bytes(), before)
        self.publish()
        self.assertEqual(self.cli("quality", "preflight")[0], 0)
        self.assertEqual(self.cli("transition", "A", "in_progress")[0], 0)
        self.artifact.write_text("amended")
        self.assertIn("stale artifact", self.cli("quality", "gate")[1])
        self.assertIn("stale artifact", cockpit.collect_quality(self.g, self.repo)["tasks"]["A"]["summary"])

    def test_readiness_requires_a_commit_even_when_artifacts_match(self):
        before = self.plan.read_bytes()
        git(self.repo, "tag", "-a", "label", self.pin, "-m", "annotated")
        for rev in (self.pin + "^{tree}", "refs/tags/label", self.pin):
            with self.subTest(rev=rev):
                obj = git(self.repo, "rev-parse", rev)
                self.report["revision"] = self.rule["revision"] = obj
                self.write_policy_file(self.policy)
                self.publish()
                code, result = self.cli("quality", "preflight", "--json")
                self.assertEqual(code, int(obj != self.pin), result)
                self.assertEqual([x["ready"] for x in json.loads(result)["tasks"]],
                                 [obj == self.pin, True])
                if obj != self.pin:
                    self.assertIn("must name a commit", result)
                self.assertEqual(before, self.plan.read_bytes())

    def test_reports_must_bind_all_inputs_and_decisions(self):
        for field, value in (("revision", "0"*40), ("scope", "other"), ("project", "x"),
                             ("blockers", ["pending"]), ("requirements", ["R2"]), ("cases", ["AC1"]),
                             ("boundary", "blocked"), ("activities", {}), ("preflightEligible", False)):
            with self.subTest(field=field):
                self.path.write_text(json.dumps(dict(self.report, **{field: value})))
                self.assertEqual(self.cli("quality", "preflight")[0], 1)
        for stage, decision in self.report["decisions"].items():
            decision["status"] = "pending"
            self.publish()
            self.assertIn(stage, self.cli("quality", "preflight")[1])
            decision["status"] = "verified"

    def test_report_in_checkout_or_symlink_or_duplicate_key_refused(self):
        self.publish()
        other = Path(self.repo, self.path.name)
        self.path.rename(other)
        self.path.symlink_to(other)
        self.assertEqual(self.cli("quality", "preflight")[0], 1)
        with mock.patch.dict(os.environ, JSTACK_READINESS_DIR=self.repo):
            self.assertEqual(self.cli("quality", "preflight")[0], 1)
        self.path.unlink()
        self.path.write_text('{"scope":"x","scope":"y"}')
        self.assertIn("duplicate report key", self.cli("quality", "preflight")[1])

    def test_missing_base_plan_task_fails_closed_not_vacuously(self):
        self.publish()
        res = q.resolve_policy(self.repo)
        gate = q.evaluate_ci_gate(graph(task("B")), res, res, self.repo, self.head,
                                  self.head, base_graph=graph(task("B")),
                                  rerun_mode="none")
        self.assertFalse(gate["ok"], gate)
        self.assertTrue(any("not in the trusted base plan" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_policy_and_ci_ignore_forged_plan(self):
        res = q.resolve_policy(self.repo)
        self.assertEqual(res["state"], "ok", res)
        self.assertTrue(q.weakening_blockers(self.policy, {"version": 1, "checks": []}))
        forged = graph(task("B"), readiness=self.report)
        gate = q.evaluate_ci_gate(forged, res, res, self.repo, self.head, self.head,
                                  base_graph=self.g, rerun_mode="none")
        self.assertFalse(gate["ok"])
        self.assertIn("readiness", [b["kind"] for b in gate["blockers"]])
        for bad in ([], [dict(self.rule, id="../bad")], [dict(self.rule, tasks=[])],
                    [dict(self.rule, activities=[])], [self.rule, self.rule]):
            self.assertTrue(q.validate_policy(dict(self.policy, readiness=bad)))
