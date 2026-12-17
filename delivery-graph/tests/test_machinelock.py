"""Tests for machinelock.py (machine-wide heavy-work lock, T4).

Run: python3 -m unittest discover -s delivery-graph/tests

Every test uses a temporary HOME and/or an explicit --lock-dir in a
temporary directory: the real ~/.local/share/jstack is never read
or written here.
"""

import contextlib
import datetime
import hashlib
import io
import json
import multiprocessing
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import machinelock  # noqa: E402

ALIVE = lambda pid: True   # noqa: E731
DEAD = lambda pid: False   # noqa: E731


def starts(mapping):
    """A process_start probe returning the start recorded for each pid."""
    return lambda pid: mapping.get(pid)


def _acquire_worker(project, home, barrier, results_dir, index):
    barrier.wait()
    try:
        machinelock.acquire(project, run_id="run-%d" % index, pid=1000 + index,
                            home=home, timeout=0, pid_alive=ALIVE,
                            process_start=lambda pid: "start-%d" % pid)
        outcome = "acquired"
    except machinelock.LockHeldError as exc:
        outcome = "held:%s" % exc
    pathlib.Path(os.path.join(results_dir, "%d.txt" % index)).write_text(outcome)


class LockCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="machinelock-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.home)
        os.makedirs(self.repo)
        self.plan = os.path.join(self.repo, "PLAN.md")
        pathlib.Path(self.plan).write_text("# Test plan\n", encoding="utf-8")
        self.lock_dir = os.path.join(self.tmp, "shared")

    def holder_file(self):
        return machinelock.holder_path(home=self.home)

    def kwargs(self, **extra):
        base = {"home": self.home}
        base.update(extra)
        return base

    def plan_bytes(self):
        return pathlib.Path(self.plan).read_bytes()

    def write_holder_raw(self, record):
        target = self.holder_file()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        pathlib.Path(target).write_text(json.dumps(record), encoding="utf-8")


class TestAcquireAndShow(LockCase):
    def test_acquire_records_project_run_pid_and_time(self):
        record = machinelock.acquire(
            "repo-a", run_id="T4-builder-a1-aaaaaaaa", pid=4242,
            label="heavy tests", **self.kwargs(process_start=lambda pid: "boot-1"))
        self.assertEqual(record["project"], "repo-a")
        self.assertEqual(record["run_id"], "T4-builder-a1-aaaaaaaa")
        self.assertEqual(record["pid"], 4242)
        self.assertEqual(record["pid_start"], "boot-1")
        self.assertTrue(record["acquired_at"])
        view = machinelock.read_holder(home=self.home,
                                       pid_alive=ALIVE,
                                       process_start=lambda pid: "boot-1")
        self.assertTrue(view["held"])
        self.assertEqual(view["state"], "live")
        self.assertIn("repo-a", view["line"])
        self.assertIn("T4-builder-a1-aaaaaaaa", view["line"])
        self.assertIn("4242", view["line"])
        self.assertIn("heavy tests", view["line"])

    def test_second_acquire_refused_with_holder_named(self):
        """AC1: a second take is refused and names the holder."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))
        before = pathlib.Path(self.holder_file()).read_bytes()
        with self.assertRaises(machinelock.LockHeldError) as caught:
            machinelock.acquire("repo-b", run_id="run-b", pid=222,
                                timeout=0, pid_alive=ALIVE,
                                **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        message = str(caught.exception)
        self.assertIn("repo-a", message)
        self.assertIn("run-a", message)
        self.assertIn("111", message)
        self.assertEqual(caught.exception.holder["project"], "repo-a")
        self.assertEqual(pathlib.Path(self.holder_file()).read_bytes(), before)

    def test_second_acquire_queues_until_timeout_then_succeeds(self):
        """AC1 queue branch: waiting acquire takes the lock on release."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))

        def release_soon():
            time.sleep(0.3)
            machinelock.release(run_id="run-a", **self.kwargs())

        thread = threading.Thread(target=release_soon)
        thread.start()
        try:
            record = machinelock.acquire(
                "repo-b", run_id="run-b", pid=222, timeout=5,
                poll_interval=0.02, pid_alive=ALIVE,
                **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        finally:
            thread.join(10)
        self.assertEqual(record["project"], "repo-b")

    def test_second_acquire_times_out_naming_holder(self):
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))
        started = time.monotonic()
        with self.assertRaises(machinelock.LockHeldError) as caught:
            machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0.3,
                                poll_interval=0.02, pid_alive=ALIVE,
                                **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("repo-a", str(caught.exception))

    def test_show_free_lock_creates_nothing(self):
        view = machinelock.read_holder(home=self.home)
        self.assertEqual(view["state"], "free")
        self.assertEqual(view["line"], "heavy-work lock: free")
        self.assertFalse(os.path.exists(self.holder_file()))

    def test_acquire_refuses_bad_identity_without_writing(self):
        for bad in ("", "  ", 7):
            with self.assertRaises(machinelock.LockError, msg=repr(bad)):
                machinelock.acquire(bad, home=self.home)
        with self.assertRaises(machinelock.LockError):
            machinelock.acquire("repo-a", pid=0, home=self.home)
        with self.assertRaises(machinelock.LockError):
            machinelock.acquire("repo-a", pid=-3, home=self.home)
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")


class TestStaleHolder(LockCase):
    def test_dead_holder_can_be_replaced(self):
        """AC2: a provably dead holder (dead pid, provable time) is replaced."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))
        record = machinelock.acquire(
            "repo-b", run_id="run-b", pid=222, timeout=0, pid_alive=DEAD,
            **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        self.assertEqual(record["project"], "repo-b")
        view = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                       process_start=lambda pid: "s2")
        self.assertEqual(view["holder"]["project"], "repo-b")

    def test_living_holder_is_never_replaced(self):
        """AC2: a live holder blocks even a long wait that times out."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))
        before = pathlib.Path(self.holder_file()).read_bytes()
        with self.assertRaises(machinelock.LockHeldError):
            machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0.2,
                                poll_interval=0.02, pid_alive=ALIVE,
                                **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        self.assertEqual(pathlib.Path(self.holder_file()).read_bytes(), before)

    def test_reused_pid_holder_can_be_replaced(self):
        """AC2 start-time check: alive pid, different start = original gone."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "original-start"))
        view = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                       process_start=lambda pid: "later-start")
        self.assertEqual(view["state"], "dead")
        self.assertIn("pid reuse", view["reason"])
        record = machinelock.acquire(
            "repo-b", run_id="run-b", pid=222, timeout=0, pid_alive=ALIVE,
            **self.kwargs(process_start=lambda pid: "later-start"))
        self.assertEqual(record["project"], "repo-b")

    def test_matching_start_time_stays_live_and_wording_is_honest(self):
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "same-start"))
        view = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                       process_start=lambda pid: "same-start")
        self.assertEqual(view["state"], "live")
        # Without a recorded start time the line must not overclaim.
        machinelock.release(run_id="run-a", **self.kwargs())
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            pid_start=None,
                            **self.kwargs(process_start=lambda pid: None))
        view = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                       process_start=lambda pid: "anything")
        self.assertEqual(view["state"], "live")
        self.assertIn("pid reuse is not excluded", view["line"])

    def test_no_pid_holder_is_unknown_and_never_stale(self):
        machinelock.acquire("repo-a", run_id="run-a", **self.kwargs())
        view = machinelock.read_holder(home=self.home, pid_alive=DEAD)
        self.assertEqual(view["state"], "unknown")
        self.assertIn("no pid recorded", view["reason"])
        with self.assertRaises(machinelock.LockHeldError):
            machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0,
                                pid_alive=DEAD, **self.kwargs())

    def test_dead_pid_with_unprovable_time_is_not_cleaned_up(self):
        """Dead holder cleaned only after pid AND time provable."""
        base = {"v": 1, "project": "repo-a", "run_id": "run-a", "pid": 111,
                "pid_start": None, "label": None}
        for stamp in ("not-a-time", None, "2999-01-01T00:00:00+00:00"):
            record = dict(base, acquired_at=stamp)
            self.write_holder_raw(record)
            view = machinelock.read_holder(home=self.home, pid_alive=DEAD)
            if stamp is None or stamp == "not-a-time":
                self.assertEqual(view["state"], "corrupt", repr(stamp))
            else:
                self.assertEqual(view["state"], "unknown", repr(stamp))
            with self.assertRaises(machinelock.LockError, msg=repr(stamp)):
                machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0,
                                    pid_alive=DEAD, **self.kwargs())

    def test_corrupt_holder_is_never_silently_overwritten(self):
        target = self.holder_file()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        pathlib.Path(target).write_text("{not json", encoding="utf-8")
        view = machinelock.read_holder(home=self.home)
        self.assertEqual(view["state"], "corrupt")
        with self.assertRaises(machinelock.LockHeldError) as caught:
            machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0,
                                pid_alive=DEAD, **self.kwargs())
        self.assertIn("corrupt", str(caught.exception))
        self.assertEqual(pathlib.Path(target).read_text(), "{not json")
        with self.assertRaises(machinelock.LockError):
            machinelock.release(run_id="run-b", **self.kwargs())
        self.assertEqual(pathlib.Path(target).read_text(), "{not json")

    def test_really_dead_pid_can_be_replaced(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        dead_pid = child.pid
        machinelock.acquire("repo-a", run_id="run-a", pid=dead_pid,
                            **self.kwargs(process_start=lambda pid: None))
        record = machinelock.acquire("repo-b", run_id="run-b", pid=child.pid + 424242,
                                     timeout=0,
                                     **self.kwargs(process_start=lambda pid: None))
        self.assertEqual(record["project"], "repo-b")


class TestReleaseIdentity(LockCase):
    def setUp(self):
        super().setUp()
        machinelock.acquire("repo-a", run_id="run-a", pid=111, pid_start="s1",
                            **self.kwargs(process_start=lambda pid: "s1"))

    def test_holder_releases_by_run_id(self):
        removed = machinelock.release(run_id="run-a", **self.kwargs())
        self.assertEqual(removed["project"], "repo-a")
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")

    def test_wrong_run_id_refused_and_holder_remains(self):
        for kwargs in ({"run_id": "run-b"},
                       {"run_id": "run-b", "pid": 111},
                       {"run_id": "run-a", "pid": 222},
                       {"run_id": "run-a", "pid_start": "other"},
                       {"pid": 111}):
            with self.assertRaises(machinelock.LockError, msg=repr(kwargs)):
                machinelock.release(**dict(kwargs, **self.kwargs()))
            self.assertEqual(machinelock.read_holder(home=self.home)["holder"]["run_id"],
                             "run-a")

    def test_release_without_identity_refused(self):
        with self.assertRaises(machinelock.LockError):
            machinelock.release(**self.kwargs())
        self.assertTrue(machinelock.read_holder(home=self.home)["held"])

    def test_release_when_free_refused(self):
        machinelock.release(run_id="run-a", **self.kwargs())
        with self.assertRaises(machinelock.LockError):
            machinelock.release(run_id="run-a", **self.kwargs())

    def test_pid_only_holder_releases_by_pid_and_start(self):
        machinelock.release(run_id="run-a", **self.kwargs())
        machinelock.acquire("repo-a", pid=555, pid_start="start-555",
                            **self.kwargs(process_start=lambda pid: "start-555"))
        with self.assertRaises(machinelock.LockError):
            machinelock.release(pid=556, **self.kwargs())
        with self.assertRaises(machinelock.LockError):
            machinelock.release(pid=555, pid_start="wrong", **self.kwargs())
        with self.assertRaises(machinelock.LockError):
            machinelock.release(run_id="anything", **self.kwargs())
        removed = machinelock.release(pid=555, pid_start="start-555", **self.kwargs())
        self.assertEqual(removed["pid"], 555)

    def test_context_manager_holds_and_releases(self):
        machinelock.release(run_id="run-a", **self.kwargs())
        with machinelock.heavy_lock("repo-a", run_id=None, home=self.home,
                                    process_start=lambda pid: "ctx-start") as record:
            self.assertEqual(record["pid"], os.getpid())
            held = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                           process_start=lambda pid: "ctx-start")
            self.assertEqual(held["state"], "live")
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")


class TestNoPlanTouchAndCli(LockCase):
    def run_cli(self, argv, env_home=True):
        out = io.StringIO()
        env = {"HOME": self.home} if env_home else {}
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out):
                code = jc.main(argv)
        return code, out.getvalue()

    def test_lock_operations_touch_no_plan_file(self):
        """AC3: acquire, refused acquire, show and release leave the plan
        bytes exactly as they were (content and digest)."""
        before = self.plan_bytes()
        digest = hashlib.sha256(before).hexdigest()
        code, out = self.run_cli(["--plan", self.plan, "lock", "acquire",
                                  "--project", "repo-a", "--run-id", "run-a",
                                  "--pid", str(os.getpid())])
        self.assertEqual(code, 0, out)
        code, out = self.run_cli(["--plan", self.plan, "lock", "acquire",
                                  "--project", "repo-b", "--run-id", "run-b"])
        self.assertEqual(code, 1, out)
        self.assertIn("repo-a", out)
        code, out = self.run_cli(["--plan", self.plan, "lock", "show"])
        self.assertEqual(code, 0, out)
        self.assertIn("run-a", out)
        code, out = self.run_cli(["--plan", self.plan, "lock", "release",
                                  "--run-id", "run-a"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.plan_bytes(), before)
        self.assertEqual(hashlib.sha256(self.plan_bytes()).hexdigest(), digest)
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")

    def test_cli_acquire_without_pid_does_not_record_cli_pid(self):
        """The T1 trap: the short-lived CLI pid must never be recorded,
        or the holder would read as dead at once and be stealable."""
        code, out = self.run_cli(["lock", "acquire", "--project", "repo-a",
                                  "--run-id", "run-a",
                                  "--lock-dir", self.lock_dir])
        self.assertEqual(code, 0, out)
        view = machinelock.read_holder(path=os.path.join(self.lock_dir,
                                                         machinelock.HOLDER_NAME))
        self.assertIsNone(view["holder"]["pid"])
        self.assertEqual(view["state"], "unknown")

    def test_cli_show_json_and_corrupt_exit(self):
        code, out = self.run_cli(["lock", "show", "--json",
                                  "--lock-dir", self.lock_dir])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["state"], "free")
        target = os.path.join(self.lock_dir, machinelock.HOLDER_NAME)
        os.makedirs(self.lock_dir, exist_ok=True)
        pathlib.Path(target).write_text("garbage", encoding="utf-8")
        code, out = self.run_cli(["lock", "show", "--lock-dir", self.lock_dir])
        self.assertEqual(code, 1, out)
        self.assertIn("corrupt", out)

    def test_cli_release_without_identity_exits_1(self):
        self.run_cli(["lock", "acquire", "--project", "repo-a",
                      "--run-id", "run-a", "--lock-dir", self.lock_dir])
        code, out = self.run_cli(["lock", "release", "--lock-dir", self.lock_dir])
        self.assertEqual(code, 1, out)
        view = machinelock.read_holder(
            path=os.path.join(self.lock_dir, machinelock.HOLDER_NAME))
        self.assertTrue(view["held"])

    def test_subprocess_acquire_show_and_refused_take(self):
        script = os.path.join(SKILL, "jstack")
        env = dict(os.environ, HOME=self.home)
        acquire = subprocess.run(
            [sys.executable, script, "lock", "acquire", "--project", "repo-a",
             "--run-id", "run-a", "--pid", str(os.getpid()),
             "--lock-dir", self.lock_dir],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(acquire.returncode, 0, acquire.stdout + acquire.stderr)
        before = self.plan_bytes()
        show = subprocess.run(
            [sys.executable, script, "lock", "show", "--lock-dir", self.lock_dir],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(show.returncode, 0, show.stdout + show.stderr)
        self.assertIn("repo-a", show.stdout)
        self.assertIn("run-a", show.stdout)
        second = subprocess.run(
            [sys.executable, script, "lock", "acquire", "--project", "repo-b",
             "--run-id", "run-b", "--lock-dir", self.lock_dir],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(second.returncode, 1, second.stdout + second.stderr)
        self.assertIn("repo-a", second.stdout)
        self.assertEqual(self.plan_bytes(), before)


class TestConcurrentAcquire(LockCase):
    def test_exactly_one_concurrent_acquire_wins(self):
        """The guard is held across check-and-take: N racing processes,
        exactly one holder, every loser refused naming that holder."""
        results = os.path.join(self.tmp, "results")
        os.makedirs(results)
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(8)
        procs = [ctx.Process(target=_acquire_worker,
                             args=("repo-%d" % i, self.home, barrier, results, i))
                 for i in range(8)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(60)
        for proc in procs:
            self.assertEqual(proc.exitcode, 0)
        outcomes = [pathlib.Path(os.path.join(results, "%d.txt" % i)).read_text()
                    for i in range(8)]
        winners = [i for i, outcome in enumerate(outcomes) if outcome == "acquired"]
        self.assertEqual(len(winners), 1, outcomes)
        for i, outcome in enumerate(outcomes):
            if i != winners[0]:
                self.assertIn("repo-%d" % winners[0], outcome)
        view = machinelock.read_holder(home=self.home, pid_alive=ALIVE,
                                       process_start=lambda pid: "start-%d" % pid)
        self.assertEqual(view["holder"]["project"], "repo-%d" % winners[0])


class TestReviewRound2(LockCase):
    """Regression tests for the T4 review round 2 findings."""

    def test_acquire_without_run_id_or_pid_refused(self):
        """Major: no identity means nobody can release or steal it."""
        with self.assertRaises(machinelock.LockError) as caught:
            machinelock.acquire("repo-a", **self.kwargs())
        message = str(caught.exception)
        self.assertIn("--run-id", message)
        self.assertIn("--pid", message)
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")
        self.assertFalse(os.path.exists(self.holder_file()))

    def test_cli_acquire_without_identity_exits_1(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(["lock", "acquire", "--project", "repo-a",
                            "--lock-dir", self.lock_dir])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("--run-id", out.getvalue())
        self.assertIn("--pid", out.getvalue())
        self.assertFalse(os.path.exists(
            os.path.join(self.lock_dir, machinelock.HOLDER_NAME)))

    def test_nonfinite_timeout_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(machinelock.LockError, msg=repr(bad)):
                machinelock.acquire("repo-a", run_id="run-a", timeout=bad,
                                    **self.kwargs())
        self.assertEqual(machinelock.read_holder(home=self.home)["state"], "free")

    def test_pid_only_release_requires_recorded_start(self):
        machinelock.acquire("repo-a", pid=555, pid_start="start-555",
                            **self.kwargs(process_start=lambda pid: "start-555"))
        with self.assertRaises(machinelock.LockError):
            machinelock.release(pid=555, **self.kwargs())
        self.assertTrue(machinelock.read_holder(home=self.home)["held"])
        removed = machinelock.release(pid=555, pid_start="start-555",
                                      **self.kwargs())
        self.assertEqual(removed["pid"], 555)

    def test_live_pid_releases_without_start_by_probe(self):
        # A holder that took the lock without --pid-start (acquire probed it)
        # can release by pid alone while it is alive: release probes the same
        # start time. A different start (pid reuse) or a dead pid still refuses.
        machinelock.acquire("repo-a", pid=555,
                            **self.kwargs(process_start=lambda pid: "start-555"))
        with self.assertRaises(machinelock.LockError) as caught:
            machinelock.release(pid=555, **self.kwargs(process_start=lambda pid: "reused"))
        self.assertIn("pass its --pid-start", str(caught.exception))
        with self.assertRaises(machinelock.LockError):
            machinelock.release(pid=555, **self.kwargs(process_start=lambda pid: None))
        self.assertTrue(machinelock.read_holder(home=self.home)["held"])
        removed = machinelock.release(pid=555, **self.kwargs(process_start=lambda pid: "start-555"))
        self.assertEqual(removed["pid"], 555)

    def test_lock_dir_from_environment(self):
        shared = os.path.join(self.home, "shared-lock")
        with mock.patch.dict(os.environ, {"JSTACK_LOCK_DIR": shared}):
            self.assertEqual(machinelock.holder_path(),
                             os.path.join(shared, machinelock.HOLDER_NAME))
            # an explicit home or path still wins over the environment
            self.assertTrue(machinelock.holder_path(home=self.home).startswith(self.home))
            self.assertEqual(machinelock.holder_path(path="/x/y.json"), "/x/y.json")

    def test_missing_fcntl_fails_closed(self):
        with mock.patch.object(machinelock, "fcntl", None):
            with self.assertRaises(machinelock.LockError) as caught:
                machinelock.acquire("repo-a", run_id="run-a", pid=111,
                                    **self.kwargs())
            self.assertIn("fcntl", str(caught.exception))
        self.assertFalse(os.path.exists(self.holder_file()))
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))
        with mock.patch.object(machinelock, "fcntl", None):
            with self.assertRaises(machinelock.LockError) as caught:
                machinelock.release(run_id="run-a", **self.kwargs())
            self.assertIn("fcntl", str(caught.exception))
        self.assertTrue(machinelock.read_holder(home=self.home)["held"])

    def test_windows_pid_probe_never_calls_os_kill(self):
        def boom(pid, sig):
            raise AssertionError("os.kill called on Windows path")

        with mock.patch.object(os, "name", "nt"):
            with mock.patch.object(os, "kill", boom):
                self.assertTrue(machinelock._pid_alive(12345))

    def test_queued_acquire_stamps_grant_time(self):
        machinelock.acquire("repo-a", run_id="run-a", pid=111,
                            **self.kwargs(process_start=lambda pid: "s1"))

        def release_later():
            time.sleep(0.6)
            machinelock.release(run_id="run-a", **self.kwargs())

        thread = threading.Thread(target=release_later)
        attempt_at = datetime.datetime.now(datetime.timezone.utc)
        thread.start()
        try:
            record = machinelock.acquire(
                "repo-b", run_id="run-b", pid=222, timeout=5,
                poll_interval=0.02, pid_alive=ALIVE,
                **self.kwargs(process_start=starts({111: "s1", 222: "s2"})))
        finally:
            thread.join(10)
        granted_at = datetime.datetime.fromisoformat(record["acquired_at"])
        self.assertGreaterEqual(granted_at, attempt_at + datetime.timedelta(seconds=0.4))

    def test_ps_probe_timeout_is_tightly_bounded(self):
        seen = {}

        class Done:
            stdout = "  Wed Dec 11 10:00:00 2026\n"

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return Done()

        with mock.patch.object(machinelock.subprocess, "run", fake_run):
            value = machinelock._process_start_time(987654)
        self.assertEqual(value, "Wed Dec 11 10:00:00 2026")
        self.assertLessEqual(seen.get("timeout", 99), 1)

    def test_holder_start_probe_runs_outside_guard(self):
        """The holder's ps probe must not run while the guard is held,
        or one slow probe blocks every release."""
        try:
            import fcntl
        except ImportError:
            self.skipTest("fcntl unavailable")
        machinelock.acquire("repo-a", run_id="run-a", pid=111, pid_start="s1",
                            **self.kwargs(process_start=lambda pid: "s1"))
        guard = machinelock.guard_path_for(self.holder_file())
        observations = []

        def probing(pid):
            handle = open(guard, "a+", encoding="utf-8")
            try:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    observations.append("held")
                else:
                    observations.append("free")
                    fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()
            return {111: "s1", 222: "s2"}.get(pid)

        with self.assertRaises(machinelock.LockHeldError):
            machinelock.acquire("repo-b", run_id="run-b", pid=222, timeout=0,
                                pid_alive=ALIVE,
                                **self.kwargs(process_start=probing))
        self.assertTrue(observations)
        self.assertNotIn("held", observations)


class TestReviewRound3(LockCase):
    """Regression tests for the T4 review round 3 findings."""

    def test_holder_turnover_same_pid_not_stolen(self):
        """Major: a probed start time must not be applied to a different
        holder who reused the pid between the outside probe and the
        guard (receiver probe_r2.py case 7)."""
        machinelock.acquire("repo-a", run_id="run-a", pid=111, pid_start="s1",
                            **self.kwargs(process_start=lambda pid: "s1"))
        target = self.holder_file()

        def evil_probe(pid):
            if pid == 222:
                return "s222"
            if pid == 111:
                # Holder A released, pid 111 reused (incarnation s2),
                # live holder B recorded s2; the value true when the
                # probe ran, before the turnover, was s1.
                record = {"v": 1, "project": "b-live", "run_id": "run-b-live",
                          "pid": 111, "pid_start": "s2", "label": None,
                          "acquired_at": datetime.datetime.now(
                              datetime.timezone.utc).isoformat()}
                with open(target, "w", encoding="utf-8") as handle:
                    json.dump(record, handle)
                return "s1"
            return None

        with self.assertRaises(machinelock.LockHeldError):
            machinelock.acquire("waiter", run_id="run-w", pid=222, timeout=0,
                                pid_alive=ALIVE,
                                **self.kwargs(process_start=evil_probe))
        view = machinelock.read_holder(
            home=self.home, pid_alive=ALIVE,
            process_start=lambda pid: "s2")
        self.assertEqual(view["holder"]["project"], "b-live")

    def test_cli_timeout_minus_inf_space_form(self):
        """Nit: `--timeout -inf` (space) gives the finite-timeout
        message with exit 1, like `--timeout=-inf`."""
        for form in (["--timeout", "-inf"], ["--timeout=-inf"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = jc.main(["lock", "acquire", "--project", "repo-a",
                                "--run-id", "run-a",
                                "--lock-dir", self.lock_dir] + form)
            self.assertEqual(code, 1, out.getvalue())
            self.assertIn("finite", out.getvalue())
            self.assertFalse(os.path.exists(
                os.path.join(self.lock_dir, machinelock.HOLDER_NAME)))

    def test_real_ps_probe_end_to_end(self):
        """Minor: the real (non-mocked) process-start probe runs end
        to end when `ps` is available; skipped when it is not."""
        if shutil.which("ps") is None:
            self.skipTest("ps is not available")
        pid = os.getpid()
        start = machinelock._process_start_time(pid)
        if not start:
            self.skipTest("ps probe returned no start time")
        record = machinelock.acquire("repo-a", run_id="run-a", pid=pid,
                                     **self.kwargs())
        self.assertEqual(record["pid_start"], start)
        with self.assertRaises(machinelock.LockHeldError):
            machinelock.acquire("repo-b", run_id="run-b", pid=pid, timeout=0,
                                **self.kwargs())
        view = machinelock.read_holder(home=self.home)
        self.assertEqual(view["state"], "live")
        self.assertEqual(view["holder"]["run_id"], "run-a")
        machinelock.release(run_id="run-a", **self.kwargs())


if __name__ == "__main__":
    unittest.main()
