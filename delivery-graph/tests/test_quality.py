"""Tests for quality.py and the `jstack quality` CLI wiring.

All data is synthetic and generic (public jstack concepts plus the
fictional Markdown table formatter example). Git tests build temporary
repositories. Run: python3 -m unittest discover -s delivery-graph/tests
"""

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import quality as q  # noqa: E402

EXAMPLE = os.path.join(SKILL, "examples", "md-table")
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R1"],
        "acceptance_criteria": ["AC1", "AC2"], "blocked_by": [],
        "scope": ["src/"], "status": "ready",
        "branch": None, "base_sha": None, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


def policy(**kw):
    pol = {
        "version": 1,
        "sources": {"requirements": "REQUIREMENTS.md", "decisions": ["docs/arch.md"]},
        "checks": [
            {"id": "unit", "kind": "command", "mandatory": True, "stage": "task",
             "criteria": ["AC1", "AC2"], "command": ["python3", "-m", "unittest"],
             "applies_to": {"tasks": ["T2"]}},
            {"id": "rev", "kind": "review", "mandatory": True, "stage": "task",
             "criteria": ["AC1", "AC2"], "skill": "compat-review@1",
             "applies_to": {"tasks": ["T2"]}},
            {"id": "docs", "kind": "review", "mandatory": False, "stage": "task",
             "criteria": ["AC1"], "skill": "docs-review@1",
             "applies_to": {"tasks": ["T3"]}},
            {"id": "cand", "kind": "command", "mandatory": True, "stage": "candidate",
             "criteria": ["AC1"], "command": ["python3", "-m", "unittest"],
             "applies_to": {"tasks": ["T2"]}},
        ],
    }
    pol.update(kw)
    return pol


def graph(*tasks, **kw):
    g = {"version": 1, "questions": [], "tasks": list(tasks)}
    g.update(kw)
    return g


def write_plan(directory, g, name="PLAN.md"):
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        handle.write("# Plan\n\n%s\nplaceholder\n%s\n\n```jstack-graph\n%s\n```\n"
                     % (jc.VIEW_START, jc.VIEW_END, json.dumps(g, indent=2)))
    return path


def run_cli(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = jc.main(list(argv))
    return code, out.getvalue()


def git(repo, *args):
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
        capture_output=True, text=True)
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def cli_run(check_id, revision, pol, result="pass", criteria=("AC1", "AC2"), **extra):
    rec = {"command": "python3 -m unittest", "result": result, "revision": revision,
           "environment": "cli-run", "criteria": list(criteria), "attested": False,
           "kind": "cli-run", "argv": ["python3", "-m", "unittest"], "exit_code": 0,
           "timed_out": False, "check_id": check_id,
           "policy_sha256": q.policy_hash(pol), "policy_version": 1}
    rec.update(extra)
    return rec


def review_rec(check_id, sha, pol, verdict="pass", status="completed", **extra):
    rec = {"check_id": check_id, "verdict": verdict, "status": status, "sha": sha,
           "skill": "compat-review@1", "reviewer": "rev1", "runner": "runner-a",
           "criteria": ["AC1", "AC2"], "findings": [],
           "policy_sha256": q.policy_hash(pol), "policy_version": 1}
    rec.update(extra)
    return rec


def resolved_ok(pol):
    return {"state": "ok", "policy": pol, "errors": [], "hash": q.policy_hash(pol),
            "version": 1, "source": "test", "path": q.POLICY_REL_PATH}


class PolicyValidation(unittest.TestCase):
    def test_complete_policy_valid(self):
        self.assertEqual(q.validate_policy(policy()), [])

    def test_unknown_and_bad_fields_fail_closed(self):
        bad = policy(version=99, bogus=True)
        errs = q.validate_policy(bad)
        self.assertTrue(any("version" in e for e in errs))
        self.assertTrue(any("unknown field" in e for e in errs))

    def test_duplicate_check_ids(self):
        pol = policy()
        pol["checks"].append(dict(pol["checks"][0]))
        self.assertTrue(any("duplicate" in e for e in q.validate_policy(pol)))

    def test_review_skill_needs_version_and_command_needs_argv(self):
        pol = policy()
        pol["checks"][1]["skill"] = "compat-review"
        pol["checks"][0]["command"] = "python3 -m unittest"
        errs = q.validate_policy(pol)
        self.assertTrue(any("name@version" in e for e in errs), errs)
        self.assertTrue(any("argv list" in e for e in errs), errs)

    def test_check_hash_binds_policy_version(self):
        self.assertNotEqual(q.policy_hash(policy()), q.policy_hash(policy(required=True)))


class ResolvePolicy(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _write(self, data):
        path = os.path.join(self.dir, "pol.json")
        with open(path, "w") as handle:
            json.dump(data, handle)
        return path

    def test_absent_is_not_invalid(self):
        res = q.resolve_policy(self.dir)
        self.assertEqual(res["state"], "absent")
        self.assertFalse(q.opted_in(graph(task("T1")), res))

    def test_explicit_and_env_precedence(self):
        path = self._write(policy())
        res = q.resolve_policy(self.dir, policy_arg=path)
        self.assertEqual(res["state"], "ok")
        res2 = q.resolve_policy(self.dir, environ={q.POLICY_ENV: path})
        self.assertEqual(res2["state"], "ok")

    def test_invalid_file_fails_closed(self):
        path = self._write({"version": 7})
        res = q.resolve_policy(self.dir, policy_arg=path)
        self.assertEqual(res["state"], "invalid")
        self.assertTrue(res["errors"])


class TempRepo(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def commit_all(self, message="c"):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def write_policy_file(self, pol=None):
        dest = os.path.join(self.repo, ".jstack", "quality.json")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w") as handle:
            json.dump(pol or policy(), handle, indent=2)
        return dest


class ResolveFromBase(TempRepo):
    def test_policy_at_base_sha_and_weakening_detection(self):
        self.write_policy_file()
        base = self.commit_all("base policy")
        weakened = policy()
        weakened["checks"] = [dict(c, mandatory=False) if c["id"] == "unit" else c
                              for c in weakened["checks"] if c["id"] != "rev"]
        self.write_policy_file(weakened)
        self.commit_all("weaken")
        res = q.resolve_policy(self.repo, base_sha=base)
        self.assertEqual(res["state"], "ok")
        blockers = q.weakening_blockers(res["policy"], weakened)
        reasons = " ".join(b["reason"] for b in blockers)
        self.assertIn("unit", reasons)
        self.assertIn("rev", reasons)
        self.assertIn("weakening", reasons)


class EvidenceEvaluation(unittest.TestCase):
    def setUp(self):
        self.pol = policy()
        self.res = resolved_ok(self.pol)

    def _eval(self, t, **kw):
        g = kw.pop("graph", graph(t))
        return q.evaluate_checks(g, self.pol, self.res, t, revision=kw.pop("revision", SHA_A), **kw)

    def test_declared_skill_without_completed_review_blocks(self):
        # A run record declaring the skill is not entered here at all:
        # only a completed quality review counts.
        t = task("T2", tip_sha=SHA_A)
        result = self._eval(t)
        checks = {b["check"] for b in result["blockers"]}
        self.assertIn("rev", checks)
        self.assertTrue(any("declared or attempted" in b["reason"] for b in result["blockers"]))

    def test_attested_command_pass_is_untrusted(self):
        rec = cli_run("unit", SHA_A, self.pol)
        rec.update(kind="attested", attested=True)
        del rec["argv"]
        t = task("T2", tip_sha=SHA_A, verifications=[rec])
        result = self._eval(t)
        self.assertTrue(any(b["check"] == "unit" and b["state"] == "untrusted"
                            for b in result["blockers"]), result)

    def test_cli_run_pass_bound_to_revision_and_policy_satisfies(self):
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_A, self.pol)],
                 quality_reviews=[review_rec("rev", SHA_A, self.pol)])
        result = self._eval(t)
        self.assertEqual({b["check"] for b in result["blockers"]}, {"cand"})
        self.assertEqual(sorted(result["satisfied"]), ["rev", "unit"])

    def test_stale_revision_policy_and_skill_version(self):
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_B, self.pol)],
                 quality_reviews=[review_rec("rev", SHA_A, self.pol, skill="compat-review@0")])
        result = self._eval(t)
        by_check = {b["check"]: b for b in result["blockers"]}
        self.assertEqual(by_check["unit"]["state"], "stale")
        self.assertEqual(by_check["rev"]["state"], "stale")

    def test_failed_timed_out_and_blocking_finding_review_block(self):
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_A, self.pol, result="fail", exit_code=1)],
                 quality_reviews=[review_rec(
                     "rev", SHA_A, self.pol,
                     findings=[{"id": "F1", "criterion": "AC1", "severity": "blocking",
                                "message": "breaks AC1"}])])
        result = self._eval(t)
        states = {b["check"]: b["state"] for b in result["blockers"]}
        self.assertEqual(states["unit"], "fail")
        self.assertEqual(states["rev"], "fail")

    def test_review_timeout_is_not_a_pass(self):
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_A, self.pol)],
                 quality_reviews=[review_rec("rev", SHA_A, self.pol, status="timeout")])
        result = self._eval(t)
        self.assertTrue(any(b["check"] == "rev" and "timed out" in b["reason"]
                            for b in result["blockers"]))

    def test_advisory_failure_visible_without_blocking(self):
        t = task("T3", tip_sha=SHA_A)
        result = self._eval(t)
        self.assertEqual(result["blockers"], [])
        self.assertEqual([a["check"] for a in result["advisory"]], ["docs"])

    def test_no_policy_no_evaluation_blockers(self):
        absent = {"state": "absent", "policy": None, "errors": [], "hash": None,
                  "version": None, "source": None}
        t = task("T2", tip_sha=SHA_A)
        result = q.evaluate_checks(graph(t), None, absent, t, revision=SHA_A)
        self.assertEqual(result["blockers"], [])

    def test_candidate_stage_binds_to_candidate_revision(self):
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_A, self.pol)])
        g = graph(t, candidate_sha=SHA_C)
        res = q.evaluate_gate(g, self.pol, self.res)
        self.assertTrue(any(b["check"] == "cand" and b["revision"] == SHA_C
                            for b in res["blockers"]), res["blockers"])
        t2 = copy.deepcopy(t)
        t2["verifications"].append(cli_run("cand", SHA_C, self.pol, criteria=("AC1",)))
        res2 = q.evaluate_gate(graph(t2, candidate_sha=SHA_C), self.pol, self.res)
        self.assertFalse(any(b["check"] == "cand" for b in res2["blockers"]), res2["blockers"])

    def test_combined_candidate_can_fail_when_branches_passed(self):
        # Each branch passed at its own revision; the candidate revision
        # has no candidate-stage evidence, so the gate still fails.
        t = task("T2", tip_sha=SHA_A,
                 verifications=[cli_run("unit", SHA_A, self.pol)],
                 quality_reviews=[review_rec("rev", SHA_A, self.pol)])
        res = q.evaluate_gate(graph(t, candidate_sha=SHA_C), self.pol, self.res)
        self.assertFalse(res["ok"])
        self.assertTrue(any(b["check"] == "cand" for b in res["blockers"]))

    def test_selection_by_glob_and_task(self):
        pol = policy()
        pol["checks"].append({"id": "glob", "kind": "command", "mandatory": False,
                              "stage": "task", "criteria": ["AC1"],
                              "command": ["true"], "applies_to": {"globs": ["docs/**"]}})
        t_docs = task("T9", scope=["docs/"])
        t_code = task("T2", scope=["src/"])
        self.assertTrue(q.check_applies(pol["checks"][-1], t_docs))
        self.assertFalse(q.check_applies(pol["checks"][-1], t_code))


class PlanningScope(TempRepo):
    def test_planning_only_task_blocked_by_implementation_diff(self):
        pol = policy()
        with open(os.path.join(self.repo, "docs.md"), "w") as h:
            h.write("plan\n")
        base = self.commit_all("base")
        with open(os.path.join(self.repo, "code.py"), "w") as h:
            h.write("impl()\n")
        head = self.commit_all("impl")
        t = task("T1", authorized_scope="planning", base_sha=base, tip_sha=head,
                 scope=["docs/"])
        result = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t,
                                   revision=head, repo=self.repo)
        self.assertTrue(any("planning-only" in b["reason"] for b in result["blockers"]), result)

    def test_planning_only_task_docs_diff_ok(self):
        pol = policy()
        with open(os.path.join(self.repo, "docs.md"), "w") as h:
            h.write("plan\n")
        base = self.commit_all("base")
        with open(os.path.join(self.repo, "docs.md"), "a") as h:
            h.write("more\n")
        head = self.commit_all("docs")
        t = task("T1", authorized_scope="planning", base_sha=base, tip_sha=head,
                 scope=["docs/"])
        result = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t,
                                   revision=head, repo=self.repo)
        self.assertEqual(result["blockers"], [])


class PreflightLogic(unittest.TestCase):
    def setUp(self):
        self.pol = policy()
        self.res = resolved_ok(self.pol)

    def test_required_question_blocks_only_dependent_task(self):
        t2 = task("T2", blocked_by=["Q1"], status="blocked")
        t3 = task("T3", status="ready")
        g = graph(t2, t3, questions=[{"id": "Q1", "answered": False, "text": "Preserve spaces?"}])
        pre = q.build_preflight(g, self.pol, self.res)
        self.assertFalse(pre["ok"])
        blocked_tasks = {b["task"] for b in pre["blockers"]}
        self.assertEqual(blocked_tasks, {"T2"})
        by_task = {t["id"]: t for t in pre["tasks"]}
        self.assertTrue(by_task["T3"]["ready"])

    def test_no_policy_suggestion_is_optional(self):
        absent = {"state": "absent", "policy": None, "errors": [], "hash": None,
                  "version": None, "source": None}
        pre = q.build_preflight(graph(task("T2")), None, absent)
        self.assertTrue(pre["ok"])
        self.assertEqual(pre["suggestions"][0]["id"], "Q-policy-suggest")
        self.assertFalse(pre["suggestions"][0]["required"])

    def test_required_missing_policy_distinct_from_absent(self):
        absent = {"state": "absent", "policy": None, "errors": [], "hash": None,
                  "version": None, "source": None}
        g = graph(task("T2"), quality={"require_policy": True})
        pre = q.build_preflight(g, None, absent)
        self.assertFalse(pre["ok"])
        self.assertTrue(pre["policy"]["required_missing"])

    def test_answered_question_not_reasked_and_stale_reopens(self):
        t2 = task("T2", blocked_by=["Q1"], status="blocked")
        ctx = q.question_context(graph(t2), t2, self.res["hash"])
        g = graph(copy.deepcopy(t2),
                  questions=[{"id": "Q1", "answered": True, "answer": "preserve",
                              "context_sha256": ctx, "text": "?"}])
        pre = q.build_preflight(g, self.pol, self.res)
        self.assertTrue(pre["ok"], pre)
        changed = copy.deepcopy(g)
        changed["tasks"][0]["title"] = "changed title"
        pre2 = q.build_preflight(changed, self.pol, self.res)
        tq = pre2["tasks"][0]["questions"][0]
        self.assertTrue(tq["stale_answer"])
        self.assertFalse(pre2["ok"])

    def test_unavailable_reviewer_blocks_only_its_task(self):
        t2 = task("T2", status="ready")
        t3 = task("T3", status="ready")
        pre = q.build_preflight(graph(t2, t3), self.pol, self.res, available_skills=[])
        blocked = {b["task"] for b in pre["blockers"] if b["kind"] == "reviewer"}
        self.assertEqual(blocked, {"T2"})
        self.assertTrue(any("Which approved runner" in b["reason"] or "unavailable" in b["reason"]
                            for b in pre["blockers"]))


class RerunCommands(unittest.TestCase):
    def test_rerun_pass_and_fail(self):
        checks = [{"id": "ok", "kind": "command", "mandatory": True, "stage": "task",
                   "criteria": ["AC1"], "command": ["python3", "-c", "raise SystemExit(0)"]},
                  {"id": "bad", "kind": "command", "mandatory": True, "stage": "task",
                   "criteria": ["AC1"], "command": ["python3", "-c", "raise SystemExit(3)"]}]
        results = q.rerun_commands(tempfile.gettempdir(), checks)
        by_id = {r["check"]: r for r in results}
        self.assertEqual(by_id["ok"]["result"], "pass")
        self.assertEqual(by_id["bad"]["result"], "fail")
        self.assertEqual(by_id["bad"]["exit_code"], 3)


class CliQuality(TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = policy()
        self.write_policy_file(self.pol)
        with open(os.path.join(self.repo, "f.txt"), "w") as h:
            h.write("base\n")
        self.base = self.commit_all("base")
        t2 = task("T2", blocked_by=["Q1"], status="blocked", base_sha=self.base)
        t3 = task("T3", status="ready")
        self.plan = write_plan(self.repo, graph(
            t2, t3, questions=[{"id": "Q1", "answered": False, "required": True,
                                "task": "T2", "text": "Preserve cell spaces?",
                                "recommendation": "Preserve them."}]))

    def cli(self, *argv):
        return run_cli("--plan", self.plan, *argv)

    def test_policy_show_and_preflight_readonly(self):
        before = open(self.plan).read()
        code, out = self.cli("quality", "policy")
        self.assertEqual(code, 0, out)
        self.assertIn("quality policy: ok", out)
        code, out = self.cli("quality", "preflight")
        self.assertEqual(code, 1, out)  # required Q1 blocks T2 only
        self.assertIn("T2", out)
        self.assertIn("mandatory [task] unit", out)
        self.assertEqual(open(self.plan).read(), before)  # read-only
        code, out = self.cli("quality", "preflight", "--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["policy"]["state"], "ok")
        self.assertEqual({b["task"] for b in payload["blockers"]}, {"T2"})

    def test_answer_binds_and_resume_does_not_reask(self):
        code, out = self.cli("quality", "answer", "Q1", "--text", "preserve cell spaces")
        self.assertEqual(code, 0, out)
        code, out = self.cli("quality", "preflight", "--task", "T2", "--json")
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertTrue(payload["tasks"][0]["questions"][0]["answered"])
        # Material change reopens: rewrite the plan with a new title.
        _, g = jc.load_plan(self.plan)
        g["tasks"][0]["title"] = "changed"
        write_plan(self.repo, g)
        code, out = self.cli("quality", "preflight", "--task", "T2")
        self.assertEqual(code, 1, out)
        self.assertIn("stale", out)

    def test_add_run_check_never_touches_policy_file(self):
        policy_path = os.path.join(self.repo, ".jstack", "quality.json")
        before = open(policy_path).read()
        code, out = self.cli("quality", "add-run-check", "T2", "--id", "extra",
                             "--kind", "command", "--mandatory", "--criteria", "AC1",
                             "--command", "python3 -m unittest")
        self.assertEqual(code, 0, out)
        self.assertEqual(open(policy_path).read(), before)
        _, g = jc.load_plan(self.plan)
        self.assertEqual(g["tasks"][0]["run_checks"][0]["id"], "extra")

    def test_record_review_malformed_records_nothing(self):
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "w") as h:
            h.write('{"check_id": "rev"}')
        before = open(self.plan).read()
        code, _out = self.cli("quality", "record-review", "T2", "--result-file", bad)
        self.assertEqual(code, 1)
        self.assertEqual(open(self.plan).read(), before)

    def test_record_review_timeout_blocks_gate(self):
        result = review_rec("rev", SHA_A, self.pol, verdict="fail", status="timeout")
        path = os.path.join(self.dir, "timeout.json")
        with open(path, "w") as h:
            json.dump(result, h)
        code, out = self.cli("quality", "record-review", "T2", "--result-file", path)
        self.assertEqual(code, 0, out)
        code, out = self.cli("quality", "gate", "--task", "T2", "--json")
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        self.assertTrue(any("timed out" in b["reason"] for b in payload["blockers"]))

    def test_gate_detects_missing_evidence_outside_jstack(self):
        code, out = self.cli("quality", "gate", "--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["blockers"])

    def test_gate_passes_with_bound_evidence(self):
        _, g = jc.load_plan(self.plan)
        t2 = g["tasks"][0]
        t2["tip_sha"] = SHA_A
        t2["verifications"] = [cli_run("unit", SHA_A, self.pol),
                               cli_run("cand", SHA_C, self.pol, criteria=("AC1",))]
        t2["quality_reviews"] = [review_rec("rev", SHA_A, self.pol)]
        g["candidate_sha"] = SHA_C
        write_plan(self.repo, g)
        code, out = self.cli("quality", "gate", "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["ok"])

    def test_run_verification_stamps_check_binding(self):
        _, g = jc.load_plan(self.plan)
        g["tasks"][0]["worktree"] = self.repo
        g["tasks"][0]["status"] = "in_progress"
        # Plan lives outside the worktree so its lock file cannot dirty it.
        plan2 = write_plan(self.dir, g, name="PLAN2.md")
        tests_dir = os.path.join(self.repo, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "test_ok.py"), "w") as h:
            h.write("import unittest\n\nclass T(unittest.TestCase):\n"
                    "    def test_ok(self):\n        self.assertTrue(True)\n")
        with open(os.path.join(self.repo, ".gitignore"), "w") as h:
            h.write("__pycache__/\n*.pyc\n")
        self.commit_all("tests")
        code, out = run_cli("--plan", plan2, "--repo", self.repo,
                            "run-verification", "T2", "--criteria", "AC1,AC2",
                            "--lock-dir", os.path.join(self.dir, "lock"),
                            "--check-id", "unit", "--", "python3", "-m", "unittest",
                            "discover", "-s", "tests")
        self.assertEqual(code, 0, out)
        _, g2 = jc.load_plan(plan2)
        rec = g2["tasks"][0]["verifications"][-1]
        self.assertEqual(rec["check_id"], "unit")
        self.assertEqual(rec["policy_sha256"], q.policy_hash(self.pol))
        self.assertEqual(rec["kind"], "cli-run")

    def test_preflight_no_policy_preserves_behavior(self):
        os.remove(os.path.join(self.repo, ".jstack", "quality.json"))
        code, out = self.cli("quality", "policy")
        self.assertEqual(code, 0, out)
        self.assertIn("never opted in", out)
        code, out = self.cli("quality", "policy", "--require-policy")
        self.assertEqual(code, 1, out)
        self.assertIn("REQUIRED", out.upper().replace("REQUIRE_POLICY", "") or out.upper())
        code, out = self.cli("ready")
        self.assertEqual(code, 0, out)
        self.assertIn("T3", out)
        self.assertNotIn("T2", out.split())


class ExampleFlow(TempRepo):
    """End-to-end fictional formatter flow with the deterministic fake reviewer."""

    def setUp(self):
        super().setUp()
        shutil.copytree(EXAMPLE, self.repo, dirs_exist_ok=True)
        self.base = self.commit_all("example base")
        self.plan = os.path.join(self.repo, "PLAN.md")

    def cli(self, *argv):
        return run_cli("--plan", self.plan, *argv)

    def _fake(self, head, out_name):
        out = os.path.join(self.dir, out_name)
        proc = subprocess.run(
            [sys.executable, os.path.join(self.repo, "fake_reviewer.py"),
             "--repo", self.repo, "--base", self.base, "--head", head,
             "--out", out], capture_output=True, text=True)
        return proc, out

    def test_preflight_question_and_docs_task_independent(self):
        code, out = self.cli("quality", "preflight", "--json")
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        by_task = {t["id"]: t for t in payload["tasks"]}
        self.assertEqual(by_task["T1"]["authorized_scope"], "planning")
        self.assertTrue(by_task["T1"]["implementation_blocked"])
        self.assertTrue(by_task["T3"]["ready"])
        self.assertTrue(any(c["id"] == "compat-review" for c in by_task["T2"]["mandatory_checks"]))
        code, out = self.cli("quality", "answer", "Q1", "--text",
                             "change only the column separators")
        self.assertEqual(code, 0, out)

    def test_second_parser_review_fail_then_correction_passes_gate(self):
        # Introduce a second parser against the architecture rule.
        with open(os.path.join(self.repo, "src", "parser2.py"), "w") as h:
            h.write("def parse_table(line):\n    return line.split('|')\n")
        bad_head = self.commit_all("second parser")
        proc, out_path = self._fake(bad_head, "bad.json")
        self.assertNotEqual(proc.returncode, 0)
        result = json.load(open(out_path))
        self.assertEqual(result["verdict"], "fail")
        code, out = self.cli("quality", "record-review", "T2", "--result-file", out_path)
        self.assertEqual(code, 0, out)
        code, out = self.cli("quality", "gate", "--task", "T2", "--json")
        self.assertEqual(code, 1, out)
        self.assertTrue(any("failed" in b["reason"] for b in json.loads(out)["blockers"]))
        # Correction: remove the second parser, keep the formatter change.
        os.remove(os.path.join(self.repo, "src", "parser2.py"))
        good_head = self.commit_all("correction")
        proc, out_path = self._fake(good_head, "good.json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        code, out = self.cli("quality", "record-review", "T2", "--result-file", out_path)
        self.assertEqual(code, 0, out)
        # Fresh deterministic evidence at the corrected revision.
        _, g = jc.load_plan(self.plan)
        pol_res = q.resolve_policy(self.repo)
        t2 = next(t for t in g["tasks"] if t["id"] == "T2")
        t2["tip_sha"] = good_head
        t2["verifications"] = [cli_run("parser-tests", good_head, pol_res["policy"]),
                               cli_run("candidate-tests", good_head, pol_res["policy"],
                                       criteria=("AC1", "AC2"))]
        g["candidate_sha"] = good_head
        write_plan(self.repo, g)
        code, out = self.cli("quality", "gate", "--task", "T2", "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["ok"])

    def test_regression_test_catches_code_block_modification(self):
        # The example's own test suite fails if fenced content changes:
        # simulate by checking the formatter output directly here, and
        # via the suite in the example directory.
        sys.path.insert(0, os.path.join(self.repo, "src"))
        import mdtable
        doc = "```\n| x|y |\n```\n"
        self.assertEqual(mdtable.format_document(doc), doc)
        proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                              cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
