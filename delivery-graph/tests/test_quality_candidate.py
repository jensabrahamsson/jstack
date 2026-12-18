"""Tests for shared candidate verification in quality.py.

Synthetic, generic data only (task ids T1..T3, check ids). Git facts
(ancestry, source hashes, tips) come from real temp repositories. Run:
python3 -m unittest discover -s delivery-graph/tests -p 'test_quality*.py'
"""

import copy
import hashlib
import json
import os
import platform
import sys
import unittest

import test_quality as tq
from test_quality import (SHA_A, SHA_B, SHA_C, TempRepo, cli_run, git, graph, policy, q,
                          resolved_ok, task, with_sources, write_plan)

CMD = ["python3", "-m", "unittest"]
CAND = ["true"]  # candidate-stage check argv; never executed by these tests


def check_obj(**over):
    """An effective check object as effective_checks() returns it (origin included)."""
    check = {"id": "unit", "kind": "command", "mandatory": True, "stage": "candidate",
             "criteria": ["AC1", "AC2"], "command": list(CMD),
             "applies_to": {"tasks": ["T1", "T2"]}, "timeout_seconds": 60,
             "origin": "policy"}
    check.update(over)
    return check


def context(**over):
    """A complete verification context built by the pure helper, then tweaked."""
    args = dict(candidate_sha=SHA_C, check=check_obj(), argv=list(CMD),
                timeout_seconds=60.0, policy_sha256="p" * 64,
                sources={"REQUIREMENTS.md": "r" * 64}, env={"PATH": "/bin", "LANG": "C"},
                runner="cli-run", expected=[("T1", SHA_A, None), ("T2", SHA_B, SHA_B)],
                covers={"T1": ["AC1", "AC2"], "T2": ["AC1"]})
    args.update(over)
    return q.verification_context(**args)


class ContextKey(unittest.TestCase):
    def test_key_is_stable_under_dict_key_order(self):
        ctx = context()
        reordered = dict(reversed(list(ctx.items())))
        reordered["covers"] = dict(reversed(list(ctx["covers"].items())))
        self.assertEqual(q.context_key(ctx), q.context_key(reordered))
        self.assertEqual(q.canonical_json(ctx), q.canonical_json(reordered))

    def test_key_has_sha256_prefix_and_is_deterministic(self):
        key = q.context_key(context())
        self.assertTrue(key.startswith("sha256:"), key)
        self.assertEqual(len(key), len("sha256:") + 64)
        self.assertEqual(key, q.context_key(context()))

    def test_each_context_field_changes_the_key(self):
        base = q.context_key(context())
        changes = {
            "candidate_sha": dict(candidate_sha=SHA_A),
            "check_id": dict(check=None, argv=list(CMD)),
            "check_sha256": dict(check=check_obj(mandatory=False)),
            "argv": dict(argv=["python3", "-m", "pytest"]),
            "timeout_seconds": dict(timeout_seconds=30.0),
            "policy_sha256": dict(policy_sha256="x" * 64),
            "sources": dict(sources={"REQUIREMENTS.md": "s" * 64}),
            "env_keys": dict(env={"PATH": "/bin", "LANG": "C", "EXTRA": "1"}),
            "env_sha256": dict(env={"PATH": "/bin", "LANG": "sv_SE.UTF-8"}),
            "runner": dict(runner="ci-runner"),
            "expected": dict(expected=[("T1", SHA_B, None), ("T2", SHA_B, SHA_B)]),
            "covers": dict(covers={"T1": ["AC1", "AC2"], "T2": ["AC2"]}),
        }
        for field, over in changes.items():
            with self.subTest(field=field):
                self.assertNotEqual(q.context_key(context(**over)), base)

    def test_platform_field_changes_the_key(self):
        other = copy.deepcopy(context())
        other["platform"] = "other-os/other-cpu"
        self.assertNotEqual(q.context_key(other), q.context_key(context()))

    def test_every_effective_check_field_changes_the_check_hash(self):
        base = q.check_sha256(check_obj())
        changes = {
            "argv": dict(command=["python3", "-m", "pytest"]),
            "criteria": dict(criteria=["AC1"]),
            "applies_to": dict(applies_to={"globs": ["src/**"]}),
            "stage": dict(stage="task"),
            "timeout_seconds": dict(timeout_seconds=61),
            "mandatory": dict(mandatory=False),
            "origin": dict(origin="run"),
        }
        for field, over in changes.items():
            with self.subTest(field=field):
                self.assertNotEqual(q.check_sha256(check_obj(**over)), base)
        self.assertEqual(q.check_sha256(check_obj()), base)

    def test_env_values_never_enter_the_context(self):
        ctx = context(env={"PATH": "/usr/bin", "API_TOKEN": "hunter2", "LANG": "C"})
        text = q.canonical_json(ctx)
        self.assertNotIn("hunter2", text)
        self.assertNotIn("/usr/bin", text)
        self.assertEqual(ctx["env_keys"], ["API_TOKEN", "LANG", "PATH"])
        # PATH is not a fingerprint key: changing only PATH keeps env_sha256.
        other = context(env={"PATH": "/opt/bin", "API_TOKEN": "hunter2", "LANG": "C"})
        self.assertEqual(ctx["env_sha256"], other["env_sha256"])

    def test_free_argv_context_has_null_check_fields(self):
        ctx = context(check=None, argv=["true"])
        self.assertIsNone(ctx["check_id"])
        self.assertIsNone(ctx["check_sha256"])
        self.assertEqual(ctx["v"], 1)
        self.assertEqual(ctx["candidate_sha"], SHA_C)

    def test_covers_and_expected_are_canonical(self):
        ctx = context(covers={"T2": ["AC2", "AC1", "AC1"], "T1": ["AC2"]},
                      expected=[("T2", SHA_B, None), ("T1", SHA_A, SHA_A)])
        self.assertEqual(list(ctx["covers"]), ["T1", "T2"])
        self.assertEqual(ctx["covers"]["T2"], ["AC1", "AC2"])
        self.assertEqual(ctx["expected"], [["T1", SHA_A, SHA_A], ["T2", SHA_B, None]])


class PlatformId(unittest.TestCase):
    def test_platform_is_os_slash_machine(self):
        self.assertEqual(q.platform_id(), "%s/%s" % (sys.platform, platform.machine()))
        self.assertEqual(context()["platform"], q.platform_id())


class CanonicalJson(unittest.TestCase):
    def test_policy_hash_unchanged_by_canonical_helper(self):
        # The canonical helper must not move existing policy hashes.
        pol = policy()
        expected = hashlib.sha256(
            json.dumps(pol, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(q.policy_hash(pol), expected)
        self.assertEqual(q.canonical_json(pol),
                         json.dumps(pol, sort_keys=True, separators=(",", ":")))


class EvidenceRevisionBinding(TempRepo):
    """Command evidence binds the policy sources at the revision it tested,
    not at the repository HEAD (run-verification records them there)."""

    def setUp(self):
        super().setUp()
        self.pol = {
            "version": 1,
            "sources": {"requirements": "REQUIREMENTS.md"},
            "checks": [
                {"id": "unit", "kind": "command", "mandatory": True, "stage": "task",
                 "criteria": ["AC1"], "command": ["true"]},
                {"id": "cand", "kind": "command", "mandatory": True, "stage": "candidate",
                 "criteria": ["AC1"], "command": ["true"]},
            ],
        }
        self.res = resolved_ok(self.pol)
        self.write_requirements("R1\n")
        self.write_policy_file(self.pol)
        self.first = self.commit_all("first")

    def write_requirements(self, body):
        with open(os.path.join(self.repo, "REQUIREMENTS.md"), "w") as handle:
            handle.write(body)

    def record(self, check_id, rev, bind_rev=None):
        """A cli-run pass for check_id at rev, sources bound at bind_rev (default rev)."""
        rec = cli_run(check_id, rev, self.pol, criteria=("AC1",), argv=["true"], command="true")
        return with_sources(rec, self.repo, self.pol, rev=bind_rev or rev)

    def task_stage(self, t, revision):
        return q.evaluate_checks(graph(t), self.pol, self.res, t, revision=revision,
                                 stage="task", repo=self.repo)

    def test_source_edit_at_head_does_not_stale_evidence_at_its_revision(self):
        t = task("T1", tip_sha=self.first, verifications=[self.record("unit", self.first)])
        self.write_requirements("R2\n")
        self.commit_all("edit requirements at HEAD")
        result = self.task_stage(t, self.first)
        self.assertEqual(result["blockers"], [], result)
        self.assertIn("unit", result["satisfied"])

    def test_binding_to_other_source_content_is_stale_at_evidence_revision(self):
        self.write_requirements("R2\n")
        second = self.commit_all("edit requirements")
        t = task("T1", tip_sha=self.first,
                 verifications=[self.record("unit", self.first, bind_rev=second)])
        result = self.task_stage(t, self.first)
        self.assertEqual([(b["check"], b["state"]) for b in result["blockers"]],
                         [("unit", "stale")], result)
        self.assertIn("requirement/decision sources", result["blockers"][0]["reason"])

    def test_candidate_move_makes_recorded_command_check_stale(self):
        t = task("T1", status="integrated", tip_sha=self.first,
                 verifications=[self.record("cand", self.first)])
        at_first = q.evaluate_checks(graph(t, candidate_sha=self.first), self.pol, self.res,
                                     t, stage="candidate", repo=self.repo)
        self.assertEqual(at_first["blockers"], [], at_first)
        with open(os.path.join(self.repo, "f.txt"), "w") as handle:
            handle.write("moved\n")
        second = self.commit_all("candidate moves")
        moved = q.evaluate_checks(graph(t, candidate_sha=second), self.pol, self.res, t,
                                  stage="candidate", repo=self.repo)
        cand = [b for b in moved["blockers"] if b["check"] == "cand"]
        self.assertEqual(len(cand), 1, moved)
        self.assertEqual(cand[0]["state"], "stale")
        self.assertEqual(cand[0]["revision"], second)
        self.assertIn("old revision", cand[0]["reason"])


def cand_policy(timeout=60):
    """One candidate-stage command check that applies to any task changing src/."""
    return {
        "version": 1,
        "sources": {"requirements": "REQUIREMENTS.md"},
        "checks": [{"id": "cand", "kind": "command", "mandatory": True, "stage": "candidate",
                    "criteria": ["AC1"], "command": list(CAND),
                    "applies_to": {"globs": ["src/**"]}, "timeout_seconds": timeout}],
    }


def shared_record(repo, pol, check, revision, expected, covers, cv_id="cv-1",
                  result="pass", **over):
    """A structurally valid shared record built with the pure helpers.

    ``check`` is the effective check object (None: a free-argv run). Fields
    may be overridden through ``over``; a test that edits ``context`` must
    recompute ``context_key`` itself (see retag).
    """
    argv = list(check["command"]) if check else list(CAND)
    ctx = q.verification_context(
        revision, check, argv, 60.0, q.policy_hash(pol),
        q.source_hashes(repo, pol, revision) if pol else None, {"LANG": "C"},
        "cli-run", expected, covers)
    rec = {"id": cv_id, "kind": "cli-run", "attested": False, "result": result,
           "revision": revision, "command": " ".join(argv), "argv": argv,
           "environment": "cli-run", "criteria": ["AC1"],
           "exit_code": 0 if result == "pass" else 1,
           "started_at": "2026-12-11T09:00:00+00:00",
           "ended_at": "2026-12-11T09:00:01+00:00", "timeout_seconds": 60.0,
           "timed_out": False, "output_sha256": "0" * 64, "output_bytes": 0,
           "output_tail": "", "policy_sha256": q.policy_hash(pol), "policy_version": 1,
           "context": ctx, "context_key": q.context_key(ctx)}
    if check:
        rec["check_id"] = check["id"]
    rec.update(over)
    return rec


def retag(rec, **context_fields):
    """Edit context fields and recompute the key, as a forged-but-valid record would."""
    rec["context"].update(context_fields)
    rec["context_key"] = q.context_key(rec["context"])
    return rec


def commit_on(repo, parent, message):
    """A new commit on ``parent`` with its tree, not reachable from the candidate line."""
    tree = git(repo, "rev-parse", parent + "^{tree}")
    return git(repo, "commit-tree", tree, "-p", parent, "-m", message)


class SharedCandidate(TempRepo):
    """Three tasks merged one after another into a candidate (c3). One shared
    run covers T1 and T2 only. Real git history, hand-built records."""

    def setUp(self):
        super().setUp()
        self.pol = cand_policy()
        self.write_policy_file(self.pol)
        self.write("REQUIREMENTS.md", "R1\n")
        self.base = self.commit_all("base")
        self.c1 = self.add_file("src/t1.txt", "one\n", "T1 merged")
        self.c2 = self.add_file("src/t2.txt", "two\n", "T2 merged")
        self.c3 = self.add_file("src/t3.txt", "three\n", "T3 merged")

    def write(self, path, body):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as handle:
            handle.write(body)

    def add_file(self, path, body, message):
        self.write(path, body)
        return self.commit_all(message)

    def tasks(self, t1_tip=None):
        return [task("T1", status="integrated", base_sha=self.base, tip_sha=t1_tip or self.c1),
                task("T2", status="integrated", base_sha=self.base, tip_sha=self.c2),
                task("T3", status="integrated", base_sha=self.base, tip_sha=self.c3)]

    def expected(self, t1_tip=None):
        return [("T1", t1_tip or self.c1, None), ("T2", self.c2, None), ("T3", self.c3, None)]

    def shared(self, pol=None, revision=None, result="pass", cv_id="cv-1", covers=None,
               expected=None, **over):
        pol = pol or self.pol
        check = dict(pol["checks"][0], origin="policy")
        return shared_record(self.repo, pol, check, revision or self.c3,
                             expected or self.expected(),
                             covers if covers is not None else {"T1": ["AC1"], "T2": ["AC1"]},
                             cv_id=cv_id, result=result, **over)

    def graph_for(self, candidate=None, records=None, tasks=None):
        g = graph(*(tasks or self.tasks()), candidate_sha=candidate or self.c3)
        if records is not None:
            g["candidate_verifications"] = records
        return g

    def cand_entries(self, g, pol=None):
        """{task id: (satisfied, cand blocker or None)} for the candidate stage."""
        pol = pol or self.pol
        res = resolved_ok(pol)
        out = {}
        for t in g["tasks"]:
            result = q.evaluate_checks(g, pol, res, t, stage="candidate", repo=self.repo)
            blocked = [b for b in result["blockers"] if b["check"] == "cand"]
            out[t["id"]] = ("cand" in result["satisfied"], blocked[0] if blocked else None)
        return out

    def test_one_shared_run_satisfies_covered_tasks_and_not_others(self):
        got = self.cand_entries(self.graph_for(records=[self.shared()]))
        self.assertEqual(got["T1"], (True, None))
        self.assertEqual(got["T2"], (True, None))
        satisfied, blocker = got["T3"]
        self.assertFalse(satisfied)
        self.assertEqual(blocker["state"], "missing")
        self.assertEqual(blocker["evidence"], "task")
        self.assertNotIn("cv-1", blocker["reason"])

    def test_candidate_move_reports_revision_mismatch(self):
        moved = self.add_file("src/t4.txt", "four\n", "candidate moves")
        blocked = self.cand_entries(self.graph_for(candidate=moved,
                                                   records=[self.shared()]))["T1"][1]
        self.assertIn("shared run cv-1: ran at candidate %s, not %s" % (self.c3, moved),
                      blocked["reason"])
        self.assertNotIn("sources changed", blocked["reason"])

    def test_policy_timeout_edit_reports_policy_and_check_definition(self):
        edited = cand_policy(timeout=61)
        g = self.graph_for(records=[self.shared()])
        blocked = self.cand_entries(g, pol=edited)["T2"][1]
        self.assertIn("shared run cv-1: policy changed since the run", blocked["reason"])
        self.assertIn("shared run cv-1: check definition changed since the run",
                      blocked["reason"])
        self.assertEqual(blocked["evidence"], "task")

    def test_source_edit_in_a_new_candidate_reports_sources(self):
        self.write("REQUIREMENTS.md", "R2\n")
        moved = self.commit_all("requirements change lands with the candidate")
        blocked = self.cand_entries(self.graph_for(candidate=moved,
                                                   records=[self.shared()]))["T1"][1]
        self.assertIn("shared run cv-1: ran at candidate %s, not %s" % (self.c3, moved),
                      blocked["reason"])
        self.assertIn("shared run cv-1: requirement/decision sources changed since the run",
                      blocked["reason"])

    def test_repaired_task_is_stale_alone(self):
        repaired = commit_on(self.repo, self.c1, "T1 repaired on its branch")
        tasks = self.tasks(t1_tip=repaired)
        got = self.cand_entries(self.graph_for(records=[self.shared()], tasks=tasks))
        self.assertEqual(got["T2"], (True, None), got)
        blocked = got["T1"][1]
        self.assertIn("task T1 changed since the candidate was verified", blocked["reason"])
        self.assertIn(repaired, blocked["reason"])

    def test_covers_without_required_criteria(self):
        g = self.graph_for(records=[self.shared(covers={"T1": ["AC2"]})])
        self.assertIn("does not cover criteria AC1", self.cand_entries(g)["T1"][1]["reason"])

    def test_covered_but_not_expected(self):
        g = self.graph_for(records=[self.shared(expected=self.expected()[1:])])
        self.assertIn("not in the candidate's expected set", self.cand_entries(g)["T1"][1]["reason"])

    def test_shared_failure_beats_stale_task_record(self):
        tasks = self.tasks()
        tasks[0]["verifications"] = [cli_run("cand", self.c3, self.pol, argv=["old"])]
        g = self.graph_for(records=[self.shared(result="fail")], tasks=tasks)
        blocker = self.cand_entries(g)["T1"][1]
        self.assertEqual((blocker["state"], blocker["evidence"]), ("fail", "cv-1"))

    def test_platform_mismatch_is_stale(self):
        rec = retag(self.shared(), platform="other-os/other-cpu")
        blocked = self.cand_entries(self.graph_for(records=[rec]))["T2"][1]
        self.assertIn("ran on platform other-os/other-cpu, not %s" % q.platform_id(),
                      blocked["reason"])

    def test_failed_shared_run_is_shown_on_every_covered_task(self):
        rec = self.shared(result="fail", failure_reason="worktree changed during run: HEAD moved")
        got = self.cand_entries(self.graph_for(records=[rec]))
        for tid in ("T1", "T2"):
            blocked = got[tid][1]
            self.assertEqual(blocked["state"], "fail", blocked)
            self.assertEqual(blocked["evidence"], "cv-1")
            self.assertIn("shared run cv-1 failed at candidate %s (exit 1): worktree changed "
                          "during run: HEAD moved; covers T1, T2" % self.c3, blocked["reason"])
        self.assertEqual(got["T3"][1]["evidence"], "task")

    def test_timed_out_shared_run_is_named_as_timed_out(self):
        rec = self.shared(result="fail", timed_out=True, exit_code=None)
        blocked = self.cand_entries(self.graph_for(records=[rec]))["T1"][1]
        self.assertIn("shared run cv-1 timed out at candidate %s; covers T1, T2" % self.c3,
                      blocked["reason"])

    def test_task_record_alone_still_satisfies_and_stale_shared_is_silent_on_pass(self):
        own = cli_run("cand", self.c3, self.pol, criteria=("AC1",), argv=list(CAND),
                      command="true")
        own = with_sources(own, self.repo, self.pol, rev=self.c3)
        stale = self.shared(revision=self.c2, cv_id="cv-2")
        tasks = self.tasks()
        tasks[2] = dict(tasks[2], verifications=[own])
        got = self.cand_entries(self.graph_for(records=[stale], tasks=tasks))
        self.assertEqual(got["T3"], (True, None), got)
        self.assertEqual(got["T1"][1]["evidence"], "task")
        self.assertIn("shared run cv-2: ran at candidate %s, not %s"
                      % (self.c2, self.c3), got["T1"][1]["reason"])

    def test_absent_and_empty_field_give_identical_gate_json(self):
        pol = self.pol
        plain = q.evaluate_gate(self.graph_for(), pol, resolved_ok(pol), repo=self.repo)
        empty = q.evaluate_gate(self.graph_for(records=[]), pol, resolved_ok(pol),
                                repo=self.repo)
        self.assertEqual(json.dumps(plain, sort_keys=True), json.dumps(empty, sort_keys=True))
        entries = plain["blockers"] + plain["advisory"]
        self.assertTrue(entries)
        for entry in entries:
            if entry.get("check"):
                self.assertEqual(entry["evidence"], "task", entry)


class SharedCandidateCi(tq.CiBase):
    """CI mode reads no plan evidence: candidate_verifications cannot change its output."""

    def test_ci_gate_output_is_identical_with_and_without_candidate_verifications(self):
        t1 = task("T1", status="integrated", base_sha=self.base, tip_sha=self.base)
        self.plan = write_plan(self.dir, graph(t1))
        code_plain, out_plain = self.gate("--no-rerun")
        record = shared_record(self.repo, None, None, self.base, [("T1", self.base, None)],
                               {"T1": ["AC1"]})
        self.plan = write_plan(self.dir, graph(t1, candidate_sha=self.base,
                                               candidate_verifications=[record]))
        code_shared, out_shared = self.gate("--no-rerun")
        self.assertEqual(code_plain, code_shared, out_shared)
        self.assertEqual(out_plain, out_shared)
        self.assertNotIn("cv-1", out_shared)


if __name__ == "__main__":
    unittest.main()
