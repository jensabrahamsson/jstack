"""Tests for messages.py (the message queue). Run: python3 -m unittest discover -s delivery-graph/tests

All data is synthetic. Git tests build temporary repositories with a
linked worktree. Message bodies carry sentinel and shell-shaped text
that must be stored as data only: never executed, escaped on display.
"""

import contextlib
import datetime
import io
import json
import multiprocessing
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import messages  # noqa: E402

BASE_SHA = "a" * 40
NOW = datetime.datetime(2026, 12, 11, 10, 0, 0, tzinfo=datetime.timezone.utc)
REPLY_ID = "20261211T100000Z-0123456789abcdef"


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R6", "R7"],
        "acceptance_criteria": ["T5-AC1"], "blocked_by": [],
        "scope": ["delivery-graph/messages.py"], "status": "in_progress",
        "branch": "feat/t5", "base_sha": BASE_SHA, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


def graph(*tasks):
    return {"version": 1, "questions": [], "tasks": list(tasks)}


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


def _write_worker(directory, index, queue):
    try:
        msg = messages.new_message(
            "T1", "builder", "T1-builder-a1-worker%d" % index, "coordinator",
            "progress", "concurrent body %d" % index, now=NOW)
        messages.write_message(directory, msg)
        queue.put(("ok", msg["id"]))
    except Exception as exc:  # surfaced to the parent as a test failure
        queue.put(("error", "%s: %s" % (type(exc).__name__, exc)))


class TestPathsAndValidation(unittest.TestCase):
    def test_msg_dir_for_explicit_and_refusal(self):
        explicit = messages.msg_dir_for(None, "relative/msgs")
        self.assertTrue(os.path.isabs(explicit))
        with self.assertRaises(messages.MessageError):
            messages.msg_dir_for(None, None)

    def test_valid_message_and_builder_status(self):
        g = graph(task("T1"), task("T2", status="ready"))
        msg = messages.new_message("T1", "builder", "T1-builder-a1-0123abcd",
                                   "coordinator", "question", "which file?",
                                   base_sha=BASE_SHA, now=NOW)
        self.assertEqual(messages.validate_message(msg, g), [])
        wrong_status = messages.new_message(
            "T2", "builder", "T2-builder-a1-0123abcd", "coordinator",
            "question", "which file?", now=NOW)
        errors = messages.validate_message(wrong_status, g)
        self.assertTrue(any("builder may send only" in e for e in errors), errors)
        # Without a graph the status rule is skipped (readers stay stable).
        self.assertEqual(messages.validate_message(wrong_status, None), [])

    def test_role_type_matrix(self):
        g = graph(task("T1"))
        cases = [
            ("builder", "answer", REPLY_ID, True),
            ("builder", "done-claim", None, False),
            ("reviewer", "question", None, True),
            ("reviewer", "blocked", None, False),
            ("expert", "answer", None, True),       # answer needs reply_to
            ("expert", "answer", REPLY_ID, False),
            ("expert", "question", None, True),
            ("coordinator", "answer", None, False),
            ("coordinator", "done-claim", None, False),
        ]
        for role, type_, reply_to, refused in cases:
            msg = messages.new_message("T1", role, "T1-%s-a1-0123abcd" % role,
                                       "coordinator", type_, "body text",
                                       reply_to=reply_to, now=NOW)
            errors = messages.validate_message(msg, g)
            self.assertEqual(bool(errors), refused, (role, type_, reply_to, errors))

    def test_shape_refusals(self):
        g = graph(task("T1"))
        good = messages.new_message("T1", "builder", "T1-builder-a1-0123abcd",
                                    "coordinator", "question", "body", now=NOW)

        def mutated(**kw):
            msg = json.loads(json.dumps(good))
            msg.update(kw)
            return msg

        cases = [
            mutated(v=2),
            mutated(id="../escape"),
            mutated(ts="2026-12-11T10:00:00"),  # no timezone
            mutated(task="T9"),
            mutated(to="wizard"),
            mutated(to="expert:Bad_Name"),
            mutated(type="shout"),
            mutated(body="   "),
            mutated(extra="never stored"),
        ]
        for msg in cases:
            self.assertTrue(messages.validate_message(msg, g), msg)
        bad_sha = json.loads(json.dumps(good))
        bad_sha["refs"]["tip_sha"] = "abc123"
        self.assertTrue(messages.validate_message(bad_sha, g))
        bad_role = json.loads(json.dumps(good))
        bad_role["from"] = {"role": "wizard", "run": "T1-wizard-a1-0123abcd"}
        self.assertTrue(messages.validate_message(bad_role, g))

    def test_body_cap_is_utf8_bytes(self):
        g = graph(task("T1"))
        at_cap = messages.new_message("T1", "builder", "T1-builder-a1-0123abcd",
                                      "coordinator", "progress",
                                      "x" * messages.BODY_MAX_BYTES, now=NOW)
        self.assertEqual(messages.validate_message(at_cap, g), [])
        over = messages.new_message("T1", "builder", "T1-builder-a1-0123abcd",
                                    "coordinator", "progress",
                                    "x" * (messages.BODY_MAX_BYTES + 1), now=NOW)
        self.assertTrue(messages.validate_message(over, g))
        multibyte = messages.new_message("T1", "builder", "T1-builder-a1-0123abcd",
                                         "coordinator", "progress",
                                         "é" * 9000, now=NOW)  # 18000 UTF-8 bytes
        self.assertTrue(messages.validate_message(multibyte, g))


class TestStorage(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.msgs = os.path.join(self.dir, "messages")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def msg(self, **kw):
        over = {"task": "T1", "from_role": "builder",
                "from_run": "T1-builder-a1-0123abcd", "to": "coordinator",
                "type_": "progress", "body": "hello", "now": NOW}
        over.update(kw)
        return messages.new_message(**over)

    def test_write_read_roundtrip_sorted_and_mode(self):
        later = self.msg(body="later", now=NOW + datetime.timedelta(hours=1))
        early = self.msg(body="early")
        messages.write_message(self.msgs, later)
        messages.write_message(self.msgs, early)
        got, corrupt = messages.read_messages(self.msgs)
        self.assertEqual(corrupt, 0)
        self.assertEqual([m["body"] for m in got], ["early", "later"])
        mode = stat.S_IMODE(os.stat(os.path.join(
            self.msgs, early["id"] + ".json")).st_mode)
        self.assertEqual(mode, 0o600)

    def test_write_refuses_overwrite_and_unknown_reply(self):
        msg = self.msg()
        messages.write_message(self.msgs, msg)
        with self.assertRaises(messages.MessageError):
            messages.write_message(self.msgs, msg)
        self.assertEqual(messages.get_message(self.msgs, msg["id"]), msg)
        orphan = self.msg(reply_to="20261211T100000Z-ffffffffffffffff")
        with self.assertRaises(messages.MessageError):
            messages.write_message(self.msgs, orphan)
        self.assertFalse(os.path.exists(os.path.join(
            self.msgs, orphan["id"] + ".json")))

    def test_corrupt_skipped_and_counted_ack_not_counted(self):
        good = self.msg()
        messages.write_message(self.msgs, good)
        messages.ack_message(self.msgs, good["id"], "coordinator", now=NOW)
        with open(os.path.join(self.msgs, "broken.json"), "w") as handle:
            handle.write("{not json")
        with open(os.path.join(self.msgs, "wrong.json"), "w") as handle:
            json.dump({"v": 99}, handle)
        impostor = self.msg(body="sneaky")
        with open(os.path.join(self.msgs, "other-name.json"), "w") as handle:
            json.dump(impostor, handle)  # file name does not match its id
        got, corrupt = messages.read_messages(self.msgs)
        self.assertEqual(corrupt, 3)  # the ack file is not a message
        self.assertEqual([m["id"] for m in got], [good["id"]])
        self.assertTrue(messages.is_acked(self.msgs, good["id"]))

    def test_missing_fcntl_fails_closed(self):
        """Without fcntl the queue lock refuses instead of writing unlocked."""
        msg = self.msg()
        with mock.patch.object(messages, "fcntl", None):
            with self.assertRaises(messages.MessageError) as caught:
                messages.write_message(self.msgs, msg)
        self.assertIn("fcntl", str(caught.exception))
        written = [n for n in os.listdir(self.msgs) if n.endswith(".json")] \
            if os.path.isdir(self.msgs) else []
        self.assertEqual(written, [])
        messages.write_message(self.msgs, msg)
        with mock.patch.object(messages, "fcntl", None):
            with self.assertRaises(messages.MessageError) as caught:
                messages.ack_message(self.msgs, msg["id"], "coordinator", now=NOW)
        self.assertIn("fcntl", str(caught.exception))
        self.assertFalse(messages.is_acked(self.msgs, msg["id"]))

    def test_ack_idempotent_and_unknown_refused(self):
        msg = self.msg()
        messages.write_message(self.msgs, msg)
        ack = messages.ack_message(self.msgs, msg["id"], "coordinator", now=NOW)
        self.assertEqual(ack["by"], "coordinator")
        again = messages.ack_message(
            self.msgs, msg["id"], "coordinator",
            now=NOW + datetime.timedelta(minutes=5))
        self.assertEqual(again["by"], "coordinator")
        with self.assertRaises(messages.MessageError):
            messages.ack_message(self.msgs, "20261211T100000Z-0000000000000000",
                                 "coordinator", now=NOW)
        with self.assertRaises(messages.MessageError):
            messages.get_message(self.msgs, "../escape")

    def test_concurrent_writes_all_land(self):
        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:
            self.skipTest("fork context unavailable")
        queue = ctx.Queue()
        procs = [ctx.Process(target=_write_worker, args=(self.msgs, i, queue))
                 for i in range(6)]
        for proc in procs:
            proc.start()
        results = [queue.get(timeout=30) for _ in procs]
        for proc in procs:
            proc.join(timeout=30)
        self.assertTrue(all(status == "ok" for status, _ in results), results)
        got, corrupt = messages.read_messages(self.msgs)
        self.assertEqual((len(got), corrupt), (6, 0))


class QueueCase(unittest.TestCase):
    """A temp git repo (main checkout) with one linked worktree and a plan."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "SKILL.md"), "w") as handle:
            handle.write("declared context\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.worktree = os.path.join(self.dir, "wt-t1")
        git(self.repo, "worktree", "add", "-q", "-b", "feat/t1", self.worktree, "HEAD")
        self.plan = os.path.join(self.repo, "PLAN.md")
        g = graph(task("T1", base_sha=self.base, worktree=self.worktree),
                  task("T2", base_sha=self.base, status="ready",
                       branch="feat/t2", worktree=None))
        with open(self.plan, "w") as handle:
            handle.write("# Plan\n\n%s\nplaceholder\n%s\n\n```jstack-graph\n%s\n```\n"
                         % (jc.VIEW_START, jc.VIEW_END, json.dumps(g, indent=2)))
        self.msgs_dir = messages.msg_dir_for(self.repo)
        self.builder_run = self.register_run("builder", "T1")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def register_run(self, role, task_id="T1", attempt=1):
        code, out, _ = run_cli(
            "--plan", self.plan, "run", "register", "--task", task_id,
            "--role", role, "--vendor", "muse", "--model", "muse-ember-1.1",
            "--attempt", str(attempt), "--base", self.base)
        self.assertEqual(code, 0, out)
        return out.split(":")[0].strip()

    def send(self, repo=None, **over):
        args = ["--task", "T1", "--from-run", self.builder_run,
                "--to", "coordinator", "--type", "question",
                "--body", "need a decision"]
        for key, value in over.items():
            flag = "--%s" % key.replace("_", "-")
            if value is None:
                continue
            if flag in args:
                args[args.index(flag) + 1] = value
            else:
                args += [flag, value]
        argv = ["--plan", self.plan]
        if repo:
            argv += ["--repo", repo]
        return run_cli(*argv, "msg", "send", *args)

    def msg_files(self):
        if not os.path.isdir(self.msgs_dir):
            return []
        return sorted(n for n in os.listdir(self.msgs_dir)
                      if n.endswith(".json") and not n.endswith(".ack.json"))

    def listed(self, *extra):
        code, out, _ = run_cli("--plan", self.plan, "msg", "list", "--json", *extra)
        self.assertEqual(code, 0, out)
        return json.loads(out)

    def sent_id(self, out):
        return out.split(":")[0].strip()

    def plan_bytes(self):
        with open(self.plan, "rb") as handle:
            return handle.read()


class TestCliQueue(QueueCase):
    def test_send_and_list_roundtrip(self):
        code, out, _ = self.send(tip=self.base)
        self.assertEqual(code, 0, out)
        mid = self.sent_id(out)
        self.assertEqual(self.msg_files(), [mid + ".json"])
        payload = self.listed("--to", "coordinator", "--task", "T1", "--unacked")
        self.assertEqual(payload["corrupt_files"], 0)
        self.assertEqual(len(payload["messages"]), 1)
        shown = payload["messages"][0]
        self.assertEqual(shown["id"], mid)
        self.assertEqual(shown["task"], "T1")
        self.assertEqual(shown["type"], "question")
        self.assertEqual(shown["body"], "need a decision")
        self.assertEqual(shown["from"], {"role": "builder", "run": self.builder_run})
        self.assertEqual(shown["refs"]["tip_sha"], self.base)
        self.assertFalse(shown["acked"])
        self.assertIsNone(shown["ack"])

    def test_send_unknown_task_refused_without_file(self):
        code, out, _ = self.send(task="T9")
        self.assertEqual(code, 1)
        self.assertIn("unknown task T9", out)
        self.assertEqual(self.msg_files(), [])

    def test_send_bad_sha_refused_without_file(self):
        for over in ({"tip": "abc123"}, {"base": "z" * 40}):
            code, out, _ = self.send(**over)
            self.assertEqual(code, 1, (over, out))
            self.assertIn("40-hex", out)
            self.assertEqual(self.msg_files(), [])

    def test_send_body_size_cap_without_file(self):
        code, out, _ = self.send(body="x" * (messages.BODY_MAX_BYTES + 1))
        self.assertEqual(code, 1)
        self.assertIn("over the %d-byte cap" % messages.BODY_MAX_BYTES, out)
        self.assertEqual(self.msg_files(), [])
        code, out, _ = self.send(body="x" * messages.BODY_MAX_BYTES)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.msg_files()), 1)

    def test_empty_question_and_unknown_type_recipient_refused(self):
        for over in ({"body": "   "}, {"type": "shout"}, {"to": "wizard"},
                     {"to": "expert:Bad_Name"}):
            code, out, _ = self.send(**over)
            self.assertEqual(code, 1, (over, out))
            self.assertEqual(self.msg_files(), [], over)

    def test_builder_role_type_matrix_cli(self):
        # A builder may not send `answer`; an expert may send only `answer`
        # and only with reply_to; a reviewer only progress/blocked.
        code, _, _ = self.send(type="answer", reply_to=REPLY_ID)
        self.assertEqual(code, 1)
        self.assertEqual(self.msg_files(), [])
        code, out, _ = self.send(type="done-claim", body="ready for review")
        self.assertEqual(code, 0, out)
        question_id = self.sent_id(self.send()[1])
        reviewer_run = self.register_run("reviewer", "T1")
        code, _, _ = self.send(from_run=reviewer_run, type="question")
        self.assertEqual(code, 1)
        code, _, _ = self.send(from_run=reviewer_run, type="blocked",
                               body="waiting on tests")
        self.assertEqual(code, 0)
        expert_run = self.register_run("expert", "T1")
        code, _, _ = self.send(from_run=expert_run, type="answer",
                               to="builder", body="see messages.py:10")
        self.assertEqual(code, 1)  # no reply_to
        code, out, _ = self.send(from_run=expert_run, type="answer",
                                 to="builder", body="see messages.py:10",
                                 reply_to=question_id, tip=self.base)
        self.assertEqual(code, 0, out)
        coordinator_run = self.register_run("coordinator", "T1")
        code, _, _ = self.send(from_run=coordinator_run, type="answer",
                               to="builder", body="proceed")
        self.assertEqual(code, 0)

    def test_builder_wrong_task_status_refused(self):
        t2_run = self.register_run("builder", "T2")
        code, out, _ = self.send(from_run=t2_run, task="T2")
        self.assertEqual(code, 1)
        self.assertIn("builder may send only", out)
        self.assertEqual(self.msg_files(), [])
        coordinator_run = self.register_run("coordinator", "T2")
        code, _, _ = self.send(from_run=coordinator_run, task="T2")
        self.assertEqual(code, 0)  # the status rule binds builders only

    def test_unknown_run_and_role_mismatch_refused(self):
        code, out, _ = self.send(from_run="T1-builder-a1-0000beef")
        self.assertEqual(code, 1)
        self.assertIn("sender", out)
        self.assertEqual(self.msg_files(), [])
        code, out, _ = self.send(from_role="reviewer")
        self.assertEqual(code, 1)
        self.assertIn("does not match", out)
        self.assertEqual(self.msg_files(), [])
        code, _, _ = self.send(from_role="builder")
        self.assertEqual(code, 0)  # matching claim is fine

    def test_run_for_other_task_and_finished_run_refused(self):
        coordinator_t1 = self.register_run("coordinator", "T1")
        code, out, _ = self.send(from_run=coordinator_t1, task="T2")
        self.assertEqual(code, 1)
        self.assertIn("is for task T1, not T2", out)
        self.assertEqual(self.msg_files(), [])
        finished = self.register_run("builder", "T1", attempt=9)
        code, out, _ = run_cli("--plan", self.plan, "run", "finish", finished,
                               "--exit-code", "0")
        self.assertEqual(code, 0, out)
        code, out, _ = self.send(from_run=finished)
        self.assertEqual(code, 1)
        self.assertIn("finished", out)
        self.assertEqual(self.msg_files(), [])

    def test_reply_to_unknown_refused_without_file(self):
        coordinator_run = self.register_run("coordinator", "T1")
        code, out, _ = self.send(from_run=coordinator_run, type="answer",
                                 to="builder", body="orphan",
                                 reply_to="20261211T100000Z-aaaaaaaaaaaaaaaa")
        self.assertEqual(code, 1)
        self.assertIn("does not name a queued message", out)
        self.assertEqual(self.msg_files(), [])

    def test_ack_idempotent_and_unacked_filter(self):
        mid = self.sent_id(self.send()[1])
        code, out, _ = run_cli("--plan", self.plan, "msg", "ack", mid,
                               "--by", "coordinator")
        self.assertEqual(code, 0, out)
        code, out, _ = run_cli("--plan", self.plan, "msg", "ack", mid,
                               "--by", "coordinator")
        self.assertEqual(code, 0, out)  # idempotent repeat
        self.assertEqual(self.listed("--unacked")["messages"], [])
        payload = self.listed()
        self.assertTrue(payload["messages"][0]["acked"])
        self.assertEqual(payload["messages"][0]["ack"]["by"], "coordinator")
        # Acking by a registered run id works too; unknown parties refuse.
        code, _, _ = run_cli("--plan", self.plan, "msg", "ack", mid,
                             "--by", self.builder_run)
        self.assertEqual(code, 0)
        code, _, _ = run_cli("--plan", self.plan, "msg", "ack", mid,
                             "--by", "wizard")
        self.assertEqual(code, 1)
        code, _, _ = run_cli("--plan", self.plan, "msg", "ack",
                             "20261211T100000Z-0000000000000000",
                             "--by", "coordinator")
        self.assertEqual(code, 1)

    def test_corrupt_file_skipped_and_counted(self):
        mid = self.sent_id(self.send()[1])
        run_cli("--plan", self.plan, "msg", "ack", mid, "--by", "coordinator")
        with open(os.path.join(self.msgs_dir, "broken.json"), "w") as handle:
            handle.write("{not json")
        with open(os.path.join(self.msgs_dir, "wrong.json"), "w") as handle:
            json.dump({"v": 99, "id": "wrong"}, handle)
        payload = self.listed()
        self.assertEqual(payload["corrupt_files"], 2)  # ack file not counted
        self.assertEqual([m["id"] for m in payload["messages"]], [mid])
        code, out, _ = run_cli("--plan", self.plan, "msg", "list")
        self.assertEqual(code, 0)
        self.assertIn(mid, out)
        self.assertIn("skipped 2 corrupt", out)

    def test_show_roundtrip_escapes_body_and_unknown_refused(self):
        body = "first line\nsecond $(touch %s) `tick` é" % os.path.join(self.dir, "pwned")
        path = os.path.join(self.dir, "body.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        code, out, _ = run_cli("--plan", self.plan, "msg", "send", "--task", "T1",
                               "--from-run", self.builder_run, "--to", "coordinator",
                               "--type", "question", "--body-file", path)
        self.assertEqual(code, 0, out)
        mid = self.sent_id(out)
        self.assertEqual(messages.get_message(self.msgs_dir, mid)["body"], body)
        code, out, _ = run_cli("--plan", self.plan, "msg", "show", mid)
        self.assertEqual(code, 0, out)
        self.assertIn("body: %s" % json.dumps(body), out)  # escaped, one line
        self.assertNotIn("\nsecond", out)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pwned")))
        code, out, _ = run_cli("--plan", self.plan, "msg", "show", mid, "--json")
        self.assertEqual(json.loads(out)["body"], body)
        for bad in ("20261211T100000Z-0000000000000000", "../escape"):
            code, _, _ = run_cli("--plan", self.plan, "msg", "show", bad)
            self.assertEqual(code, 1, bad)

    def test_shared_git_common_dir_visibility(self):
        # AC1: send from the linked worktree, list from the main checkout.
        code, out, _ = self.send(repo=self.worktree)
        self.assertEqual(code, 0, out)
        mid = self.sent_id(out)
        expected = os.path.join(self.repo, ".git", "jstack", "messages", mid + ".json")
        self.assertTrue(os.path.isfile(expected), expected)
        self.assertEqual(messages.msg_dir_for(self.repo),
                         messages.msg_dir_for(self.worktree))
        payload = self.listed("--to", "coordinator", "--unacked")
        self.assertEqual([m["id"] for m in payload["messages"]], [mid])

    def test_done_claim_changes_no_status_or_evidence(self):
        # AC3: a done-claim is transport only (R7). Plan bytes and the
        # graph's status/review/tip/verifications all stay put.
        before = self.plan_bytes()
        _text, before_graph = jc.load_plan(self.plan)
        before_task = json.loads(json.dumps(jc.tasks_by_id(before_graph)["T1"]))
        code, out, _ = self.send(type="done-claim", body="all done, trust me",
                                 tip=self.base)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.plan_bytes(), before)
        _text, after_graph = jc.load_plan(self.plan)
        after_task = jc.tasks_by_id(after_graph)["T1"]
        self.assertEqual(after_task, before_task)
        self.assertEqual(after_task["status"], "in_progress")
        self.assertIsNone(after_task["review"])
        self.assertEqual(after_task["verifications"], [])
        self.assertIsNone(after_task["tip_sha"])

    def test_msg_commands_do_not_modify_plan(self):
        before = self.plan_bytes()
        code, out, _ = self.send()
        self.assertEqual(code, 0, out)
        mid = self.sent_id(out)
        for argv in (["msg", "list"], ["msg", "list", "--json", "--unacked"],
                     ["msg", "show", mid], ["msg", "show", mid, "--json"],
                     ["msg", "ack", mid, "--by", "coordinator"]):
            code, _, _ = run_cli("--plan", self.plan, *argv)
            self.assertEqual(code, 0, argv)
            self.assertEqual(self.plan_bytes(), before, argv)
        # Refused sends write no plan bytes either.
        code, _, _ = self.send(task="T9")
        self.assertEqual(code, 1)
        self.assertEqual(self.plan_bytes(), before)
