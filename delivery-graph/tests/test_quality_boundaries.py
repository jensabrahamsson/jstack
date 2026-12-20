"""Offline regression cases for structured verdicts and tests-only changes."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_quality import (TempRepo, cli_run, git, graph, q, resolved_ok, run_cli,
                          SHA_A, task, write_plan)
import enforcer

STRICT = {"format": "json", "require": ["C1"], "require_pass": True}
REPORT = {"verdict": "PASS", "blockers": [], "assessments": [{"rule": "C1", "status": "pass"}]}


def evaluate(obj):
    return enforcer.evaluate(STRICT, 0, json.dumps(obj).encode())


class StrictVerdict(unittest.TestCase):
    def test_strict_contract(self):
        self.assertEqual([], enforcer.validate_result(STRICT))
        self.assertEqual("pass", evaluate(REPORT)["outcome"])
        for bad in [{"require_pass": True}, {"format": "json", "require_pass": True},
                    dict(STRICT, require_pass=1), dict(STRICT, require_pass=None)]:
            self.assertTrue(enforcer.validate_result(bad))
        for report in [REPORT["assessments"], {"assessments": REPORT["assessments"]},
                       dict(REPORT, blockers=None), dict(REPORT, blockers=["open"]),
                       dict(REPORT, verdict="BLOCKED"), dict(REPORT, verdict="pass"),
                       dict(REPORT, assessments=[]), dict(REPORT, assessments=REPORT["assessments"] * 2),
                       dict(REPORT, assessments=[{"rule": "C1", "status": "missing"}])]:
            with self.subTest(report=report):
                self.assertNotEqual("pass", evaluate(report)["outcome"])
        self.assertNotEqual("pass", enforcer.evaluate(STRICT, 1, json.dumps(REPORT).encode())["outcome"])

    def test_ambiguous_json(self):
        for body in [b'{"verdict":"BLOCKED",' + json.dumps(REPORT).encode()[1:],
                     json.dumps(REPORT).replace('"status":', '"status":"fail","status":').encode(),
                     b'[' * 5000 + b']' * 5000]:
            self.assertEqual("invalid", enforcer.evaluate(STRICT, 0, body)["outcome"])

    def test_rerun_and_legacy(self):
        argv = [sys.executable, "-c", "print(%r)" % json.dumps(dict(REPORT, verdict="BLOCKED"))]
        check = {"id": "probe", "command": argv, "mandatory": True, "kind": "command"}
        results = q.rerun_commands(".", [check, dict(check, result=STRICT)])
        self.assertEqual([0, 0], [r["exit_code"] for r in results])
        self.assertEqual(["pass", "fail"], [r["result"] for r in results])

    def test_latest_strict_task_result_and_stored_verdict(self):
        check = {"id": "probe", "command": ["python3", "-m", "unittest"],
                 "result": STRICT, "criteria": ["AC1"]}
        pol = {"version": 1, "checks": [check]}
        ev = evaluate(REPORT)
        good = cli_run("probe", SHA_A, pol, enforcer=ev, output_sha256=ev["output_sha256"])
        bad = dict(good, result="fail", enforcer=evaluate(dict(REPORT, verdict="BLOCKED")))
        def state(*records):
            return q._command_evidence(task("T", verifications=list(records)), check,
                                       SHA_A, q.policy_hash(pol))[0]
        self.assertEqual("pass", state(good))
        self.assertEqual("fail", state(good, bad))
        self.assertEqual("pass", state(bad, good))
        self.assertNotEqual("pass", state(dict(good, enforcer=dict(good["enforcer"], verdict=None))))
        self.assertNotEqual("pass", state(dict(good, enforcer=dict(good["enforcer"], blockers=["x"]))))
        self.assertNotEqual("pass", state(dict(good, policy_sha256="0" * 64)))
        shared = dict(good, shared_id="cv-1")
        for field, value, reason in (("output_sha256", "0" * 64, "digest"),
                                     ("exit_outcome", "invalid", "exit outcome"),
                                     ("problems", ["unresolved"], "problems")):
            with self.subTest(field=field):
                inconsistent = dict(good, enforcer=dict(ev, **{field: value}))
                self.assertIn(reason, enforcer.enforcer_problem(check, inconsistent) or "")
                self.assertEqual("fail", state(good, inconsistent))
                self.assertEqual("fail", state(shared, inconsistent))
                self.assertEqual("pass", state(inconsistent, good))
        for digest in (None, "", "x" * 64):
            invalid = dict(good, output_sha256=digest, enforcer=dict(ev, output_sha256=digest))
            self.assertEqual("fail", state(invalid))


class TestPaths(TempRepo):
    def setUp(self):
        super().setUp()
        self.path = "tests/a test.py"
        self.pol = {"version": 1, "authorization": {"default_scope": "tests",
                    "test_paths": [self.path, "tests/new.py"]}, "checks": []}
        self.file = Path(self.repo, self.path)
        self.file.parent.mkdir()
        self.file.write_text("a")
        Path(self.repo, "main.py").write_text("a")
        self.write_policy_file(self.pol)
        self.plan = write_plan(self.repo, graph(task("T")))
        self.base = self.commit_all()

    def gate(self, *args):
        code, out = run_cli("--plan", self.plan, "quality", "gate", "--ci", "--base",
                            self.base, "--require-policy", "--json", *args)
        result = json.loads(out)
        self.assertEqual(code, int(not result["ok"]), out)
        return result

    def test_validation(self):
        self.assertFalse(q.validate_policy(self.pol))
        for paths in [None, [], ["../x"], ["a/./b"], ["/root"], ["tests/**"], ["a", "a"],
                      ["dir/"], ["a\x00b"], ["a\nb"], ["a\\b"]]:
            auth = dict(self.pol["authorization"], test_paths=paths)
            self.assertTrue(q.validate_policy(dict(self.pol, authorization=auth)), paths)
        self.assertTrue(q.validate_policy(dict(self.pol, authorization={"default_scope": "tests"})))

    def test_tests_only_needs_commit_objects(self):
        self.file.write_text("b")
        tip = self.commit_all()
        self.assertIsNone(q.test_path_problem(self.repo, self.pol, self.base, tip))
        git(self.repo, "tag", "-a", "sample", "-m", "annotated", tip)
        for base, head in [(git(self.repo, "rev-parse", self.base + "^{tree}"), tip),
                           (self.base, git(self.repo, "rev-parse", tip + "^{tree}")),
                           (self.base, git(self.repo, "rev-parse", "refs/tags/sample")),
                           ("e" * 40, tip)]:
            with self.subTest(base=base, head=head):
                self.assertIn("commit IDs", q.test_path_problem(self.repo, self.pol, base, head) or "")

    def test_regular_files_and_local_tip(self):
        self.file.write_text("b")
        Path(self.repo, "tests/new.py").write_text("c")
        tip = self.commit_all()
        self.assertTrue(self.gate()["ok"])
        t = task("T", base_sha=self.base, tip_sha=tip)
        def local(revision):
            return q.evaluate_checks(graph(t), self.pol, resolved_ok(self.pol), t,
                                     repo=self.repo, revision=revision)["blockers"]
        self.assertFalse(local(tip))
        Path(self.repo, "main.py").write_text("b")
        changed = self.commit_all()
        self.assertTrue(local(changed))
        self.assertTrue(local("e" * 40))
        self.assertFalse(local(None))
        for mode in [(), ("--rerun-only",), ("--no-rerun",)]:
            self.assertTrue(any("main.py" in b["reason"] for b in self.gate(*mode)["blockers"]))

    def test_rename_outside_to_allowed_name(self):
        git(self.repo, "mv", "main.py", "tests/new.py")
        self.commit_all()
        self.assertFalse(self.gate()["ok"])

    def test_mode_type_and_deletion(self):
        self.file.chmod(0o755)
        self.commit_all()
        self.assertFalse(self.gate()["ok"])
        self.file.unlink()
        self.file.symlink_to("../main.py")
        self.commit_all()
        self.assertFalse(self.gate()["ok"])
        self.file.unlink()
        self.commit_all()
        self.assertFalse(self.gate()["ok"])

    def test_override_cannot_replace_the_base_or_hide_policy_edits(self):
        relaxed = dict(self.pol, authorization={"default_scope": "implementation"})
        self.write_policy_file(relaxed)
        self.commit_all()
        with patch.dict(os.environ, {"JSTACK_QUALITY_POLICY": str(Path(self.repo, ".jstack/quality.json"))}):
            self.assertTrue(any("weakening" in b["reason"] for b in self.gate()["blockers"]))

    def test_scope_and_allowlist_cannot_expand(self):
        for delta in [{"test_paths": [self.path, "main.py"]}, {"tasks": {"NEW": "implementation"}}]:
            head = dict(self.pol, authorization=dict(self.pol["authorization"], **delta))
            self.assertTrue(q.weakening_blockers(self.pol, head))

    def test_outside_change_stops_before_execution(self):
        Path(self.repo, "main.py").write_text("b")
        tip = self.commit_all()
        res = resolved_ok(self.pol)
        out = q.evaluate_ci_gate(graph(), res, res, self.repo, self.base, tip,
                                 rerun_fn=lambda *_: self.fail("unexpected rerun"))
        self.assertFalse(out["ok"])

    def test_plan_narrowing_needs_paths_before_start(self):
        t = task("T", authorized_scope="tests")
        pol = {"version": 1, "checks": []}
        pre = q.build_preflight(graph(t), pol, resolved_ok(pol))
        self.assertFalse(pre["ok"])
        self.assertFalse(pre["tasks"][0]["ready"])

    def test_absence_warns_locally_and_required_mode_blocks(self):
        Path(self.repo, ".jstack/quality.json").unlink()
        args = ["--plan", self.plan, "quality", "gate", "--json"]
        code, out = run_cli(*args)
        self.assertEqual(code, 0)
        self.assertIn("--require-policy", json.loads(out)["advisory"][0]["reason"])
        self.assertEqual(run_cli(*args, "--require-policy")[0], 1)

    def test_mixed_policy_and_incomplete_base_plan_cannot_widen_scope(self):
        pol = dict(self.pol, authorization={"tasks": {"other": "tests"},
                                            "test_paths": [self.path]})
        res = resolved_ok(pol)
        Path(self.repo, "main.py").write_text("b")
        tip = self.commit_all()
        for plan in [None, graph(task("T")), graph(task("T"), task("other"))]:
            gate = q.evaluate_ci_gate(graph(task("T")), res, res, self.repo, self.base, tip,
                                      base_graph=plan, task_id="T")
            self.assertTrue(any("main.py" in b["reason"] for b in gate["blockers"]))

    def test_ci_reruns_strict_command_at_the_candidate(self):
        cmd = [sys.executable, "-I", "-c",
               "from pathlib import Path; print(Path('tests/a test.py').read_text())"]
        check = {"id": "probe", "kind": "command", "mandatory": True, "stage": "candidate",
                 "criteria": ["C1"], "command": cmd, "result": STRICT}
        self.write_policy_file(dict(self.pol, checks=[check]))
        self.base = self.commit_all()
        for name, ok in [("PASS", True), ("BLOCKED", False)]:
            self.file.write_text(json.dumps(dict(REPORT, verdict=name)))
            self.commit_all()
            gate = self.gate()
            self.assertEqual(gate["ok"], ok, gate)
            self.assertEqual(gate["rerun"][0]["exit_code"], 0)
