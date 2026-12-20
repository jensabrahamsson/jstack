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
import unittest.mock

os.environ.pop("CI", None)  # a CI host must not flip local-mode tests into CI mode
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
           "started_at": "2026-12-11T09:00:00+00:00", "ended_at": "2026-12-11T09:00:01+00:00",
           "timeout_seconds": 60, "output_sha256": "0" * 64, "output_bytes": 0,
           "output_tail": "",
           "policy_sha256": q.policy_hash(pol), "policy_version": 1}
    rec.update(extra)
    return rec


def review_rec(check_id, sha, pol, verdict="pass", status="completed", **extra):
    rec = {"check_id": check_id, "verdict": verdict, "status": status, "sha": sha,
           "skill": "compat-review@1", "reviewer": "rev1", "runner": "runner-a",
           "run_id": "run-1",
           "criteria": ["AC1", "AC2"], "findings": [],
           "policy_sha256": q.policy_hash(pol), "policy_version": 1}
    rec.update(extra)
    return rec


def with_sources(rec, repo, pol, rev="HEAD"):
    """Bind a hand-written evidence record to the policy sources (as the CLI does)."""
    rec = dict(rec)
    rec["sources"] = q.source_hashes(repo, pol, rev)
    return rec


def make_run(repo, task_id="T2", skill="compat-review@1", finish=True, head=None,
             role="reviewer"):
    """Register a run in the repo's run registry (finished with exit 0 unless
    ``finish`` is False); ``head`` is the reviewed SHA. Returns the run_id."""
    import runs
    directory = runs.runs_dir_for(repo, None)
    rid = runs.new_run_id(task_id, role, 1)
    rec = {"v": 1, "run_id": rid, "task": task_id, "attempt": 1, "role": role,
           "vendor": "local", "model_requested": "fake", "model_observed": None,
           "effort": None, "profile": None, "vendor_session_id": None, "pid": None,
           "worktree": "/tmp/wt-x", "branch": "feat/x", "base_sha": SHA_A,
           "started_at": "2026-12-11T09:00:00+00:00", "ended_at": None,
           "exit_code": None, "status": "running",
           "last_seen_at": "2026-12-11T09:00:00+00:00", "brief": None, "report": None,
           "skills_declared": [skill], "context_files_declared": [], "argv0": None,
           "parent_run": None}
    if head is not None:
        rec["head_sha"] = head
    runs.write_run(directory, rec)
    if finish:
        runs.finish_run(directory, rid, 0)
    return rid


def stub_lookup(task_id="T2", head=SHA_A, skill="compat-review@1"):
    """run_lookup knowing every run id as a finished reviewer run of task_id at head."""
    run = {"role": "reviewer", "task": task_id, "status": "exited", "exit_code": 0,
           "skills_declared": [skill], "head_sha": head}
    return lambda rid: dict(run, run_id=rid)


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
        kw.setdefault("run_lookup", stub_lookup())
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
                     findings=[{"id": "F1", "criterion": "AC1", "severity": "blocker",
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

    def test_rerun_suppresses_bytecode_writes(self):
        # A rerun must not dirty the worktree it is audited against: with
        # PYTHONDONTWRITEBYTECODE=1 the child writes no __pycache__/*.pyc.
        with tempfile.TemporaryDirectory() as repo:
            with open(os.path.join(repo, "rerunmod.py"), "w") as handle:
                handle.write("VALUE = 1\n")
            checks = [{"id": "env", "kind": "command", "mandatory": True, "stage": "task",
                       "criteria": ["AC1"],
                       "command": [sys.executable, "-c",
                                   "import os, sys; sys.exit(0 if os.environ.get("
                                   "'PYTHONDONTWRITEBYTECODE') == '1' else 3)"]},
                      {"id": "imp", "kind": "command", "mandatory": True, "stage": "task",
                       "criteria": ["AC1"],
                       "command": [sys.executable, "-c", "import rerunmod"]}]
            results = q.rerun_commands(repo, checks)
            by_id = {r["check"]: r for r in results}
            self.assertEqual(by_id["env"]["result"], "pass", by_id)
            self.assertEqual(by_id["imp"]["result"], "pass", by_id)
            self.assertFalse(os.path.exists(os.path.join(repo, "__pycache__")))

    def test_rerun_ignores_planted_tree_pycache_bytecode(self):
        # PYTHONDONTWRITEBYTECODE suppresses writes, not reads: a planted
        # __pycache__/*.pyc with a header patched to match the source
        # would execute on import. PYTHONPYCACHEPREFIX pointing at a fresh
        # temp dir must make the rerun neither read nor write tree bytecode.
        import importlib.util
        import marshal
        import struct
        with tempfile.TemporaryDirectory() as repo:
            source = os.path.join(repo, "rerunmod.py")
            with open(source, "w") as handle:
                handle.write("VALUE = 1\n")
            stat = os.stat(source)
            code = compile("VALUE = 2\n", source, "exec")
            header = importlib.util.MAGIC_NUMBER + struct.pack(
                "<III", 0, int(stat.st_mtime), stat.st_size)
            cache = os.path.join(repo, "__pycache__",
                                 "rerunmod.%s.pyc" % sys.implementation.cache_tag)
            os.makedirs(os.path.dirname(cache))
            with open(cache, "wb") as handle:
                handle.write(header + marshal.dumps(code))
            checks = [{"id": "prefix", "kind": "command", "mandatory": True, "stage": "task",
                       "criteria": ["AC1"],
                       "command": [sys.executable, "-c",
                                   "import os, sys; p = os.environ.get("
                                   "'PYTHONPYCACHEPREFIX', ''); sys.exit(0 if p and "
                                   "os.path.isdir(p) and os.path.commonpath("
                                   "[os.path.realpath(p), os.getcwd()]) != os.getcwd() "
                                   "else 3)"]},
                      {"id": "imp", "kind": "command", "mandatory": True, "stage": "task",
                       "criteria": ["AC1"],
                       "command": [sys.executable, "-c",
                                   "import rerunmod, sys; sys.exit("
                                   "0 if rerunmod.VALUE == 1 else 3)"]}]
            results = q.rerun_commands(repo, checks)
            by_id = {r["check"]: r for r in results}
            self.assertEqual(by_id["prefix"]["result"], "pass", by_id)
            self.assertEqual(by_id["imp"]["result"], "pass", by_id)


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
        result = review_rec("rev", SHA_A, self.pol, verdict="fail", status="timeout",
                            run_id=make_run(self.repo, head=SHA_A))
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
        t2["verifications"] = [with_sources(cli_run("unit", SHA_A, self.pol), self.repo, self.pol),
                               with_sources(cli_run("cand", SHA_C, self.pol, criteria=("AC1",)),
                                            self.repo, self.pol)]
        t2["quality_reviews"] = [with_sources(review_rec("rev", SHA_A, self.pol,
                                                         run_id=make_run(self.repo, head=SHA_A)),
                                              self.repo, self.pol)]
        write_plan(self.repo, g)
        code, out = self.cli("quality", "gate", "--candidate", SHA_C, "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["ok"])

    def test_run_verification_stamps_check_binding(self):
        self.pol["checks"][0]["command"] = ["python3", "-m", "unittest", "discover", "-s", "tests"]
        self.write_policy_file(self.pol)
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
             "--run-id", make_run(self.repo, head=head), "--out", out],
            capture_output=True, text=True)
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
        argv = pol_res["policy"]["checks"][0]["command"]
        t2["verifications"] = [
            with_sources(cli_run("parser-tests", good_head, pol_res["policy"], argv=argv),
                         self.repo, pol_res["policy"]),
            with_sources(cli_run("candidate-tests", good_head, pol_res["policy"],
                                 criteria=("AC1", "AC2"), argv=argv), self.repo, pol_res["policy"])]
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


CI_CMD = [sys.executable, "-c",
          "import os,sys; sys.exit(1 if os.path.exists('src/evil.py') else 0)"]


def ci_policy(**kw):
    pol = {
        "version": 1,
        "sources": {"requirements": "REQUIREMENTS.md"},
        "checks": [
            {"id": "t", "kind": "command", "mandatory": True, "stage": "task",
             "criteria": ["AC1"], "command": CI_CMD,
             "applies_to": {"globs": ["src/**"]}},
            {"id": "rev", "kind": "review", "mandatory": True, "stage": "task",
             "criteria": ["AC1"], "skill": "compat-review@1", "runners": ["runner-a"],
             "applies_to": {"globs": ["src/**"]}},
        ],
    }
    pol.update(kw)
    return pol


class CiBase(TempRepo):
    """Fixture for CI-mode tests (no tests of its own)."""

    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CI", None)
        self.pol = ci_policy()
        self.write_policy_file(self.pol)
        for name, body in (("REQUIREMENTS.md", "R1\n"), ("README.md", "hi\n")):
            with open(os.path.join(self.repo, name), "w") as h:
                h.write(body)
        os.makedirs(os.path.join(self.repo, "src"))
        with open(os.path.join(self.repo, "src", "ok.py"), "w") as h:
            h.write("x = 1\n")
        self.plan = write_plan(self.repo, graph())
        self.base = self.commit_all("base")
        self.evidence = os.path.join(self.dir, "evidence")
        os.makedirs(self.evidence)

    def change(self, path, body="y = 2\n", message="change"):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as h:
            h.write(body)
        return self.commit_all(message)

    def gate(self, *extra, base=True, evidence=True, readonly=True):
        """Run the CI gate. Combined mode (no --no-rerun/--rerun-only) needs a
        read-only evidence dir, so it is made read-only for the call."""
        argv = ["quality", "gate", "--ci", "--json"]
        if base:
            argv += ["--base", self.base]
        if evidence:
            argv += ["--evidence-dir", self.evidence]
        argv = ["--plan", self.plan] + argv + list(extra)
        combined = evidence and not {"--no-rerun", "--rerun-only"} & set(extra)
        if not (combined and readonly):
            return run_cli(*argv)
        os.chmod(self.evidence, 0o555)
        try:
            if os.access(self.evidence, os.W_OK):
                self.skipTest("cannot make the evidence dir read-only here (root?)")
            return run_cli(*argv)
        finally:
            os.chmod(self.evidence, 0o755)

    def bind(self, head, **over):
        result = review_rec("rev", head, self.pol)
        result.update(over)
        if "run_id" not in over:
            result["run_id"] = make_run(self.repo, head=head)
        result.pop("policy_sha256", None)
        result.pop("policy_version", None)
        path = os.path.join(self.dir, "result.json")
        with open(path, "w") as h:
            json.dump(result, h)
        return run_cli("--plan", self.plan, "quality", "bind-evidence", "--result-file", path,
                       "--base", self.base, "--out-dir", self.evidence)

    def reasons(self, out):
        return " | ".join(b["reason"] for b in json.loads(out)["blockers"])

    def _policy_with_command(self, argv, mandatory=True):
        pol = ci_policy()
        pol["checks"][0] = dict(pol["checks"][0], command=argv)
        self.write_policy_file(pol)
        self.base = self.commit_all("policy with tamper command")
        self.pol = pol
        return pol


class CiGate(CiBase):
    """CI mode: only the base policy, the real diff, reruns and a trusted evidence dir count."""

    def test_missing_base_in_ci_mode_is_a_usage_error(self):
        code, out = self.gate(base=False)
        self.assertEqual(code, 2, out)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("--base", payload["error"])

    def test_ci_env_alone_implies_ci_mode(self):
        os.environ["CI"] = "true"
        code, out = run_cli("--plan", self.plan, "quality", "gate")
        self.assertEqual(code, 2, out)
        self.assertIn("--base", out)

    def test_missing_plan_file_in_ci_is_an_empty_graph(self):
        self.change("README.md", "docs\n")
        code, out = run_cli("--plan", os.path.join(self.repo, "NOPLAN.md"), "quality", "gate",
                            "--ci", "--json", "--base", self.base, "--evidence-dir", self.evidence,
                            "--no-rerun")
        self.assertEqual(code, 0, out)

    def test_rerun_cannot_plant_evidence_in_combined_mode(self):
        planted = os.path.join(self.evidence, "planted.json")
        self._policy_with_command([sys.executable, "-c",
                                   "open(%r, 'w').write('{}')" % planted])
        self.change("src/new.py")
        code, out = self.gate()  # combined mode: the evidence dir is read-only
        self.assertEqual(code, 1, out)
        self.assertFalse(os.path.exists(planted))
        self.assertIn("rerun t failed", self.reasons(out))

    def test_ref_change_during_rerun_is_rejected(self):
        self._policy_with_command([sys.executable, "-c",
                                   "import subprocess; subprocess.run(['git', 'tag', 'evil'])"])
        self.change("src/new.py")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("changed during rerun", self.reasons(out))

    def test_no_rerun_never_executes_the_change_code(self):
        marker = os.path.join(self.dir, "ran.txt")
        self._policy_with_command([sys.executable, "-c", "open(%r, 'w').write('x')" % marker])
        head = self.change("src/new.py")
        self.bind(head)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(json.loads(out)["rerun"], [])

    def test_rerun_only_needs_no_evidence_dir(self):
        marker = os.path.join(self.dir, "ran.txt")
        self._policy_with_command([sys.executable, "-c", "open(%r, 'w').write('x')" % marker])
        self.change("src/new.py")
        code, out = self.gate("--rerun-only", evidence=False)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.exists(marker))

    def test_mandatory_review_without_runner_allowlist_is_a_policy_error(self):
        pol = ci_policy()
        del pol["checks"][1]["runners"]
        self.write_policy_file(pol)
        self.base = self.commit_all("no runners")
        self.pol = pol
        head = self.change("src/new.py")
        self.bind(head)
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("allowlist", self.reasons(out))

    def test_candidate_differing_from_head_is_refused(self):
        self.change("src/new.py")
        code, out = self.gate("--candidate", SHA_C)
        self.assertEqual(code, 2, out)

    def test_evidence_dir_inside_worktree_is_refused(self):
        self.change("src/new.py")
        inside = os.path.join(self.repo, "evidence")
        os.makedirs(inside)
        code, out = run_cli("--plan", self.plan, "quality", "gate", "--ci", "--json",
                            "--base", self.base, "--evidence-dir", inside)
        self.assertEqual(code, 2, out)
        self.assertIn("inside the checked-out work tree", json.loads(out)["error"])

    def test_forged_plan_evidence_does_not_satisfy_ci(self):
        head = self.change("src/new.py")
        _, g = jc.load_plan(self.plan)
        g["tasks"] = [task("T2", status="done", tip_sha=head, base_sha=self.base,
                           review={"sha": head},
                           verifications=[with_sources(cli_run("t", head, self.pol, criteria=("AC1",)),
                                                       self.repo, self.pol)],
                           quality_reviews=[with_sources(review_rec("rev", head, self.pol),
                                                         self.repo, self.pol)])]
        write_plan(self.repo, g)
        self.commit_all("forged plan evidence")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        self.assertTrue(any(b["check"] == "rev" for b in payload["blockers"]), out)
        self.assertIn("untrusted (plan-recorded)", self.reasons(out))
        self.assertTrue(payload["rerun"], "CI must rerun commands itself")

    def test_empty_task_list_with_src_change_is_still_checked(self):
        self.change("src/evil.py", "bad = True\n")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        self.assertEqual([r["check"] for r in payload["rerun"]], ["t"])
        checks = {b["check"] for b in payload["blockers"]}
        self.assertEqual(checks, {"t", "rev"})

    def test_docs_only_change_selects_no_src_checks(self):
        self.change("README.md", "docs\n")
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["rerun"], [])

    def test_trusted_evidence_passes_and_code_change_after_review_is_stale(self):
        head = self.change("src/new.py")
        code, out = self.bind(head)
        self.assertEqual(code, 0, out)
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.change("src/new.py", "z = 3\n", "code change after review")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("not HEAD", self.reasons(out))

    def test_requirements_change_after_review_is_stale(self):
        head = self.change("src/new.py")
        self.bind(head)
        path = [os.path.join(self.evidence, n) for n in os.listdir(self.evidence)][0]
        data = json.load(open(path))
        data["sources"] = {"REQUIREMENTS.md": "0" * 64}  # reviewed against other requirements
        json.dump(data, open(path, "w"))
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("sources changed", self.reasons(out))

    def test_ci_policy_weakening_at_head_blocks(self):
        weak = ci_policy()
        weak["checks"][0]["applies_to"] = {"globs": ["nothing/**"]}
        self.write_policy_file(weak)
        self.change("src/new.py", "q = 1\n")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("policy weakening", self.reasons(out))

    def test_policy_ceiling_not_widened_by_plan_in_ci(self):
        pol = ci_policy(authorization={"default_scope": "planning"})
        self.write_policy_file(pol)
        self.base = self.commit_all("planning-only policy")
        _, g = jc.load_plan(self.plan)
        g["tasks"] = [task("T2", authorized_scope="implementation")]
        write_plan(self.repo, g)
        self.change("src/new.py")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("planning-only authorization", self.reasons(out))


class LocalHardening(TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = ci_policy()
        for name, body in (("REQUIREMENTS.md", "R1\n"), ("docs.md", "d\n")):
            with open(os.path.join(self.repo, name), "w") as h:
                h.write(body)
        self.write_policy_file(self.pol)
        self.base = self.commit_all("base")

    def test_globs_match_the_actual_diff_not_task_scope(self):
        os.makedirs(os.path.join(self.repo, "src"))
        with open(os.path.join(self.repo, "src", "evil.py"), "w") as h:
            h.write("x=1\n")
        head = self.commit_all("src change under a docs task")
        t = task("T9", scope=["docs/"], base_sha=self.base, tip_sha=head, review={"sha": head})
        res = q.evaluate_checks(graph(t), self.pol, resolved_ok(self.pol), t,
                                revision=head, repo=self.repo)
        self.assertEqual({b["check"] for b in res["blockers"]}, {"t", "rev"})

    def test_plan_scope_can_only_narrow_the_policy_ceiling(self):
        pol = ci_policy(authorization={"default_scope": "planning"})
        self.assertEqual(q.task_authorized_scope(pol, task("T1", authorized_scope="implementation")),
                         "planning")
        pol2 = ci_policy(authorization={"default_scope": "implementation"})
        self.assertEqual(q.task_authorized_scope(pol2, task("T1", authorized_scope="planning")),
                         "planning")

    def test_requirements_change_makes_recorded_evidence_stale(self):
        head = self.base
        t = task("T2", scope=["src/"], base_sha=head, tip_sha=head, review={"sha": head},
                 quality_reviews=[with_sources(review_rec("rev", head, self.pol), self.repo, self.pol)],
                 verifications=[with_sources(cli_run("t", head, self.pol, criteria=("AC1",)),
                                             self.repo, self.pol)])
        pol = dict(self.pol)
        pol["checks"] = [dict(c, applies_to={"tasks": ["T2"]}) for c in self.pol["checks"]]
        res = resolved_ok(pol)
        t["quality_reviews"] = [with_sources(review_rec("rev", head, pol,
                                                        run_id=make_run(self.repo, head=head)),
                                             self.repo, pol)]
        t["verifications"] = [with_sources(cli_run("t", head, pol, criteria=("AC1",), argv=CI_CMD),
                                           self.repo, pol)]
        ok = q.evaluate_checks(graph(t), pol, res, t, revision=head, repo=self.repo)
        self.assertEqual(ok["blockers"], [], ok)
        with open(os.path.join(self.repo, "REQUIREMENTS.md"), "w") as h:
            h.write("R1 changed\n")
        self.commit_all("requirements change")
        stale = q.evaluate_checks(graph(t), pol, res, t, revision=head, repo=self.repo)
        self.assertEqual({b["state"] for b in stale["blockers"]}, {"stale"}, stale)

    def test_review_without_run_id_is_not_a_pass(self):
        pol = dict(self.pol)
        pol["checks"] = [dict(c, applies_to={"tasks": ["T2"]}) for c in self.pol["checks"]]
        rec = with_sources(review_rec("rev", self.base, pol), self.repo, pol)
        rec["run_id"] = None
        t = task("T2", base_sha=self.base, tip_sha=self.base, review={"sha": self.base},
                 quality_reviews=[rec])
        res = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t, revision=self.base,
                                repo=self.repo)
        self.assertTrue(any(b["check"] == "rev" and b["state"] == "untrusted" for b in res["blockers"]), res)

    def test_advisory_findings_in_passing_review_are_kept(self):
        pol = dict(self.pol)
        pol["checks"] = [dict(c, applies_to={"tasks": ["T2"]}) for c in self.pol["checks"]]
        rec = with_sources(review_rec("rev", self.base, pol, run_id=make_run(self.repo, head=self.base),
                                      findings=[{"id": "F9", "criterion": "AC1",
                                                 "severity": "minor", "message": "nit"}]),
                           self.repo, pol)
        t = task("T2", base_sha=self.base, tip_sha=self.base, review={"sha": self.base},
                 quality_reviews=[rec])
        res = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t, revision=self.base,
                                repo=self.repo)
        self.assertIn("rev", res["satisfied"])
        self.assertTrue(any("F9" in a["reason"] for a in res["advisory"]), res["advisory"])

    def test_weakening_covers_the_whole_policy(self):
        base = ci_policy(authorization={"default_scope": "planning"})
        head = ci_policy(authorization={"default_scope": "implementation"})
        head["checks"][0]["applies_to"] = {"globs": ["x/**"]}
        head["checks"][1]["criteria"] = []
        head["checks"][1]["stage"] = "candidate"
        reasons = " ".join(b["reason"] for b in q.weakening_blockers(base, head))
        for needle in ("applies_to", "fewer criteria", "stage", "default_scope"):
            self.assertIn(needle, reasons)

    def test_gate_without_base_warns_that_policy_is_untrusted(self):
        plan = write_plan(self.repo, graph())
        code, out = run_cli("--plan", plan, "quality", "gate", "--json")
        payload = json.loads(out)
        self.assertTrue(any(a["kind"] == "policy" and a["state"] == "untrusted"
                            for a in payload["advisory"]), payload)

    def test_gate_blocks_on_invalid_graph(self):
        t = task("T2")
        t["verifications"] = [{"check_id": "t", "kind": "cli-run", "result": "pass", "revision": SHA_A}]
        plan = write_plan(self.repo, graph(t))
        code, out = run_cli("--plan", plan, "quality", "gate", "--json")
        self.assertEqual(code, 1, out)
        self.assertTrue(any(b["kind"] == "graph" for b in json.loads(out)["blockers"]))


class StaleAnswers(unittest.TestCase):
    def test_stale_answer_counts_as_unanswered(self):
        t = task("T2", blocked_by=["Q1"], status="blocked")
        g = graph(t, questions=[{"id": "Q1", "answered": True, "answer": "yes"}])
        g["questions"][0]["task_context_sha256"] = q.question_context(g, t, None)
        self.assertTrue(jc.blocker_satisfied(g, "Q1", t))
        t["title"] = "changed scope of work"
        self.assertFalse(jc.blocker_satisfied(g, "Q1", t))
        self.assertNotIn("T2", jc.ready_tasks(g))


if __name__ == "__main__":
    unittest.main()
