"""Tests for shared candidate verification in quality.py.

Synthetic, generic data only (task ids T1..T3, check ids, fixed SHAs).
Real temp git repositories where a git fact matters. Run:
python3 -m unittest discover -s delivery-graph/tests -p 'test_quality*.py'
"""

import copy
import hashlib
import json
import os
import platform
import sys
import unittest

from test_quality import (SHA_A, SHA_B, SHA_C, TempRepo, cli_run, graph, policy, q,
                          resolved_ok, task, with_sources)

CMD = ["python3", "-m", "unittest"]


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


if __name__ == "__main__":
    unittest.main()
