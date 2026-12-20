"""Tests for runs.py (the run registry). Run: python3 -m unittest discover -s delivery-graph/tests

All data is synthetic. Git tests build temporary repositories with a
linked worktree. File contents used as briefs/context carry sentinel
strings that must never appear in a registry file (hashes only).
"""

import contextlib
import datetime
import hashlib
import io
import json
import multiprocessing
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import runs  # noqa: E402

BASE_SHA = "a" * 40
NOW = datetime.datetime(2026, 12, 11, 10, 0, 0, tzinfo=datetime.timezone.utc)


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R6"],
        "acceptance_criteria": ["T1-AC1"], "blocked_by": [],
        "scope": ["delivery-graph/runs.py"], "status": "in_progress",
        "branch": "feat/t1", "base_sha": BASE_SHA, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


def graph(*tasks):
    return {"version": 1, "questions": [], "tasks": list(tasks)}


def record(**kw):
    rec = {
        "v": 1,
        "run_id": runs.new_run_id("T1", "builder", 1),
        "task": "T1", "attempt": 1, "role": "builder", "vendor": "muse",
        "model_requested": "muse-ember-1.1", "model_observed": None,
        "effort": "medium", "profile": None, "vendor_session_id": None,
        "pid": 4242, "worktree": "/tmp/wt-t1", "branch": "feat/t1",
        "base_sha": BASE_SHA,
        "started_at": "2026-12-11T10:00:00+00:00", "ended_at": None,
        "exit_code": None, "status": "running",
        "last_seen_at": "2026-12-11T10:00:00+00:00",
        "brief": None, "report": None, "skills_declared": ["delivery-graph"],
        "context_files_declared": [], "argv0": None, "parent_run": None,
    }
    rec.update(kw)
    return rec


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = jc.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def git(repo, *args):
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
        capture_output=True, text=True)
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def _concurrent_child(directory, run_id, op, value, now_iso, queue):
    """One writer process for the concurrency tests (top-level for fork/spawn).

    The read is slowed after it returns, which widens the read-modify-write
    window to a scheduler pause between the read and the write. A correct
    registry holds its lock across that pause, so the other process still
    reads the first process's result.
    """
    try:
        original_get = runs.get_run

        def slow_get(dir_arg, id_arg):
            found = original_get(dir_arg, id_arg)
            time.sleep(0.3)
            return found

        runs.get_run = slow_get
        moment = datetime.datetime.fromisoformat(now_iso)
        if op == "bind":
            runs.bind_run(directory, run_id, value, now=moment)
        elif op == "touch":
            runs.touch_run(directory, run_id, now=moment)
        elif op == "finish":
            runs.finish_run(directory, run_id, value, now=moment)
        queue.put((op, value, "ok", ""))
    except runs.RunError as exc:
        queue.put((op, value, "refused", str(exc)))
    except Exception as exc:  # surfaced to the parent as a test failure
        queue.put((op, value, "error", "%s: %s" % (type(exc).__name__, exc)))


class RegistryCase(unittest.TestCase):
    """A temp git repo (main checkout) with one linked worktree and a plan."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "SKILL.md"), "w") as handle:
            handle.write("declared context sentinel\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.worktree = os.path.join(self.dir, "wt-t1")
        git(self.repo, "worktree", "add", "-q", "-b", "feat/t1", self.worktree, "HEAD")
        self.plan = os.path.join(self.repo, "PLAN.md")
        g = graph(task("T1", base_sha=self.base, worktree=self.worktree))
        with open(self.plan, "w") as handle:
            handle.write("# Plan\n\n%s\nplaceholder\n%s\n\n```jstack-graph\n%s\n```\n"
                         % (jc.VIEW_START, jc.VIEW_END, json.dumps(g, indent=2)))
        self.brief = os.path.join(self.dir, "brief.md")
        with open(self.brief, "w") as handle:
            handle.write("brief sentinel SECRET_SENTINEL_123\n")
        self.runs_dir = runs.runs_dir_for(self.repo)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def register(self, repo=None, **over):
        args = ["--plan", self.plan, "run", "register",
                "--task", "T1", "--role", "builder", "--vendor", "muse",
                "--model", "muse-ember-1.1", "--effort", "medium",
                "--worktree", self.worktree, "--branch", "feat/t1",
                "--base", self.base, "--brief", self.brief,
                "--skill", "delivery-graph", "--context-file", "SKILL.md"]
        if repo:
            args[0:0] = ["--repo", repo]
        for key, value in over.items():
            args += ["--%s" % key.replace("_", "-"), str(value)]
        return run_cli(*args)

    def registered_id(self, out):
        return out.split(":")[0].strip()


class TestRunIdsAndPaths(unittest.TestCase):
    def test_new_run_id_form_and_refusals(self):
        rid = runs.new_run_id("T1", "builder", 2)
        self.assertRegex(rid, r"^T1-builder-a2-[0-9a-f]{8}$")
        for bad_args in (("../x", "builder", 1), ("T1", "bad role", 1),
                         ("T 1", "builder", 1), ("T1", "builder", 0),
                         ("T1", "builder", "1")):
            with self.assertRaises(runs.RunError, msg=repr(bad_args)):
                runs.new_run_id(*bad_args)

    def test_runs_dir_for(self):
        explicit = runs.runs_dir_for(None, "relative/runs")
        self.assertTrue(os.path.isabs(explicit))
        with self.assertRaises(runs.RunError):
            runs.runs_dir_for(None, None)


class TestValidation(unittest.TestCase):
    def test_valid_record(self):
        self.assertEqual(runs.validate_run(record(), graph(task("T1"))), [])

    def test_unknown_task_role_vendor_sha_and_extras(self):
        g = graph(task("T1"))
        cases = [
            record(task="T9", run_id="T9-builder-a1-0123abcd"),
            record(role="wizard", run_id="T1-wizard-a1-0123abcd"),
            record(vendor="holodeck"),
            record(base_sha="abc123"),
            record(base_sha="g" * 40),
            record(started_at="2026-12-11T10:00:00"),  # no timezone
            record(status="done"),
            record(prompt_text="never stored"),
            record(attempt=0),
        ]
        for rec in cases:
            self.assertTrue(runs.validate_run(rec, g), rec)

    def test_lost_status_rejected_by_validate_run(self):
        # 'lost' is derived at reading time; a stored record must never
        # validate with it, so validate_run itself (not only the write
        # path) refuses it.
        errors = runs.validate_run(record(status="lost"), graph(task("T1")))
        self.assertTrue(errors)
        self.assertTrue(any("lost" in e for e in errors), errors)

    def test_finished_shape(self):
        bad = record(status="failed")
        self.assertTrue(runs.validate_run(bad, graph(task("T1"))))
        good = record(status="failed", ended_at="2026-12-11T11:00:00+00:00",
                      exit_code=3)
        self.assertEqual(runs.validate_run(good, graph(task("T1"))), [])


class TestHashDeclared(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(os.path.join(self.repo, "sub"))
        with open(os.path.join(self.repo, "sub", "doc.md"), "w") as handle:
            handle.write("hello\n")
        self.expected = hashlib.sha256(b"hello\n").hexdigest()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_hash_matches_content_without_storing_it(self):
        entry = runs.hash_file_declared("sub/doc.md", self.repo)
        self.assertEqual(entry, {"path": "sub/doc.md", "sha256": self.expected,
                                 "bytes": 6})

    def test_secret_paths_refused(self):
        bad = [".env", ".env.local", "deploy.pem", "server.key", "id_rsa",
               "aws/credentials.json", ".aws/config", "my_secret_token.txt",
               ".ssh/id_ed25519", "../outside.env"]
        for rel in bad:
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)

    def test_secret_paths_refused_even_when_files_exist(self):
        # Real files on disk: refusal must come from the secret-path
        # check, not from a missing-file error.
        bad = ["secrets/api.txt", "config/secrets/app.json",
               ".secrets/api.txt", "SECRETS/api.txt",
               "prod.env", "deploy.env.local", "app.env",
               "db_password.txt", "password.txt",
               "api_token.txt", "token.txt"]
        for rel in bad:
            part = os.path.join(self.repo, *rel.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)

    def test_missing_and_escaping_paths_refused(self):
        for rel in ("nope.md", "../escape.md"):
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)

    def test_symlink_declared_file_refused(self):
        link = os.path.join(self.repo, "sub", "link.md")
        try:
            os.symlink(os.path.join(self.repo, "sub", "doc.md"), link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("symlinks unavailable: %s" % exc)
        with self.assertRaises(runs.RunError):
            runs.hash_file_declared("sub/link.md", self.repo)
        with self.assertRaises(runs.RunError):
            runs.hash_file_declared(link, self.repo)

    def test_secret_directory_names_matched_case_insensitively(self):
        for messy in (".AWS/config", ".Aws/config", ".SSH/id_ed25519"):
            part = os.path.join(self.repo, *messy.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=messy):
                runs.hash_file_declared(messy, self.repo)
            with self.assertRaises(runs.RunError, msg=messy):
                runs.hash_file_declared(part, self.repo)

    def test_secret_containing_directory_names_refused(self):
        # Directory components containing "secret" are secret-like,
        # like basenames: my-secrets, secret-data, secrets.d.
        for rel in ("my-secrets/api.txt", "secret-data/app.json",
                    "secrets.d/config.txt", "deep/my-secrets/api.txt"):
            part = os.path.join(self.repo, *rel.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(part, self.repo)

    def test_tokens_and_space_delimited_token_names_refused(self):
        # tokens.txt, a space-delimited token, and token2.txt are all
        # token files; tokenizer.md and tokenomics.md stay allowed
        # because no delimited part equals token/tokens.
        for rel in ("tokenomics.md", "tokenizer.md"):
            part = os.path.join(self.repo, "sub", rel)
            with open(part, "w") as handle:
                handle.write("docs\n")
            entry = runs.hash_file_declared("sub/" + rel, self.repo)
            self.assertEqual(entry["path"], "sub/" + rel)
        for rel in ("tokens.txt", "api token.txt", "token2.txt"):
            bad = os.path.join(self.repo, "sub", rel)
            with open(bad, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared("sub/" + rel, self.repo)

    def test_secretary_notes_directory_allowed_secret_dirs_refused(self):
        # Only a delimited secret/secrets part refuses a directory:
        # secretary-notes passes, while my-secrets, secret-data,
        # secrets.d and a space-delimited secret dir stay refused.
        good = os.path.join(self.repo, "secretary-notes", "doc.md")
        os.makedirs(os.path.dirname(good), exist_ok=True)
        with open(good, "w") as handle:
            handle.write("notes\n")
        entry = runs.hash_file_declared("secretary-notes/doc.md", self.repo)
        self.assertEqual(entry["path"], "secretary-notes/doc.md")
        for rel in ("my-secrets/api.txt", "secret-data/app.json",
                    "secrets.d/config.txt", "secret data/api.txt"):
            part = os.path.join(self.repo, *rel.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)

    def test_digit_suffixed_secret_directories_refused(self):
        # Like token2: secret2/ and secrets2/ are secret directories.
        for rel in ("secret2/doc.md", "secrets2/doc.md", "deep/Secrets10/doc.md",
                    "my-secret2/doc.md", "secret 3/doc.md"):
            part = os.path.join(self.repo, *rel.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared(rel, self.repo)

    def test_unrelated_digit_directory_names_still_allowed(self):
        for rel in ("secretary2/doc.md", "secretary-notes2/doc.md", "secret2x/doc.md",
                    "2secret/doc.md", "secrecy2/doc.md"):
            part = os.path.join(self.repo, *rel.split("/"))
            os.makedirs(os.path.dirname(part), exist_ok=True)
            with open(part, "w") as handle:
                handle.write("notes\n")
            entry = runs.hash_file_declared(rel, self.repo)
            self.assertEqual(entry["path"], rel)

    def test_tokenizer_filename_allowed_token_parts_refused(self):
        # "token" must be a delimited name part: ordinary words that
        # merely contain it (tokenizer.md) pass, while a real token
        # part (api_token.txt, token.txt) stays refused.
        part = os.path.join(self.repo, "sub", "tokenizer.md")
        with open(part, "w") as handle:
            handle.write("docs\n")
        entry = runs.hash_file_declared("sub/tokenizer.md", self.repo)
        self.assertEqual(entry["path"], "sub/tokenizer.md")
        for rel in ("api_token.txt", "token.txt"):
            bad = os.path.join(self.repo, "sub", rel)
            with open(bad, "w") as handle:
                handle.write("sentinel\n")
            with self.assertRaises(runs.RunError, msg=rel):
                runs.hash_file_declared("sub/" + rel, self.repo)


class TestStorage(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.runs_dir = os.path.join(self.dir, "runs")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_write_read_roundtrip_sorted(self):
        later = record(started_at="2026-12-11T12:00:00+00:00",
                       last_seen_at="2026-12-11T12:00:00+00:00", attempt=2)
        later["run_id"] = runs.new_run_id("T1", "builder", 2)
        early = record()
        runs.write_run(self.runs_dir, later)
        runs.write_run(self.runs_dir, early)
        got, corrupt = runs.read_runs(self.runs_dir)
        self.assertEqual(corrupt, 0)
        self.assertEqual([r["run_id"] for r in got], [early["run_id"], later["run_id"]])
        mode = stat.S_IMODE(os.stat(os.path.join(
            self.runs_dir, early["run_id"] + ".json")).st_mode)
        self.assertEqual(mode, 0o600)

    def test_write_refuses_other_runs_id_in_its_file(self):
        first = record()
        runs.write_run(self.runs_dir, first)
        other = record(attempt=2)
        other["run_id"] = runs.new_run_id("T1", "builder", 2)
        with open(os.path.join(self.runs_dir, other["run_id"] + ".json"), "w") as handle:
            json.dump(first, handle)  # file name says other, content says first
        with self.assertRaises(runs.RunError):
            runs.write_run(self.runs_dir, other)

    def test_write_refuses_lost_status(self):
        with self.assertRaises(runs.RunError):
            runs.write_run(self.runs_dir, record(status="lost"))

    def test_stored_lost_record_reads_as_corrupt(self):
        # A hand-written stored 'lost' file never went through the
        # write path; reading it must count it corrupt, not return it.
        os.makedirs(self.runs_dir)
        rec = record(status="lost")
        with open(os.path.join(self.runs_dir, rec["run_id"] + ".json"),
                  "w") as handle:
            json.dump(rec, handle)
        records, corrupt = runs.read_runs(self.runs_dir)
        self.assertEqual(records, [])
        self.assertEqual(corrupt, 1)

    def test_finish_idempotent(self):
        runs.write_run(self.runs_dir, record())
        rid = None
        got, _ = runs.read_runs(self.runs_dir)
        rid = got[0]["run_id"]
        done = runs.finish_run(self.runs_dir, rid, 0,
                               report="/tmp/report.md", now=NOW)
        self.assertEqual(done["status"], "exited")
        self.assertEqual(done["ended_at"], "2026-12-11T10:00:00+00:00")
        self.assertEqual(done["report"], {"path": "/tmp/report.md"})
        again = runs.finish_run(self.runs_dir, rid, 0, now=NOW + datetime.timedelta(hours=1))
        self.assertEqual(again, done)  # same values: idempotent, ended_at untouched
        with self.assertRaises(runs.RunError):
            runs.finish_run(self.runs_dir, rid, 1, now=NOW)

    def test_finish_failure_sets_failed_status(self):
        rec = record()
        runs.write_run(self.runs_dir, rec)
        done = runs.finish_run(self.runs_dir, rec["run_id"], 3, now=NOW)
        self.assertEqual((done["status"], done["exit_code"]), ("failed", 3))


class TestLiveness(unittest.TestCase):
    def test_fake_pid_outcomes(self):
        alive = lambda pid: True   # noqa: E731
        dead = lambda pid: False   # noqa: E731
        self.assertEqual(runs.run_liveness(record(), NOW, alive)[0], "live")
        self.assertEqual(runs.run_liveness(record(), NOW, dead)[0], "dead")
        self.assertEqual(runs.run_liveness(record(pid=None), NOW, alive)[0], "unknown")
        future = record(started_at="2999-01-01T00:00:00+00:00")
        self.assertEqual(runs.run_liveness(future, NOW, alive)[0], "unknown")
        finished = record(status="exited", ended_at="2026-12-11T11:00:00+00:00",
                          exit_code=0)
        self.assertEqual(runs.run_liveness(finished, NOW, alive)[0], "dead")

    def test_live_reason_does_not_overstate_pid_reuse_check(self):
        state, reason = runs.run_liveness(record(), NOW, lambda pid: True)
        self.assertEqual(state, "live")
        self.assertIn("reuse", reason)  # a live pid may be a reused pid

    def test_liveness_does_not_modify_record(self):
        rec = record()
        runs.run_liveness(rec, NOW, lambda pid: False)
        self.assertEqual(rec["status"], "running")


class TestCliRoundtrip(RegistryCase):
    def test_register_and_list_roundtrip(self):
        code, out, _ = self.register()
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        self.assertRegex(rid, r"^T1-builder-a1-[0-9a-f]{8}$")
        path = os.path.join(self.runs_dir, rid + ".json")
        with open(path) as handle:
            stored_text = handle.read()
        stored = json.loads(stored_text)
        self.assertNotIn("SECRET_SENTINEL_123", stored_text)
        self.assertNotIn("declared context sentinel", stored_text)
        self.assertEqual(stored["brief"]["sha256"],
                         hashlib.sha256(open(self.brief, "rb").read()).hexdigest())
        self.assertEqual(stored["context_files_declared"][0]["bytes"],
                         len(b"declared context sentinel\n"))
        self.assertEqual(stored["status"], "starting")
        self.assertIsNone(stored["ended_at"])
        code, out, _ = run_cli("--plan", self.plan, "run", "list", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual([r["run_id"] for r in payload["runs"]], [rid])
        self.assertEqual(payload["corrupt_files"], 0)

    def test_bind_touch_finish_lifecycle(self):
        code, out, _ = self.register()
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        code, out, _ = run_cli("--plan", self.plan, "run", "touch", rid)
        self.assertEqual(code, 0, out)
        code, out, _ = run_cli("--plan", self.plan, "run", "show", rid, "--json")
        shown = json.loads(out)
        self.assertEqual(shown["status"], "running")  # touch promotes starting
        code, out, _ = run_cli("--plan", self.plan, "run", "bind", rid,
                               "--vendor-session-id", "thread-123")
        self.assertEqual(code, 0, out)
        code, out, _ = run_cli("--plan", self.plan, "run", "finish", rid,
                               "--exit-code", "0", "--report", "/tmp/r.md")
        self.assertEqual(code, 0, out)
        code, out, _ = run_cli("--plan", self.plan, "run", "finish", rid,
                               "--exit-code", "0")
        self.assertEqual(code, 0, out)  # idempotent repeat
        code, _, _ = run_cli("--plan", self.plan, "run", "finish", rid,
                             "--exit-code", "1")
        self.assertEqual(code, 1)  # conflicting repeat refused
        code, _, _ = run_cli("--plan", self.plan, "run", "touch", rid)
        self.assertEqual(code, 1)  # finished runs cannot be touched

    def test_register_unknown_task_refused(self):
        code, out, _ = self.register(task="T9")
        self.assertEqual(code, 1)
        self.assertIn("unknown task T9", out)
        self.assertEqual(runs.read_runs(self.runs_dir), ([], 0))

    def test_register_bad_sha_and_bad_role_refused(self):
        for over in ({"base": "not-a-sha"}, {"role": "wizard"}):
            code, out, _ = self.register(**over)
            self.assertEqual(code, 1, (over, out))
            self.assertEqual(runs.read_runs(self.runs_dir), ([], 0))

    def test_register_unknown_vendor_refused(self):
        code, out, _ = self.register(vendor="holodeck")
        self.assertEqual(code, 1)
        self.assertIn("unknown vendor", out)
        self.assertEqual(runs.read_runs(self.runs_dir), ([], 0))

    def test_context_file_secret_path_refused(self):
        secret = os.path.join(self.repo, ".env")
        with open(secret, "w") as handle:
            handle.write("SECRET_SENTINEL_123\n")
        code, out, _ = run_cli(
            "--plan", self.plan, "run", "register", "--task", "T1",
            "--role", "builder", "--vendor", "muse", "--model", "m",
            "--worktree", self.worktree, "--branch", "feat/t1",
            "--base", self.base, "--context-file", ".env")
        self.assertEqual(code, 1, out)
        self.assertIn("refusing to hash", out)
        self.assertEqual(runs.read_runs(self.runs_dir), ([], 0))

    def test_corrupt_run_file_counted_and_skipped(self):
        code, out, _ = self.register()
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        with open(os.path.join(self.runs_dir, "broken.json"), "w") as handle:
            handle.write("{not json")
        with open(os.path.join(self.runs_dir, "wrong.json"), "w") as handle:
            json.dump({"run_id": "wrong", "v": 99}, handle)
        got, corrupt = runs.read_runs(self.runs_dir)
        self.assertEqual(corrupt, 2)
        self.assertEqual([r["run_id"] for r in got], [rid])
        code, out, _ = run_cli("--plan", self.plan, "run", "list")
        self.assertEqual(code, 0)
        self.assertIn(rid, out)
        self.assertIn("skipped 2 corrupt", out)
        code, out, _ = run_cli("--plan", self.plan, "run", "list", "--json")
        self.assertEqual(json.loads(out)["corrupt_files"], 2)

    def test_shared_git_common_dir_visibility(self):
        # AC1: register from the linked worktree, list from the main checkout.
        code, out, _ = self.register(repo=self.worktree)
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        expected = os.path.join(self.repo, ".git", "jstack", "runs", rid + ".json")
        self.assertTrue(os.path.isfile(expected), expected)
        code, out, _ = run_cli("--plan", self.plan, "run", "list", "--task", "T1")
        self.assertEqual(code, 0)
        self.assertIn(rid, out)
        self.assertEqual(runs.runs_dir_for(self.repo), runs.runs_dir_for(self.worktree))

    def test_run_commands_do_not_modify_plan(self):
        before = open(self.plan, "rb").read()
        code, out, _ = self.register()
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        for argv in (["run", "bind", rid, "--vendor-session-id", "thread-1"],
                     ["run", "touch", rid],
                     ["run", "finish", rid, "--exit-code", "0"],
                     ["run", "list"], ["run", "show", rid],
                     ["run", "attribution", "--goal", "g"]):
            code, _, _ = run_cli("--plan", self.plan, *argv)
            self.assertEqual(code, 0, argv)
            self.assertEqual(open(self.plan, "rb").read(), before, argv)
        # Attribution --out onto the plan itself is refused too.
        code, out, _ = run_cli("--plan", self.plan, "run", "attribution",
                               "--goal", "g", "--out", self.plan)
        self.assertEqual(code, 1)
        self.assertEqual(open(self.plan, "rb").read(), before)

    def test_attribution_marks_unmeasured_runs(self):
        # AC4: codex with a known thread id is measurable; the rest are not.
        code, out, _ = self.register()
        self.assertEqual(code, 0, out)
        muse_id = self.registered_id(out)
        code, out, _ = self.register(vendor="codex", attempt=2)
        self.assertEqual(code, 0, out)
        codex_id = self.registered_id(out)
        code, _, _ = run_cli("--plan", self.plan, "run", "bind", codex_id,
                             "--vendor-session-id", "codex-thread-9")
        self.assertEqual(code, 0)
        code, out, _ = run_cli("--plan", self.plan, "run", "attribution",
                               "--goal", "demo-goal")
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["goal"], "demo-goal")
        by_id = {r["id"]: r for r in payload["runs"]}
        self.assertEqual(by_id["codex-thread-9"]["source"], "codex")
        self.assertEqual(by_id["codex-thread-9"]["attempt"], 2)
        self.assertEqual(by_id[muse_id]["source"], "none")
        self.assertIn("not measured", by_id[muse_id]["note"])
        # Function form agrees, including a codex run without a thread id.
        records, _ = runs.read_runs(self.runs_dir)
        plain = [r for r in records if r["vendor"] == "codex"]
        plain[0]["vendor_session_id"] = None
        entry = runs.attribution_from_runs(plain, "g")["runs"][0]
        self.assertEqual(entry["source"], "none")
        # --out writes the same JSON shape to the requested file only.
        out_path = os.path.join(self.dir, "attribution.json")
        code, out, _ = run_cli("--plan", self.plan, "run", "attribution",
                               "--goal", "demo-goal", "--out", out_path)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(open(out_path).read())["goal"], "demo-goal")

    def test_dead_pid_reads_as_lost_without_rewriting_file(self):
        code, out, _ = self.register(pid=999999)
        self.assertEqual(code, 0, out)
        rid = self.registered_id(out)
        path = os.path.join(self.runs_dir, rid + ".json")
        before = open(path, "rb").read()
        code, out, _ = run_cli("--plan", self.plan, "run", "list", "--json")
        shown = json.loads(out)["runs"][0]
        self.assertEqual(shown["status"], "lost")       # derived at reading
        self.assertEqual(shown["liveness"], "dead")
        self.assertEqual(open(path, "rb").read(), before)  # file untouched
        self.assertEqual(json.loads(before)["status"], "starting")

    def test_subprocess_register_then_list_reads_unknown_not_lost(self):
        # Major 1: through the real CLI the registering process exits at
        # once, so a default pid would be dead on the first list. With no
        # --pid the record must carry pid null and read as unknown.
        cli = os.path.join(SKILL, "jstack_cli.py")

        def cli_proc(*argv):
            return subprocess.run([sys.executable, cli, "--plan", self.plan] + list(argv),
                                  capture_output=True, text=True, cwd=self.repo)

        proc = cli_proc("run", "register", "--task", "T1", "--role", "builder",
                        "--vendor", "muse", "--model", "muse-ember-1.1",
                        "--effort", "medium", "--worktree", self.worktree,
                        "--branch", "feat/t1", "--base", self.base,
                        "--brief", self.brief, "--skill", "delivery-graph")
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        rid = self.registered_id(proc.stdout)
        with open(os.path.join(self.runs_dir, rid + ".json")) as handle:
            stored = json.load(handle)
        self.assertIsNone(stored["pid"])
        proc = cli_proc("run", "list", "--json")
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        shown = json.loads(proc.stdout)["runs"][0]
        self.assertEqual(shown["run_id"], rid)
        self.assertEqual(shown["status"], "starting")
        self.assertEqual(shown["liveness"], "unknown")

    def test_attribution_out_through_symlinked_dir_refused(self):
        # Minor 2: --out via a symlinked parent still names the plan file.
        before = open(self.plan, "rb").read()
        alias_dir = os.path.join(self.dir, "alias")
        try:
            os.symlink(self.repo, alias_dir)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("symlinks unavailable: %s" % exc)
        code, out, _ = run_cli("--plan", self.plan, "run", "attribution",
                               "--goal", "g", "--out",
                               os.path.join(alias_dir, "PLAN.md"))
        self.assertEqual(code, 1, out)
        self.assertEqual(open(self.plan, "rb").read(), before)


class TestConcurrentWriters(unittest.TestCase):
    """Major 2: two processes updating one run must not lose updates."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.runs_dir = os.path.join(self.dir, "runs")
        self.rec = record(status="starting")
        runs.write_run(self.runs_dir, self.rec)
        self.rid = self.rec["run_id"]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run_pair(self, first, second):
        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:
            ctx = multiprocessing.get_context()
        queue = ctx.Queue()
        procs = []
        for op, value, moment in (first, second):
            proc = ctx.Process(target=_concurrent_child,
                               args=(self.runs_dir, self.rid, op, value,
                                     moment.isoformat(), queue))
            proc.start()
            procs.append(proc)
        results = []
        for _ in range(2):
            results.append(queue.get(timeout=30))
        for proc in procs:
            proc.join(timeout=10)
            self.assertEqual(proc.exitcode, 0)
        queue.close()
        return results

    def test_concurrent_bind_and_touch_keep_both(self):
        bind_at = NOW + datetime.timedelta(hours=1)
        touch_at = NOW + datetime.timedelta(hours=2)
        results = self._run_pair(("bind", "thread-concurrent", bind_at),
                                 ("touch", None, touch_at))
        self.assertEqual(sorted(r[2] for r in results), ["ok", "ok"], results)
        final = runs.get_run(self.runs_dir, self.rid)
        self.assertEqual(final["vendor_session_id"], "thread-concurrent")
        self.assertEqual(final["status"], "running")  # touch promotion kept
        self.assertIn(final["last_seen_at"],
                      {bind_at.isoformat(), touch_at.isoformat()})

    def test_concurrent_conflicting_finishes_exactly_one_wins(self):
        results = self._run_pair(("finish", 0, NOW + datetime.timedelta(hours=1)),
                                 ("finish", 1, NOW + datetime.timedelta(hours=2)))
        outcomes = sorted(r[2] for r in results)
        self.assertEqual(outcomes, ["ok", "refused"], results)
        winner = [r for r in results if r[2] == "ok"][0]
        final = runs.get_run(self.runs_dir, self.rid)
        self.assertEqual(final["exit_code"], winner[1])
        self.assertEqual(final["status"], "exited" if winner[1] == 0 else "failed")


class TestPinnedCopy(unittest.TestCase):
    def test_copy_with_only_cli_and_heartbeat_still_validates(self):
        # R10: the pinned heartbeat copy holds just two files; the lazy
        # runs import must not break `validate` there.
        holders = tempfile.mkdtemp()
        try:
            for name in ("jstack_cli.py", "heartbeat.py"):
                shutil.copy(os.path.join(SKILL, name), os.path.join(holders, name))
            plan = os.path.join(holders, "PLAN.md")
            with open(plan, "w") as handle:
                handle.write("# Plan\n\n```jstack-graph\n%s\n```\n"
                             % json.dumps(graph(task("T1")), indent=2))
            proc = subprocess.run(
                [sys.executable, os.path.join(holders, "jstack_cli.py"),
                 "--plan", plan, "validate"],
                capture_output=True, text=True, cwd=holders)
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            self.assertIn("valid", proc.stdout)
        finally:
            shutil.rmtree(holders, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
