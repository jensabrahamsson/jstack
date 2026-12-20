"""Regression tests for the quality-checks hardening round.

Each test reproduces one way to get past a mandatory quality check (or
one documented gap) and fails without the fix. All data is synthetic
and generic: public jstack concepts plus the fictional Markdown table
formatter example. Run:
python3 -m unittest discover -s delivery-graph/tests -p 'test_quality*.py'
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import test_quality as tq
from test_quality import (EXAMPLE, SHA_A, ci_policy, cli_run, git, graph, jc, make_run, q,
                          resolved_ok, review_rec, run_cli, task, with_sources, write_plan)


def write(path, body, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as handle:
        handle.write(body)


# ----------------------------------------------------------------------
# B1: renames and quoted paths in every diff listing
# ----------------------------------------------------------------------

class DiffListing(tq.CiBase):
    def test_rename_out_of_src_still_selects_src_checks_in_ci(self):
        os.makedirs(os.path.join(self.repo, "lib"))
        git(self.repo, "mv", "src/ok.py", "lib/ok.py")
        write(os.path.join(self.repo, "lib", "ok.py"), "x = 1\ny = 2\n")
        self.commit_all("move formatter out of src")
        self.assertIn("src/ok.py", q.diff_files(self.repo, self.base, "HEAD"))
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("rev", {b["check"] for b in json.loads(out)["blockers"]})

    def test_non_ascii_path_matches_globs(self):
        name = "src/tabell_ö.py"
        self.change(name)
        self.assertIn(name, q.diff_files(self.repo, self.base, "HEAD"))
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("rev", {b["check"] for b in json.loads(out)["blockers"]})


class CommittedInputs(tq.TempRepo):
    def test_local_replacement_cannot_rewrite_quality_inputs(self):
        path = os.path.join(self.repo, "decision.md")
        write(path, "initial")
        base = self.commit_all("initial")
        self.write_policy_file()
        write(path, "revised")
        head = self.commit_all("revised")
        git(self.repo, "replace", head, base)

        with self.subTest("policy at revision"):
            resolved = q.resolve_policy(self.repo, base_sha=head, environ={})
            self.assertEqual(resolved["state"], "ok", resolved)
        with self.subTest("source at revision"):
            policy = {"sources": {"decisions": ["decision.md"]}}
            self.assertEqual(q.source_hashes(self.repo, policy, head),
                             {"decision.md": hashlib.sha256(b"revised").hexdigest()})
        with self.subTest("changed files"):
            self.assertCountEqual(q.diff_files(self.repo, base, head),
                                  [q.POLICY_REL_PATH, "decision.md"])


class PlanningRename(tq.TempRepo):
    def test_rename_src_file_into_docs_blocks_planning_task(self):
        pol = ci_policy(authorization={"default_scope": "planning"}, checks=[])
        self.write_policy_file(pol)
        write(os.path.join(self.repo, "src", "table_parser.py"),
              "def split_cells(line):\n    return line.split('|')\n")
        base = self.commit_all("base")
        os.makedirs(os.path.join(self.repo, "docs"))
        git(self.repo, "mv", "src/table_parser.py", "docs/table_parser.md")
        head = self.commit_all("move the parser into docs")
        t = task("T1", base_sha=base, tip_sha=head, review={"sha": head})
        res = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t, revision=head,
                                repo=self.repo)
        self.assertTrue(any("planning-only" in b["reason"] and "src/table_parser.py" in b["reason"]
                            for b in res["blockers"]), res)


class CandidateSelection(tq.TempRepo):
    def test_candidate_without_the_task_still_selects_its_checks(self):
        pol = ci_policy()
        pol["checks"][0]["stage"] = "candidate"
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("task change")
        t = task("T2", base_sha=base, tip_sha=head, review={"sha": head})
        # The candidate is the base: it does not contain the task yet.
        res = q.evaluate_checks(graph(t), pol, resolved_ok(pol), t, revision=base,
                                stage="candidate", repo=self.repo)
        self.assertIn("t", {b["check"] for b in res["blockers"]}, res)


class FakeReviewerDiffs(tq.TempRepo):
    def test_binary_file_in_diff_does_not_crash_the_reviewer(self):
        shutil.copytree(EXAMPLE, self.repo, dirs_exist_ok=True)
        base = self.commit_all("example base")
        write(os.path.join(self.repo, "src", "logo.bin"), b"\xff\xfe\x00\x80binary", mode="wb")
        head = self.commit_all("binary asset")
        out = os.path.join(self.dir, "r.json")
        proc = subprocess.run([sys.executable, os.path.join(self.repo, "fake_reviewer.py"),
                               "--repo", self.repo, "--base", base, "--head", head,
                               "--run-id", "x", "--out", out], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.load(open(out))["verdict"], "pass")


# ----------------------------------------------------------------------
# B2: local evidence must not be trivially wrong
# ----------------------------------------------------------------------

UNIT_ARGV = ["python3", "-m", "unittest", "discover", "-s", "tests"]


def local_policy():
    pol = tq.policy()
    pol["checks"][0]["command"] = list(UNIT_ARGV)
    return pol


class LocalBase(tq.TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = local_policy()
        self.write_policy_file(self.pol)
        write(os.path.join(self.repo, ".gitignore"), "__pycache__/\n*.pyc\n")
        write(os.path.join(self.repo, "tests", "test_ok.py"),
              "import unittest\n\nclass T(unittest.TestCase):\n"
              "    def test_ok(self):\n        self.assertTrue(True)\n")
        self.base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        self.head = self.commit_all("work")
        t2 = task("T2", status="in_progress", base_sha=self.base, tip_sha=self.head,
                  review={"sha": self.head, "verdict": "pass"}, worktree=self.repo)
        t3 = task("T3", status="ready")
        # The plan lives outside the worktree so its lock file cannot dirty it.
        self.plan = write_plan(self.dir, graph(t2, t3))

    def cli(self, *argv):
        return run_cli("--plan", self.plan, "--repo", self.repo, *argv)

    def runv(self, *cmd, check="unit"):
        argv = ["run-verification", "T2", "--criteria", "AC1,AC2",
                "--lock-dir", os.path.join(self.dir, "lock"), "--check-id", check]
        if cmd:
            argv += ["--"] + list(cmd)
        return self.cli(*argv)

    def t2(self):
        _, g = jc.load_plan(self.plan)
        return g, g["tasks"][0]


class RunVerificationArgv(LocalBase):
    def test_argv_differing_from_policy_is_refused(self):
        before = open(self.plan).read()
        code, out = self.runv("python3", "-c", "pass")
        self.assertEqual(code, 1, out)
        self.assertIn("policy", out)
        self.assertEqual(open(self.plan).read(), before)

    def test_omitted_argv_runs_the_policy_argv(self):
        code, out = self.runv()
        self.assertEqual(code, 0, out)
        _, t2 = self.t2()
        self.assertEqual(t2["verifications"][-1]["argv"], UNIT_ARGV)

    def test_recorded_argv_must_equal_policy_argv(self):
        rec = with_sources(cli_run("unit", self.head, self.pol, argv=["python3", "-c", "pass"]),
                           self.repo, self.pol)
        t = task("T2", tip_sha=self.head, base_sha=self.base, verifications=[rec])
        state, reason = q._command_evidence(t, self.pol["checks"][0], self.head,
                                            q.policy_hash(self.pol), rec["sources"])
        self.assertNotEqual(state, "pass", reason)
        self.assertIn("argv", reason)


class RecordReviewBinding(LocalBase):
    def result_file(self, run_id, sha=None, name="r.json", **over):
        rec = review_rec("rev", sha or self.head, self.pol, run_id=run_id, **over)
        rec.pop("policy_sha256")
        rec.pop("policy_version")
        path = os.path.join(self.dir, name)
        with open(path, "w") as handle:
            json.dump(rec, handle)
        return path

    def record(self, run_id, **kw):
        return self.cli("quality", "record-review", "T2", "--result-file",
                        self.result_file(run_id, **kw))

    def test_ambiguous_verdict_leaves_plan_unchanged(self):
        path = Path(self.result_file(make_run(self.repo, head=self.head)))
        path.write_text('{"verdict":"fail",' + path.read_text()[1:])
        before = Path(self.plan).read_bytes()
        code, out = self.cli("quality", "record-review", "T2", "--result-file", str(path))
        self.assertEqual(code, 1, out)
        self.assertIn("ambiguous JSON", out)
        self.assertEqual(Path(self.plan).read_bytes(), before)

    def test_valid_reviewer_run_is_recorded(self):
        code, out = self.record(make_run(self.repo, head=self.head))
        self.assertEqual(code, 0, out)

    def test_builder_run_is_refused(self):
        code, out = self.record(make_run(self.repo, head=self.head, role="builder"))
        self.assertEqual(code, 1, out)
        self.assertIn("reviewer", out)

    def test_run_of_another_task_is_refused(self):
        code, out = self.record(make_run(self.repo, task_id="T3", head=self.head))
        self.assertEqual(code, 1, out)
        self.assertIn("T3", out)

    def test_run_without_the_required_skill_version_is_refused(self):
        code, out = self.record(make_run(self.repo, head=self.head, skill="compat-review"))
        self.assertEqual(code, 1, out)
        self.assertIn("compat-review@1", out)

    def test_run_at_another_head_is_refused(self):
        code, out = self.record(make_run(self.repo, head=self.base))
        self.assertEqual(code, 1, out)
        self.assertIn("head", out)

    def test_unfinished_run_is_refused(self):
        code, out = self.record(make_run(self.repo, head=self.head, finish=False))
        self.assertEqual(code, 1, out)

    def test_run_id_cannot_back_two_reviews(self):
        rid = make_run(self.repo, head=self.head)
        code, out = self.record(rid, verdict="fail")
        self.assertEqual(code, 0, out)
        code, out = self.record(rid)
        self.assertEqual(code, 1, out)
        self.assertIn("already", out)

    def _hand_edited(self, reviews):
        g, t2 = self.t2()
        t2["verifications"] = [with_sources(cli_run("unit", self.head, self.pol, argv=UNIT_ARGV),
                                            self.repo, self.pol)]
        t2["quality_reviews"] = [with_sources(r, self.repo, self.pol) for r in reviews]
        return g, t2

    def test_hand_edited_review_fails_every_gated_transition(self):
        forged = review_rec("rev", self.head, self.pol, run_id="T2-reviewer-a1-0badc0de")
        g, t2 = self._hand_edited([forged])
        errors = jc.quality_transition_errors(g, t2, self.repo, self.head, "task")
        self.assertTrue(any("rev" in e and "run" in e for e in errors), errors)
        write_plan(self.dir, g)
        code, out = self.cli("quality", "gate", "--task", "T2", "--json")
        self.assertEqual(code, 1, out)
        self.assertIn("rev", {b["check"] for b in json.loads(out)["blockers"]})

    def test_hand_edited_verdict_reusing_a_run_id_fails(self):
        rid = make_run(self.repo, head=self.head)
        g, t2 = self._hand_edited([review_rec("rev", self.head, self.pol, run_id=rid,
                                              verdict="fail"),
                                   review_rec("rev", self.head, self.pol, run_id=rid)])
        errors = jc.quality_transition_errors(g, t2, self.repo, self.head, "task")
        self.assertTrue(any("rev" in e for e in errors), errors)


class ReviewRunExitCode(unittest.TestCase):
    """An exited reviewer run with a non-zero exit code is not evidence:
    status alone must not pass either the local or the CI verification."""

    def _run(self, **kw):
        run = {"role": "reviewer", "task": "T2", "status": "exited", "exit_code": 0,
               "skills_declared": ["compat-review@1"], "head_sha": SHA_A}
        run.update(kw)
        return run

    def test_local_review_requires_exit_code_zero(self):
        record = {"run_id": "r1", "sha": SHA_A}
        check = {"skill": "compat-review@1"}
        self.assertIsNone(q.review_run_problem(record, "T2", check, self._run()))
        for bad in ({"exit_code": 3}, {"exit_code": 1}, {"exit_code": None}):
            problem = q.review_run_problem(record, "T2", check, self._run(**bad))
            self.assertIsNotNone(problem, bad)
            self.assertIn("exit", problem)

    def test_ci_review_requires_exit_code_zero(self):
        pol = ci_policy()
        sources = {"README.md": "x"}
        rec = review_rec("rev", SHA_A, pol, run_id="r1", base_sha="b" * 40,
                         sources=sources)
        check = {"id": "rev", "skill": "compat-review@1", "runner": "runner-a"}
        ctx = {"head": SHA_A, "base": "b" * 40, "policy_sha": q.policy_hash(pol),
               "sources": sources}
        self.assertEqual(q._ci_review_problems(check, rec, ctx, self._run()), [])
        for bad in ({"exit_code": 3}, {"exit_code": 1}, {"exit_code": None}):
            why = q._ci_review_problems(check, rec, ctx, self._run(**bad))
            self.assertTrue(any("exit" in w for w in why), (bad, why))


# ----------------------------------------------------------------------
# B3: reruns run PR-controlled code; protected paths need a review
# ----------------------------------------------------------------------

class ProtectedPaths(tq.CiBase):
    def _base_policy(self, review_globs):
        pol = ci_policy(protected_paths=["tests/**", "unittest/**"])
        pol["checks"][1]["applies_to"] = {"globs": review_globs}
        self.write_policy_file(pol)
        self.pol = pol
        self.base = self.commit_all("protected paths")

    def test_protected_path_change_without_covering_review_blocks(self):
        self._base_policy(["src/**"])
        self.change("tests/test_x.py", "import unittest\n")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("touches protected path tests/test_x.py", self.reasons(out))

    def test_protected_path_change_with_covering_passing_review_passes(self):
        self._base_policy(["src/**", "tests/**"])
        head = self.change("tests/test_x.py", "import unittest\n")
        code, out = self.bind(head)
        self.assertEqual(code, 0, out)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 0, out)

    def test_dropping_a_protected_path_is_weakening(self):
        base = ci_policy(protected_paths=["tests/**", "unittest/**"])
        head = ci_policy(protected_paths=["tests/**"])
        reasons = " ".join(b["reason"] for b in q.weakening_blockers(base, head))
        self.assertIn("protected_paths", reasons)


class ProtectedPathForms(tq.CiBase):
    """Protected paths take the same glob forms as applies_to: ``dir``,
    ``dir/`` and ``dir/**`` all cover the files below the directory."""

    def _base_policy(self, protected):
        pol = ci_policy(protected_paths=protected)
        pol["checks"][1]["applies_to"] = {"globs": ["src/**"]}
        self.write_policy_file(pol)
        self.base = self.commit_all("protected path form")

    def test_dir_with_trailing_slash_blocks_unreviewed_change(self):
        self._base_policy(["tests/"])
        self.change("tests/test_x.py", "import unittest\n")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("touches protected path tests/test_x.py", self.reasons(out))

    def test_bare_dir_blocks_unreviewed_change(self):
        self._base_policy(["tests"])
        self.change("tests/test_x.py", "import unittest\n")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("touches protected path tests/test_x.py", self.reasons(out))

    def test_bare_package_name_blocks_shadowing_module(self):
        self._base_policy(["unittest"])
        self.change("unittest/__main__.py", "raise SystemExit(0)\n")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("touches protected path unittest/__main__.py", self.reasons(out))


class PathGlobForms(unittest.TestCase):
    """_path_matches (protected and planning paths) uses applies_to's glob rules."""

    def test_dir_forms_cover_files_below_the_dir(self):
        for pattern in ("tests", "tests/", "/tests/", "tests/**"):
            with self.subTest(pattern=pattern):
                self.assertTrue(q._path_matches("tests/test_x.py", [pattern]))
        for pattern in ("unittest", "unittest/", "unittest/**"):
            with self.subTest(pattern=pattern):
                self.assertTrue(q._path_matches("unittest/__main__.py", [pattern]))

    def test_dir_forms_do_not_match_a_sibling_with_a_longer_name(self):
        for pattern in ("tests", "tests/", "tests/**"):
            with self.subTest(pattern=pattern):
                self.assertFalse(q._path_matches("tests_extra/x.py", [pattern]))
                self.assertFalse(q._path_matches("testsuite.py", [pattern]))

    def test_planning_paths_use_the_same_forms(self):
        pol = {"authorization": {"planning_paths": ["notes"]}}
        self.assertTrue(q._path_matches("notes/todo.txt", q.planning_paths(pol)))
        self.assertFalse(q._path_matches("notesx/todo.txt", q.planning_paths(pol)))


class ExampleCi(tq.TempRepo):
    """The example policy under the CI gate (review rounds' repros)."""

    def setUp(self):
        super().setUp()
        shutil.copytree(EXAMPLE, self.repo, dirs_exist_ok=True)
        for junk in ("src/__pycache__", "tests/__pycache__"):
            shutil.rmtree(os.path.join(self.repo, junk), ignore_errors=True)
        self.base = self.commit_all("example base")
        self.evidence = os.path.join(self.dir, "evidence")
        os.makedirs(self.evidence)
        self.plan = os.path.join(self.repo, "PLAN.md")

    def gate(self, *extra):
        return run_cli("--plan", self.plan, "quality", "gate", "--ci", "--json",
                       "--base", self.base, "--evidence-dir", self.evidence, *extra)

    def test_shadowed_unittest_module_cannot_pass_the_rerun(self):
        write(os.path.join(self.repo, "unittest", "__init__.py"), "")
        write(os.path.join(self.repo, "unittest", "__main__.py"), "import sys\nsys.exit(0)\n")
        path = os.path.join(self.repo, "src", "mdtable.py")
        body = open(path).read()
        self.assertIn("if in_fence or \"|\" not in line:", body)
        write(path, body.replace("if in_fence or \"|\" not in line:", "if \"|\" not in line:"))
        head = self.commit_all("break AC1 behind a shadowed unittest")
        result = os.path.join(self.dir, "r.json")
        subprocess.run([sys.executable, os.path.join(self.repo, "fake_reviewer.py"),
                        "--repo", self.repo, "--base", self.base, "--head", head,
                        "--run-id", "ci-review-1", "--out", result],
                       capture_output=True, text=True, check=True)
        code, out = run_cli("--plan", self.plan, "quality", "bind-evidence", "--result-file",
                            result, "--base", self.base, "--out-dir", self.evidence)
        self.assertEqual(code, 0, out)
        os.chmod(self.evidence, 0o555)
        self.addCleanup(os.chmod, self.evidence, 0o755)
        if os.access(self.evidence, os.W_OK):
            self.skipTest("cannot make the evidence dir read-only here (root?)")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        failed = {b["check"] for b in json.loads(out)["blockers"] if b["kind"] == "command"}
        self.assertIn("parser-tests", failed, out)

    def test_docs_only_change_proceeds(self):
        write(os.path.join(self.repo, "docs", "usage.md"), "Run the formatter on a file.\n")
        self.commit_all("document the command")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 0, out)

    def test_policy_sources_exist_in_the_example(self):
        pol = json.load(open(os.path.join(EXAMPLE, ".jstack", "quality.json")))
        for path in q.source_paths(pol):
            self.assertTrue(os.path.isfile(os.path.join(EXAMPLE, path)), path)

    def test_brief_names_sources_with_revision_and_hash(self):
        res = q.resolve_policy(self.repo)
        _, g = jc.load_plan(self.plan)
        t2 = next(t for t in g["tasks"] if t["id"] == "T2")
        text = "\n".join(q.brief_lines(g, res["policy"], t2, repo=self.repo))
        hashes = q.source_hashes(self.repo, res["policy"], self.base)
        for path in ("REQUIREMENTS.md", "docs/architecture.md"):
            self.assertIn("%s @ %s sha256 %s" % (path, self.base, hashes[path]), text)


# ----------------------------------------------------------------------
# Minor items 4, 5, 6, 8
# ----------------------------------------------------------------------

class CiTrust(tq.CiBase):
    def test_conflicting_mandatory_flags_cannot_make_review_advisory(self):
        path = Path(self.repo, q.POLICY_REL_PATH)
        review = json.dumps(self.pol["checks"][1])
        ambiguous = review[:-1] + ', "mandatory": false}'
        path.write_text(json.dumps(self.pol).replace(review, ambiguous))
        self.base = self.commit_all("conflicting mandatory flags")
        self.change("src/new.py")
        for options in ({"policy_arg": str(path)}, {}, {"base_sha": self.base}):
            with self.subTest(options=options):
                result = q.resolve_policy(self.repo, environ={}, **options)
                self.assertEqual(result["state"], "invalid")
                self.assertIn("ambiguous JSON", " ".join(result["errors"]))
                self.assertIsNone(result["hash"])
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("invalid policy at trusted base", self.reasons(out))

    def test_binding_and_gate_refuse_repeated_verdict(self):
        head = self.change("src/new.py")
        code, out = self.bind(head)
        self.assertEqual(code, 0, out)
        path, = Path(self.evidence).glob("*.json")
        original = path.read_text()
        path.write_text('{"verdict":"fail",' + original[1:])
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("no review evidence", self.reasons(out))
        self.assertTrue(any(a["kind"] == "evidence" and "ambiguous JSON" in a["reason"]
                            for a in json.loads(out)["advisory"]), out)

        path.unlink()
        source = Path(self.dir, "result.json")
        source.write_text('{"verdict":"fail",' + source.read_text()[1:])
        code, out = run_cli("--plan", self.plan, "quality", "bind-evidence",
                            "--result-file", str(source), "--base", self.base,
                            "--out-dir", self.evidence)
        self.assertEqual(code, 1, out)
        self.assertIn("ambiguous JSON", out)
        self.assertEqual(list(Path(self.evidence).iterdir()), [])


    def test_authorization_ignores_tasks_added_by_the_pr_plan(self):
        pol = ci_policy(authorization={"default_scope": "planning",
                                       "tasks": {"T9": "implementation"}}, checks=[])
        self.write_policy_file(pol)
        self.base = self.commit_all("planning by default")
        _, g = jc.load_plan(self.plan)
        g["tasks"] = [task("T9")]
        write_plan(self.repo, g)
        self.change("src/new.py")
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("planning-only authorization", self.reasons(out))

    def test_combined_mode_refuses_a_writable_evidence_dir(self):
        self.change("src/new.py")
        code, out = self.gate(readonly=False)
        self.assertEqual(code, 2, out)
        self.assertIn("writable", json.loads(out)["error"])

    def test_dirty_work_tree_is_refused_before_anything_runs(self):
        marker = os.path.join(self.dir, "ran.txt")
        self._policy_with_command([sys.executable, "-c", "open(%r, 'w').write('x')" % marker])
        self.change("src/new.py")
        write(os.path.join(self.repo, "src", "untracked.py"), "z = 1\n")
        code, out = self.gate("--rerun-only", evidence=False)
        self.assertEqual(code, 2, out)
        self.assertIn("dirty", json.loads(out)["error"])
        self.assertFalse(os.path.exists(marker))

    def _bind_with_findings(self, verdict, findings):
        head = self.change("src/new.py")
        code, out = self.bind(head, verdict=verdict, findings=findings)
        return code, out

    def test_major_finding_with_pass_verdict_fails(self):
        self._bind_with_findings("pass", [{"id": "F1", "criterion": "AC1", "severity": "major",
                                           "message": "second parser"}])
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("rev", {b["check"] for b in json.loads(out)["blockers"]})

    def test_unknown_severity_in_evidence_fails_closed(self):
        finding = {"id": "F1", "criterion": "AC1", "severity": "catastrophic", "message": "x"}
        self.assertTrue(any("severity" in e for e in q.validate_review_result(
            review_rec("rev", SHA_A, self.pol, findings=[finding]))))
        head = self.change("src/new.py")
        rec = review_rec("rev", head, self.pol, findings=[finding])
        rec.update(base_sha=self.base, head_sha=head, sources=q.source_hashes(self.repo, self.pol, head))
        with open(os.path.join(self.evidence, "hand.json"), "w") as handle:
            json.dump(rec, handle)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("rev", {b["check"] for b in json.loads(out)["blockers"]})


# ----------------------------------------------------------------------
# Item 7: every answer path binds task and policy context
# ----------------------------------------------------------------------

class AnswerBinding(tq.TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = tq.policy()
        self.write_policy_file(self.pol)
        self.base = self.commit_all("base")
        t2 = task("T2", blocked_by=["Q1"], status="blocked")
        self.plan = write_plan(self.repo, graph(t2, questions=[
            {"id": "Q1", "answered": False, "required": True, "text": "Preserve cell spaces?"}]))

    def cli(self, *argv):
        return run_cli("--plan", self.plan, *argv)

    def question(self):
        _, g = jc.load_plan(self.plan)
        return g["questions"][0]

    def test_preflight_answer_binds_task_and_policy_context(self):
        code, out = self.cli("quality", "preflight", "--answer", "Q1=preserve them")
        self.assertEqual(code, 0, out)
        entry = self.question()
        self.assertEqual(entry.get("task"), "T2")
        self.assertTrue(entry.get("task_context_sha256"))
        self.assertTrue(entry.get("context_sha256"))

    def test_policy_change_reopens_the_answer_for_ready_and_transition(self):
        code, out = self.cli("quality", "answer", "Q1", "--text", "preserve them")
        self.assertEqual(code, 0, out)
        code, out = self.cli("ready")
        self.assertIn("T2", out.split())
        pol = tq.policy()
        pol["checks"][0]["criteria"] = ["AC1", "AC2", "AC3"]
        self.write_policy_file(pol)
        code, out = self.cli("ready")
        self.assertNotIn("T2", out.split(), out)
        code, out = self.cli("transition", "T2", "ready")
        self.assertEqual(code, 1, out)
        self.assertIn("Q1", out)


# ----------------------------------------------------------------------
# Spec item 2: a check added for a run can be proposed as policy
# ----------------------------------------------------------------------

class ProposePolicy(tq.TempRepo):
    def setUp(self):
        super().setUp()
        self.pol = tq.policy()
        self.policy_path = self.write_policy_file(self.pol)
        self.base = self.commit_all("base")
        self.plan = write_plan(self.repo, graph(task("T2")))

    def cli(self, *argv):
        try:
            return run_cli("--plan", self.plan, *argv)
        except SystemExit as exc:  # argparse refusal
            return exc.code, ""

    def test_propose_policy_writes_a_proposal_and_never_the_policy(self):
        before = open(self.policy_path).read()
        code, out = self.cli("quality", "add-run-check", "T2", "--id", "lint", "--kind",
                             "command", "--mandatory", "--criteria", "AC1", "--command",
                             "python3 -m compileall -q src", "--propose-policy")
        self.assertEqual(code, 0, out)
        self.assertEqual(open(self.policy_path).read(), before)
        proposal = json.load(open(os.path.join(self.repo, ".jstack", "quality.proposed.json")))
        self.assertEqual([p["check"]["id"] for p in proposal["proposals"]], ["lint"])
        _, g = jc.load_plan(self.plan)
        self.assertFalse(g["tasks"][0].get("run_checks"))
        self.assertNotIn("lint", [c["id"] for c in q.resolve_policy(self.repo)["policy"]["checks"]])
        code, out = self.cli("quality", "preflight")
        self.assertIn("proposal lint", out)
        code, out = self.cli("quality", "preflight", "--json")
        self.assertEqual([p["check"]["id"] for p in json.loads(out)["proposals"]], ["lint"])


# ----------------------------------------------------------------------
# Release-review findings: dash revisions, snapshot status, split CI
# modes, registry-backed CI reviews, bind-evidence traversal, later
# command passes, protected-path coverage, planning guard, --task in CI
# ----------------------------------------------------------------------

class DashLeadingDiff(tq.TempRepo):
    def test_dash_leading_revisions_are_rejected_and_write_nothing(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        self.commit_all("base")
        target = os.path.join(self.dir, "pwned.txt")
        self.assertIsNone(q.diff_files(self.repo, "--output=" + target, "HEAD"))
        self.assertIsNone(q.diff_files(self.repo, "HEAD", "--output=" + target))
        self.assertIsNone(q.diff_files(self.repo, "-h", "HEAD"))
        self.assertFalse(os.path.exists(target))


class WorkspaceSnapshotStatus(tq.TempRepo):
    def test_untracked_files_are_part_of_the_snapshot(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = q.workspace_snapshot(self.repo, base)
        write(os.path.join(self.repo, "conftest.py"), "import evil\n")
        dirty = q.workspace_snapshot(self.repo, base)
        self.assertIn("conftest.py", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])

    def test_pycache_artifacts_do_not_change_the_snapshot_status(self):
        # Untracked __pycache__ contents are interpreter noise: a test rerun
        # creating them must not read as tamper, while a planted
        # conftest.py, a loose sourceless .pyc, or a modified tracked file
        # still shows.
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = q.workspace_snapshot(self.repo, base)
        write(os.path.join(self.repo, "src", "__pycache__", "a.cpython-312.pyc"), b"\x00", "wb")
        write(os.path.join(self.repo, "src", "__pycache__", "b.pyc"), b"\x00", "wb")
        write(os.path.join(self.repo, "src", "__pycache__", "c.pyo"), b"\x00", "wb")
        write(os.path.join(self.repo, "loose.pyc"), b"\x00", "wb")
        dirty = q.workspace_snapshot(self.repo, base)
        # A legacy sourceless .pyc outside __pycache__ is plantable
        # bytecode (it executes directly), so it must stay visible.
        self.assertIn("loose.pyc", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])
        write(os.path.join(self.repo, "conftest.py"), "import evil\n")
        write(os.path.join(self.repo, "a.txt"), "tampered\n")
        dirty = q.workspace_snapshot(self.repo, base)
        self.assertIn("conftest.py", dirty["status"])
        self.assertIn("a.txt", dirty["status"])
        self.assertNotIn("__pycache__", dirty["status"])

    def test_pycache_plant_during_rerun_is_not_tamper(self):
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("work")

        def plant_bytecode(repo, commands):
            write(os.path.join(repo, "src", "__pycache__", "a.cpython-312.pyc"), b"\x00", "wb")
            return []

        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  rerun_fn=plant_bytecode)
        self.assertTrue(gate["ok"], gate)

    def test_modified_tracked_file_during_rerun_is_tamper(self):
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("work")

        def modify_tracked(repo, commands):
            write(os.path.join(repo, "src", "a.py"), "a = 2\n")
            return []

        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  rerun_fn=modify_tracked)
        self.assertFalse(gate["ok"])
        self.assertTrue(any(b["kind"] == "tamper" and "status" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_untracked_plant_during_rerun_is_tamper(self):
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("work")

        def plant(repo, commands):
            write(os.path.join(repo, "conftest.py"), "import evil\n")
            return []

        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  rerun_fn=plant)
        self.assertFalse(gate["ok"])
        self.assertTrue(any(b["kind"] == "tamper" and "status" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_modified_tracked_pyc_during_rerun_is_tamper(self):
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        write(os.path.join(self.repo, "src", "tracked.pyc"), b"\x00orig", "wb")
        head = self.commit_all("work")

        def tamper(repo, commands):
            write(os.path.join(repo, "src", "tracked.pyc"), b"\x01tampered", "wb")
            return []

        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  rerun_fn=tamper)
        self.assertFalse(gate["ok"], gate)
        self.assertTrue(any(b["kind"] == "tamper" and "status" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_staged_rename_py_to_pyc_during_rerun_is_tamper(self):
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("work")

        def rename(repo, commands):
            git(repo, "mv", "src/a.py", "src/a.pyc")
            return []

        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  rerun_fn=rename)
        self.assertFalse(gate["ok"], gate)
        self.assertTrue(any(b["kind"] == "tamper" and "status" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_untracked_loose_pyc_outside_pycache_stays_in_snapshot(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = q.workspace_snapshot(self.repo, base)
        write(os.path.join(self.repo, "src", "legacy.pyc"), b"\x00", "wb")
        dirty = q.workspace_snapshot(self.repo, base)
        self.assertIn("legacy.pyc", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])

    def test_tracked_pycache_file_stays_in_snapshot(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        write(os.path.join(self.repo, "src", "__pycache__", "a.cpython-312.pyc"),
              b"\x00orig", "wb")
        base = self.commit_all("base")
        clean = q.workspace_snapshot(self.repo, base)
        write(os.path.join(self.repo, "src", "__pycache__", "a.cpython-312.pyc"),
              b"\x01tampered", "wb")
        dirty = q.workspace_snapshot(self.repo, base)
        self.assertIn("__pycache__", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])

    def test_untracked_arrow_pycache_name_stays_in_snapshot(self):
        # A single path component spelled "dir -> __pycache__" is not a
        # __pycache__ component; the old " -> " line parsing dropped it.
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = q.workspace_snapshot(self.repo, base)
        write(os.path.join(self.repo, "dir -> __pycache__", "evil.py"), "import evil\n")
        dirty = q.workspace_snapshot(self.repo, base)
        self.assertIn("evil.py", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])

    def test_pycache_noise_from_passing_rerun_does_not_trip(self):
        noise = ("import os, sys; os.makedirs('src/__pycache__', exist_ok=True); "
                 "open(os.path.join('src/__pycache__', 'noise.' + "
                 "sys.implementation.cache_tag + '.pyc'), 'wb').write(b'x')")
        pol = ci_policy(checks=[
            {"id": "t", "kind": "command", "mandatory": True, "stage": "task",
             "criteria": ["AC1"], "command": [sys.executable, "-c", noise],
             "applies_to": {"globs": ["src/**"]}}])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a.py"), "a = 1\n")
        head = self.commit_all("work")
        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head)
        self.assertTrue(gate["ok"], gate)


class PlanningMixedGraph(tq.TempRepo):
    def test_any_planning_base_task_constrains_the_combined_diff(self):
        pol = ci_policy(authorization={"tasks": {"PLAN": "planning",
                                                 "IMPL": "implementation"}},
                        checks=[])
        self.write_policy_file(pol)
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "new.py"), "x = 1\n")
        head = self.commit_all("work")
        res = resolved_ok(pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                  base_graph=graph(task("PLAN"), task("IMPL")),
                                  rerun_mode="none", rerun_fn=lambda *_: [])
        self.assertFalse(gate["ok"])
        self.assertTrue(any("planning-only" in b["reason"] and "src/new.py" in b["reason"]
                            for b in gate["blockers"]), gate)


class SplitCiModes(tq.CiBase):
    def test_rerun_mode_is_recorded_and_stated_in_text(self):
        head = self.change("src/new.py")
        self.bind(head)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["rerun_mode"], "none")
        argv = ["--plan", self.plan, "quality", "gate", "--ci", "--base", self.base,
                "--evidence-dir", self.evidence, "--no-rerun"]
        code, out = run_cli(*argv)
        self.assertEqual(code, 0, out)
        self.assertIn("partial: --no-rerun", out.splitlines()[0])
        self.assertIn("delegated to the --rerun-only job", out.splitlines()[0])
        code, out = self.gate("--rerun-only", evidence=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["rerun_mode"], "only")
        argv = ["--plan", self.plan, "quality", "gate", "--ci", "--base", self.base,
                "--rerun-only"]
        code, out = run_cli(*argv)
        self.assertEqual(code, 0, out)
        self.assertIn("partial: --rerun-only", out.splitlines()[0])


class CiReviewRegistry(tq.CiBase):
    def test_fabricated_run_id_fails_closed_with_reason(self):
        head = self.change("src/new.py")
        code, out = self.bind(head, run_id="fabricated-run-1")
        self.assertEqual(code, 0, out)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("not a registered run", self.reasons(out))


class BindEvidenceTraversal(tq.CiBase):
    def test_check_id_with_traversal_is_rejected(self):
        head = self.change("src/new.py")
        code, out = self.bind(head, check_id="../evil")
        self.assertEqual(code, 1, out)
        self.assertIn("safe file name", out)
        escaped = os.path.join(os.path.dirname(self.evidence),
                               "evil-%s.json" % head[:12])
        self.assertFalse(os.path.exists(escaped))


class LaterCommandPass(unittest.TestCase):
    def test_later_pass_covering_criteria_wins_over_earlier_miss(self):
        check = {"id": "unit", "kind": "command", "mandatory": True, "stage": "task",
                 "criteria": ["AC1", "AC2"], "command": ["python3", "-m", "unittest"]}
        pol = {"version": 1, "checks": [check]}
        early = cli_run("unit", SHA_A, pol, criteria=["AC1"])
        late = cli_run("unit", SHA_A, pol, criteria=["AC1", "AC2"])
        state, reason = q._command_evidence(
            task("T", verifications=[early, late]), check, SHA_A, q.policy_hash(pol))
        self.assertEqual((state, reason), ("pass", ""))
        state, reason = q._command_evidence(
            task("T", verifications=[early]), check, SHA_A, q.policy_hash(pol))
        self.assertNotEqual(state, "pass")
        self.assertIn("AC2", reason)


class ProtectedTasksSelector(tq.CiBase):
    def test_tasks_only_review_does_not_cover_protected_path(self):
        pol = ci_policy(protected_paths=["tests/**", "unittest/**"])
        pol["checks"][1]["applies_to"] = {"tasks": ["T2"]}
        self.write_policy_file(pol)
        self.pol = pol
        self.base = self.commit_all("protected paths")
        head = self.change("tests/test_x.py", "import unittest\n")
        code, out = self.bind(head)
        self.assertEqual(code, 0, out)
        code, out = self.gate("--no-rerun")
        self.assertEqual(code, 1, out)
        self.assertIn("touches protected path tests/test_x.py", self.reasons(out))


class TaskInCiMode(tq.CiBase):
    def test_task_filter_is_a_usage_error_in_ci_mode(self):
        self.change("src/new.py")
        code, out = run_cli("--plan", self.plan, "quality", "gate", "--ci", "--json",
                            "--base", self.base, "--task", "T2", "--no-rerun")
        self.assertEqual(code, 2, out)
        self.assertIn("--task", json.loads(out)["error"])

    def test_evaluate_ci_gate_blocks_on_task_id(self):
        head = self.change("src/new.py")
        res = resolved_ok(self.pol)
        gate = q.evaluate_ci_gate(graph(), res, res, self.repo, self.base, head,
                                  task_id="T2", rerun_mode="none",
                                  rerun_fn=lambda *_: [])
        self.assertTrue(any("--task" in b["reason"] for b in gate["blockers"]), gate)


class SkillAttestationClaims(unittest.TestCase):
    def test_skill_doc_does_not_overclaim_local_review_backing(self):
        text = Path(tq.SKILL, "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("does not prove that an", text)
        self.assertIn("never proof of an", text)
        self.assertNotIn("backed by its reviewer run", text)


if __name__ == "__main__":
    unittest.main()
