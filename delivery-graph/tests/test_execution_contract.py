"""Policy links, per-command identity and complete rerun accounting."""
import json
import sys
import unittest
from pathlib import Path

from test_quality import TempRepo, q, resolved_ok
import enforcer


STRICT = dict(format="json", require_pass=True, require=["retain", "deliver"])
CHECK = dict(id="behavior", mandatory=True, stage="candidate", kind="command",
             criteria=["AC1"], command=["probe"], result=STRICT)
RULE = dict(id="pilot", project="demo", scope="delivery", revision="a"*40,
            activities=["options"], tasks=["T1"], required_checks={"behavior": ["retain", "deliver"]})


class PolicyLinks(unittest.TestCase):
    def test_require_named_candidate_checks_without_teaching_core_the_domain(self):
        for selector in ({}, {"tasks": ["T1", "T2"]}):
            check = dict(CHECK, applies_to=selector)
            policy = dict(version=1, checks=[check], readiness=[RULE])
            self.assertEqual([], q.validate_policy(policy))
            self.assertTrue(q.weakening_blockers(policy, dict(policy, readiness=[])))

    def test_missing_filtered_or_weaker_checks_are_invalid_before_start(self):
        for checks in ([], [dict(CHECK, mandatory=False)], [dict(CHECK, stage="task")],
                       [dict(CHECK, applies_to={"tasks": ["T2"]})],
                       [dict(CHECK, applies_to={"globs": ["docs/**"]})],
                       [dict(CHECK, result=dict(STRICT, require=["retain"]))],
                       [dict(CHECK, result=dict(STRICT, require_pass=False))],
                       [dict(CHECK, result={})]):
            with self.subTest(checks=checks):
                self.assertTrue(q.validate_policy(dict(version=1, checks=checks, readiness=[RULE])))
        for spec in (None, {}, [], {"behavior": []}, {"behavior": ["retain", "retain"]}):
            self.assertTrue(q.validate_policy(dict(version=1, checks=[CHECK],
                                                   readiness=[dict(RULE, required_checks=spec)])))

    def test_binding_only_works_with_explicit_strict_results(self):
        self.assertEqual([], enforcer.validate_result(dict(STRICT, bind_run=True)))
        for config in ({"bind_run": True}, dict(STRICT, bind_run=1), dict(STRICT, bind_run=None)):
            self.assertTrue(enforcer.validate_result(config))


class Execution(TempRepo):
    def setUp(self):
        super().setUp()
        Path(self.repo, "input").write_text("first")
        self.base = self.commit_all()
        Path(self.repo, "input").write_text("second")
        self.head = self.commit_all()

    def gate(self, checks, **kwargs):
        res = resolved_ok(dict(version=1, checks=checks))
        return q.evaluate_ci_gate({}, res, res, self.repo, self.base, self.head, **kwargs)

    def test_one_result_per_mandatory_command(self):
        check = {k: v for k, v in CHECK.items() if k != "result"}
        good = dict(check="behavior", result="pass", exit_code=0, timed_out=False)
        for rows in ([], [good, good], [dict(good, check="other")], [good, None],
                     [dict(good, timed_out=True)], [dict(good, exit_code=2)]):
            with self.subTest(rows=rows):
                gate = self.gate([check], rerun_fn=lambda *_: rows)
                self.assertFalse(gate["ok"])
                self.assertTrue(gate["blockers"])
        self.assertTrue(self.gate([check], rerun_fn=lambda *_: [good])["ok"])
        self.assertFalse(self.gate([CHECK], rerun_fn=lambda *_: [good])["ok"])
        self.assertTrue(self.gate([check], rerun_mode="none")["ok"])

    def test_current_run_and_both_outcomes_required(self):
        script = """import json, os, sys
inv = json.loads(os.environ["JSTACK_INVOCATION"])
report = dict(verdict="PASS", blockers=[], invocation=inv,
              assessments=[dict(rule=rule, status="pass") for rule in ("retain", "deliver")])
"""
        def run(change):
            command = [sys.executable, "-I", "-c", script + change + "\nprint(json.dumps(report))"]
            return self.gate([dict(CHECK, command=command, result=dict(STRICT, bind_run=True))],
                             rerun_mode="only")
        good = run("")
        self.assertTrue(good["ok"], good)
        receipt = good["rerun"][0]["enforcer"]["invocation"]
        self.assertEqual(self.head, receipt["revision"])
        self.assertEqual("behavior", receipt["check"])
        for change in ("report.pop('invocation')", "report['invocation'] = %r" % receipt,
                       "inv['revision'] = 'f' * 40", "inv['check'] = 'other'",
                       "report['assessments'].pop()", "report['assessments'][1]['status'] = 'fail'",
                       "report['verdict'] = 'BLOCKED'"):
            with self.subTest(change=change):
                failed = run(change)
                self.assertFalse(failed["ok"])
                self.assertEqual(0, failed["rerun"][0]["exit_code"])
                self.assertNotIn("behavior", failed["satisfied"])
        self.assertTrue(run("")["ok"])
