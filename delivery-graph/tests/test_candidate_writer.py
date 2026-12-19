"""One fictional three-branch project, using real Git and the public CLI."""
import json
import os
import time
from pathlib import Path
import sys
import unittest
from unittest import mock

from test_quality import TempRepo, git, graph, jc, q, run_cli, task, write_plan
from test_quality_candidate import commit_on
import cockpit


class CandidateWriter(TempRepo):
    def setUp(self):
        super().setUp()
        self.plan = Path(self.dir, "PLAN.md")
        self.marker = Path(self.dir, "runs")
        self.policy = {"version": 1, "checks": [
            {"id": "suite", "kind": "command", "stage": "candidate", "mandatory": True,
             "criteria": ["AC1"], "command": [sys.executable, "-I", "suite.py"]},
            {"id": "local", "kind": "command", "stage": "task", "mandatory": False,
             "criteria": ["AC1"], "command": ["true"]}]}
        self.write_policy_file(self.policy)
        Path(self.repo, "suite.py").write_text(
            "from pathlib import Path\n"
            "for n in range(1,4): assert Path('T'+str(n)).exists()\n"
            "with Path(%r).open('a') as f: f.write('x')\n"
            "if Path(%r).exists(): raise SystemExit(1)\n" %
            (str(self.marker), str(Path(self.dir, "fail"))))
        self.base = self.commit_all("base")
        tasks = []
        for name in ("T1", "T2", "T3"):
            git(self.repo, "checkout", "-qb", name, self.base)
            Path(self.repo, name).write_text(name)
            tip = self.commit_all(name)
            tasks.append(task(name, scope=[name], branch=name, base_sha=self.base,
                              status="integrated", tip_sha=tip, acceptance_criteria=["AC1"]))
        git(self.repo, "checkout", "-qb", "int", self.base)
        for t in tasks:
            git(self.repo, "merge", "--no-ff", "-m", "combine", t["id"])
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.g = graph(*tasks, candidate_sha=self.sha, integration_branch="int")
        self.save()

    def save(self):
        write_plan(self.dir, self.g)

    def cli(self, *args):
        return run_cli("--repo", self.repo, "--plan", str(self.plan), *args)

    def verify(self, *args, check="suite"):
        return self.cli("run-verification", "--candidate", "--check-id", check,
                        "--lock-dir", self.dir, *args)

    def read(self):
        return jc.load_plan(str(self.plan))[1]

    def refuse(self, *args, check="suite"):
        before = self.plan.read_bytes()
        code, out = self.verify(*args, check=check)
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertFalse(self.marker.exists())
        return out

    def snapshot(self):
        return cockpit.collect_snapshot(str(self.plan), repo=self.repo, home=self.dir)["quality"]

    def test_linked_checkout_selected_and_enforcer_record_reused(self):
        self.policy["checks"][0].update(command=[sys.executable, "-c", "raise SystemExit(4)"],
                                         result={"exit_codes": {"4": "pass"}})
        self.write_policy_file(self.policy)
        self.g["candidate_sha"] = self.commit_all("mapped exit")
        self.save()
        path = str(Path(self.dir, "linked checkout"))
        git(self.repo, "worktree", "add", "--detach", path, "HEAD")
        Path(self.repo, "untracked").touch()
        _, data = self.cli("quality", "next", "--json")
        argv = json.loads(data)["tasks"][0]["actions"][0]["argv"]
        self.assertIn(str(Path(path).resolve()), argv)
        code, out = self.verify("--candidate-worktree", path)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli("validate")[0], 0)
        self.assertEqual(self.cli("quality", "next")[0], 0)

    def test_bound_shared_run_matches_each_covered_task(self):
        command = [sys.executable, "-I", "-c",
                   "import os,json; print(json.dumps(dict(verdict='PASS',blockers=[],"
                   "invocation=json.loads(os.environ['JSTACK_INVOCATION']),"
                   "assessments=[dict(rule='C1',status='pass')])))"]
        self.policy["checks"][0].update(
            command=command,
            result=dict(format="json", require_pass=True, require=["C1"], bind_run=True))
        self.write_policy_file(self.policy)
        self.g["candidate_sha"] = self.commit_all("bound check")
        self.save()
        self.assertEqual(0, self.verify()[0])
        self.assertEqual(0, self.cli("quality", "next")[0])
        self.assertEqual(0, self.verify("--again")[0])
        self.g = self.read()
        first, second = self.g["candidate_verifications"]
        self.assertNotEqual(first["invocation_id"], second["invocation_id"])
        second["enforcer"]["invocation"] = first["enforcer"]["invocation"]
        self.save()
        self.assertEqual(1, self.cli("quality", "next")[0])

    def test_strict_shared_pass_must_match_its_output(self):
        report = {"verdict": "PASS", "blockers": [],
                  "assessments": [{"rule": "C1", "status": "pass"}]}
        self.policy["checks"][0].update(
            command=[sys.executable, "-c", "print(%r)" % json.dumps(report)],
            result={"require_pass": True, "format": "json", "require": ["C1"]})
        self.write_policy_file(self.policy)
        self.g["candidate_sha"] = self.commit_all("strict check")
        self.save()
        self.assertEqual(0, self.verify()[0])
        self.assertEqual(0, self.cli("quality", "next")[0])
        self.assertIn("already verified", self.verify()[1])
        self.assertEqual(0, self.verify("--again")[0])
        self.g = self.read()
        records = self.g["candidate_verifications"]
        self.assertEqual(2, len(records))
        records[-1]["output_sha256"] = "0" * 64
        self.save()
        self.assertEqual(1, self.cli("quality", "next")[0])
        for item in self.g["tasks"]:
            self.assertEqual(set(), q.shared_pass_criteria(
                self.g, item, self.g["candidate_sha"], self.repo))
        code, out = self.verify()
        self.assertEqual(0, code, out)
        self.assertNotIn("already verified", out)
        self.assertEqual(3, len(self.read()["candidate_verifications"]))
        self.assertEqual(0, self.cli("quality", "next")[0])

    def test_parallel_branches_to_one_run_then_one_repair(self):
        code, out = self.cli("quality", "next", "--json")
        self.assertEqual(code, 1, out)
        actions = [e["actions"][0] for e in json.loads(out)["tasks"]]
        self.assertEqual(len({a["command"] for a in actions}), 1)
        argv = actions[0]["argv"]
        self.assertIn("--candidate", argv)
        # Execute exactly the suggested argv. The plan is outside the repo.
        with mock.patch.dict(os.environ, JSTACK_LOCK_DIR=self.dir):
            code, out = run_cli(*argv[1:])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.marker.read_text(), "x")
        self.assertEqual(self.cli("quality", "next")[0], 0)
        for t in self.read()["tasks"]:
            self.assertFalse(t["verifications"])
            code, out = self.cli("transition", t["id"], "verified")
            self.assertEqual(code, 0, out)
        self.g = self.read()
        self.assertTrue(self.snapshot()["candidate"]["pass"])
        self.g["tasks"][1]["tip_sha"] = commit_on(self.repo, self.base, "repair")
        self.save()
        view = self.snapshot()
        states = {k: next(c["state"] for c in v["checks"] if c["check"] == "suite")
                  for k, v in view["tasks"].items()}
        self.assertEqual(states, {"T1": "pass", "T2": "stale", "T3": "pass"})
        self.assertIn("T2=stale", self.cli("status")[1])

    def test_idempotence_and_again(self):
        self.assertEqual(self.verify()[0], 0)
        before = self.plan.read_bytes()
        self.assertIn("already verified", self.verify()[1])
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.verify("--again")[0], 0)
        self.assertEqual(self.marker.read_text(), "xx")
        self.assertEqual([r["id"] for r in self.read()["candidate_verifications"]], ["cv-1", "cv-2"])

    def test_all_tips_and_review_even_when_narrowed(self):
        other = commit_on(self.repo, self.base, "other")
        self.g["tasks"][0]["tip_sha"] = None
        self.g["tasks"][1]["tip_sha"] = other
        self.g["tasks"][1]["review"] = {"sha": other, "result": "pass"}
        self.save()
        out = self.refuse("--tasks", "T3")
        for term in ("T1", "T2", "reviewed SHA"):
            self.assertIn(term, out)

    def test_refusals(self):
        self.assertIn("candidate-stage", self.refuse(check="local"))
        self.refuse("--tasks", "T4")
        self.refuse("--tasks", "T1", "--covers", "T2=AC1")
        self.refuse("--covers", "T1=AC2")
        self.refuse("--candidate-worktree", "")
        self.g["integration_branch"] = "main"
        self.save()
        self.assertIn("integration branch", self.refuse())
        git(self.repo, "checkout", "--detach", self.base)
        out = self.refuse()
        self.assertIn("integration branch", out)
        self.assertIn("worktree HEAD", out)

    def test_latest_failure_blocks_then_retry_recovers(self):
        self.assertEqual(self.verify()[0], 0)
        fail = Path(self.dir, "fail")
        fail.touch()
        self.assertEqual(self.verify("--again")[0], 1)
        for t in self.g["tasks"]:
            code, out = self.cli("transition", t["id"], "verified")
            self.assertEqual(code, 1)
            self.assertIn("cv-2", out)
        fail.unlink()
        self.assertEqual(self.verify()[0], 0)
        self.assertEqual(self.marker.read_text(), "xxx")
        self.assertEqual(self.cli("quality", "next")[0], 0)

    def test_advance_runs_the_combined_check_once(self):
        with mock.patch.dict(os.environ, CI="", JSTACK_LOCK_DIR=self.dir):
            code, out = self.cli("quality", "advance", "--run-checks", "--max-steps", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.marker.read_text(), "x")
        self.assertEqual(len(self.read()["candidate_verifications"]), 1)

    def test_invalid_cli_combinations(self):
        before = self.plan.read_bytes()
        for flags in ([], ["T1", "--candidate"], ["--candidate"], ["T1", "--again"],
                      ["--candidate", "--check-id", "suite", "--", "true"]):
            code, out = self.cli("run-verification", *flags, "--lock-dir", self.dir)
            self.assertNotEqual(code, 0, out)
            self.assertEqual(self.plan.read_bytes(), before)

    def concurrent(self, field, value):
        # The command itself is an independent editor. Taking the plan
        # lock here would time out if the coordinator held it across exec.
        copy = Path(self.dir, "edited")
        source = ("import sys, pathlib\n"
                  "sys.path.insert(0, %r)\n"
                  "import jstack_cli as cli\n"
                  "p = %r\n"
                  "with cli.plan_lock(p):\n"
                  "    text, graph = cli.load_plan(p)\n"
                  "    graph['tasks'][%d][%r] = %r\n"
                  "    cli.save_plan(p, text, graph)\n"
                  "    pathlib.Path(%r).write_bytes(pathlib.Path(p).read_bytes())\n" %
                  (str(Path(jc.__file__).parent), str(self.plan), 2 if field == "notes" else 0,
                   field, value, str(copy)))
        Path(self.repo, "suite.py").write_text(source)
        self.g["candidate_sha"] = self.commit_all("independent editor")
        self.save()
        result = self.verify("--tasks", "T2,T1", "--covers", "T1=AC1,T2=AC1", "--timeout", "8")
        self.edited = copy.read_bytes()
        return result

    def test_relevant_edit_preserved_without_append(self):
        code, out = self.concurrent("status", "verified")
        self.assertEqual(code, 1)
        self.assertIn("plan changed during run; rerun", out)
        self.assertEqual(self.plan.read_bytes(), self.edited)

    def test_unrelated_edit_preserved_with_append(self):
        code, out = self.concurrent("notes", "keep")
        self.assertEqual(code, 0, out)
        g = self.read()
        self.assertEqual(g["tasks"][2]["notes"], "keep")
        self.assertEqual(set(g["candidate_verifications"][0]["context"]["covers"]), {"T1", "T2"})


class RerunOutput(unittest.TestCase):
    def test_grandchild_retaining_streams_does_not_extend_timeout(self):
        source = ("import subprocess,sys,time; "
                  "subprocess.Popen([sys.executable,'-c','import time; time.sleep(4)']); "
                  "time.sleep(5)")
        start = time.monotonic()
        result = q.rerun_commands(".", [{"kind": "command", "mandatory": True,
                                          "command": [sys.executable, "-c", source],
                                          "timeout_seconds": 0.4}])
        self.assertTrue(result[0]["timed_out"])
        self.assertLess(time.monotonic() - start, 3)

    def test_rerun_uses_files_for_both_streams(self):
        real = q.subprocess.run
        def execute(*args, **kwargs):
            for name in ("stdout", "stderr"):
                self.assertTrue(hasattr(kwargs.get(name), "fileno"))
            return real(*args, **kwargs)
        with mock.patch.object(q.subprocess, "run", execute):
            result = q.rerun_commands(".", [{"kind": "command", "mandatory": True,
                                              "command": [sys.executable, "-c", "print(1)"]}])
        self.assertEqual(result[0]["result"], "pass")
