"""Tests for external enforcer support (result block on command checks)."""

import json
import os
import subprocess
import sys
import unittest

import test_quality as tq
from test_quality import (SHA_A, cli_run, jc, q, run_cli, task, write_plan)

import enforcer

FAKE = os.path.join(os.path.dirname(os.path.abspath(tq.__file__)), "..", "examples",
                    "fake_enforcer.py")
FAKE = os.path.abspath(FAKE)
RES = {"exit_codes": {"0": "pass", "1": "fail", "2": "missing", "3": "invalid"},
       "format": "json", "require": ["R-1", "R-2"]}


def run_fake(assess, mode=None, require="R-1,R-2"):
    argv = [sys.executable, FAKE, "--format", "json", "--require", require, "--assess", assess]
    if mode:
        argv += ["--mode", mode]
    proc = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
    return proc.returncode, proc.stdout


def ev(assess, **kw):
    code, out = run_fake(assess, **kw)
    return enforcer.evaluate(RES, code, out)


class Evaluate(unittest.TestCase):
    def test_pass(self):
        r = ev("R-1=pass,R-2=pass")
        self.assertEqual(r["outcome"], "pass")
        self.assertEqual(r["rules"], {"R-1": "pass", "R-2": "pass"})
        self.assertEqual(len(r["output_sha256"]), 64)

    def test_failed_requirement_exit(self):
        self.assertEqual(ev("R-1=pass,R-2=fail")["outcome"], "fail")

    def test_missing_evidence_exit(self):
        self.assertEqual(ev("R-1=pass")["outcome"], "missing")

    def test_invalid_config_exit(self):
        self.assertEqual(enforcer.evaluate(RES, 3, b"[]")["outcome"], "invalid")

    def test_unmapped_exit_fails(self):
        self.assertEqual(enforcer.evaluate(RES, 9, b"[]")["outcome"], "fail")

    def test_success_exit_with_missing_rule_fails(self):
        r = enforcer.evaluate(RES, 0, b'[{"rule":"R-1","status":"pass"}]')
        self.assertEqual(r["outcome"], "fail")
        self.assertIn("R-2", " ".join(r["problems"]))

    def test_success_exit_with_failed_rule_fails(self):
        out = b'[{"rule":"R-1","status":"pass"},{"rule":"R-2","status":"fail"}]'
        self.assertEqual(enforcer.evaluate(RES, 0, out)["outcome"], "fail")

    def test_duplicate_contradictory(self):
        code, out = run_fake("R-1=pass,R-2=pass", mode="dup")
        r = enforcer.evaluate(RES, code, out)
        self.assertEqual(r["outcome"], "fail")
        self.assertEqual(r["rules"]["R-1"], "duplicate")

    def test_malformed_json_invalid(self):
        self.assertEqual(enforcer.evaluate(RES, 0, b"not json")["outcome"], "invalid")
        self.assertEqual(enforcer.evaluate(RES, 0, b'{"x":1}')["outcome"], "invalid")
        self.assertEqual(enforcer.evaluate(
            RES, 0, b'[{"rule":"R-1","status":"maybe"}]')["outcome"], "invalid")

    def test_oversized_output_invalid(self):
        code, out = run_fake("R-1=pass,R-2=pass", mode="big")
        self.assertEqual(enforcer.evaluate(RES, code, out)["outcome"], "invalid")
        self.assertEqual(enforcer.evaluate(RES, 0, b"[]", truncated=True)["outcome"], "invalid")

    def test_default_exit_mapping_without_result(self):
        self.assertEqual(enforcer.evaluate(None, 0, b"x")["outcome"], "pass")
        self.assertEqual(enforcer.evaluate({}, 1, b"x")["outcome"], "fail")

    def test_extra_failing_rule_fails(self):
        out = b'[{"rule":"R-1","status":"pass"},{"rule":"R-2","status":"pass"},' \
              b'{"rule":"R-9","status":"fail"}]'
        self.assertEqual(enforcer.evaluate(RES, 0, out)["outcome"], "fail")


class Validation(unittest.TestCase):
    def check(self, **result):
        return {"id": "e", "kind": "command", "mandatory": True, "stage": "task",
                "criteria": ["AC1"], "command": ["x"], "result": result}

    def test_valid_and_invalid(self):
        self.assertEqual(q.validate_check(self.check(**RES)), [])
        self.assertTrue(q.validate_check(self.check(exit_codes={"0": "ok"})))
        self.assertTrue(q.validate_check(self.check(require=["R-1"])))  # needs format
        self.assertTrue(q.validate_check(self.check(format="xml")))
        self.assertTrue(q.validate_check(self.check(bogus=1)))
        bad = self.check(**RES)
        bad["kind"] = "review"
        bad["skill"] = "s@1"
        del bad["command"]
        self.assertTrue(q.validate_check(bad))


class Evidence(unittest.TestCase):
    def setUp(self):
        self.check = {"id": "e", "kind": "command", "mandatory": True, "stage": "task",
                      "criteria": ["AC1"], "command": ["python3", "x"], "result": RES}
        self.pol = {"version": 1, "checks": [self.check]}
        self.h = q.policy_hash(self.pol)

    def rec(self, rules, outcome="pass", required=("R-1", "R-2")):
        r = cli_run("e", SHA_A, self.pol, criteria=("AC1",), argv=["python3", "x"])
        r["enforcer"] = {"outcome": outcome, "rules": rules, "required": list(required)}
        return r

    def state(self, rec):
        t = task("T2", verifications=[rec])
        return q._command_evidence(t, self.check, SHA_A, self.h)[0]

    def test_pass(self):
        self.assertEqual(self.state(self.rec({"R-1": "pass", "R-2": "pass"})), "pass")

    def test_missing_enforcer_block_not_pass(self):
        r = cli_run("e", SHA_A, self.pol, criteria=("AC1",), argv=["python3", "x"])
        self.assertNotEqual(self.state(r), "pass")

    def test_rule_not_pass_or_outcome_fail(self):
        self.assertNotEqual(self.state(self.rec({"R-1": "pass", "R-2": "fail"})), "pass")
        self.assertNotEqual(self.state(self.rec({"R-1": "pass", "R-2": "pass"}, "fail")), "pass")

    def test_required_set_comes_from_policy_not_record(self):
        # a record evaluated against a narrower required list does not count
        self.assertNotEqual(self.state(self.rec({"R-1": "pass"}, required=("R-1",))), "pass")

    def test_change_cannot_narrow_required_rules_in_ci(self):
        head = json.loads(json.dumps(self.pol))
        head["checks"][0]["result"]["require"] = ["R-1"]
        reasons = " ".join(b["reason"] for b in q.weakening_blockers(self.pol, head))
        self.assertIn("result", reasons)

    def test_rerun_commands_evaluates_enforcer(self):
        for assess, want in (("R-1=pass,R-2=pass", "pass"), ("R-1=pass", "fail")):
            chk = dict(self.check, command=[sys.executable, FAKE, "--format", "json",
                                            "--require", "R-1,R-2", "--assess", assess])
            res = q.rerun_commands(os.getcwd(), [chk])[0]
            self.assertEqual(res["result"], want)
            self.assertIn("enforcer", res)

    def test_backward_compatible_without_result(self):
        chk = {k: v for k, v in self.check.items() if k != "result"}
        pol = {"version": 1, "checks": [chk]}
        rec = cli_run("e", SHA_A, pol, criteria=("AC1",), argv=["python3", "x"])
        t = task("T2", verifications=[rec])
        self.assertEqual(q._command_evidence(t, chk, SHA_A, q.policy_hash(pol))[0], "pass")
        res = q.rerun_commands(os.getcwd(), [dict(chk, command=[sys.executable, "-c", "pass"])])[0]
        self.assertEqual(res["result"], "pass")
        self.assertNotIn("enforcer", res)


class RunVerification(tq.TempRepo):
    def run_check(self, assess):
        check = {"id": "enf", "kind": "command", "mandatory": True, "stage": "task",
                 "criteria": ["AC1"], "applies_to": {"tasks": ["T2"]}, "result": RES,
                 "command": [sys.executable, FAKE, "--format", "json",
                             "--require", "R-1,R-2", "--assess", assess]}
        pol = {"version": 1, "checks": [check]}
        self.write_policy_file(pol)
        with open(os.path.join(self.repo, ".gitignore"), "w") as h:
            h.write("__pycache__/\n")
        base = self.commit_all("base")
        t2 = task("T2", status="in_progress", base_sha=base, worktree=self.repo)
        plan = write_plan(self.dir, tq.graph(t2), name="PLAN2.md")
        code, out = run_cli("--plan", plan, "--repo", self.repo, "run-verification", "T2",
                            "--criteria", "AC1", "--lock-dir", os.path.join(self.dir, "lock"),
                            "--check-id", "enf")
        _, g = jc.load_plan(plan)
        return code, out, g["tasks"][0]["verifications"][-1]

    def test_pass_records_evaluation(self):
        code, out, rec = self.run_check("R-1=pass,R-2=pass")
        self.assertEqual(rec["result"], "pass", out)
        self.assertEqual(rec["enforcer"]["outcome"], "pass")
        self.assertEqual(rec["enforcer"]["rules"], {"R-1": "pass", "R-2": "pass"})
        self.assertEqual(rec["enforcer"]["output_sha256"], rec["output_sha256"])

    def test_missing_rule_records_fail(self):
        _, _, rec = self.run_check("R-1=pass")
        self.assertEqual(rec["result"], "fail")
        self.assertEqual(rec["enforcer"]["outcome"], "missing")


if __name__ == "__main__":
    unittest.main()
