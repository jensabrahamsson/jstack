"""Tests for jstack_cli.py. Run: python3 -m unittest discover -s delivery-graph/tests

All data is synthetic. Git tests build temporary repositories.
"""

import contextlib
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R1"],
        "acceptance_criteria": ["AC1"], "blocked_by": [],
        "scope": ["src/%s/" % tid.lower()], "status": "ready",
        "branch": None, "base_sha": None, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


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


def _concurrent_transition(job):
    plan, tid = job
    return jc.main(["--plan", plan, "transition", tid, "in_progress"])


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


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make_repo(self):
        repo = os.path.join(self.dir, "repo")
        os.makedirs(repo)
        git(repo, "init", "-q", "-b", "main")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("base\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "base")
        return repo


class Validate(unittest.TestCase):
    def test_valid_graph(self):
        self.assertEqual(jc.validate(graph(task("T1"))), [])

    def test_duplicate_ids(self):
        errs = jc.validate(graph(task("T1"), task("T1")))
        self.assertIn("duplicate task id: T1", errs)

    def test_missing_dependency(self):
        errs = jc.validate(graph(task("T1", blocked_by=["T9"])))
        self.assertTrue(any("unknown task/question T9" in e for e in errs), errs)

    def test_question_dependency_must_be_declared(self):
        g = graph(task("T1", blocked_by=["Q1"]),
                  questions=[{"id": "Q1", "answered": False}])
        self.assertEqual(jc.validate(g), [])

    def test_missing_work_area_and_traces(self):
        errs = jc.validate(graph(task("T1", scope=[], traces_to=[])))
        self.assertTrue(any("missing work area" in e for e in errs), errs)
        self.assertTrue(any("traces_to is empty" in e for e in errs), errs)

    def test_cycle(self):
        errs = jc.validate(graph(task("T1", blocked_by=["T2"]),
                                 task("T2", blocked_by=["T1"])))
        self.assertTrue(any("dependency cycle" in e for e in errs), errs)

    def test_self_cycle(self):
        errs = jc.validate(graph(task("T1", blocked_by=["T1"])))
        self.assertTrue(any("cycle" in e for e in errs), errs)

    def test_bad_verification_record(self):
        bad = task("T1", verifications=[{"command": "pytest", "result": "pass"}])
        errs = jc.validate(graph(bad))
        self.assertTrue(any("verifications[0] missing revision" in e for e in errs), errs)


CV_CAND = "c" * 40
CV_TIP = "d" * 40


def shared_cv(cv_id="cv-1", revision=CV_CAND, covers=None, expected=None, check=None,
              policy=None, **over):
    """A structurally valid candidate_verifications record, built with the
    same pure helpers the CLI uses. ``check`` (an effective check object)
    binds it to a candidate check of ``policy``; without it the record is a
    free-argv run. ``over`` edits the record afterwards."""
    covers = {"T1": ["AC1"]} if covers is None else covers
    expected = [("T1", CV_TIP, None)] if expected is None else expected
    argv = ["true"] if check is None else list(check["command"])
    ctx = jc._quality.verification_context(
        revision, check, argv, 60.0, jc._quality.policy_hash(policy), None, {},
        "cli-run", expected, covers)
    rec = {"id": cv_id, "kind": "cli-run", "attested": False, "result": "pass",
           "revision": revision, "command": " ".join(argv), "argv": argv,
           "environment": "cli-run", "criteria": ["AC1"], "exit_code": 0,
           "started_at": "2026-12-11T09:00:00+00:00",
           "ended_at": "2026-12-11T09:00:01+00:00", "timeout_seconds": 60.0,
           "timed_out": False, "output_sha256": "0" * 64, "output_bytes": 0,
           "output_tail": "", "context": ctx,
           "context_key": jc._quality.context_key(ctx)}
    if check is not None:
        rec["check_id"] = check["id"]
        rec["policy_sha256"] = jc._quality.policy_hash(policy)
    rec.update(over)
    return rec


class CandidateVerificationValidation(unittest.TestCase):
    def valid_graph(self, *records):
        return graph(task("T1", status="integrated", tip_sha=CV_TIP),
                     task("T2", status="ready"), candidate_sha=CV_CAND,
                     candidate_verifications=list(records))

    def test_absent_empty_and_null_fields_are_valid(self):
        self.assertEqual(jc.validate(graph(task("T1"))), [])
        self.assertEqual(jc.validate(self.valid_graph()), [])
        g = graph(task("T1"))
        g["candidate_verifications"] = None
        self.assertEqual(jc.validate(g), [])

    def test_well_formed_record_is_valid(self):
        g = self.valid_graph(shared_cv(covers={"T1": ["AC1"]}))
        self.assertEqual(jc.validate(g), [])

    def test_duplicate_id_errors(self):
        errs = jc.validate(self.valid_graph(shared_cv("cv-1"), shared_cv("cv-1")))
        self.assertIn("duplicate candidate verification id: cv-1", errs)

    def test_id_must_be_cv_n(self):
        for bad in ("cv-0", "cv-x", "run-1", "", None):
            with self.subTest(bad=bad):
                errs = jc.validate(self.valid_graph(shared_cv(bad)))
                self.assertTrue(any("must be cv-<n>" in e for e in errs), errs)

    def test_unknown_task_in_covers_errors(self):
        rec = shared_cv(covers={"T1": ["AC1"], "T9": ["AC1"]},
                        expected=[("T1", CV_TIP, None), ("T9", CV_TIP, None)])
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("unknown task T9" in e for e in errs), errs)
        covers_only = shared_cv(covers={"T2": ["AC1"]}, expected=[("T1", CV_TIP, None)])
        errs = jc.validate(self.valid_graph(covers_only))
        self.assertTrue(any("covers names task T2" in e and "expected set" in e
                            for e in errs), errs)

    def test_tampered_context_key_errors(self):
        rec = shared_cv()
        rec["context"]["argv"] = ["false"]  # edited without recomputing the key
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("context_key does not match" in e for e in errs), errs)

    def test_revision_must_equal_context_candidate(self):
        other = "e" * 40
        rec = shared_cv(revision=other)
        rec["revision"] = CV_CAND  # the context names another candidate
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("is not context.candidate_sha" in e for e in errs), errs)

    def test_cli_run_shape_and_result_are_checked(self):
        errs = jc.validate(self.valid_graph(shared_cv(kind="attested")))
        self.assertTrue(any("kind must be cli-run" in e for e in errs), errs)
        errs = jc.validate(self.valid_graph(shared_cv(exit_code=1)))
        self.assertTrue(any("cli-run pass requires exit_code 0" in e for e in errs), errs)
        rec = shared_cv()
        del rec["argv"]
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("missing argv" in e for e in errs), errs)

    def test_non_list_and_non_object_entries_error(self):
        g = self.valid_graph()
        g["candidate_verifications"] = {"cv-1": shared_cv()}
        self.assertIn("candidate_verifications must be a list", jc.validate(g))
        errs = jc.validate(self.valid_graph("not-an-object"))
        self.assertTrue(any("must be an object" in e for e in errs), errs)

    def test_expected_and_covers_shape_errors(self):
        rec = shared_cv(expected=[("T1", "not-a-sha", None)])
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("tip for T1 must be a full 40-hex" in e for e in errs), errs)
        rec = shared_cv()
        rec["context"]["covers"]["T1"] = "AC1"  # the builder would normalise this; a file need not
        rec["context_key"] = jc._quality.context_key(rec["context"])
        errs = jc.validate(self.valid_graph(rec))
        self.assertTrue(any("covers[T1] must be a list" in e for e in errs), errs)


class SharedCandidateCoverage(TempDir):
    """`verified` coverage from one shared run (DESIGN test 3): three tasks
    merged into main, the candidate is main's HEAD, and no task records."""

    with_policy = False

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        if self.with_policy:
            os.makedirs(os.path.join(self.repo, ".jstack"))
            with open(os.path.join(self.repo, ".jstack", "quality.json"), "w") as handle:
                json.dump(self.policy_dict(), handle)
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-q", "-m", "policy")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.tips = {}
        for n in (1, 2, 3):
            tid = "T%d" % n
            wt = os.path.join(self.dir, "wt-%s" % tid.lower())
            git(self.repo, "worktree", "add", "-q", "-b", "feat/%s" % tid.lower(), "--",
                wt, "main")
            os.makedirs(os.path.join(wt, "src", tid.lower()))
            with open(os.path.join(wt, "src", tid.lower(), "f.txt"), "w") as handle:
                handle.write(tid)
            git(wt, "add", "-A")
            git(wt, "commit", "-q", "-m", tid)
            self.tips[tid] = git(wt, "rev-parse", "HEAD")
        for n in (1, 2, 3):
            git(self.repo, "merge", "--no-ff", "-q", "-m", "merge T%d" % n,
                "feat/t%d" % n)
        self.candidate = git(self.repo, "rev-parse", "HEAD")
        # The candidate checkout sits at a relative path outside the repo.
        git(self.repo, "worktree", "add", "-q", "--detach", "../cand-wt", self.candidate)

    def policy_dict(self):
        return {"version": 1, "checks": [{
            "id": "cand", "kind": "command", "mandatory": True, "stage": "candidate",
            "criteria": ["AC1"], "command": ["true"]}]}

    def tasks(self):
        return [task("T%d" % n, status="integrated", base_sha=self.base,
                     tip_sha=self.tips["T%d" % n], branch="feat/t%d" % n,
                     review={"sha": self.tips["T%d" % n], "verdict": "pass",
                             "reviewer": "reviewer"})
                for n in (1, 2, 3)]

    def expected(self):
        return [("T%d" % n, self.tips["T%d" % n], self.tips["T%d" % n]) for n in (1, 2, 3)]

    def verified_errors(self, records):
        g = graph(*self.tasks(), candidate_sha=self.candidate)
        if records is not None:
            g["candidate_verifications"] = records
        return {t["id"]: jc.transition_errors(g, t, "verified", self.repo) for t in g["tasks"]}


class SharedCandidateCoverageFreeArgv(SharedCandidateCoverage):
    def test_one_free_argv_shared_run_covers_all_three_tasks(self):
        covers = {"T1": ["AC1"], "T2": ["AC1"], "T3": ["AC1"]}
        rec = shared_cv("cv-1", revision=self.candidate, covers=covers,
                        expected=self.expected())
        self.assertEqual(jc.validate(graph(*self.tasks(), candidate_sha=self.candidate,
                                           candidate_verifications=[rec])), [])
        self.assertEqual(self.verified_errors([rec]),
                         {"T1": [], "T2": [], "T3": []})

    def test_without_the_shared_run_each_task_lacks_coverage(self):
        errors = self.verified_errors(None)
        for tid in ("T1", "T2", "T3"):
            self.assertTrue(any("does not cover criteria AC1" in e for e in errors[tid]),
                            errors)

    def test_shared_run_for_another_candidate_does_not_cover(self):
        covers = {"T1": ["AC1"], "T2": ["AC1"], "T3": ["AC1"]}
        old = shared_cv("cv-1", revision=self.base, covers=covers,
                        expected=self.expected())
        errors = self.verified_errors([old])
        self.assertTrue(all(errors[tid] for tid in ("T1", "T2", "T3")), errors)


class SharedCandidateCoveragePolicy(SharedCandidateCoverage):
    with_policy = True

    def check_record(self, covers, cv_id="cv-1"):
        check = dict(self.policy_dict()["checks"][0], origin="policy")
        return shared_cv(cv_id, revision=self.candidate, covers=covers,
                         expected=self.expected(), check=check, policy=self.policy_dict())

    def test_check_record_covers_and_satisfies_the_quality_gate(self):
        covers = {"T1": ["AC1"], "T2": ["AC1"], "T3": ["AC1"]}
        rec = self.check_record(covers)
        self.assertEqual(self.verified_errors([rec]), {"T1": [], "T2": [], "T3": []})

    def test_missing_check_evidence_still_blocks_verified(self):
        errors = self.verified_errors(None)
        for tid in ("T1", "T2", "T3"):
            self.assertTrue(any("quality gate (candidate)" in e for e in errors[tid]), errors)

    def test_free_argv_run_covers_but_does_not_satisfy_the_check(self):
        covers = {"T1": ["AC1"]}
        free = shared_cv("cv-2", revision=self.candidate, covers=covers,
                         expected=self.expected(), policy=self.policy_dict())
        errors = self.verified_errors([free])
        self.assertFalse(any("does not cover" in e for e in errors["T1"]), errors)
        self.assertTrue(any("quality gate (candidate)" in e for e in errors["T1"]), errors)
        self.assertTrue(all(errors[tid] for tid in ("T2", "T3")), errors)


class Ready(unittest.TestCase):
    def test_ready_computation(self):
        g = graph(task("T1"),
                  task("T2", blocked_by=["T1"], status="blocked"),
                  task("T3", blocked_by=["T1", "Q1"], status="blocked"),
                  questions=[{"id": "Q1", "answered": False}])
        self.assertEqual(jc.ready_tasks(g), ["T1"])
        g["tasks"][0]["status"] = "integrated"
        self.assertEqual(jc.ready_tasks(g), ["T2"])
        g["questions"][0]["answered"] = True
        self.assertEqual(jc.ready_tasks(g), ["T2", "T3"])

    def test_done_and_verified_blockers_satisfy(self):
        for status in ("integrated", "verified", "done"):
            g = graph(task("T1", status=status),
                      task("T2", blocked_by=["T1"], status="blocked"))
            self.assertEqual(jc.ready_tasks(g), ["T2"], status)

    def test_review_does_not_satisfy_blocker(self):
        g = graph(task("T1", status="review"),
                  task("T2", blocked_by=["T1"], status="blocked"))
        self.assertEqual(jc.ready_tasks(g), [])


class Transitions(unittest.TestCase):
    def errs(self, g, tid, new, repo=None):
        return jc.transition_errors(g, jc.tasks_by_id(g)[tid], new, repo)

    def test_illegal_transition(self):
        errs = self.errs(graph(task("T1", status="blocked")), "T1", "integrated")
        self.assertTrue(any("illegal transition" in e for e in errs), errs)

    def test_done_is_terminal(self):
        errs = self.errs(graph(task("T1", status="done")), "T1", "ready")
        self.assertTrue(any("illegal transition" in e for e in errs), errs)

    def test_start_requires_satisfied_blockers(self):
        g = graph(task("T1", status="review"),
                  task("T2", blocked_by=["T1"], status="ready"))
        self.assertTrue(any("blockers not satisfied" in e
                            for e in self.errs(g, "T2", "in_progress")))

    def test_scope_overlap_blocks_parallel_start(self):
        g = graph(task("T1", status="in_progress", scope=["src/api/"]),
                  task("T2", status="ready", scope=["src/api/export.py"]))
        self.assertTrue(any("overlaps" in e for e in self.errs(g, "T2", "in_progress")))

    def test_disjoint_scope_can_start(self):
        g = graph(task("T1", status="in_progress", scope=["src/a/"]),
                  task("T2", status="ready", scope=["src/b/"]))
        self.assertEqual(self.errs(g, "T2", "in_progress"), [])

    def test_review_to_integrated_happy_path_no_git(self):
        t = task("T1", status="review", tip_sha="aaa",
                 review={"sha": "aaa", "verdict": "pass"},
                 verifications=[{"command": "pytest -q", "result": "pass",
                                 "revision": "aaa", "environment": "local",
                                 "criteria": ["AC1"]}])
        self.assertEqual(self.errs(graph(t), "T1", "integrated"), [])

    def test_stale_review_sha_recorded_tip(self):
        t = task("T1", status="review", tip_sha="bbb",
                 review={"sha": "aaa", "verdict": "pass"},
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": "aaa", "environment": "local",
                                 "criteria": ["AC1"]}])
        errs = self.errs(graph(t), "T1", "integrated")
        self.assertTrue(any("stale review" in e for e in errs), errs)

    def test_review_fail_blocks_integration(self):
        t = task("T1", status="review", tip_sha="aaa",
                 review={"sha": "aaa", "verdict": "fail"})
        self.assertTrue(any("passing review" in e
                            for e in self.errs(graph(t), "T1", "integrated")))

    def test_verification_at_old_revision_detected(self):
        t = task("T1", status="review", tip_sha="bbb",
                 review={"sha": "bbb", "verdict": "pass"},
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": "aaa", "environment": "local",
                                 "criteria": ["AC1"]}])
        errs = self.errs(graph(t), "T1", "integrated")
        self.assertTrue(any("does not cover" in e or "old revision" in e
                            for e in errs), errs)

    def test_verification_missing_criteria_detected(self):
        t = task("T1", status="review", tip_sha="aaa",
                 acceptance_criteria=["AC1", "AC2"],
                 review={"sha": "aaa", "verdict": "pass"},
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": "aaa", "environment": "local",
                                 "criteria": ["AC1"]}])
        errs = self.errs(graph(t), "T1", "integrated")
        self.assertTrue(any("AC2" in e for e in errs), errs)

    def test_failed_verification_does_not_cover(self):
        t = task("T1", status="review", tip_sha="aaa",
                 review={"sha": "aaa", "verdict": "pass"},
                 verifications=[{"command": "pytest", "result": "fail",
                                 "revision": "aaa", "environment": "local",
                                 "criteria": ["AC1"]}])
        self.assertTrue(self.errs(graph(t), "T1", "integrated"))

    def test_verified_requires_candidate_coverage(self):
        t = task("T1", status="integrated",
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": "cand1", "environment": "local",
                                 "criteria": ["AC1"]}])
        self.assertEqual(self.errs(graph(t, candidate_sha="cand1"),
                                   "T1", "verified"), [])
        self.assertTrue(self.errs(graph(t, candidate_sha="cand2"),
                                  "T1", "verified"))

    def test_done_requires_landed_record(self):
        t = task("T1", status="verified")
        self.assertTrue(any("landed record" in e
                            for e in self.errs(graph(t), "T1", "done")))


class RepairBudget(unittest.TestCase):
    def attempts(self, sigs, diagnoses=None):
        return [{"n": i + 1, "failure_signature": s,
                 "diagnosis": (diagnoses[i] if diagnoses else "d%d" % i),
                 "result": "fail"} for i, s in enumerate(sigs)]

    def test_budget_exhaustion_blocks_more_repair(self):
        t = task("T1", status="in_progress",
                 repair={"max_attempts": 2, "attempts": self.attempts(["a", "b"])})
        errs = jc.transition_errors(graph(t), t, "repairing", None)
        self.assertTrue(any("budget exhausted" in e for e in errs), errs)

    def test_budget_exhaustion_blocks_retry(self):
        t = task("T1", status="repairing",
                 repair={"max_attempts": 2, "attempts": self.attempts(["a", "b"])})
        errs = jc.transition_errors(graph(t), t, "in_progress", None)
        self.assertTrue(any("budget exhausted" in e for e in errs), errs)

    def test_repeated_failure_needs_new_diagnosis(self):
        t = task("T1", status="repairing",
                 repair={"max_attempts": 5,
                         "attempts": self.attempts(["KeyError", "KeyError"],
                                                   diagnoses=["same", "same"])})
        errs = jc.transition_errors(graph(t), t, "in_progress", None)
        self.assertTrue(any("new diagnosis required" in e for e in errs), errs)

    def test_repeated_failure_with_new_diagnosis_can_retry(self):
        t = task("T1", status="repairing",
                 repair={"max_attempts": 5,
                         "attempts": self.attempts(["KeyError", "KeyError"],
                                                   diagnoses=["old", "new cause"])})
        self.assertEqual(jc.transition_errors(graph(t), t, "in_progress", None), [])

    def test_different_failure_can_retry(self):
        t = task("T1", status="repairing",
                 repair={"max_attempts": 5,
                         "attempts": self.attempts(["a", "b"])})
        self.assertEqual(jc.transition_errors(graph(t), t, "in_progress", None), [])


class GitChecks(TempDir):
    def branch_with_commit(self, repo, branch, content="work\n"):
        git(repo, "checkout", "-q", "-b", branch)
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write(content)
        git(repo, "commit", "-q", "-am", "work on %s" % branch)
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        return head

    def test_stale_review_against_real_branch_head(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        t = task("T1", status="review", branch="feat/t1", tip_sha=head,
                 review={"sha": "0" * 40, "verdict": "pass"},
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": head, "environment": "local",
                                 "criteria": ["AC1"]}])
        errs = jc.transition_errors(graph(t), t, "integrated", repo)
        self.assertTrue(any("stale review" in e for e in errs), errs)
        t["review"]["sha"] = head
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        self.assertEqual(jc.transition_errors(graph(t), t, "integrated", repo), [])

    def test_zero_own_commit_branch_is_never_merged(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/fresh")
        merged, reason = jc.is_merged(task("T1", branch="feat/fresh"), repo)
        self.assertFalse(merged)
        self.assertIn("zero own commits", reason)

    def test_merged_branch_by_ancestor_heuristic(self):
        repo = self.make_repo()
        self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        merged, _ = jc.is_merged(task("T1", branch="feat/t1"), repo)
        self.assertTrue(merged)

    def test_unmerged_branch(self):
        repo = self.make_repo()
        self.branch_with_commit(repo, "feat/t1")
        merged, _ = jc.is_merged(task("T1", branch="feat/t1"), repo)
        self.assertFalse(merged)

    def test_landed_record_is_primary_and_tip_must_not_move(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        t = task("T1", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": landing})
        self.assertTrue(jc.is_merged(t, repo)[0])
        t["landed"]["tip_sha"] = "0" * 40
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_done_transition_uses_landed_evidence(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": landing})
        self.assertEqual(jc.transition_errors(graph(t), t, "done", repo), [])
        t2 = task("T1", status="verified", branch="feat/t1", landed=None)
        self.assertTrue(jc.transition_errors(graph(t2), t2, "done", repo))

    def test_landed_record_survives_branch_cleanup_before_done(self):
        # Feedback 2026-12-09: the CLI tells you to remove the worktree and branch right after
        # integration; done must still accept the landed record once the branch is gone.
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": landing})
        merged, reason = jc.is_merged(t, repo)
        self.assertTrue(merged, reason)
        self.assertEqual(jc.transition_errors(graph(t), t, "done", repo), [])

    def test_deleted_branch_with_landing_outside_target_is_not_merged(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": head})
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged)
        self.assertIn("not an ancestor", reason)

    def test_check_after_cleanup_reports_merged_and_fails_when_not(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-D", "feat/t1")
        done = task("T1", status="done", branch="feat/t1", tip_sha=head,
                    landed={"tip_sha": head, "landing_sha": landing})
        plan = write_plan(self.dir, graph(done))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("merged into main: True", out)
        stray = self.branch_with_commit(repo, "feat/stray", content="stray\n")
        git(repo, "branch", "-D", "feat/stray")
        done["landed"]["landing_sha"] = stray  # a commit that never reached main
        plan = write_plan(self.dir, graph(done))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertNotIn(": ok", out)

    def test_check_integrated_task_without_landed_record_after_cleanup_and_fast_forward(self):
        # Review finding: integrated tasks carry no landed record; the reviewed commit is the proof.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "int/goal", "main")
        git(repo, "checkout", "-q", "int/goal")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="integrated", branch="feat/t1", base_sha=base, tip_sha=head,
                 review={"sha": head, "verdict": "pass"})
        g = graph(t, integration_branch="int/goal")
        plan = write_plan(self.dir, g)
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)  # fast-forward, branch still present
        git(repo, "branch", "-D", "feat/t1")
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)  # branch deleted as the CLI asks
        self.assertIn("reviewed commit", out)

    def test_review_of_the_base_commit_proves_nothing(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "feat/fresh")
        t = task("T1", branch="feat/fresh", base_sha=base, review={"sha": base, "verdict": "pass"})
        self.assertFalse(jc.is_merged(t, repo)[0])

    # Review findings 2026-12-09 (Haiku and Sonnet): proofs must be tied to the task's own branch.
    def _advance_main(self, repo, name):
        with open(os.path.join(repo, name), "w") as handle:
            handle.write(name)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD")

    def test_review_that_predates_base_is_no_proof(self):
        repo = self.make_repo()
        old = git(repo, "rev-parse", "HEAD")
        base = self._advance_main(repo, "b.txt")
        self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="integrated", branch="feat/t1", base_sha=base,
                 review={"sha": old, "verdict": "pass"})
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_review_proof_needs_a_base(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="integrated", branch="feat/t1", base_sha=None,
                 review={"sha": head, "verdict": "pass"})
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_unreviewed_commits_after_the_review_are_not_merged(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        h1 = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        git(repo, "checkout", "-q", "feat/t1")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("more\n")
        git(repo, "commit", "-q", "-am", "h2")
        h2 = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base, tip_sha=h2,
                 review={"sha": h1, "verdict": "pass"})
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_landing_sha_must_be_a_commit_sha_not_a_ref(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": "main"})
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged)
        self.assertIn("not a full SHA", reason)

    def test_landing_on_the_base_or_without_the_tip_is_no_proof(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "-D", "feat/t1")
        later = self._advance_main(repo, "c.txt")
        on_base = task("T1", status="verified", branch="feat/t1", base_sha=base,
                       landed={"tip_sha": head, "landing_sha": base})
        self.assertFalse(jc.is_merged(on_base, repo)[0])
        unrelated = task("T1", status="verified", branch="feat/t1", base_sha=base,
                         landed={"tip_sha": head, "landing_sha": later})
        merged, reason = jc.is_merged(unrelated, repo)
        self.assertFalse(merged)
        self.assertIn("not contained in landing", reason)

    def test_fresh_branch_at_base_with_main_advanced_is_not_merged(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "feat/fresh")
        self._advance_main(repo, "d.txt")
        merged, reason = jc.is_merged(task("T1", branch="feat/fresh", base_sha=base), repo)
        self.assertFalse(merged)
        self.assertIn("zero own commits", reason)

    def test_done_needs_a_repository(self):
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": "a" * 40, "landing_sha": "b" * 40})
        errs = jc.transition_errors(graph(t), t, "done", None)
        self.assertTrue(any("needs a git repository" in e for e in errs), errs)

    def test_check_refuses_done_without_landed_record(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        t = task("T1", status="done", branch="feat/t1", base_sha=base, tip_sha=head,
                 review={"sha": head, "verdict": "pass"})
        code, out = run_cli("--plan", write_plan(self.dir, graph(t)), "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("no landed record", out)

    def test_uppercase_shas_cannot_bypass_the_base_guards(self):
        # Final review finding: SHA comparisons must ignore case (git accepts both).
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "feat/t1")
        self._advance_main(repo, "e.txt")
        git(repo, "branch", "-D", "feat/t1")
        up = base.upper()
        by_review = task("T1", status="integrated", branch="feat/t1", base_sha=base, tip_sha=up,
                         review={"sha": up, "verdict": "pass"})
        self.assertFalse(jc.is_merged(by_review, repo)[0])
        by_record = task("T1", status="verified", branch="feat/t1", base_sha=base,
                         landed={"tip_sha": up, "landing_sha": up})
        self.assertFalse(jc.is_merged(by_record, repo)[0])

    def test_landed_record_needs_a_tip_of_own_work(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "feat/t1")
        later = self._advance_main(repo, "g.txt")
        for tip in (None, base):
            t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                     landed={"tip_sha": tip, "landing_sha": later})
            self.assertFalse(jc.is_merged(t, repo)[0], tip)

    def test_malformed_records_fail_closed(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/t1")
        for landed in ({"tip_sha": 1, "landing_sha": 123}, "str"):
            self.assertFalse(jc.is_merged(task("T1", branch="feat/t1", landed=landed), repo)[0])

    def test_fast_forward_landing_counts_as_merged(self):
        # After a fast-forward the branch head equals main; the landed record must win over the
        # zero-own-commits guard, which exists for fresh builder branches without a landing.
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": head})
        merged, reason = jc.is_merged(t, repo)
        self.assertTrue(merged, reason)

    # T11: candidate tree equality and squash landings.
    def squash(self, repo, branch, subject="squash"):
        git(repo, "merge", "-q", "--squash", branch)
        git(repo, "commit", "-q", "-m", subject)
        return git(repo, "rev-parse", "HEAD")

    def test_squash_landing_same_tree_survives_branch_deletion(self):
        # T11-AC2: a squash landing whose tree equals the tip (and the
        # candidate) counts even after the branch is deleted.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        landing = self.squash(repo, "feat/t1")
        self.assertEqual(git(repo, "rev-parse", "%s^{tree}" % landing),
                         git(repo, "rev-parse", "%s^{tree}" % head))
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": head, "landing_sha": landing})
        merged, reason = jc.is_merged(t, repo)
        self.assertTrue(merged, reason)
        self.assertIn("squash", reason)
        # A tied candidate (the tip itself) keeps the done gate green.
        g = graph(t, candidate_sha=head)
        self.assertEqual(jc.transition_errors(g, t, "done", repo), [])
        # Round 2 (B1): candidate = landing is untied, so the done gate
        # refuses it even though tip-tree equality alone proves the
        # landing. A candidate can never substitute for tip containment.
        g = graph(t, candidate_sha=landing)
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("untied candidate" in e for e in errs), errs)

    def test_squash_tree_equals_untied_candidate_refused(self):
        # Round 2 (B1): the landing tree differs from the tip tree
        # because main moved, and the cherry-pick candidate carries
        # only a copy of the tip, so the tip is not an ancestor of the
        # candidate. The candidate is untied and, with no candidate
        # fallback in is_merged, cannot prove the landing.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        self._advance_main(repo, "other.txt")
        git(repo, "branch", "int/goal", "main")
        git(repo, "checkout", "-q", "int/goal")
        git(repo, "cherry-pick", head)
        candidate = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        landing = self.squash(repo, "feat/t1")
        self.assertNotEqual(git(repo, "rev-parse", "%s^{tree}" % landing),
                            git(repo, "rev-parse", "%s^{tree}" % head))
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": head, "landing_sha": landing})
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged, reason)
        self.assertIn("tree differs from the tip tree", reason)
        self.assertNotIn("candidate", reason)
        g = graph(t, candidate_sha=candidate)
        self.assertTrue(any("untied candidate" in e
                            for e in jc.done_landing_tree_errors(g, t, repo)))
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("not landed" in e for e in errs), errs)

    def test_deleted_branch_squash_with_differing_tree_fails_closed(self):
        # T11-AC1 (deleted-branch half): no tree equality and no tip
        # containment means no proof, even with a landing verification.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--squash", "feat/t1")
        with open(os.path.join(repo, "extra.txt"), "w") as handle:
            handle.write("not in tip\n")
        git(repo, "add", "extra.txt")
        git(repo, "commit", "-q", "-m", "squash plus extra")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-D", "feat/t1")
        ver = {"command": "pytest", "result": "pass", "revision": landing,
               "environment": "local", "criteria": ["AC1"]}
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 verifications=[ver],
                 landed={"tip_sha": head, "landing_sha": landing})
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged)
        self.assertIn("not contained in landing", reason)
        self.assertIn("tree differs", reason)
        errs = jc.transition_errors(graph(t, candidate_sha=head), t, "done", repo)
        self.assertTrue(any("not landed" in e for e in errs), errs)

    def test_differing_candidate_tree_needs_landing_verification(self):
        # T11-AC1: the landing merged extra main work, so its tree is
        # not the candidate tree; candidate verification alone refuses
        # done, and a passing verification at the landing revision
        # (any case spelling) covers it.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        self._advance_main(repo, "main.txt")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        at_candidate = {"command": "pytest", "result": "pass", "revision": head,
                        "environment": "local", "criteria": ["AC1"]}
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 tip_sha=head, verifications=[at_candidate],
                 landed={"tip_sha": head, "landing_sha": landing})
        g = graph(t, candidate_sha=head)
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("tree differs from candidate" in e for e in errs), errs)
        self.assertTrue(any("landing revision %s" % landing in e for e in errs), errs)
        t["verifications"].append(
            {"command": "pytest", "result": "pass", "revision": landing.upper(),
             "environment": "local", "criteria": ["AC1"]})
        self.assertEqual(jc.transition_errors(g, t, "done", repo), [])

    def test_multi_task_candidate_landing_tree_rules(self):
        # Risk case from C5: the candidate carries T1+T2. Landing the
        # whole candidate has the candidate tree and needs no landing
        # verification; landing only T1 differs and needs one.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        h1 = self.branch_with_commit(repo, "feat/t1")
        git(repo, "checkout", "-q", "-b", "feat/t2", "main")
        with open(os.path.join(repo, "g.txt"), "w") as handle:
            handle.write("t2\n")
        git(repo, "add", "g.txt")
        git(repo, "commit", "-q", "-m", "t2")
        h2 = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "branch", "int/goal", "main")
        git(repo, "checkout", "-q", "int/goal")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "int t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t2", "-m", "int t2")
        candidate = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "land t1 only")
        landing1 = git(repo, "rev-parse", "HEAD")
        at_candidate = {"command": "pytest", "result": "pass", "revision": candidate,
                        "environment": "local", "criteria": ["AC1"]}
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 tip_sha=h1, verifications=[dict(at_candidate)],
                 landed={"tip_sha": h1, "landing_sha": landing1})
        g = graph(t, candidate_sha=candidate)
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("tree differs from candidate" in e for e in errs), errs)
        t["verifications"].append(
            {"command": "pytest", "result": "pass", "revision": landing1,
             "environment": "local", "criteria": ["AC1"]})
        self.assertEqual(jc.transition_errors(g, t, "done", repo), [])
        # Now land the whole candidate: same tree, candidate record alone does.
        git(repo, "merge", "-q", "--no-ff", "int/goal", "-m", "land candidate")
        landing_all = git(repo, "rev-parse", "HEAD")
        t2 = task("T2", status="verified", branch="feat/t2", base_sha=base,
                  tip_sha=h2, verifications=[dict(at_candidate)],
                  landed={"tip_sha": h2, "landing_sha": landing_all})
        g2 = graph(task("T1", status="verified"), t2, candidate_sha=candidate)
        self.assertEqual(jc.transition_errors(g2, t2, "done", repo), [])

    def test_done_gate_fails_closed_on_unprovable_candidate(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="verified", branch="feat/t1", tip_sha=head,
                 landed={"tip_sha": head, "landing_sha": landing})
        for candidate in ("main", "0" * 40, "not-a-sha"):
            g = graph(t, candidate_sha=candidate)
            errs = jc.transition_errors(g, t, "done", repo)
            self.assertTrue(any("cannot compare trees" in e for e in errs),
                            (candidate, errs))
        # No candidate recorded: pre-T11 behavior, no tree check invented.
        self.assertEqual(jc.transition_errors(graph(t), t, "done", repo), [])
        # Uppercase candidate spelling is the same commit.
        g = graph(t, candidate_sha=head.upper())
        self.assertEqual(jc.transition_errors(g, t, "done", repo), [])

    def test_unrelated_landing_as_candidate_refused(self):
        # Round 2 (B1) scenario 1: the tip adds t1.txt, the landing is
        # an unrelated main commit that lacks it, the branch is
        # deleted, and the candidate is set to the landing itself.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "t1.txt"), "w") as handle:
            handle.write("t1\n")
        git(repo, "add", "t1.txt")
        git(repo, "commit", "-q", "-m", "t1")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        landing = self._advance_main(repo, "other.txt")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": head, "landing_sha": landing})
        g = graph(t, candidate_sha=landing)
        self.assertTrue(any("untied candidate" in e
                            for e in jc.done_landing_tree_errors(g, t, repo)))
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("not landed" in e for e in errs), errs)
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_candidate_with_only_other_task_refused(self):
        # Round 2 (B1) scenario 2: the candidate contains only T2 and
        # the landing is a squash of that candidate, so T1's file is
        # absent from the landing. T1 must not ride on T2's candidate.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "t1.txt"), "w") as handle:
            handle.write("t1\n")
        git(repo, "add", "t1.txt")
        git(repo, "commit", "-q", "-m", "t1")
        h1 = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "checkout", "-q", "-b", "feat/t2")
        with open(os.path.join(repo, "t2.txt"), "w") as handle:
            handle.write("t2\n")
        git(repo, "add", "t2.txt")
        git(repo, "commit", "-q", "-m", "t2")
        candidate = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        landing = self.squash(repo, "feat/t2", "land t2")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": h1, "landing_sha": landing})
        g = graph(t, candidate_sha=candidate)
        self.assertTrue(any("untied candidate" in e
                            for e in jc.done_landing_tree_errors(g, t, repo)))
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("not landed" in e for e in errs), errs)
        self.assertFalse(jc.is_merged(t, repo)[0])

    def test_differing_tree_squash_candidate_equals_landing_refused(self):
        # Round 2 (B1) scenario 3: a differing-tree squash must stay
        # refused even when the candidate is set to the landing.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "merge", "-q", "--squash", "feat/t1")
        with open(os.path.join(repo, "extra.txt"), "w") as handle:
            handle.write("not in tip\n")
        git(repo, "add", "extra.txt")
        git(repo, "commit", "-q", "-m", "squash plus extra")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": head, "landing_sha": landing})
        g = graph(t, candidate_sha=landing)
        self.assertTrue(any("untied candidate" in e
                            for e in jc.done_landing_tree_errors(g, t, repo)))
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("not landed" in e for e in errs), errs)
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged, reason)
        self.assertIn("tree differs from the tip tree", reason)
        self.assertNotIn("candidate", reason)

    def test_candidate_not_building_on_recorded_base_refused(self):
        # Round 2 (B1): containing the tip is not enough; the
        # candidate must also build on the recorded base.
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        recorded_base = self._advance_main(repo, "main.txt")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="verified", branch="feat/t1",
                 base_sha=recorded_base, tip_sha=head,
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": landing, "environment": "local",
                                 "criteria": ["AC1"]}],
                 landed={"tip_sha": head, "landing_sha": landing})
        g = graph(t, candidate_sha=head)
        errs = jc.transition_errors(g, t, "done", repo)
        self.assertTrue(any("untied candidate" in e for e in errs), errs)
        self.assertTrue(any("does not build on recorded base" in e
                            for e in errs), errs)

    def test_empty_tip_tree_equals_base_refused_on_squash_path(self):
        # Round 2 (M2): an empty tip (tree equal to the base tree) must
        # not match an empty landing by tree equality.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feat/t1")
        git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "empty landing")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-D", "feat/t1")
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 landed={"tip_sha": head, "landing_sha": landing})
        merged, reason = jc.is_merged(t, repo)
        self.assertFalse(merged, reason)
        self.assertIn("tip tree equals the base tree", reason)
        self.assertNotIn("candidate", reason)

    def test_commit_tree_rejects_tree_object_sha(self):
        # Round 2 (N1): a tree object's own SHA must not resolve to a
        # tree through _commit_tree; only commits do.
        repo = self.make_repo()
        head = git(repo, "rev-parse", "HEAD")
        tree = git(repo, "rev-parse", "%s^{tree}" % head)
        self.assertEqual(jc._commit_tree(repo, head), tree)
        self.assertIsNone(jc._commit_tree(repo, tree))

    def test_done_refusal_writes_nothing_and_landing_run_verification_covers(self):
        # CLI level: a differing-tree done refusal writes nothing, and a
        # T10 run-verification at the landing revision covers the gate.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self.branch_with_commit(repo, "feat/t1")
        self._advance_main(repo, "main.txt")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        home = os.path.join(self.dir, "home")
        os.makedirs(home)
        wt = os.path.join(self.dir, "wt-landing")
        git(repo, "worktree", "add", "-q", "--detach", "--", wt, landing)
        t = task("T1", status="verified", branch="feat/t1", base_sha=base,
                 tip_sha=head, worktree=wt,
                 verifications=[{"command": "pytest", "result": "pass",
                                 "revision": head, "environment": "local",
                                 "criteria": ["AC1"]}],
                 landed={"tip_sha": head, "landing_sha": landing})
        plan = write_plan(self.dir, graph(t, candidate_sha=head))
        with open(plan, "rb") as handle:
            before = handle.read()
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            code, out = run_cli("--plan", plan, "--repo", repo, "transition", "T1", "done")
            self.assertEqual(code, 1, out)
            self.assertIn("tree differs from candidate", out)
            with open(plan, "rb") as handle:
                self.assertEqual(handle.read(), before)
            lock_dir = os.path.join(self.dir, "lock")
            code, out = run_cli("--plan", plan, "--repo", repo, "run-verification", "T1",
                                "--criteria", "AC1", "--lock-dir", lock_dir,
                                "--", sys.executable, "-c", "print(1)")
            self.assertEqual(code, 0, out)
            _, g = jc.load_plan(plan)
            rec = g["tasks"][0]["verifications"][-1]
            self.assertEqual(rec["revision"], landing)
            self.assertEqual(rec["kind"], "cli-run")
            code, out = run_cli("--plan", plan, "--repo", repo, "transition", "T1", "done")
            self.assertEqual(code, 0, out)
            _, g = jc.load_plan(plan)
            self.assertEqual(g["tasks"][0]["status"], "done")


class Restart(TempDir):
    def test_duplicate_inflight_branch_flagged(self):
        g = graph(task("T1", status="in_progress", branch="feat/x"),
                  task("T2", status="review", branch="feat/x"))
        warns = jc.restart_warnings(g, None)
        self.assertTrue(any("duplicate in-flight" in w for w in warns), warns)

    def test_in_progress_without_worktree_flagged_in_real_repo(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/t1")
        g = graph(task("T1", status="in_progress", branch="feat/t1"))
        warns = jc.restart_warnings(g, repo)
        self.assertTrue(any("no worktree holds" in w for w in warns), warns)

    def test_in_progress_with_worktree_is_quiet(self):
        repo = self.make_repo()
        wt = os.path.join(self.dir, "wt-t1")
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt)
        g = graph(task("T1", status="in_progress", branch="feat/t1", worktree=wt))
        warns = jc.restart_warnings(g, repo)
        self.assertEqual([w for w in warns if w.startswith("T1")], [], warns)

    def commit_on(self, repo, branch, base=None):
        git(repo, "checkout", "-q", *(["-b", branch] + ([base] if base else [])))
        with open(os.path.join(repo, "f.txt"), "a") as handle:
            handle.write("work %s\n" % branch)
        git(repo, "commit", "-q", "-am", "work")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        return head

    def test_ready_task_with_real_commits_flagged_as_duplicate_start(self):
        repo = self.make_repo()
        self.commit_on(repo, "feat/t1")
        g = graph(task("T1", status="ready", branch="feat/t1"))
        warns = jc.restart_warnings(g, repo)
        self.assertTrue(any("do not start a duplicate" in w for w in warns), warns)

    def test_precreated_branch_without_base_not_flagged(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/t1")
        g = graph(task("T1", status="ready", branch="feat/t1"))
        self.assertEqual(jc.restart_warnings(g, repo), [])

    def test_precreated_branch_at_recorded_base_not_flagged(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        self.commit_on(repo, "other")
        git(repo, "branch", "feat/t1", base)
        g = graph(task("T1", status="ready", branch="feat/t1", base_sha=base))
        self.assertEqual(jc.restart_warnings(g, repo), [])

    def test_branch_beyond_recorded_base_flagged(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        self.commit_on(repo, "feat/t1")
        g = graph(task("T1", status="ready", branch="feat/t1", base_sha=base))
        warns = jc.restart_warnings(g, repo)
        self.assertTrue(any("1 commits beyond" in w for w in warns), warns)

    def test_moved_branch_tip_flagged(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/t1")
        g = graph(task("T1", status="review", branch="feat/t1", tip_sha="0" * 40))
        warns = jc.restart_warnings(g, repo)
        self.assertTrue(any("moved" in w for w in warns), warns)


    def test_integrated_task_with_worktree_still_present_is_flagged(self):
        repo = self.make_repo()
        wt = os.path.join(self.dir, "wt-t1")
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt)
        for status in ("integrated", "verified", "done"):
            g = graph(task("T1", status=status, branch="feat/t1", worktree=wt))
            warns = jc.restart_warnings(g, repo)
            self.assertTrue(any("still holds branch" in w and "remove the worktree" in w for w in warns), warns)

    def test_integrated_task_with_branch_left_is_flagged(self):
        repo = self.make_repo()
        git(repo, "branch", "feat/t1")
        g = graph(task("T1", status="integrated", branch="feat/t1"))
        warns = jc.restart_warnings(g, repo)
        self.assertTrue(any("branch feat/t1 still exists" in w for w in warns), warns)

    def test_integrated_task_cleaned_up_is_quiet(self):
        repo = self.make_repo()
        g = graph(task("T1", status="integrated", branch="feat/t1",
                       worktree=os.path.join(self.dir, "gone")))
        warns = jc.restart_warnings(g, repo)
        self.assertEqual([w for w in warns if w.startswith("T1")], [], warns)


class SizeAndReviewSignals(TempDir):
    SHA = "a" * 40

    def big(self, n, **kw):
        return task("T1", acceptance_criteria=["AC%d" % i for i in range(n)], **kw)

    def test_default_threshold_warns_above_five_criteria_and_never_errors(self):
        g = graph(self.big(6))
        self.assertEqual(jc.validate(g), [])
        warns = jc.size_warnings(g)
        self.assertEqual(len(warns), 1, warns)
        self.assertIn("T1", warns[0])
        self.assertIn("split", warns[0])
        self.assertEqual(jc.size_warnings(graph(self.big(5))), [])

    def test_threshold_is_configurable_through_limits(self):
        self.assertEqual(jc.size_warnings(graph(self.big(6), limits={"max_acceptance_criteria": 8})), [])
        self.assertEqual(len(jc.size_warnings(graph(self.big(3), limits={"max_acceptance_criteria": 2}))), 1)

    def test_malformed_limits_are_errors(self):
        for bad in ({"max_acceptance_criteria": 0}, {"max_review_rounds": "x"},
                    {"max_review_rounds": True}, "nope"):
            self.assertTrue(jc.validate(graph(task("T1"), limits=bad)), bad)
        self.assertEqual(jc.validate(graph(task("T1"), limits={})), [])

    def test_plans_without_new_fields_validate_unchanged(self):
        g = graph(task("T1"), task("T2", blocked_by=["T1"], status="blocked"))
        self.assertEqual(jc.validate(g), [])
        self.assertEqual(jc.size_warnings(g), [])
        self.assertEqual(jc.review_round_warnings(g), [])

    def test_validate_command_prints_warning_and_exits_zero(self):
        plan = write_plan(self.dir, graph(self.big(7)))
        code, out = run_cli("--plan", plan, "validate")
        self.assertEqual(code, 0)
        self.assertIn("warning: T1", out)
        self.assertIn("valid: 1 tasks", out)

    def test_failed_reviews_are_counted_and_passes_are_not(self):
        plan = write_plan(self.dir, graph(task("T1")))
        for verdict in ("fail", "pass", "fail"):
            self.assertEqual(run_cli("--plan", plan, "record-review", "T1", "--sha", self.SHA,
                                     "--verdict", verdict, "--reviewer", "r")[0], 0)
        _, g = jc.load_plan(plan)
        self.assertEqual(g["tasks"][0]["review_rounds"], 2)

    def test_status_warns_at_four_failed_rounds_by_default(self):
        plan = write_plan(self.dir, graph(task("T1", review_rounds=3), task("T2", review_rounds=4)))
        code, out = run_cli("--plan", plan, "status")
        self.assertEqual(code, 0)
        self.assertIn("warning: T2", out)
        self.assertIn("4 failed review rounds", out)
        self.assertNotIn("warning: T1", out)

    def test_review_round_limit_is_configurable(self):
        g = graph(task("T1", review_rounds=2), limits={"max_review_rounds": 2})
        self.assertEqual(len(jc.review_round_warnings(g)), 1)

    def test_bad_review_rounds_value_is_an_error(self):
        self.assertTrue(jc.validate(graph(task("T1", review_rounds=-1))))
        self.assertTrue(jc.validate(graph(task("T1", review_rounds="2"))))


class CliRoundTrip(TempDir):
    def test_check_without_repo_does_not_print_ok_for_a_done_task(self):
        plan = write_plan(self.dir, graph(task("T1", status="done", branch="feat/t1",
                                               landed={"tip_sha": "a" * 40, "landing_sha": "b" * 40})))
        code, out = run_cli("--plan", plan, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertNotIn(": ok", out)

    def test_validate_ready_status_commands(self):
        plan = write_plan(self.dir, graph(task("T1"),
                                          task("T2", blocked_by=["T1"], status="blocked")))
        self.assertEqual(run_cli("--plan", plan, "validate")[0], 0)
        code, out = run_cli("--plan", plan, "ready")
        self.assertEqual((code, out.strip()), (0, "T1"))
        code, out = run_cli("--plan", plan, "status")
        self.assertEqual(code, 0)
        self.assertIn("Ready (frontier): T1", out)

    def test_validate_command_fails_on_cycle(self):
        plan = write_plan(self.dir, graph(task("T1", blocked_by=["T2"]),
                                          task("T2", blocked_by=["T1"])))
        code, out = run_cli("--plan", plan, "validate")
        self.assertEqual(code, 1)
        self.assertIn("cycle", out)

    def test_transition_writes_status_and_generated_view(self):
        plan = write_plan(self.dir, graph(task("T1")))
        code, _ = run_cli("--plan", plan, "transition", "T1", "in_progress")
        self.assertEqual(code, 0)
        _, g = jc.load_plan(plan)
        self.assertEqual(g["tasks"][0]["status"], "in_progress")
        with open(plan) as handle:
            text = handle.read()
        self.assertIn("| T1 T1 |", text)
        self.assertIn("in_progress", text)

    def test_illegal_transition_refuses_and_does_not_write(self):
        plan = write_plan(self.dir, graph(task("T1", status="blocked")))
        code, out = run_cli("--plan", plan, "transition", "T1", "done")
        self.assertEqual(code, 1)
        self.assertIn("illegal transition", out)
        _, g = jc.load_plan(plan)
        self.assertEqual(g["tasks"][0]["status"], "blocked")

    def test_render_round_trip_is_idempotent(self):
        g = graph(task("T1"), task("T2", blocked_by=["T1"], status="blocked"))
        plan = write_plan(self.dir, g)
        self.assertEqual(run_cli("--plan", plan, "render", "--write")[0], 0)
        with open(plan) as handle:
            first = handle.read()
        self.assertEqual(run_cli("--plan", plan, "render", "--write")[0], 0)
        with open(plan) as handle:
            self.assertEqual(handle.read(), first)
        _, loaded = jc.load_plan(plan)
        self.assertEqual(loaded, g)
        self.assertIn(jc.render_status(g), first)

    def test_check_command_reports_stale_review(self):
        repo = self.make_repo()
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("work\n")
        git(repo, "commit", "-q", "-am", "work")
        head = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="review", branch="feat/t1", tip_sha=head,
                 review={"sha": "0" * 40, "verdict": "pass"})
        plan = write_plan(repo, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1)
        self.assertIn("stale review", out)

    def test_missing_block_is_an_error(self):
        path = os.path.join(self.dir, "PLAN.md")
        with open(path, "w") as handle:
            handle.write("# no graph\n")
        code, out = run_cli("--plan", path, "validate")
        self.assertEqual(code, 1)
        self.assertIn("no ```jstack-graph block", out)
        self.assertIn("templates/PLAN.md", out)


class AtomicLockedWrites(TempDir):
    def test_crash_before_replace_leaves_old_file_intact(self):
        plan = write_plan(self.dir, graph(task("T1")))
        with open(plan) as handle:
            before = handle.read()
        _, g = jc.load_plan(plan)
        g["tasks"][0]["status"] = "in_progress"
        with unittest.mock.patch.object(jc.os, "replace", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                jc.save_plan(plan, before, g)
        with open(plan) as handle:
            self.assertEqual(handle.read(), before)

    def test_two_concurrent_transitions_both_land(self):
        plan = write_plan(self.dir, graph(task("T1", scope=["src/a/"]),
                                          task("T2", scope=["src/b/"])))
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(2) as pool:
            codes = pool.map(_concurrent_transition, [(plan, "T1"), (plan, "T2")])
        self.assertEqual(codes, [0, 0])
        _, g = jc.load_plan(plan)
        self.assertEqual([t["status"] for t in g["tasks"]], ["in_progress", "in_progress"])
        self.assertTrue(os.path.exists(jc.lock_path_for(plan)))


class IntegrationProof(TempDir):
    def branch_with_commit(self, repo, branch):
        git(repo, "checkout", "-q", "-b", branch)
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("work\n")
        git(repo, "commit", "-q", "-am", "work on %s" % branch)
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        return head

    def reviewed(self, head, branch="feat/t1"):
        return task("T1", status="review", branch=branch, tip_sha=head,
                    review={"sha": head, "verdict": "pass"},
                    verifications=[{"command": "pytest", "result": "pass",
                                    "revision": head, "environment": "local",
                                    "criteria": ["AC1"]}])

    def test_refused_when_reviewed_sha_not_in_integration_branch(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        t = self.reviewed(head)
        errs = jc.transition_errors(graph(t), t, "integrated", repo)
        self.assertTrue(any("proof" in e and "integration branch" in e for e in errs), errs)

    def test_success_after_merge_into_custom_integration_branch(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        git(repo, "branch", "int/goal")
        git(repo, "checkout", "-q", "int/goal")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        git(repo, "checkout", "-q", "main")
        t = self.reviewed(head)
        g = graph(t, integration_branch="int/goal")
        self.assertEqual(jc.transition_errors(g, t, "integrated", repo), [])

    def test_success_via_landed_record(self):
        repo = self.make_repo()
        head = self.branch_with_commit(repo, "feat/t1")
        landing = git(repo, "rev-parse", "main")
        t = self.reviewed(head)
        t["landed"] = {"tip_sha": head, "landing_sha": landing}
        self.assertEqual(jc.transition_errors(graph(t), t, "integrated", repo), [])


class StartGuardsExtra(unittest.TestCase):
    def errs(self, g, tid, new):
        return jc.transition_errors(g, jc.tasks_by_id(g)[tid], new, None)

    def test_repairing_to_in_progress_scope_overlap(self):
        g = graph(task("T1", status="in_progress", scope=["src/api/"]),
                  task("T2", status="repairing", scope=["src/api/x.py"]))
        self.assertTrue(any("overlaps" in e for e in self.errs(g, "T2", "in_progress")))

    def test_repairing_to_in_progress_duplicate_branch(self):
        g = graph(task("T1", status="review", branch="feat/x"),
                  task("T2", status="repairing", branch="feat/x", scope=["src/z/"]))
        self.assertTrue(any("duplicate start" in e for e in self.errs(g, "T2", "in_progress")))

    def test_review_to_in_progress_scope_overlap(self):
        g = graph(task("T1", status="in_progress", scope=["src/api/"]),
                  task("T2", status="review", scope=["src/api/y.py"], tip_sha="a" * 40))
        self.assertTrue(any("overlaps" in e for e in self.errs(g, "T2", "in_progress")))

    def test_repairing_to_in_progress_disjoint_ok(self):
        g = graph(task("T1", status="in_progress", scope=["src/a/"]),
                  task("T2", status="repairing", scope=["src/b/"]))
        self.assertEqual(self.errs(g, "T2", "in_progress"), [])


    def test_scope_overlap_with_review_and_repairing_tasks(self):
        for other in ("review", "repairing"):
            g = graph(task("T1", status=other, scope=["src/api/"], tip_sha="a" * 40),
                      task("T2", status="ready", scope=["src/api/x.py"]))
            self.assertTrue(any("overlaps" in e for e in self.errs(g, "T2", "in_progress")), other)

    def test_scope_disjoint_from_review_task_ok(self):
        g = graph(task("T1", status="review", scope=["src/a/"], tip_sha="a" * 40),
                  task("T2", status="ready", scope=["src/b/"]))
        self.assertEqual(self.errs(g, "T2", "in_progress"), [])


class ScopeArtifacts(TempDir):
    """T12: artifacts field, start-guard overlap, and check diff."""

    def errs(self, g, tid):
        return jc.transition_errors(g, jc.tasks_by_id(g)[tid], "in_progress", None)

    def test_no_artifacts_field_behaves_as_today(self):
        # T12-AC3: absence is valid, warns never, and starts as before.
        g = graph(task("T1", status="in_progress", scope=["src/a/"]),
                  task("T2", status="ready", scope=["src/b/"]))
        self.assertEqual(jc.validate(g), [])
        self.assertEqual(jc.artifact_warnings(g), [])
        self.assertEqual(self.errs(g, "T2"), [])
        empty = graph(task("T1", artifacts=[]))
        self.assertEqual(jc.validate(empty), [])

    def test_malformed_artifacts_are_validate_errors(self):
        for bad in ("/abs/lock", "../lock", "a/../lock", "", "  ", 7):
            errs = jc.validate(graph(task("T1", artifacts=[bad])))
            self.assertTrue(any("artifact" in e for e in errs), (bad, errs))
        errs = jc.validate(graph(task("T1", artifacts=["a.lock", "a.lock"])))
        self.assertTrue(any("duplicate artifact" in e for e in errs), errs)
        errs = jc.validate(graph(task("T1", artifacts="a.lock")))
        self.assertTrue(any("artifacts must be a list" in e for e in errs), errs)
        # A Windows-style absolute path is refused too.
        errs = jc.validate(graph(task("T1", artifacts=["C:\\lock"])))
        self.assertTrue(any("artifact" in e for e in errs), errs)

    def test_shared_artifact_warns_in_validate_but_is_not_an_error(self):
        g = graph(task("T1", artifacts=["poetry.lock"]),
                  task("T2", artifacts=["poetry.lock"]))
        self.assertEqual(jc.validate(g), [])
        warns = jc.artifact_warnings(g)
        self.assertTrue(any("T1" in w and "T2" in w and "poetry.lock" in w
                            for w in warns), warns)
        plan = write_plan(self.dir, g)
        code, out = run_cli("--plan", plan, "validate")
        self.assertEqual(code, 0, out)
        self.assertIn("warning:", out)
        self.assertIn("poetry.lock", out)

    def test_shared_artifact_blocks_parallel_start(self):
        # T12-AC1 at the guard level: scopes are disjoint, artifact is shared.
        g = graph(task("T1", status="in_progress", scope=["src/a/"],
                       artifacts=["poetry.lock"]),
                  task("T2", status="ready", scope=["src/b/"],
                       artifacts=["poetry.lock"]))
        errs = self.errs(g, "T2")
        self.assertTrue(any("artifact" in e and "poetry.lock" in e
                            and "overlaps" in e for e in errs), errs)

    def test_artifact_overlapping_other_scope_blocks_start(self):
        g = graph(task("T1", status="in_progress", scope=["src/a/"],
                       artifacts=["shared.lock"]),
                  task("T2", status="ready", scope=["shared.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g, "T2")),
                        self.errs(g, "T2"))
        g2 = graph(task("T1", status="repairing", scope=["shared.lock"],
                        tip_sha="a" * 40),
                   task("T2", status="ready", scope=["src/b/"],
                        artifacts=["shared.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g2, "T2")),
                        self.errs(g2, "T2"))

    def test_artifact_glob_and_prefix_overlap_block_start(self):
        g = graph(task("T1", status="review", scope=["src/a/"], tip_sha="a" * 40,
                       artifacts=["locks/*.lock"]),
                  task("T2", status="ready", scope=["src/b/"],
                       artifacts=["locks/one.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g, "T2")),
                        self.errs(g, "T2"))

    def test_disjoint_artifacts_can_start(self):
        g = graph(task("T1", status="in_progress", scope=["src/a/"],
                       artifacts=["a.lock"]),
                  task("T2", status="ready", scope=["src/b/"],
                       artifacts=["b.lock"]))
        self.assertEqual(self.errs(g, "T2"), [])

    def _branch_with_files(self, repo, branch, files):
        git(repo, "checkout", "-q", "-b", branch)
        for name, content in files.items():
            path = os.path.join(repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write(content)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "work")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        return head

    def test_start_command_refuses_shared_artifact_and_writes_nothing(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        t1 = task("T1", status="in_progress", scope=["src/a/"],
                  artifacts=["poetry.lock"])
        t2 = task("T2", status="ready", scope=["src/b/"],
                  artifacts=["poetry.lock"])
        plan = write_plan(self.dir, graph(t1, t2))
        with open(plan) as handle:
            before = handle.read()
        wt = os.path.join(self.dir, "wt2")
        code, out = run_cli("--plan", plan, "--repo", repo, "start", "T2",
                            "--branch", "feat/t2", "--base", base,
                            "--worktree", wt, "--create")
        self.assertEqual(code, 1, out)
        self.assertIn("poetry.lock", out)
        with open(plan) as handle:
            self.assertEqual(handle.read(), before)
        # The refusal happened before any creation under the lock.
        self.assertFalse(os.path.lexists(wt))
        self.assertIsNone(jc._branch_ref_head(repo, "feat/t2"))

    def test_check_flags_files_outside_scope_and_artifacts(self):
        # T12-AC2: in-scope and artifact files pass, outside file is flagged.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {
            "src/t1/a.py": "a\n", "shared.lock": "lock\n", "outside.txt": "x\n"})
        t = task("T1", status="in_progress", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"], artifacts=["shared.lock"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("outside scope", out)
        self.assertIn("outside.txt", out)
        self.assertNotIn("src/t1/a.py, ", out)
        self.assertNotIn("shared.lock, ", out)

    def test_check_passes_when_diff_stays_in_scope_and_artifacts(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {
            "src/t1/a.py": "a\n", "shared.lock": "lock\n"})
        t = task("T1", status="review", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"], artifacts=["shared.lock"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("within scope and artifacts", out)

    def test_check_glob_scope_covers_changed_files(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {"src/x.py": "x\n"})
        t = task("T1", status="in_progress", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/*.py"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)

    def test_check_reports_unknown_when_tip_is_unreadable(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="in_progress", base_sha=base, tip_sha="a" * 40,
                 scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("out-of-scope diff check: unknown", out)

    def test_check_without_artifacts_field_still_flags_outside_scope(self):
        # T12-AC3 is about the absent field, not about skipping the diff:
        # scope alone still defines what check allows.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {"outside.txt": "x\n"})
        t = task("T1", status="in_progress", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"])
        self.assertNotIn("artifacts", t)
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("outside.txt", out)

    def test_artifact_prefix_overlap_blocks_start(self):
        # The prefix half of the glob/prefix case: a directory artifact
        # or scope covers files under it, in both directions.
        g = graph(task("T1", status="in_progress", scope=["src/a/"],
                       artifacts=["locks/"]),
                  task("T2", status="ready", scope=["src/b/"],
                       artifacts=["locks/one.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g, "T2")),
                        self.errs(g, "T2"))
        g2 = graph(task("T1", status="in_progress", scope=["src/a/"],
                        artifacts=["locks/one.lock"]),
                   task("T2", status="ready", scope=["locks/"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g2, "T2")),
                        self.errs(g2, "T2"))
        g3 = graph(task("T1", status="in_progress", scope=["locks/"]),
                   task("T2", status="ready", scope=["src/b/"],
                        artifacts=["locks/one.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g3, "T2")),
                        self.errs(g3, "T2"))

    def test_noncanonical_artifact_spellings_block_start(self):
        # Round 2: `./x`, `a//b` and `a/./b` normalise to the plain
        # spelling, so the shared-artifact guard still catches them.
        for left, right in (("./poetry.lock", "poetry.lock"),
                            ("poetry.lock", "./poetry.lock"),
                            ("a//b.lock", "a/b.lock"),
                            ("a/./b.lock", "a/b.lock")):
            g = graph(task("T1", status="in_progress", scope=["src/a/"],
                           artifacts=[left]),
                      task("T2", status="ready", scope=["src/b/"],
                           artifacts=[right]))
            self.assertTrue(any("artifact" in e for e in self.errs(g, "T2")),
                            (left, right, self.errs(g, "T2")))
        # A non-canonical scope spelling catches a plain artifact too.
        g = graph(task("T1", status="in_progress", scope=["src/a/"],
                       artifacts=["poetry.lock"]),
                  task("T2", status="ready", scope=["./poetry.lock"]))
        self.assertTrue(any("artifact" in e for e in self.errs(g, "T2")),
                        self.errs(g, "T2"))
        # And validate warns on the shared pair when both tasks exist.
        warns = jc.artifact_warnings(
            graph(task("T1", artifacts=["./poetry.lock"]),
                  task("T2", artifacts=["poetry.lock"])))
        self.assertTrue(any("poetry.lock" in w for w in warns), warns)

    def test_artifact_dot_and_drive_paths_are_validate_errors(self):
        for bad in (".", "./", "C:lock"):
            errs = jc.validate(graph(task("T1", artifacts=[bad])))
            self.assertTrue(any("artifact" in e for e in errs), (bad, errs))
        # Two spellings of one file are duplicates after normalising.
        errs = jc.validate(graph(task("T1", artifacts=["a.lock", "./a.lock"])))
        self.assertTrue(any("duplicate artifact" in e for e in errs), errs)

    def test_check_noncanonical_scope_and_artifact_spellings_pass(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {
            "src/t1/a.py": "a\n", "shared.lock": "lock\n"})
        t = task("T1", status="review", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["./src/t1/"],
                 artifacts=["./shared.lock"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("within scope and artifacts", out)

    def test_check_non_ascii_path_in_scope_passes(self):
        # Round 2: git quotes non-ASCII names without -z; the quoted
        # form must not be flagged as outside its scope.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1",
                                       {"src/t1/åäö.py": "x\n"})
        t = task("T1", status="review", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("within scope and artifacts", out)

    def test_check_non_ascii_path_outside_scope_flagged_by_real_name(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1",
                                       {"rea/åäö.txt": "x\n"})
        t = task("T1", status="in_progress", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("rea/åäö.txt", out)

    def test_malformed_artifact_reported_once_on_transition(self):
        # Round 2 nit: validate and the start guard both see the bad
        # artifact; the CLI must report it once, not twice.
        t = task("T2", status="ready", scope=["src/t2/"],
                 artifacts=["/abs/lock"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "transition", "T2", "in_progress")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("must be a relative path"), 1, out)

    def test_artifact_warnings_deduplicated_per_pair(self):
        # Round 2 nit: several overlapping entries for one pair and one
        # shared artifact produce a single warning.
        g = graph(task("T1", scope=["poetry.lock"],
                       artifacts=["poetry.lock"]),
                  task("T2", artifacts=["poetry.lock"]))
        warns = [w for w in jc.artifact_warnings(g)
                 if "T1" in w and "T2" in w and "poetry.lock" in w]
        self.assertEqual(len(warns), 1, warns)

    def test_check_rename_into_outside_scope_is_flagged(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feat/t1")
        git(repo, "mv", "f.txt", "outside.txt")
        git(repo, "commit", "-q", "-m", "rename")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="in_progress", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("outside.txt", out)

    def test_check_deletion_outside_scope_flagged_and_inside_passes(self):
        repo = self.make_repo()
        for name in ("src/t1/a.py", "outside.txt"):
            path = os.path.join(repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write("x\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "seed files")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feat/del-in")
        git(repo, "rm", "-q", "src/t1/a.py")
        git(repo, "commit", "-q", "-m", "delete in scope")
        head_in = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="review", branch="feat/del-in", base_sha=base,
                 tip_sha=head_in, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        git(repo, "checkout", "-q", "-b", "feat/del-out")
        git(repo, "rm", "-q", "outside.txt")
        git(repo, "commit", "-q", "-m", "delete outside scope")
        head_out = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="in_progress", branch="feat/del-out",
                 base_sha=base, tip_sha=head_out, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 1, out)
        self.assertIn("outside.txt", out)

    def test_check_missing_branch_reports_unknown(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        t = task("T1", status="in_progress", branch="feat/missing",
                 base_sha=base, tip_sha=None, scope=["src/t1/"])
        plan = write_plan(self.dir, graph(t))
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("out-of-scope diff check: unknown", out)

    def test_check_integrated_task_warns_on_outside_files(self):
        # The warning path: already integrated, so outside files warn
        # instead of failing; the merged proof remains the gate.
        repo = self.make_repo()
        base = git(repo, "rev-parse", "HEAD")
        head = self._branch_with_files(repo, "feat/t1", {"outside.txt": "x\n"})
        git(repo, "branch", "int/goal", "main")
        git(repo, "checkout", "-q", "int/goal")
        git(repo, "merge", "-q", "--ff-only", "feat/t1")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="integrated", branch="feat/t1", base_sha=base,
                 tip_sha=head, scope=["src/t1/"],
                 review={"sha": head, "verdict": "pass"})
        g = graph(t, integration_branch="int/goal")
        plan = write_plan(self.dir, g)
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertIn("warning:", out)
        self.assertIn("outside scope", out)
        self.assertIn("outside.txt", out)


class FenceRoundTrip(TempDir):
    def test_backticks_in_recorded_text_round_trip(self):
        text = "see ```python\nprint(1)\n``` and ```jstack-graph\n{}\n```"
        g = graph(task("T1", title=text))
        plan = write_plan(self.dir, graph(task("T1")))
        t, _ = jc.load_plan(plan)
        jc.save_plan(plan, t, g)
        t2, g2 = jc.load_plan(plan)
        self.assertEqual(g2["tasks"][0]["title"], text)
        jc.save_plan(plan, t2, g2)  # second write still finds exactly one block
        self.assertEqual(jc.load_plan(plan)[1]["tasks"][0]["title"], text)


class ExactIdAndDelivery(TempDir):
    def test_warn_mentions_task_exact_token(self):
        self.assertFalse(jc.warn_mentions_task("T10: in_progress but no worktree", "T1"))
        self.assertTrue(jc.warn_mentions_task("T10: in_progress but no worktree", "T10"))
        self.assertTrue(jc.warn_mentions_task("duplicate branch used by T1, T10", "T1"))

    def test_check_t1_does_not_report_t10_warning(self):
        repo = self.make_repo()
        g = graph(task("T1"), task("T10", status="in_progress", branch="feat/t10"))
        plan = write_plan(repo, g)
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T1")
        self.assertEqual(code, 0, out)
        self.assertNotIn("no worktree holds", out)
        code, out = run_cli("--plan", plan, "--repo", repo, "check", "T10")
        self.assertIn("no worktree holds", out)

    def test_ready_branch_warning_reports_commits_ahead(self):
        repo = self.make_repo()
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("work\n")
        git(repo, "commit", "-q", "-am", "work")
        git(repo, "checkout", "-q", "main")
        warns = jc.restart_warnings(graph(task("T1", status="ready", branch="feat/t1")), repo)
        self.assertTrue(any("1 commits beyond" in w for w in warns), warns)

    def test_done_uses_delivery_branch(self):
        repo = self.make_repo()
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("work\n")
        git(repo, "commit", "-q", "-am", "work")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "checkout", "-q", "-b", "release")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "merge t1")
        landing = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="verified", branch="feat/t1",
                 landed={"tip_sha": head, "landing_sha": landing})
        self.assertEqual(jc.transition_errors(graph(t, delivery_branch="release"), t, "done", repo), [])
        self.assertTrue(jc.transition_errors(graph(t), t, "done", repo))


class RecordCommands(TempDir):
    SHA = "a" * 40

    def test_record_review_verification_attempt_and_set_tip(self):
        plan = write_plan(self.dir, graph(task("T1")))
        self.assertEqual(run_cli("--plan", plan, "record-review", "T1", "--sha", self.SHA,
                                 "--verdict", "pass", "--reviewer", "opus")[0], 0)
        self.assertEqual(run_cli("--plan", plan, "record-verification", "T1", "--command",
                                 "pytest -q", "--result", "pass", "--revision", self.SHA,
                                 "--environment", "local", "--criteria", "AC1,AC2")[0], 0)
        self.assertEqual(run_cli("--plan", plan, "record-attempt", "T1",
                                 "--failure-signature", "KeyError", "--diagnosis", "d1",
                                 "--result", "fail", "--started-at", "2026-01-01T00:00:00Z",
                                 "--ended-at", "2026-01-01T00:10:00Z")[0], 0)
        self.assertEqual(run_cli("--plan", plan, "set-tip", "T1", "--sha", self.SHA)[0], 0)
        _, g = jc.load_plan(plan)
        t = g["tasks"][0]
        self.assertEqual(t["review"], {"sha": self.SHA, "verdict": "pass", "reviewer": "opus"})
        self.assertEqual(t["verifications"][0]["criteria"], ["AC1", "AC2"])
        self.assertEqual(t["repair"]["attempts"][0]["n"], 1)
        self.assertEqual(t["repair"]["attempts"][0]["started_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(t["tip_sha"], self.SHA)

    def test_record_rejects_short_sha_and_does_not_write(self):
        plan = write_plan(self.dir, graph(task("T1")))
        code, out = run_cli("--plan", plan, "set-tip", "T1", "--sha", "abc123")
        self.assertEqual(code, 1)
        self.assertIn("40-hex", out)
        _, g = jc.load_plan(plan)
        self.assertIsNone(g["tasks"][0]["tip_sha"])
        code, out = run_cli("--plan", plan, "record-review", "T1", "--sha", "xyz",
                            "--verdict", "pass", "--reviewer", "r")
        self.assertEqual(code, 1)

    def test_record_verification_rejects_bad_revision_and_empty_criteria(self):
        plan = write_plan(self.dir, graph(task("T1")))
        code, _ = run_cli("--plan", plan, "record-verification", "T1", "--command", "pytest",
                          "--result", "pass", "--revision", "short",
                          "--environment", "local", "--criteria", "AC1")
        self.assertEqual(code, 1)
        code, _ = run_cli("--plan", plan, "record-verification", "T1", "--command", "pytest",
                          "--result", "pass", "--revision", self.SHA,
                          "--environment", "local", "--criteria", ",,")
        self.assertEqual(code, 1)

    def test_record_unknown_task(self):
        plan = write_plan(self.dir, graph(task("T1")))
        code, out = run_cli("--plan", plan, "set-tip", "T9", "--sha", self.SHA)
        self.assertEqual(code, 1)
        self.assertIn("unknown task", out)


class RunVerification(TempDir):
    """T10: CLI-run verifications behind the machine lock."""

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.worktree = os.path.join(self.dir, "wt-t1")
        git(self.repo, "worktree", "add", "-q", "-b", "feat/t1", "--", self.worktree, "main")
        self.head = git(self.worktree, "rev-parse", "HEAD")
        self.lock_dir = os.path.join(self.dir, "lock")
        t = task("T1", status="in_progress", branch="feat/t1",
                 base_sha=self.head, tip_sha=self.head, worktree=self.worktree)
        self.plan = write_plan(self.dir, graph(t))

    def run_verification(self, *argv, **kw):
        timeout = kw.pop("timeout", None)
        args = ["--plan", self.plan, "--repo", self.repo, "run-verification", "T1",
                "--criteria", "AC1", "--lock-dir", self.lock_dir]
        if timeout is not None:
            args += ["--timeout", str(timeout)]
        args += ["--"] + list(argv)
        return run_cli(*args)

    def plan_bytes(self):
        with open(self.plan, "rb") as handle:
            return handle.read()

    def records(self):
        _, g = jc.load_plan(self.plan)
        return g["tasks"][0]["verifications"]

    # Candidate worktree: run-verification --candidate-worktree PATH runs the
    # command in an existing clean checkout at the graph candidate_sha. Every
    # refusal asserts that the plan bytes are unchanged.
    CHECK_OTHER = "assert open('other.txt').read() == 'combined'"
    POLICY = {"version": 1, "checks": [
        {"id": "cand-other", "kind": "command", "mandatory": True, "stage": "candidate",
         "criteria": ["AC1"], "command": [sys.executable, "-c", CHECK_OTHER]}]}

    def t1(self, **fields):
        base = {"status": "in_progress", "branch": "feat/t1", "base_sha": self.head,
                "tip_sha": self.tip, "worktree": self.worktree}
        base.update(fields)
        return task("T1", **base)

    def write_plan_with(self, tasks, candidate_sha=None):
        extra = {} if candidate_sha is None else {"candidate_sha": candidate_sha}
        write_plan(self.dir, graph(*tasks, **extra))
        return self.plan_bytes()

    def candidate_run(self, path, *argv, task_id="T1", check_id=None):
        args = ["--plan", self.plan, "--repo", self.repo, "run-verification", task_id,
                "--criteria", "AC1", "--lock-dir", self.lock_dir]
        if path is not None:
            args.append("--candidate-worktree=%s" % path)
        if check_id:
            args += ["--check-id", check_id]
        if argv:
            args += ["--"] + list(argv)
        return run_cli(*args)

    def assert_refused(self, code, out, before, *needles):
        self.assertNotEqual(code, 0, out)
        for needle in needles:
            self.assertIn(needle, out)
        self.assertEqual(self.plan_bytes(), before, "a refusal must leave the plan unchanged")

    def commit_file(self, path, name, text):
        with open(os.path.join(path, name), "w") as handle:
            handle.write(text)
        git(path, "add", name)
        git(path, "commit", "-qm", "add %s" % name)
        return git(path, "rev-parse", "HEAD")

    def commit_task_work(self):
        self.tip = self.commit_file(self.worktree, "task.txt", "task")

    def integrate(self, path, *branches):
        """Detached checkout of main at path, with the named branches merged in."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "--detach", path, "main")
        for branch in branches:
            git(path, "merge", "-q", "--no-edit", branch)
        return git(path, "rev-parse", "HEAD")

    def candidate_checkout(self):
        """Linked worktree at main + T1's work + other.txt (a commit beyond the tip)."""
        self.candidate_path = os.path.join(self.dir, "linked", "cand")
        self.integrate(self.candidate_path, "feat/t1")
        self.candidate = self.commit_file(self.candidate_path, "other.txt", "combined")

    def commit_policy(self, policy):
        """Quality policy committed on main, so a candidate cut from main carries it."""
        os.makedirs(os.path.join(self.repo, ".jstack"))
        with open(os.path.join(self.repo, ".jstack", "quality.json"), "w") as handle:
            json.dump(policy, handle)
        git(self.repo, "add", ".jstack/quality.json")
        git(self.repo, "commit", "-qm", "policy")

    def test_candidate_linked_worktree_success_at_relative_path(self):
        self.commit_task_work()
        self.candidate_checkout()
        self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        # "../linked/cand" is relative to the repository root. The cwd below
        # has no such path, so only root-relative resolution can succeed.
        deep = os.path.join(self.dir, "elsewhere", "deep")
        os.makedirs(deep)
        cwd = os.getcwd()
        os.chdir(deep)
        try:
            code, out = self.candidate_run("../linked/cand", sys.executable, "-c",
                                           "import os; " + self.CHECK_OTHER
                                           + "; print(os.getcwd())")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        self.assertEqual(rec["revision"], self.candidate)
        self.assertEqual(rec["kind"], "cli-run")
        self.assertEqual(rec["result"], "pass")
        self.assertIn(os.path.realpath(self.candidate_path), rec["output_tail"])

    def test_candidate_sha_absent_refused(self):
        self.commit_task_work()
        self.candidate_checkout()
        before = self.write_plan_with([self.t1()])
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate_sha", "candidate worktree")

    def test_candidate_sha_short_or_not_hex_refused(self):
        self.commit_task_work()
        self.candidate_checkout()
        for value in (self.candidate[:12], "z" * 40, self.candidate + "0"):
            before = self.write_plan_with([self.t1()], candidate_sha=value)
            code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", "pass")
            self.assert_refused(code, out, before, "candidate_sha", "candidate worktree")

    def test_candidate_head_must_equal_candidate_sha(self):
        self.commit_task_work()
        self.candidate_checkout()
        # The candidate checkout is at self.candidate, not at the task tip.
        before = self.write_plan_with([self.t1()], candidate_sha=self.tip)
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree", "does not match candidate_sha")

    def test_candidate_missing_task_tip_refused(self):
        self.commit_task_work()
        # The repository checkout (main) is the candidate: it is the base and lacks the tip.
        before = self.write_plan_with([self.t1()], candidate_sha=self.head)
        code, out = self.candidate_run(self.repo, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree",
                            "recorded tip %s" % self.tip)

    def test_candidate_reviewed_sha_cannot_replace_recorded_tip(self):
        self.commit_task_work()
        self.candidate_checkout()
        review = {"sha": self.head, "verdict": "pass", "reviewer": "reviewer"}
        before = self.write_plan_with([self.t1(tip_sha="f" * 40, review=review)],
                                      candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree", "recorded tip " + "f" * 40)

    def test_candidate_foreign_repository_refused(self):
        self.commit_task_work()
        self.candidate_checkout()
        before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.make_other_repo(), sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree", "does not belong")

    def test_candidate_separate_clone_sharing_objects_refused(self):
        self.commit_task_work()
        self.candidate_checkout()
        clone = os.path.join(self.dir, "clone")
        git(self.dir, "clone", "-q", "--shared", "--no-checkout", self.repo, clone)
        git(clone, "checkout", "-q", "--detach", self.candidate)
        before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(clone, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree", "does not belong")

    def test_candidate_symlink_to_linked_worktree_resolves(self):
        self.commit_task_work()
        self.candidate_checkout()
        link = os.path.join(self.dir, "candidate-link")
        os.symlink(self.candidate_path, link)
        self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(link, sys.executable, "-c", self.CHECK_OTHER)
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        self.assertEqual(rec["revision"], self.candidate)

    def test_candidate_dirty_checkout_refused(self):
        self.commit_task_work()
        self.candidate_checkout()
        with open(os.path.join(self.candidate_path, "dirty.txt"), "w") as handle:
            handle.write("dirty")
        before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", "pass")
        self.assert_refused(code, out, before, "candidate worktree", "dirty")

    def test_candidate_task_stage_check_refused_with_check_id(self):
        self.commit_task_work()
        self.candidate_checkout()
        task_check = {"id": "task-check", "kind": "command", "mandatory": True,
                      "stage": "task", "criteria": ["AC1"],
                      "command": [sys.executable, "-c", "pass"]}
        before = self.write_plan_with([self.t1(run_checks=[task_check])],
                                      candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, check_id="task-check")
        self.assert_refused(code, out, before, "must be a candidate-stage check")

    def test_candidate_empty_or_dash_value_refused_first(self):
        self.commit_task_work()
        self.candidate_checkout()
        for value in ("", "   ", "-x"):
            before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
            code, out = self.candidate_run(value, sys.executable, "-c", "pass")
            self.assert_refused(code, out, before, "candidate worktree path")
            self.assertNotIn("run `start`", out)

    def test_candidate_failed_command_records_candidate_revision(self):
        self.commit_task_work()
        self.candidate_checkout()
        self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c",
                                       "import sys; print('boom'); sys.exit(3)")
        self.assertEqual(code, 1, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "fail")
        self.assertEqual(rec["exit_code"], 3)
        self.assertEqual(rec["revision"], self.candidate)
        self.assertEqual(rec["kind"], "cli-run")
        self.assertIn("boom", rec["output_tail"])

    def test_candidate_moved_makes_earlier_record_stale(self):
        self.commit_task_work()
        self.candidate_checkout()
        self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", self.CHECK_OTHER)
        self.assertEqual(code, 0, out)
        git(self.candidate_path, "commit", "-q", "--allow-empty", "-m", "moved")
        moved = git(self.candidate_path, "rev-parse", "HEAD")
        _, g = jc.load_plan(self.plan)
        g["candidate_sha"] = moved
        write_plan(self.dir, g)
        task_now = g["tasks"][0]
        self.assertEqual(jc.verification_errors(task_now, self.candidate, "candidate"), [])
        errors = jc.verification_errors(task_now, moved, "candidate")
        self.assertTrue(errors)
        self.assertIn("old revision", " ".join(errors))
        code, out = self.candidate_run(self.candidate_path, sys.executable, "-c", self.CHECK_OTHER)
        self.assertEqual(code, 0, out)
        _, g = jc.load_plan(self.plan)
        self.assertEqual(jc.verification_errors(g["tasks"][0], moved, "candidate"), [])

    def test_candidate_check_passes_only_on_combined_candidate(self):
        check = {"id": "both", "kind": "command", "mandatory": True, "stage": "candidate",
                 "criteria": ["AC1"],
                 "command": [sys.executable, "-c",
                             "import os; assert os.path.exists('a.txt') and os.path.exists('b.txt')"]}
        self.tip = tip1 = self.commit_file(self.worktree, "a.txt", "a")
        t2_path = os.path.join(self.dir, "wt-t2")
        git(self.repo, "worktree", "add", "-q", "-b", "feat/t2", "--", t2_path, "main")
        tip2 = self.commit_file(t2_path, "b.txt", "b")
        cand_path = os.path.join(self.dir, "linked", "cand")
        candidate = self.integrate(cand_path, "feat/t1", "feat/t2")
        t2 = task("T2", status="in_progress", branch="feat/t2", base_sha=self.head,
                  tip_sha=tip2, worktree=t2_path, run_checks=[check])
        self.write_plan_with([self.t1(tip_sha=tip1, run_checks=[check]), t2],
                             candidate_sha=candidate)
        # Neither branch passes alone: each worktree holds only one of the halves.
        for tid in ("T1", "T2"):
            code, out = self.candidate_run(None, task_id=tid, check_id="both")
            self.assertNotEqual(code, 0, out)
        # The combined checkout passes, so the command ran there.
        for tid in ("T1", "T2"):
            code, out = self.candidate_run(cand_path, task_id=tid, check_id="both")
            self.assertEqual(code, 0, out)
        _, g = jc.load_plan(self.plan)
        for t in g["tasks"]:
            passes = [v["revision"] for v in t["verifications"] if v.get("result") == "pass"]
            self.assertEqual(passes, [candidate])

    def test_candidate_check_id_uses_policy_when_identical(self):
        self.commit_policy(self.POLICY)
        self.commit_task_work()
        self.candidate_checkout()
        self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, check_id="cand-other")
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        self.assertEqual(rec["check_id"], "cand-other")
        self.assertEqual(rec["revision"], self.candidate)
        self.assertEqual(rec["policy_sha256"], jc._quality.policy_hash(self.POLICY))

    def test_candidate_policy_mismatch_refused(self):
        self.commit_policy(self.POLICY)
        self.commit_task_work()
        self.candidate_checkout()
        # The repository working tree now holds a different policy than the candidate.
        changed = dict(self.POLICY, checks=[dict(self.POLICY["checks"][0],
                                                 command=[sys.executable, "-c", "pass"])])
        with open(os.path.join(self.repo, ".jstack", "quality.json"), "w") as handle:
            json.dump(changed, handle)
        before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        code, out = self.candidate_run(self.candidate_path, check_id="cand-other")
        self.assert_refused(code, out, before, "candidate worktree",
                            "policy in candidate worktree differs from the repository policy")

    def make_other_repo(self):
        other = os.path.join(self.dir, "other-repo")
        os.mkdir(other)
        git(other, "init", "-q")
        return other

    def test_pass_run_records_exit_times_hash_and_head(self):
        # T10-AC1 (pass half) + T10-AC2: revision is the worktree HEAD
        # at run time, the command runs in the worktree, and the
        # record carries exit code, times and the full-output hash.
        import hashlib
        code, out = self.run_verification(
            sys.executable, "-c", "import os; print('hello'); print(os.getcwd())")
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "pass")
        self.assertEqual(rec["exit_code"], 0)
        self.assertEqual(rec["revision"], self.head)
        self.assertFalse(rec["attested"])
        self.assertEqual(rec["kind"], "cli-run")
        self.assertEqual(rec["argv"][0], sys.executable)
        self.assertEqual(rec["criteria"], ["AC1"])
        self.assertIsNotNone(jc._parse_iso(rec["started_at"]))
        self.assertIsNotNone(jc._parse_iso(rec["ended_at"]))
        self.assertLessEqual(jc._parse_iso(rec["started_at"]), jc._parse_iso(rec["ended_at"]))
        expected = ("hello\n%s\n" % os.path.realpath(self.worktree)).encode()
        self.assertEqual(rec["output_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(rec["output_bytes"], len(expected))
        self.assertIn(os.path.realpath(self.worktree), rec["output_tail"])
        self.assertFalse(rec["timed_out"])
        _, g = jc.load_plan(self.plan)
        self.assertEqual(jc.validate(g), [])
        self.assertIn("(cli-run)", jc.render_status(g))

    def test_revision_tracks_new_head(self):
        # T10-AC2: after HEAD moves, the next record binds the new HEAD.
        code, _ = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 0)
        with open(os.path.join(self.worktree, "f.txt"), "a") as handle:
            handle.write("more\n")
        git(self.worktree, "commit", "-q", "-am", "second")
        new_head = git(self.worktree, "rev-parse", "HEAD")
        self.assertNotEqual(new_head, self.head)
        code, out = self.run_verification(sys.executable, "-c", "print(2)")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.records()[1]["revision"], new_head)

    def test_nonzero_exit_can_never_pass(self):
        # T10-AC1: nonzero exit writes a fail record and exits 1.
        code, out = self.run_verification(
            sys.executable, "-c", "import sys; print('boom'); sys.exit(3)")
        self.assertEqual(code, 1, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "fail")
        self.assertEqual(rec["exit_code"], 3)
        self.assertIn("boom", rec["output_tail"])
        # And validate refuses a hand-edited cli-run pass on exit != 0.
        bad = dict(rec, result="pass")
        t = task("T1", verifications=[bad])
        errs = jc.validate(graph(t))
        self.assertTrue(any("cli-run pass requires exit_code 0" in e for e in errs), errs)
        bad_none = dict(rec, result="pass", exit_code=None, timed_out=True)
        errs = jc.validate(graph(task("T1", verifications=[bad_none])))
        self.assertTrue(any("cli-run pass requires exit_code 0" in e for e in errs), errs)
        self.assertTrue(any("timed-out" in e for e in errs), errs)

    def test_timeout_records_fail_not_pass(self):
        code, out = self.run_verification(
            sys.executable, "-c", "import time; print('start', flush=True); time.sleep(5)",
            timeout=1)
        self.assertEqual(code, 1, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "fail")
        self.assertIsNone(rec["exit_code"])
        self.assertTrue(rec["timed_out"])
        self.assertIn("start", rec["output_tail"])

    def test_verification_refuses_git_checkout_overrides(self):
        self.commit_task_work()
        self.candidate_checkout()
        before = self.write_plan_with([self.t1()], candidate_sha=self.candidate)
        gitdir = git(self.candidate_path, "rev-parse", "--absolute-git-dir")
        for key, value in (("GIT_DIR", gitdir), ("GIT_WORK_TREE", self.candidate_path),
                           ("GIT_COMMON_DIR", gitdir), ("GIT_INDEX_FILE", os.path.join(gitdir, "index"))):
            with self.subTest(key=key):
                code, out = run_cli(
                    "--plan", self.plan, "--repo", self.repo, "run-verification", "T1",
                    "--criteria", "AC1", "--lock-dir", self.lock_dir,
                    "--env", key + "=" + value, "--", "git", "rev-parse", "HEAD")
                self.assert_refused(code, out, before, key)
                self.assertNotIn(value, out)

    def test_parent_git_context_cannot_relabel_verified_head(self):
        # Same files, different commit. A clean status cannot distinguish these.
        git(self.repo, "commit", "--allow-empty", "-qm", "different revision")
        gitdir = git(self.repo, "rev-parse", "--absolute-git-dir")
        before = self.plan_bytes()
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": gitdir, "GIT_WORK_TREE": self.worktree}):
            code, out = self.run_verification("git", "rev-parse", "HEAD")
        self.assert_refused(code, out, before, "GIT_DIR")
        self.assertNotIn(gitdir, out)
        code, out = self.run_verification("git", "rev-parse", "HEAD")
        self.assertEqual(code, 0, out)
        record, = self.records()
        self.assertEqual(record["revision"], self.head)
        self.assertEqual(record["output_tail"].strip(), self.head)

    def test_cleaned_environment_and_secret_scrubbing(self):
        # Parent secrets never reach the child; an explicit --env
        # value reaches it but is scrubbed from the stored tail.
        secret = "parent-secret-value-12345"
        explicit = "explicit-secret-value-67890"
        old = os.environ.get("JSTACK_TEST_SECRET")
        os.environ["JSTACK_TEST_SECRET"] = secret
        try:
            code, out = run_cli(
                "--plan", self.plan, "--repo", self.repo, "run-verification", "T1", "--criteria", "AC1",
                "--lock-dir", self.lock_dir, "--env", "MY_MARK=%s" % explicit,
                "--", sys.executable, "-c",
                "import os; print(os.environ.get('JSTACK_TEST_SECRET', 'ABSENT'));"
                " print(os.environ.get('MY_MARK', 'ABSENT'))")
        finally:
            if old is None:
                os.environ.pop("JSTACK_TEST_SECRET", None)
            else:
                os.environ["JSTACK_TEST_SECRET"] = old
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        self.assertIn("ABSENT", rec["output_tail"])
        self.assertNotIn(secret, rec["output_tail"])
        self.assertNotIn(explicit, rec["output_tail"])
        self.assertIn("***", rec["output_tail"])

    def test_refusals_write_nothing(self):
        before = self.plan_bytes()
        # Unknown executable: refused before anything runs.
        code, out = self.run_verification("jstack-no-such-command-t10")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.plan_bytes(), before)
        # Empty command after --.
        code, _ = self.run_verification()
        self.assertEqual(code, 1)
        self.assertEqual(self.plan_bytes(), before)
        # Dirty worktree: HEAD would not describe the code run.
        with open(os.path.join(self.worktree, "f.txt"), "a") as handle:
            handle.write("dirty\n")
        code, out = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 1, out)
        self.assertIn("dirty", out)
        self.assertEqual(self.plan_bytes(), before)
        git(self.worktree, "checkout", "-q", "--", "f.txt")

    def test_machine_lock_refuses_concurrent_run(self):
        # T10-AC3: while one run-verification holds the machine lock
        # in another process, a second one (even at lock-timeout 0)
        # is refused, writes nothing and never runs its command.
        import subprocess as sp
        script = os.path.join(SKILL, "jstack_cli.py")
        env = dict(os.environ)
        env["HOME"] = self.dir
        marker = os.path.join(self.dir, "second-ran")
        first = sp.Popen(
            [sys.executable, script, "--plan", self.plan, "--repo", self.repo, "run-verification", "T1",
             "--criteria", "AC1", "--lock-dir", self.lock_dir, "--",
             sys.executable, "-c", "import time; time.sleep(2); print('first')"],
            stdout=sp.PIPE, stderr=sp.STDOUT, text=True, env=env)
        try:
            # Wait until the first process holds the lock.
            import machinelock
            import time as _time
            holder = os.path.join(self.lock_dir, "heavy-lock.json")
            deadline = _time.time() + 10
            while not os.path.exists(holder) and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertTrue(os.path.exists(holder), "first run never took the lock")
            before = self.plan_bytes()
            code, out = run_cli(
                "--plan", self.plan, "--repo", self.repo, "run-verification", "T1", "--criteria", "AC1",
                "--lock-dir", self.lock_dir, "--lock-timeout", "0", "--",
                sys.executable, "-c",
                "open(%r, 'w').write('ran')" % marker)
            self.assertEqual(code, 1, out)
            self.assertIn("heavy-work lock", out)
            self.assertFalse(os.path.exists(marker))
            self.assertEqual(self.plan_bytes(), before)
        finally:
            out, _ = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "pass")

    def test_attested_records_marked_in_render_and_cockpit(self):
        # T10-AC4: hand-written records stay, marked attested, in
        # render_status and in the cockpit projection; CLI-run
        # records are shown as CLI-run, never attested.
        import cockpit
        code, out = run_cli("--plan", self.plan, "record-verification", "T1",
                            "--command", "external-ci <b>check</b>", "--result", "pass",
                            "--revision", self.head, "--environment", "external",
                            "--criteria", "AC1")
        self.assertEqual(code, 0, out)
        code, out = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 0, out)
        recs = self.records()
        self.assertEqual([r["kind"] for r in recs], ["attested", "cli-run"])
        self.assertTrue(recs[0]["attested"])
        rendered = jc.render_status(jc.load_plan(self.plan)[1])
        self.assertIn("(attested)", rendered)
        self.assertIn("(cli-run)", rendered)
        proj = cockpit._project_task(jc.load_plan(self.plan)[1]["tasks"][0], {})
        self.assertEqual([v["attested"] for v in proj["verifications"]], [True, False])
        self.assertEqual([v["kind"] for v in proj["verifications"]], ["attested", "cli-run"])
        self.assertEqual(proj["verifications"][1]["exit_code"], 0)
        snap = {"tasks": [proj], "project": {"name": "t"}, "timeline": [],
                "generated_at": "2026-12-11T00:00:00+00:00", "mode": "single",
                "poll_seconds": 10, "sources": {}, "warnings": {},
                "validation_errors": [], "errors": []}
        page = cockpit.render_html(snap, static=True)
        self.assertIn("Verification (attested): ", page)
        self.assertIn("Verification (CLI-run): ", page)
        # Everything is escaped: the raw payload never reaches the page
        # as markup (the JSON embedding escapes `<` and the client
        # esc() handles the rest) and no payload inline style appears.
        self.assertNotIn("<b>check</b>", page)
        self.assertNotIn("style=", proj["verifications"][0]["command"])

    def test_command_editing_tracked_file_during_run_never_passes(self):
        # Round 2 major: a command that edits a tracked file during
        # the run must not produce a pass at the pre-run HEAD.
        code, out = self.run_verification(
            sys.executable, "-c",
            "open('f.txt', 'a').write('edited during run\\n'); print('edited')")
        self.assertEqual(code, 1, out)
        self.assertIn("worktree changed during run", out)
        recs = self.records()
        self.assertTrue(recs)
        self.assertEqual(recs[-1]["result"], "fail")
        self.assertNotIn("pass", [r["result"] for r in recs])

    def test_command_committing_during_run_never_passes(self):
        # Round 2 major: a command that commits during the run moves
        # HEAD, so the run must record a failure, never a pass.
        code, out = self.run_verification(
            sys.executable, "-c",
            "import subprocess; open('f.txt', 'a').write('committed during run\\n');"
            " subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t',"
            " 'commit', '-q', '-am', 'during'], check=True); print('committed')")
        self.assertEqual(code, 1, out)
        self.assertIn("worktree changed during run", out)
        recs = self.records()
        self.assertEqual(recs[-1]["result"], "fail")
        self.assertNotIn("pass", [r["result"] for r in recs])

    def test_exec_failure_is_clean_refusal_not_traceback(self):
        # Round 2 minor 1: an executable whose interpreter is missing
        # raises FileNotFoundError at exec; that is a clean refusal.
        badinterp = os.path.join(self.dir, "badinterp.sh")
        with open(badinterp, "w") as handle:
            handle.write("#!/nonexistent-jstack-interpreter\nprint(1)\n")
        os.chmod(badinterp, 0o755)
        before = self.plan_bytes()
        code, out = self.run_verification(badinterp)
        self.assertEqual(code, 1, out)
        self.assertIn("error:", out)
        self.assertEqual(self.plan_bytes(), before)

    def test_huge_timeout_is_clean_refusal_not_traceback(self):
        # Round 2 minor 1: --timeout 1e308 overflows subprocess
        # timeout handling; validation must refuse it cleanly.
        before = self.plan_bytes()
        code, out = self.run_verification(sys.executable, "-c", "print(1)",
                                          timeout="1e308")
        self.assertEqual(code, 1, out)
        self.assertIn("error:", out)
        self.assertEqual(self.plan_bytes(), before)

    def test_validate_requires_every_cli_run_field_and_time_order(self):
        # Round 2 minor 2: validate requires every field the CLI
        # writes for a cli-run record, and ended_at >= started_at.
        code, _ = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 0)
        (rec,) = self.records()
        for field in ("argv", "output_tail", "output_bytes",
                      "timeout_seconds", "timed_out", "exit_code",
                      "started_at", "ended_at"):
            bad = dict(rec)
            del bad[field]
            errs = jc.validate(graph(task("T1", verifications=[bad])))
            self.assertTrue(any(field in e and "missing" in e for e in errs),
                            (field, errs))
        started = jc._parse_iso(rec["started_at"])
        import datetime as _dt
        bad = dict(rec, ended_at=(started - _dt.timedelta(days=1)).isoformat())
        errs = jc.validate(graph(task("T1", verifications=[bad])))
        self.assertTrue(any("ended_at" in e and "started_at" in e for e in errs), errs)

    def test_invalid_cli_run_shown_as_invalid_not_cli_run(self):
        # Round 2 minor 3: a hand-flipped cli-run record that fails
        # full validation is shown as invalid, not CLI-run, in both
        # render and the cockpit.
        import cockpit
        code, _ = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 0)
        (rec,) = self.records()
        bad = dict(rec)
        del bad["argv"]
        g = graph(task("T1", verifications=[bad]))
        rendered = jc.render_status(g)
        self.assertIn("(invalid)", rendered)
        self.assertNotIn("(cli-run)", rendered)
        proj = cockpit._project_task(g["tasks"][0], {})
        self.assertEqual(proj["verifications"][0]["kind"], "invalid")
        snap = {"tasks": [proj], "project": {"name": "t"}, "timeline": [],
                "generated_at": "2026-12-11T00:00:00+00:00", "mode": "single",
                "poll_seconds": 10, "sources": {}, "warnings": {},
                "validation_errors": [], "errors": []}
        page = cockpit.render_html(snap, static=True)
        self.assertIn("Verification (invalid): ", page)
        self.assertIn("invalid verification", page)

    def test_refuses_worktree_from_other_repo(self):
        # Round 2 minor 4: the recorded worktree must belong to the
        # --repo repository (same git common dir).
        other = os.path.join(self.dir, "other-repo")
        os.makedirs(other)
        git(other, "init", "-q", "-b", "main")
        with open(os.path.join(other, "g.txt"), "w") as handle:
            handle.write("other\n")
        git(other, "add", ".")
        git(other, "commit", "-q", "-m", "other")
        before = self.plan_bytes()
        code, out = run_cli("--plan", self.plan, "--repo", other,
                            "run-verification", "T1", "--criteria", "AC1",
                            "--lock-dir", self.lock_dir, "--",
                            sys.executable, "-c", "print(1)")
        self.assertEqual(code, 1, out)
        self.assertIn("error:", out)
        self.assertEqual(self.plan_bytes(), before)

    def test_refuses_when_git_status_fails(self):
        # Round 2 minor 4: a failing git status refuses (fail closed).
        before = self.plan_bytes()
        orig = jc.run_git

        def fake(repo, *a):
            if a and a[0] == "status":
                return (1, "")
            return orig(repo, *a)

        with unittest.mock.patch.object(jc, "run_git", fake):
            code, out = self.run_verification(sys.executable, "-c", "print(1)")
        self.assertEqual(code, 1, out)
        self.assertIn("git status", out)
        self.assertEqual(self.plan_bytes(), before)

    def test_machine_lock_refuses_different_project_run(self):
        # Round 2 minor 5 / T10-AC3: two different projects (two
        # plans, two repos) sharing one lock directory never run at
        # the same time.
        import subprocess as sp
        import time as _time
        repo2 = os.path.join(self.dir, "repo2")
        os.makedirs(repo2)
        git(repo2, "init", "-q", "-b", "main")
        with open(os.path.join(repo2, "f2.txt"), "w") as handle:
            handle.write("base2\n")
        git(repo2, "add", ".")
        git(repo2, "commit", "-q", "-m", "base2")
        head2 = git(repo2, "rev-parse", "HEAD")
        proj2_dir = os.path.join(self.dir, "proj2")
        os.makedirs(proj2_dir)
        t2 = task("T2", status="in_progress", branch="main",
                  base_sha=head2, tip_sha=head2, worktree=repo2)
        plan2 = write_plan(proj2_dir, graph(t2))
        script = os.path.join(SKILL, "jstack_cli.py")
        env = dict(os.environ)
        env["HOME"] = self.dir
        marker = os.path.join(self.dir, "second-project-ran")
        first = sp.Popen(
            [sys.executable, script, "--plan", self.plan, "--repo", self.repo,
             "run-verification", "T1", "--criteria", "AC1",
             "--lock-dir", self.lock_dir, "--",
             sys.executable, "-c", "import time; time.sleep(2); print('first')"],
            stdout=sp.PIPE, stderr=sp.STDOUT, text=True, env=env)
        try:
            holder = os.path.join(self.lock_dir, "heavy-lock.json")
            deadline = _time.time() + 10
            while not os.path.exists(holder) and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertTrue(os.path.exists(holder), "first run never took the lock")
            with open(plan2, "rb") as handle:
                before2 = handle.read()
            code, out = run_cli(
                "--plan", plan2, "--repo", repo2, "run-verification", "T2",
                "--criteria", "AC1", "--lock-dir", self.lock_dir,
                "--lock-timeout", "0", "--",
                sys.executable, "-c", "open(%r, 'w').write('ran')" % marker)
            self.assertEqual(code, 1, out)
            self.assertIn("heavy-work lock", out)
            self.assertFalse(os.path.exists(marker))
            with open(plan2, "rb") as handle:
                self.assertEqual(handle.read(), before2)
        finally:
            out, _ = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, out)

    def test_signal_killed_command_records_fail(self):
        code, out = self.run_verification(
            sys.executable, "-c",
            "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        self.assertEqual(code, 1, out)
        (rec,) = self.records()
        self.assertEqual(rec["result"], "fail")
        self.assertEqual(rec["exit_code"], -9)

    def test_lock_released_after_timeout(self):
        code, _ = self.run_verification(
            sys.executable, "-c", "import time; time.sleep(5)", timeout=1)
        self.assertEqual(code, 1)
        holder = os.path.join(self.lock_dir, "heavy-lock.json")
        self.assertFalse(os.path.exists(holder))
        code, out = self.run_verification(sys.executable, "-c", "print(2)")
        self.assertEqual(code, 0, out)

    def test_large_output_hash_tail_bounded(self):
        # Round 2 minor 7: streaming still hashes the full output
        # while only the bounded tail is kept.
        import hashlib
        code, out = self.run_verification(
            sys.executable, "-c", "print('x' * 300000)")
        self.assertEqual(code, 0, out)
        (rec,) = self.records()
        expected = ("x" * 300000 + "\n").encode()
        self.assertEqual(rec["output_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(rec["output_bytes"], len(expected))
        self.assertLessEqual(len(rec["output_tail"]), 1024)

    def test_subcommand_finder_anchors_on_subcommand_position(self):
        # Round 2 nit: the run-verification token scan keys on the
        # subcommand position, not any token in argv.
        self.assertEqual(
            jc._subcommand_index(["--plan", "run-verification", "validate"]), 2)
        self.assertEqual(
            jc._subcommand_index(["--plan", "p", "--repo=r", "run-verification", "T1"]), 3)
        self.assertIsNone(jc._subcommand_index(["--plan", "p"]))


class RepairSeconds(unittest.TestCase):
    def timed(self, seconds, max_seconds=60):
        return task("T1", status="repairing", repair={
            "max_attempts": 5, "max_seconds": max_seconds,
            "attempts": [{"n": 1, "failure_signature": "x", "diagnosis": "d",
                          "result": "fail",
                          "started_at": "2026-01-01T00:00:00Z",
                          "ended_at": "2026-01-01T00:%02d:%02dZ" % (seconds // 60, seconds % 60)}]})

    def test_max_seconds_enforced_from_timestamps(self):
        t = self.timed(120)
        errs = jc.transition_errors(graph(t), t, "in_progress", None)
        self.assertTrue(any("budget exhausted" in e and "seconds" in e for e in errs), errs)
        t2 = task("T1", status="in_progress", repair=t["repair"])
        errs = jc.transition_errors(graph(t2), t2, "repairing", None)
        self.assertTrue(any("budget exhausted" in e for e in errs), errs)

    def test_max_seconds_ignored_without_timestamps(self):
        t = task("T1", status="repairing", repair={
            "max_attempts": 5, "max_seconds": 1,
            "attempts": [{"n": 1, "failure_signature": "x", "diagnosis": "d", "result": "fail"}]})
        self.assertEqual(jc.transition_errors(graph(t), t, "in_progress", None), [])

    def test_max_seconds_within_budget_ok(self):
        t = self.timed(30)
        self.assertEqual(jc.transition_errors(graph(t), t, "in_progress", None), [])
        self.assertEqual(jc.repair_seconds(t), 30.0)




class SavePlanFileMode(unittest.TestCase):
    def test_save_plan_keeps_file_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            import stat

            plan = os.path.join(directory, "PLAN.md")
            with open(plan, "w", encoding="utf-8") as handle:
                handle.write("x\n```jstack-graph\n{\"version\": 1, \"tasks\": []}\n```\n")
            os.chmod(plan, 0o644)
            text, graph = jc.load_plan(plan)
            jc.save_plan(plan, text, graph)
            self.assertEqual(stat.S_IMODE(os.stat(plan).st_mode), 0o644)


class StartCommand(TempDir):
    def plan_repo(self, **kw):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(task("T1"), **kw))
        return repo, base, plan

    def start(self, plan, repo, base, branch="feat/t1", wt="/tmp/wt-t1", create=False):
        argv = ["--plan", plan, "--repo", repo, "start", "T1",
                "--branch", branch, "--base", base, "--worktree", wt]
        if create:
            argv.append("--create")
        return run_cli(*argv)

    def test_start_records_fields_and_moves_to_in_progress(self):
        # T9: without --create the worktree and branch must really exist
        # on the base, so the fixture now creates them for real.
        repo, base, plan = self.plan_repo()
        wt = os.path.join(self.dir, "wt-t1")
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt, base)
        code, _ = self.start(plan, repo, base, wt=wt)
        self.assertEqual(code, 0)
        _, g = jc.load_plan(plan)
        t = g["tasks"][0]
        self.assertEqual((t["status"], t["branch"], t["base_sha"], t["worktree"]),
                         ("in_progress", "feat/t1", base, os.path.realpath(wt)))

    def test_start_refuses_short_sha_and_writes_nothing(self):
        repo, base, plan = self.plan_repo()
        before = open(plan).read()
        code, out = self.start(plan, repo, base[:7])
        self.assertEqual(code, 1)
        self.assertIn("40-hex", out)
        self.assertEqual(open(plan).read(), before)

    def test_start_refuses_unknown_sha(self):
        repo, base, plan = self.plan_repo()
        before = open(plan).read()
        code, out = self.start(plan, repo, "a" * 40)
        self.assertEqual(code, 1)
        self.assertIn("does not exist", out)
        self.assertEqual(open(plan).read(), before)

    def test_start_refuses_when_guard_fails(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(task("T0", status="in_progress", scope=["src/t1/"]),
                                          task("T1")))
        before = open(plan).read()
        code, out = self.start(plan, repo, base)
        self.assertEqual(code, 1)
        self.assertIn("overlaps", out)
        self.assertEqual(open(plan).read(), before)

    def test_start_refuses_empty_branch(self):
        repo, base, plan = self.plan_repo()
        code, _ = self.start(plan, repo, base, branch=" ")
        self.assertEqual(code, 1)

    def test_start_requires_base_to_contain_landed_blocker(self):
        repo = self.make_repo()
        old = git(repo, "rev-parse", "main")
        with open(os.path.join(repo, "f.txt"), "a") as handle:
            handle.write("landed\n")
        git(repo, "commit", "-q", "-am", "landed")
        landing = git(repo, "rev-parse", "main")
        t0 = task("T0", status="integrated", landed={"tip_sha": landing, "landing_sha": landing})
        plan = write_plan(self.dir, graph(t0, task("T1", blocked_by=["T0"], scope=["src/t1/"])))
        code, out = self.start(plan, repo, old)
        self.assertEqual(code, 1)
        self.assertIn("T0", out)
        # T9: the successful retry needs a real worktree on the landing base.
        wt = os.path.join(self.dir, "wt-t1")
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt, landing)
        self.assertEqual(self.start(plan, repo, landing, wt=wt)[0], 0)


class StartCreate(TempDir):
    """T9: start --create creates and proves branch+worktree under the plan
    lock; without --create both must already exist on the given base."""

    def plan_repo(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(task("T1")))
        return repo, base, plan

    def wt_path(self, name="wt-t1"):
        return os.path.join(self.dir, name)

    def branch_exists(self, repo, branch):
        proc = subprocess.run(["git", "-C", repo, "rev-parse", "--verify",
                               "refs/heads/%s^{commit}" % branch],
                              capture_output=True, text=True)
        return proc.returncode == 0

    def start(self, plan, repo, base, wt, branch="feat/t1", create=True):
        argv = ["--plan", plan, "--repo", repo, "start", "T1",
                "--branch", branch, "--base", base, "--worktree", wt]
        if create:
            argv.append("--create")
        return run_cli(*argv)

    def register_run(self, plan, repo, base, wt, pid=None):
        argv = ["--plan", plan, "--repo", repo, "run", "register",
                "--task", "T1", "--role", "builder", "--vendor", "local",
                "--model", "m", "--worktree", wt, "--branch", "feat/t1",
                "--base", base]
        if pid is not None:
            argv += ["--pid", str(pid)]
        code, out = run_cli(*argv)
        self.assertEqual(code, 0, out)
        return out.split(":")[0].strip()

    def test_create_makes_real_worktree_on_base_and_records_it(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isdir(wt))
        self.assertEqual(git(wt, "rev-parse", "HEAD"), base)
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD"), "feat/t1")
        self.assertIn(os.path.realpath(wt),
                      [os.path.realpath(w["path"]) for w in jc.worktrees(repo) if w.get("path")])
        _, g = jc.load_plan(plan)
        t = g["tasks"][0]
        self.assertEqual((t["status"], t["branch"], t["base_sha"], t["worktree"]),
                         ("in_progress", "feat/t1", base, os.path.realpath(wt)))

    def test_create_with_relative_worktree_resolves_against_repo(self):
        repo, base, plan = self.plan_repo()
        code, out = self.start(plan, repo, base, "wt-rel")
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isdir(os.path.join(repo, "wt-rel")))
        _, g = jc.load_plan(plan)
        self.assertEqual(g["tasks"][0]["worktree"],
                         os.path.realpath(os.path.join(repo, "wt-rel")))

    def test_double_start_same_path_refused_before_writing(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        self.assertEqual(self.start(plan, repo, base, wt)[0], 0)
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertEqual(open(plan).read(), before)
        self.assertEqual(git(wt, "rev-parse", "HEAD"), base)

    def test_create_refuses_existing_path_and_writes_nothing(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        os.makedirs(wt)
        with open(os.path.join(wt, "sentinel.txt"), "w") as handle:
            handle.write("keep\n")
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertEqual(open(plan).read(), before)
        self.assertEqual(open(os.path.join(wt, "sentinel.txt")).read(), "keep\n")
        self.assertFalse(self.branch_exists(repo, "feat/t1"))

    def test_create_refuses_existing_branch_and_creates_nothing(self):
        repo, base, plan = self.plan_repo()
        git(repo, "branch", "feat/t1", base)
        wt = self.wt_path()
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertIn("already exists", out)
        self.assertEqual(open(plan).read(), before)
        self.assertFalse(os.path.exists(wt))

    def test_create_refuses_flag_like_and_invalid_names(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()
        for branch in ("feat/../escape", "feat t1", "feat/t1.lock"):
            code, out = self.start(plan, repo, base, wt, branch=branch)
            self.assertEqual(code, 1, (branch, out))
        code, out = run_cli("--plan", plan, "--repo", repo, "start", "T1",
                            "--branch=-x", "--base", base, "--worktree", wt, "--create")
        self.assertEqual(code, 1, out)
        code, out = run_cli("--plan", plan, "--repo", repo, "start", "T1",
                            "--branch", "feat/t1", "--base", base,
                            "--worktree=-x", "--create")
        self.assertEqual(code, 1, out)
        code, out = self.start(plan, repo, base, repo)
        self.assertEqual(code, 1, out)
        self.assertEqual(open(plan).read(), before)
        self.assertFalse(os.path.exists(wt))
        self.assertFalse(self.branch_exists(repo, "feat/t1"))

    def test_prove_mode_refuses_nonexistent_worktree(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt, create=False)
        self.assertEqual(code, 1, out)
        self.assertIn("worktree", out)
        self.assertEqual(open(plan).read(), before)
        self.assertFalse(self.branch_exists(repo, "feat/t1"))

    def test_prove_mode_refuses_worktree_holding_other_branch(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        git(repo, "worktree", "add", "-q", "-b", "feat/other", wt, base)
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt, create=False)
        self.assertEqual(code, 1, out)
        self.assertIn("feat/other", out)
        self.assertEqual(open(plan).read(), before)

    def test_prove_mode_refuses_branch_head_not_at_base(self):
        repo, base, plan = self.plan_repo()
        with open(os.path.join(repo, "f.txt"), "a") as handle:
            handle.write("second\n")
        git(repo, "commit", "-q", "-am", "second")
        newer = git(repo, "rev-parse", "main")
        wt = self.wt_path()
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt, newer)
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt, create=False)
        self.assertEqual(code, 1, out)
        self.assertIn("not at base", out)
        self.assertEqual(open(plan).read(), before)

    def test_create_rolls_back_when_plan_write_fails(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()
        with unittest.mock.patch.object(jc, "save_plan",
                                        side_effect=OSError("disk full")):
            code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertEqual(open(plan).read(), before)
        self.assertFalse(os.path.exists(wt))
        self.assertFalse(self.branch_exists(repo, "feat/t1"))
        self.assertNotIn(os.path.realpath(wt),
                         [os.path.realpath(w["path"]) for w in jc.worktrees(repo)
                          if w.get("path")])

    def test_create_refuses_ref_ambiguous_branch_names(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()
        for branch in ("refs/heads/evil", "refs/tags/evil", "refs",
                       "heads/foo", "tags/foo", "remotes/origin/x", "HEAD"):
            code, out = self.start(plan, repo, base, wt, branch=branch)
            self.assertEqual(code, 1, (branch, out))
            self.assertEqual(open(plan).read(), before)
            self.assertFalse(os.path.exists(wt), branch)
            self.assertFalse(self.branch_exists(repo, branch), branch)

    def test_failed_create_never_removes_preexisting_directory(self):
        # The path exists before the create attempt (preflight is bypassed
        # here to reach rollback directly): rollback must not delete it.
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        os.makedirs(wt)
        with open(os.path.join(wt, "sentinel.txt"), "w") as handle:
            handle.write("keep\n")
        before = open(plan).read()
        with unittest.mock.patch.object(jc, "_start_mode_errors", return_value=[]), \
                unittest.mock.patch.object(jc, "_run_git_full",
                                           return_value=(1, "", "simulated create failure")):
            code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertEqual(open(os.path.join(wt, "sentinel.txt")).read(), "keep\n")
        self.assertEqual(open(plan).read(), before)

    def test_failed_create_leaves_unowned_path_and_reports_incomplete_rollback(self):
        # A failed `git worktree add` leaves a path this call did not
        # successfully create as a worktree: leave it in place, report
        # the incomplete rollback, and never recursively delete it.
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()

        def fake_add(repo_arg, *args):
            os.makedirs(wt)
            with open(os.path.join(wt, "sentinel.txt"), "w") as handle:
                handle.write("keep\n")
            return 1, "", "simulated partial failure"

        with unittest.mock.patch.object(jc, "_run_git_full", side_effect=fake_add):
            code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1, out)
        self.assertIn("rollback incomplete", out)
        self.assertEqual(open(os.path.join(wt, "sentinel.txt")).read(), "keep\n")
        self.assertEqual(open(plan).read(), before)

    def test_plan_write_failure_reports_incomplete_rollback(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        before = open(plan).read()
        real_run_git = jc.run_git

        def flaky_run_git(repo_arg, *args):
            if args[:2] == ("worktree", "remove"):
                return 1, "simulated remove failure"
            return real_run_git(repo_arg, *args)

        def bad_save(*args):
            jc.run_git = flaky_run_git
            raise OSError("disk full")

        with unittest.mock.patch.object(jc, "save_plan", side_effect=bad_save):
            try:
                code, out = self.start(plan, repo, base, wt)
            finally:
                jc.run_git = real_run_git
        self.assertEqual(code, 1, out)
        self.assertIn("rollback incomplete", out)
        self.assertTrue(os.path.isdir(wt))
        self.assertEqual(open(plan).read(), before)

    def test_rollback_code_path_has_no_recursive_delete(self):
        with open(jc.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("rmtree", source)

    def test_prove_mode_warns_on_dirty_worktree(self):
        repo, base, plan = self.plan_repo()
        wt = self.wt_path()
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt, base)
        with open(os.path.join(wt, "new.txt"), "w") as handle:
            handle.write("uncommitted\n")
        code, out = self.start(plan, repo, base, wt, create=False)
        self.assertEqual(code, 0, out)
        self.assertIn("dirty", out)

    def test_registry_read_failure_warns_and_does_not_block(self):
        import runs

        home = os.path.join(self.dir, "home")
        os.makedirs(home)
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            repo, base, plan = self.plan_repo()
            wt = self.wt_path()
            with unittest.mock.patch.object(runs, "read_runs",
                                            side_effect=OSError("unreadable")):
                code, out = self.start(plan, repo, base, wt)
            self.assertEqual(code, 0, out)
            self.assertIn("warning", out)
            self.assertIn("registry", out)
            self.assertTrue(os.path.isdir(wt))

    def test_live_run_at_worktree_blocks_start_until_finished(self):
        home = os.path.join(self.dir, "home")
        os.makedirs(home)
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            repo, base, plan = self.plan_repo()
            wt = self.wt_path()
            run_id = self.register_run(plan, repo, base, wt, pid=os.getpid())
            before = open(plan).read()
            code, out = self.start(plan, repo, base, wt)
            self.assertEqual(code, 1, out)
            self.assertIn("live run", out)
            self.assertEqual(open(plan).read(), before)
            self.assertFalse(os.path.exists(wt))
            self.assertFalse(self.branch_exists(repo, "feat/t1"))
            code, out = run_cli("--plan", plan, "--repo", repo, "run", "finish",
                                run_id, "--exit-code", "0")
            self.assertEqual(code, 0, out)
            self.assertEqual(self.start(plan, repo, base, wt)[0], 0)

    def test_run_without_pid_is_unknown_and_does_not_block(self):
        home = os.path.join(self.dir, "home")
        os.makedirs(home)
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            repo, base, plan = self.plan_repo()
            wt = self.wt_path()
            self.register_run(plan, repo, base, wt, pid=None)
            code, out = self.start(plan, repo, base, wt)
            self.assertEqual(code, 0, out)
            self.assertTrue(os.path.isdir(wt))


class Init(TempDir):
    """jstack init: one-step setup from the templates; never overwrites."""

    def repo(self):
        return self.make_repo()

    def init(self, repo, *extra, plan="ops/PLAN.md"):
        return run_cli("--plan", os.path.join(repo, plan), "init", *extra)

    def test_creates_plan_log_requirements_with_valid_graph_and_mandate(self):
        repo = self.repo()
        code, out = self.init(repo, "--until", "2026-12-30T10:00:00+01:00",
                              "--delivery-boundary", "merged to local main")
        self.assertEqual(code, 0, out)
        plan = os.path.join(repo, "ops", "PLAN.md")
        for path in (plan, os.path.join(repo, "ops", "LOG.md"), os.path.join(repo, "REQUIREMENTS.md")):
            self.assertTrue(os.path.isfile(path), path)
        _, g = jc.load_plan(plan)
        self.assertEqual(jc.validate(g), [])
        self.assertEqual(g["tasks"], [])
        self.assertEqual(g["mandate"], {"until": "2026-12-30T10:00:00+01:00",
                                        "delivery_boundary": "merged to local main",
                                        "advance_allowed": False})
        text = open(plan).read()
        self.assertIn("# Plan: repo", text)
        self.assertIn("- Window: until 2026-12-30T10:00:00+01:00", text)
        self.assertNotIn("T3 <task needing T1 and Q1>", text)  # template example rows are gone
        self.assertIn("makeitso init", open(os.path.join(repo, "ops", "LOG.md")).read())
        self.assertIn("not git-ignored", out)

    def test_second_run_keeps_every_file(self):
        repo = self.repo()
        self.assertEqual(self.init(repo)[0], 0)
        plan = os.path.join(repo, "ops", "PLAN.md")
        with open(plan, "a") as handle:
            handle.write("\nmy notes\n")
        before = open(plan).read()
        code, out = self.init(repo)
        self.assertEqual(code, 0, out)
        self.assertIn("kept", out)
        self.assertEqual(open(plan).read(), before)

    def test_existing_plan_without_graph_refuses_unless_add_graph(self):
        repo = self.repo()
        plan = os.path.join(repo, "IMPLEMENTATION_PLAN.md")
        with open(plan, "w") as handle:
            handle.write("# Our plan\n\nkeep me\n")
        code, out = self.init(repo, plan="IMPLEMENTATION_PLAN.md")
        self.assertEqual(code, 1)
        self.assertIn("--add-graph", out)
        self.assertEqual(open(plan).read(), "# Our plan\n\nkeep me\n")
        code, out = self.init(repo, "--add-graph", plan="IMPLEMENTATION_PLAN.md")
        self.assertEqual(code, 0, out)
        text = open(plan).read()
        self.assertTrue(text.startswith("# Our plan\n\nkeep me\n"))
        _, g = jc.load_plan(plan)
        self.assertEqual(jc.validate(g), [])

    def test_dry_run_writes_nothing(self):
        repo = self.repo()
        code, out = self.init(repo, "--dry-run", "--until", "2026-12-30T10:00:00+01:00",
                              "--heartbeat", "30m")
        self.assertEqual(code, 0, out)
        self.assertIn("nothing was written", out)
        self.assertIn("heartbeat: would install", out)
        self.assertFalse(os.path.exists(os.path.join(repo, "ops")))
        self.assertFalse(os.path.exists(os.path.join(repo, "REQUIREMENTS.md")))

    def test_argument_refusals_write_nothing(self):
        repo = self.repo()
        for extra, needle in ((("--heartbeat", "30m"), "--until"),
                              (("--delivery-boundary", "x"), "--until"),
                              (("--until", "tomorrow"), "timezone")):
            code, out = self.init(repo, *extra)
            self.assertEqual(code, 1, extra)
            self.assertIn(needle, out)
        self.assertFalse(os.path.exists(os.path.join(repo, "ops")))

    def test_heartbeat_install_is_delegated_with_plan_log_and_until(self):
        repo = self.repo()
        calls = []
        original = jc.heartbeat.dispatch
        jc.heartbeat.dispatch = lambda args, r: calls.append((args, r)) or 0
        try:
            code, out = self.init(repo, "--until", "2026-12-30T10:00:00+01:00",
                                  "--heartbeat", "30m", "--caffeinate")
        finally:
            jc.heartbeat.dispatch = original
        self.assertEqual(code, 0, out)
        (args, r), = calls
        self.assertEqual((args.hb_command, args.every, args.until, args.agent, args.caffeinate),
                         ("install", "30m", "2026-12-30T10:00:00+01:00", "claude", True))
        self.assertEqual(args.log, os.path.join(repo, "ops", "LOG.md"))
        self.assertEqual(os.path.realpath(r), os.path.realpath(repo))


class StartAdopt(TempDir):
    """start --adopt records a branch that already has commits on top of
    --base, refusing out-of-scope work, a non-descendant and --create."""

    def setup_branch(self, files=("src/t1/a.py",)):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(task("T1")))
        wt = os.path.join(self.dir, "wt-t1")
        git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt, base)
        for rel in files:
            path = os.path.join(wt, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write("x\n")
        git(wt, "add", ".")
        git(wt, "commit", "-q", "-m", "work")
        return repo, base, plan, wt

    def start(self, plan, repo, base, wt, *extra):
        return run_cli("--plan", plan, "--repo", repo, "start", "T1", "--branch", "feat/t1",
                       "--base", base, "--worktree", wt, *extra)

    def test_without_adopt_refusal_names_the_flag(self):
        repo, base, plan, wt = self.setup_branch()
        code, out = self.start(plan, repo, base, wt)
        self.assertEqual(code, 1)
        self.assertIn("--adopt", out)

    def test_adopt_records_branch_base_and_tip(self):
        repo, base, plan, wt = self.setup_branch()
        code, out = self.start(plan, repo, base, wt, "--adopt")
        self.assertEqual(code, 0, out)
        self.assertIn("1 commit(s) since base", out)
        _, g = jc.load_plan(plan)
        t = g["tasks"][0]
        self.assertEqual((t["status"], t["base_sha"], t["tip_sha"]),
                         ("in_progress", base, git(repo, "rev-parse", "feat/t1")))
        self.assertEqual(run_cli("--plan", plan, "--repo", repo, "transition", "T1", "review")[0], 0)

    def test_adopt_refuses_out_of_scope_work_and_writes_nothing(self):
        repo, base, plan, wt = self.setup_branch(files=("src/t1/a.py", "other/b.py"))
        before = open(plan).read()
        code, out = self.start(plan, repo, base, wt, "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("other/b.py", out)
        self.assertEqual(open(plan).read(), before)

    def test_adopt_refuses_base_that_is_not_an_ancestor(self):
        repo, base, plan, wt = self.setup_branch()
        with open(os.path.join(repo, "f.txt"), "a") as handle:
            handle.write("main moved\n")
        git(repo, "commit", "-q", "-am", "main moved")
        code, out = self.start(plan, repo, git(repo, "rev-parse", "main"), wt, "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("not an ancestor", out)

    def test_adopt_and_create_are_exclusive(self):
        repo, base, plan, wt = self.setup_branch()
        code, out = self.start(plan, repo, base, wt, "--adopt", "--create")
        self.assertEqual(code, 1)
        self.assertIn("exclusive", out)


class DispatchDryRun(TempDir):
    """dispatch --dry-run prints start, agent and lock lines per ready task
    and writes nothing."""

    def setup_plan(self, *tasks):
        repo = self.make_repo()
        plan = write_plan(self.dir, graph(*(tasks or (task("T1"),))))
        return repo, plan

    def dispatch(self, plan, repo, *extra):
        return run_cli("--plan", plan, "--repo", repo, "dispatch", "--vendor", "muse",
                       "--binary", "/usr/local/bin/muse", "--allow-commit", *extra)

    def test_requires_dry_run(self):
        repo, plan = self.setup_plan()
        code, out = self.dispatch(plan, repo)
        self.assertEqual(code, 1)
        self.assertIn("--dry-run", out)

    def test_prints_commands_and_writes_nothing(self):
        repo, plan = self.setup_plan()
        before = open(plan).read()
        code, out = self.dispatch(plan, repo, "--dry-run")
        self.assertEqual(code, 0, out)
        base = git(repo, "rev-parse", "main")
        self.assertIn("start T1 --branch t1-t1 --base %s" % base, out)
        self.assertIn("--create", out)
        self.assertIn("start check: ok", out)
        self.assertIn("/usr/local/bin/muse", out)
        self.assertIn("makeitso lock acquire", out)
        self.assertEqual(open(plan).read(), before)
        self.assertEqual(git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_printed_start_command_works(self):
        repo, plan = self.setup_plan()
        code, out = self.dispatch(plan, repo, "--dry-run", "--json")
        self.assertEqual(code, 0, out)
        row = json.loads(out)["tasks"][0]
        argv = row["start"][1:]  # drop the "makeitso" program name
        argv[argv.index("--plan") + 1] = plan
        self.assertEqual(run_cli("--repo", repo, *argv)[0], 0)
        _, g = jc.load_plan(plan)
        self.assertEqual(g["tasks"][0]["status"], "in_progress")

    def test_flags_overlapping_ready_tasks(self):
        repo, plan = self.setup_plan(task("T1", scope=["src/"]), task("T2", scope=["src/x/"]))
        code, out = self.dispatch(plan, repo, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("serialize: T1 and T2", out)

    def test_reports_start_refusal_and_agent_refusal(self):
        repo, plan = self.setup_plan(task("T0", status="in_progress", scope=["src/t1/"]),
                                     task("T1"))
        code, out = run_cli("--plan", plan, "--repo", repo, "dispatch", "--dry-run",
                            "--vendor", "muse", "--binary", "/usr/local/bin/muse")
        self.assertEqual(code, 0, out)
        self.assertIn("start would refuse", out)
        self.assertIn("agent refused", out)  # build without --allow-commit on muse

    def test_unknown_or_unready_task_refused(self):
        repo, plan = self.setup_plan()
        self.assertEqual(self.dispatch(plan, repo, "--dry-run", "--task", "T9")[0], 1)

    def test_relative_binary_refused(self):
        repo, plan = self.setup_plan()
        code, out = run_cli("--plan", plan, "--repo", repo, "dispatch", "--dry-run",
                            "--vendor", "muse", "--binary", "muse")
        self.assertEqual(code, 1)
        self.assertIn("absolute", out)


class PerTaskIntegration(TempDir):
    def test_task_integration_branch_overrides_graph(self):
        t = task("T1", integration_branch="int/money")
        self.assertEqual(jc.integration_branch(graph(t, integration_branch="x"), t), "int/money")
        self.assertEqual(jc.integration_branch(graph(t, integration_branch="x"), task("T2")), "x")
        self.assertEqual(jc.integration_branch(graph(t), task("T2")), "main")

    def test_validate_rejects_bad_task_integration_branch(self):
        for bad in ("", 5, "  "):
            errs = jc.validate(graph(task("T1", integration_branch=bad)))
            self.assertTrue(any("integration_branch" in e for e in errs), (bad, errs))

    def test_integrated_checks_task_level_branch(self):
        repo = self.make_repo()
        git(repo, "checkout", "-q", "-b", "feat/t1")
        with open(os.path.join(repo, "f.txt"), "w") as handle:
            handle.write("w\n")
        git(repo, "commit", "-q", "-am", "w")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        git(repo, "checkout", "-q", "-b", "int/money")
        git(repo, "merge", "-q", "--no-ff", "feat/t1", "-m", "m")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="review", branch="feat/t1", tip_sha=head,
                 review={"sha": head, "verdict": "pass"},
                 verifications=[{"command": "p", "result": "pass", "revision": head,
                                 "environment": "l", "criteria": ["AC1"]}])
        self.assertTrue(jc.transition_errors(graph(t), t, "integrated", repo))
        t["integration_branch"] = "int/money"
        self.assertEqual(jc.transition_errors(graph(t), t, "integrated", repo), [])


class RepairRound1(TempDir):
    def dirty_wt(self, repo, branch, base=None, dirty=True):
        wt = os.path.join(self.dir, "wt-" + branch.replace("/", "-"))
        git(repo, "worktree", "add", "-q", "-b", branch, wt, *([base] if base else []))
        if dirty:
            with open(os.path.join(wt, "new.txt"), "w") as handle:
                handle.write("x\n")
        return wt

    def cases(self, repo):
        base = git(repo, "rev-parse", "main")
        return [("ready", base), ("ready", None), ("blocked", None)]

    def test_uncommitted_worktree_warns_and_clean_is_quiet(self):
        for i, (status, base) in enumerate(self.cases(self.make_repo()) ):
            for dirty in (True, False):
                d = tempfile.mkdtemp(dir=self.dir)
                repo = os.path.join(d, "repo")
                os.makedirs(repo)
                git(repo, "init", "-q", "-b", "main")
                open(os.path.join(repo, "f.txt"), "w").write("b\n")
                git(repo, "add", "."); git(repo, "commit", "-q", "-m", "b")
                b = git(repo, "rev-parse", "main") if base else None
                self.dir_saved = self.dir
                wt = os.path.join(d, "wt")
                git(repo, "worktree", "add", "-q", "-b", "feat/t1", wt)
                if dirty:
                    open(os.path.join(wt, "new.txt"), "w").write("x\n")
                g = graph(task("T1", status=status, branch="feat/t1", base_sha=b))
                warns = jc.restart_warnings(g, repo)
                self.assertEqual(bool(warns), dirty, (status, base, dirty, warns))

    def test_moved_tip_flagged_even_with_zero_commits_beyond_base(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        git(repo, "branch", "feat/t1", base)
        g = graph(task("T1", status="ready", branch="feat/t1", base_sha=base, tip_sha="0" * 40))
        self.assertTrue(any("moved" in w for w in jc.restart_warnings(g, repo)))

    def test_validate_checks_sha_format(self):
        for field in ("base_sha", "tip_sha"):
            errs = jc.validate(graph(task("T1", **{field: "abc"})))
            self.assertTrue(any(field in e for e in errs), errs)
        self.assertEqual(jc.validate(graph(task("T1", base_sha="a" * 40, tip_sha=None))), [])

    def test_start_only_from_ready(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(task("T1", status="review", branch="feat/t1",
                                               tip_sha=base)))
        before = open(plan).read()
        code, out = run_cli("--plan", plan, "--repo", repo, "start", "T1", "--branch", "feat/t1",
                            "--base", base, "--worktree", "/tmp/w")
        self.assertEqual(code, 1)
        self.assertIn("ready", out)
        self.assertEqual(open(plan).read(), before)

    def test_start_refuses_worktree_used_by_other_task(self):
        repo = self.make_repo()
        base = git(repo, "rev-parse", "main")
        plan = write_plan(self.dir, graph(
            task("T0", status="in_progress", branch="feat/t0", worktree="/tmp/w", scope=["src/a/"]),
            task("T1")))
        code, out = run_cli("--plan", plan, "--repo", repo, "start", "T1", "--branch", "feat/t1",
                            "--base", base, "--worktree", "/tmp/w")
        self.assertEqual(code, 1)
        self.assertIn("worktree", out)

    def test_verified_requires_candidate_to_contain_reviewed_sha(self):
        repo = self.make_repo()
        main = git(repo, "rev-parse", "main")
        git(repo, "checkout", "-q", "-b", "feat/t1")
        open(os.path.join(repo, "f.txt"), "w").write("w\n")
        git(repo, "commit", "-q", "-am", "w")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        t = task("T1", status="integrated", branch="feat/t1", tip_sha=head,
                 review={"sha": head, "verdict": "pass"},
                 verifications=[{"command": "p", "result": "pass", "revision": main,
                                 "environment": "l", "criteria": ["AC1"]}])
        errs = jc.transition_errors(graph(t, candidate_sha=main), t, "verified", repo)
        self.assertTrue(any("candidate" in e and "reviewed" in e for e in errs), errs)
        t["verifications"][0]["revision"] = head
        self.assertEqual(jc.transition_errors(graph(t, candidate_sha=head), t, "verified", repo), [])


class Mandate(unittest.TestCase):
    """T6: optional machine-readable mandate object in the graph."""

    FAR = "2999-01-01T00:00:00+00:00"
    PAST = "2020-01-01T00:00:00+00:00"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def mandate_graph(self, mandate):
        return graph(task("T1"), mandate=mandate)

    def test_absent_mandate_validates_unchanged(self):
        # T6-AC2: old plans without the object behave as before.
        self.assertEqual(jc.validate(graph(task("T1"))), [])
        self.assertEqual(jc.mandate_errors(graph(task("T1"))), [])
        info = jc.mandate_info(graph(task("T1")))
        self.assertEqual(info["state"], "absent")
        self.assertFalse(info["valid"])
        self.assertIsNone(jc.mandate_line(graph(task("T1"))))

    def test_valid_mandate_validates(self):
        g = self.mandate_graph({"until": self.FAR,
                                "delivery_boundary": "merged to local main",
                                "advance_allowed": False})
        self.assertEqual(jc.validate(g), [])
        info = jc.mandate_info(g)
        self.assertTrue(info["valid"])
        self.assertEqual(info["state"], "ok")
        self.assertEqual(info["delivery_boundary"], "merged to local main")
        self.assertIs(info["advance_allowed"], False)

    def test_mandate_optional_fields_may_be_omitted(self):
        g = self.mandate_graph({"until": self.FAR})
        self.assertEqual(jc.validate(g), [])

    def test_invalid_mandate_shapes_are_refused_by_validate(self):
        bad = [
            "2026-12-14",                                            # not an object
            None,                                                    # null object
            {},                                                      # until missing
            {"until": "2026-12-14T10:00:00"},                        # no timezone
            {"until": "soon"},                                       # not a timestamp
            {"until": 42},                                           # not a string
            {"until": self.FAR, "delivery_boundary": ""},            # empty boundary
            {"until": self.FAR, "delivery_boundary": 3},             # non-string boundary
            {"until": self.FAR, "advance_allowed": "yes"},           # non-boolean
            {"until": self.FAR, "advance_allowed": 1},               # int is not bool
            {"until": self.FAR, "untill": self.FAR},                 # typo field
        ]
        for mandate in bad:
            with self.subTest(mandate=mandate):
                errs = jc.validate(self.mandate_graph(mandate))
                self.assertTrue(any(e.startswith("mandate") for e in errs), errs)

    def test_mandate_states_against_fixed_clock(self):
        import datetime as _dt
        moment = _dt.datetime(2026, 12, 5, 12, 0, tzinfo=_dt.timezone.utc)
        cases = [
            ("2026-12-05T11:00:00+00:00", "expired"),
            ("2026-12-05T12:00:00+00:00", "expired"),
            ("2026-12-06T11:00:00+00:00", "near_expiry"),
            ("2026-12-07T12:00:00+00:00", "ok"),
        ]
        for until, state in cases:
            with self.subTest(until=until):
                info = jc.mandate_info(self.mandate_graph({"until": until}), moment)
                self.assertEqual(info["state"], state)
        self.assertIn("MANDATE EXPIRED",
                      jc.mandate_line(self.mandate_graph({"until": cases[0][0]}), moment))

    def test_status_prints_mandate_expired_distinct_from_heartbeat(self):
        # T6-AC3 (CLI half): both ends named, with different values.
        g = self.mandate_graph({"until": self.PAST,
                                "delivery_boundary": "local main",
                                "advance_allowed": False})
        g["heartbeat"] = {"id": "hb1", "scheduler": "launchd",
                          "interval_seconds": 1800, "until": self.FAR,
                          "wrapper": "/tmp/wrapper.sh"}
        out = jc.render_status(g)
        self.assertIn("MANDATE EXPIRED", out)
        self.assertIn(self.PAST, out)
        self.assertIn("heartbeat: hb1", out)
        self.assertIn(self.FAR, out)

    def test_validate_and_status_leave_plan_bytes_unchanged(self):
        plan = write_plan(self.dir, self.mandate_graph(
            {"until": self.PAST, "delivery_boundary": "x", "advance_allowed": True}))
        before = open(plan, "rb").read()
        self.assertEqual(run_cli("--plan", plan, "validate")[0], 0)
        code, out = run_cli("--plan", plan, "status")
        self.assertEqual(code, 0, out)
        self.assertIn("MANDATE EXPIRED", out)
        self.assertEqual(open(plan, "rb").read(), before)

    def _cockpit_lamp(self, g, moment_text="2026-12-05T12:00:00+00:00", heartbeat=None):
        import cockpit
        import datetime as _dt
        moment = _dt.datetime.fromisoformat(moment_text)
        mandate = cockpit._mandate_snapshot(g, moment)
        snap = {"tasks": [], "warnings": {"restart": []}, "runs": [],
                "worktrees": [], "questions": [], "mandate": mandate,
                "validation_errors": [], "generated_at": cockpit._iso(moment),
                "heartbeat": heartbeat or {},
                "quota": {"muse": {"status": "unknown"}, "agy": {"status": "unknown"}}}
        lamps = {l["id"]: l for l in cockpit.warning_lights(snap)}
        return lamps["mandate"], mandate, snap

    def test_cockpit_mandate_lamp_levels(self):
        # T6-AC3 (cockpit half): absent grey, valid ok, near warning,
        # expired red; mandate end never read from the heartbeat.
        lamp, mandate, _ = self._cockpit_lamp(graph(task("T1")))
        self.assertEqual(lamp["level"], "unknown")
        self.assertFalse(mandate["machine_readable"])

        lamp, mandate, _ = self._cockpit_lamp(
            self.mandate_graph({"until": self.FAR,
                                "delivery_boundary": "local main",
                                "advance_allowed": True}),
            heartbeat={"effective_until": "2030-06-01T00:00:00+00:00"})
        self.assertEqual(lamp["level"], "green")
        self.assertTrue(mandate["valid"])
        self.assertIn(self.FAR, lamp["detail"])
        self.assertIn("2030-06-01", lamp["detail"])
        self.assertIn("separate", lamp["detail"])

        lamp, _, _ = self._cockpit_lamp(
            self.mandate_graph({"until": "2026-12-06T00:00:00+00:00"}))
        self.assertEqual(lamp["level"], "amber")
        self.assertIn("near expiry", lamp["detail"])

        lamp, mandate, _ = self._cockpit_lamp(
            self.mandate_graph({"until": self.PAST}),
            heartbeat={"effective_until": self.FAR})
        self.assertEqual(lamp["level"], "red")
        self.assertIn("MANDATE EXPIRED", lamp["detail"])
        self.assertIn(self.PAST, lamp["detail"])
        self.assertIn(self.FAR, lamp["detail"])  # heartbeat end, kept separate

        lamp, _, _ = self._cockpit_lamp(
            self.mandate_graph({"until": "2026-12-14T10:00:00"}))  # naive: invalid
        self.assertEqual(lamp["level"], "unknown")

    def test_cockpit_bare_mandate_object_stays_unknown(self):
        # A snapshot not built through _mandate_snapshot (no validated
        # flag) must not turn green on a far-future string alone.
        import cockpit
        snap = {"tasks": [], "warnings": {"restart": []}, "runs": [],
                "worktrees": [], "questions": [],
                "mandate": {"machine_readable": True, "mandate_until": self.FAR},
                "validation_errors": [], "heartbeat": {},
                "generated_at": "2026-12-05T12:00:00+00:00",
                "quota": {"muse": {"status": "unknown"}, "agy": {"status": "unknown"}}}
        lamps = {l["id"]: l for l in cockpit.warning_lights(snap)}
        self.assertEqual(lamps["mandate"]["level"], "unknown")

    def test_cockpit_page_has_separate_mandate_gauge(self):
        import cockpit
        _, mandate, snap = self._cockpit_lamp(
            self.mandate_graph({"until": self.FAR,
                                "delivery_boundary": "local main",
                                "advance_allowed": False}))
        snap["project"] = {"name": "t"}
        snap["heartbeat"] = {"installed": True, "effective_until": self.FAR}
        page = cockpit.render_html(snap, static=True)
        self.assertIn("Mandate — days left", page)
        self.assertIn("Autopilot — days left", page)
        self.assertIn("mandateGauge", page)
        self.assertIn(self.FAR, page)


class RenderWithoutTip(unittest.TestCase):
    def test_started_task_without_tip_key_renders(self):
        t = task("T1", status="in_progress", branch="b1", base_sha="a" * 40)
        t.pop("tip_sha", None)
        row = [line for line in jc.render_status(graph(t)).splitlines() if line.startswith("| T1")][0]
        self.assertIn("b1 @ -", row)


class FallbackPlanLockTests(unittest.TestCase):
    """T25-AC2: O_CREAT|O_EXCL fallback lock, stale only by proven identity."""

    PAST = "2026-01-01T00:00:00+00:00"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.plan = write_plan(self.tmp, graph())
        # Round 2: the fallback lock has its own file name, distinct from the
        # flock sentinel. Fall back to the old shared name only so these
        # tests still run (and fail) against the round-1 code.
        self.lock_path = getattr(jc, "fallback_lock_path_for", jc.lock_path_for)(self.plan)
        self.flock_path = jc.lock_path_for(self.plan)

    def write_lock(self, record):
        with open(self.lock_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=30)
        return proc.pid

    def test_dead_holder_with_provable_identity_is_recovered(self):
        self.write_lock({"pid": self.dead_pid(), "pid_start": "some-start",
                         "token": "stale-token", "acquired_at": self.PAST})
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertNotEqual(record["token"], "stale-token")  # ours now
        self.assertFalse(os.path.exists(self.lock_path))  # released

    def test_pid_reuse_detected_by_start_time_mismatch(self):
        # Same live pid, wrong start time: the recorded holder is gone.
        # The start-time probe is injected (as in machinelock tests) because
        # the sandbox here cannot run `ps`.
        self.write_lock({"pid": os.getpid(), "pid_start": "bogus-start-0",
                         "token": "reused-token", "acquired_at": self.PAST})
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "_process_start_time",
                                           lambda pid: "real-start-123"):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertNotEqual(record["token"], "reused-token")

    def test_live_holder_is_never_stolen_and_wait_is_bounded(self):
        self.write_lock({"pid": os.getpid(),
                         "pid_start": jc._process_start_time(os.getpid()),
                         "token": "live-token", "acquired_at": self.PAST})
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 0.3):
            with self.assertRaises(jc.PlanError):
                with jc.plan_lock(self.plan):
                    pass
        record = json.loads(open(self.lock_path).read())
        self.assertEqual(record["token"], "live-token")  # untouched

    def test_dead_pid_without_provable_timestamp_is_not_stale(self):
        # Pid alone never proves death: no parseable acquired_at, no recovery.
        self.write_lock({"pid": self.dead_pid(), "pid_start": "some-start",
                         "token": "unknown-token", "acquired_at": "not-a-time"})
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 0.3):
            with self.assertRaises(jc.PlanError):
                with jc.plan_lock(self.plan):
                    pass
        self.assertEqual(json.loads(open(self.lock_path).read())["token"], "unknown-token")

    def test_release_removes_only_own_token(self):
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True):
            with jc.plan_lock(self.plan):
                self.write_lock({"pid": os.getpid(), "pid_start": None,
                                 "token": "someone-else", "acquired_at": self.PAST})
        # Another holder's lock must survive our release.
        self.assertEqual(json.loads(open(self.lock_path).read())["token"], "someone-else")

    def test_two_concurrent_writers_on_fallback_leave_valid_json(self):
        # Real subprocesses, fallback forced through the env seam, no shell.
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import jstack_cli as jc\n"
            "plan, rounds = sys.argv[2], int(sys.argv[3])\n"
            "for _ in range(rounds):\n"
            "    with jc.plan_lock(plan):\n"
            "        text, graph = jc.load_plan(plan)\n"
            "        graph['counter'] = graph.get('counter', 0) + 1\n"
            "        jc.save_plan(plan, text, graph)\n"
        )
        rounds, writers = 15, 4
        env = dict(os.environ)
        env["JSTACK_FORCE_FALLBACK_LOCK"] = "1"
        env["HOME"] = os.path.join(self.tmp, "home")  # temp HOME, nothing real
        procs = [subprocess.Popen(
            [sys.executable, "-c", script, SKILL, self.plan, str(rounds)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            for _ in range(writers)]
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err or out)
        _text, final = jc.load_plan(self.plan)  # parses: the JSON block is valid
        self.assertEqual(final["counter"], rounds * writers)  # no lost updates
        self.assertFalse(os.path.exists(self.lock_path))  # last writer released


class FallbackLockRound2Tests(unittest.TestCase):
    """Round 2 repair: distinct fallback name, serialized recovery, safe
    write/release, aged partial records, and an accurate timeout text."""

    PAST = "2026-01-01T00:00:00+00:00"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.plan = write_plan(self.tmp, graph())
        self.lock_path = getattr(jc, "fallback_lock_path_for", jc.lock_path_for)(self.plan)
        self.flock_path = jc.lock_path_for(self.plan)

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=30)
        return proc.pid

    def write_stale_lock(self):
        with open(self.lock_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": self.dead_pid(), "pid_start": "some-start",
                                 "token": "stale-token",
                                 "acquired_at": self.PAST}) + "\n")

    def test_fallback_name_distinct_and_leftover_empty_flock_file_does_not_block(self):
        self.assertNotEqual(self.lock_path, self.flock_path)
        open(self.flock_path, "w").close()  # empty sentinel a flock use leaves behind
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 5):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertIn("token", record)  # our fallback record, not the sentinel

    def test_empty_partial_lock_stale_only_after_bound(self):
        open(self.lock_path, "w").close()  # crashed mid-acquire leaves this
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 0.3):
            with self.assertRaises(jc.PlanError):
                with jc.plan_lock(self.plan):
                    pass
        self.assertTrue(os.path.exists(self.lock_path))  # fresh partial not stolen
        old = 978307200  # 2001-01-01: long past any sane bound
        os.utime(self.lock_path, (old, old))
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 5):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertNotEqual(record.get("token"), "")

    def test_acquire_write_failure_removes_own_partial_lock(self):
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc.os, "write",
                                           side_effect=OSError("simulated write failure")):
            with self.assertRaises(OSError):
                with jc.plan_lock(self.plan):
                    pass
        self.assertFalse(os.path.exists(self.lock_path))

    def test_acquire_write_loops_until_record_complete(self):
        real_write = os.write

        def one_byte_write(fd, data):
            return real_write(fd, bytes(data[:1]))

        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc.os, "write", one_byte_write):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertTrue(record["token"])  # full record, not one byte

    def test_release_never_unlinks_a_successor_swapped_in_late(self):
        armed = []
        real_rename = os.rename
        lock_abs = os.path.abspath(self.lock_path)
        successor = {"pid": os.getpid(), "pid_start": None, "token": "successor-token",
                     "acquired_at": self.PAST}

        def swapping_rename(src, dst, *args, **kwargs):
            if armed and not armed[0] and os.path.abspath(src) == lock_abs:
                armed[0] = True
                os.unlink(self.lock_path)  # successor takes the path over
                with open(self.lock_path, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(successor) + "\n")
            return real_rename(src, dst, *args, **kwargs)

        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc.os, "rename", swapping_rename):
            with jc.plan_lock(self.plan):
                armed.append(False)  # arm the swap for the release below
        self.assertEqual(json.loads(open(self.lock_path).read())["token"],
                         "successor-token")  # successor's lock survived our release

    def test_stale_recovery_race_with_real_subprocesses(self):
        # Real subprocesses race to recover one planted stale lock, with the
        # judge-to-rename windows widened by patched reads/renames in each
        # child. Recovery must be serialized so no live lock is ever moved
        # or overwritten: every increment must land exactly once.
        self.write_stale_lock()
        # Each child barriers after judging the planted lock stale (via a
        # judged-file in a shared dir), so all recoverers are inside the
        # judge-to-rename window at once; the first judged child renames at
        # once, the others sleep before renaming so their rename lands on
        # the winner's live lock. A restore rename that overwrites a third
        # holder planted at the path (simulated in the rename wrapper)
        # leaves a marker file the parent asserts absent.
        script = (
            "import json, os, sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import jstack_cli as jc\n"
            "plan, rounds, barrier = sys.argv[2], int(sys.argv[3]), sys.argv[4]\n"
            "lock = getattr(jc, 'fallback_lock_path_for', jc.lock_path_for)(plan)\n"
            "judged = os.path.join(barrier, 'judged-%d' % os.getpid())\n"
            "state = {'barriered': False, 'renamed': False, 'marked': False}\n"
            "def judged_files():\n"
            "    return sorted(f for f in os.listdir(barrier) if f.startswith('judged-'))\n"
            "real_is_stale = jc._fallback_lock_is_stale\n"
            "def barrier_is_stale(record, *a, **k):\n"
            "    result = real_is_stale(record, *a, **k)\n"
            "    if result and isinstance(record, dict) and record.get('token') == 'stale-token' and not state['barriered']:\n"
            "        state['barriered'] = True\n"
            "        with open(judged, 'w') as fh:\n"
            "            fh.write('x')\n"
            "        deadline = time.monotonic() + 3\n"
            "        while time.monotonic() < deadline and len(judged_files()) < 3:\n"
            "            time.sleep(0.02)\n"
            "    return result\n"
            "jc._fallback_lock_is_stale = barrier_is_stale\n"
            "real_rename = os.rename\n"
            "def racing_rename(src, dst, *a, **k):\n"
            "    if '.stale.' in str(src) and not state['marked']:\n"
            "        state['marked'] = True\n"
            "        with open(lock, 'w') as fh:\n"
            "            fh.write(json.dumps({'pid': os.getpid(), 'pid_start': jc._process_start_time(os.getpid()), 'token': 'third-holder', 'acquired_at': '2026-01-01T00:00:00+00:00'}) + '\\n')\n"
            "        result = real_rename(src, dst, *a, **k)\n"
            "        try:\n"
            "            token = json.loads(open(lock).read()).get('token')\n"
            "        except Exception:\n"
            "            token = None\n"
            "        if token != 'third-holder':\n"
            "            with open(plan + '.clobbered', 'w') as fh:\n"
            "                fh.write('a live lock was overwritten by a restore rename\\n')\n"
            "        return result\n"
            "    if os.path.abspath(src) == os.path.abspath(lock) and not state['renamed'] and state['barriered']:\n"
            "        state['renamed'] = True\n"
            "        files = judged_files()\n"
            "        mine = os.path.basename(judged)\n"
            "        if not files or files[0] != mine:\n"
            "            time.sleep(0.6)\n"
            "    return real_rename(src, dst, *a, **k)\n"
            "os.rename = racing_rename\n"
            "for _ in range(rounds):\n"
            "    with jc.plan_lock(plan):\n"
            "        text, graph = jc.load_plan(plan)\n"
            "        if graph.get('counter', 0) == 0:\n"
            "            time.sleep(1.5)\n"
            "        graph['counter'] = graph.get('counter', 0) + 1\n"
            "        jc.save_plan(plan, text, graph)\n"
        )
        rounds, writers = 6, 4
        barrier = os.path.join(self.tmp, "barrier")
        os.makedirs(barrier)
        env = dict(os.environ)
        env["JSTACK_FORCE_FALLBACK_LOCK"] = "1"
        env["HOME"] = os.path.join(self.tmp, "home")
        procs = [subprocess.Popen(
            [sys.executable, "-c", script, SKILL, self.plan, str(rounds), barrier],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            for _ in range(writers)]
        for proc in procs:
            out, err = proc.communicate(timeout=180)
            self.assertEqual(proc.returncode, 0, err or out)
        self.assertFalse(os.path.exists(self.plan + ".clobbered"),
                         "a restore rename overwrote a live lock")
        _text, final = jc.load_plan(self.plan)
        self.assertEqual(final["counter"], rounds * writers)  # no lost updates
        self.assertFalse(os.path.exists(self.lock_path))

    def test_abandoned_recovery_mutex_is_recovered(self):
        # A recoverer killed while holding the recovery mutex must not block
        # recovery forever: an aged-out mutex is taken over by identity.
        mutex_path = getattr(jc, "_fallback_recovery_mutex_path",
                             lambda path: path + ".recover")(self.lock_path)
        open(mutex_path, "w").close()
        old = 978307200  # 2001-01-01
        os.utime(mutex_path, (old, old))
        self.write_stale_lock()
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 10):
            with jc.plan_lock(self.plan):
                record = json.loads(open(self.lock_path).read())
                self.assertNotEqual(record["token"], "stale-token")

    def test_windows_timeout_text_names_manual_removal(self):
        # On Windows a killed holder is not recovered; the timeout text must
        # say so and name the lock file instead of claiming a live holder.
        with open(self.lock_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": self.dead_pid(), "pid_start": "some-start",
                                 "token": "dead-token",
                                 "acquired_at": self.PAST}) + "\n")
        with unittest.mock.patch.object(jc, "_FORCE_FALLBACK_LOCK", True), \
                unittest.mock.patch.object(jc, "PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS", 0.3), \
                unittest.mock.patch.object(jc.os, "name", "nt"):
            with self.assertRaises(jc.PlanError) as caught:
                with jc.plan_lock(self.plan):
                    pass
        message = str(caught.exception)
        self.assertIn("Windows", message)
        self.assertIn(self.lock_path, message)
        self.assertIn("remove", message)


if __name__ == "__main__":
    unittest.main()
