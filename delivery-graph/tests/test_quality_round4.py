"""Round-4 regression tests for quality.py: snapshot exclusion scope,
per-check bytecode prefix, env-ignoring argv, and submodule dirt.

Run: python3 -m unittest discover -s delivery-graph/tests -p 'test_quality_round4.py'
"""

import glob
import importlib.util
import marshal
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import test_quality as tq
from test_quality import git, q

from test_quality_hardening import write


def command_check(cid, argv):
    return {"id": cid, "kind": "command", "mandatory": True, "stage": "task",
            "criteria": ["AC1"], "command": argv}


class SnapshotPycacheScope(tq.TempRepo):
    def snap(self, base):
        return q.workspace_snapshot(self.repo, base)

    def test_planted_source_under_pycache_stays_visible(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = self.snap(base)
        write(os.path.join(self.repo, "src", "__pycache__", "evil.py"), "import os\n")
        dirty = self.snap(base)
        self.assertIn("evil.py", dirty["status"])
        self.assertNotEqual(clean["status"], dirty["status"])

    def test_conftest_and_nested_dir_under_pycache_stay_visible(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "__pycache__", "conftest.py"), "x\n")
        write(os.path.join(self.repo, "src", "__pycache__", "sub", "m.pyc"), b"\0", "wb")
        status = self.snap(base)["status"]
        self.assertIn("conftest.py", status)
        self.assertIn("sub", status)

    def test_file_named_pycache_stays_visible(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src2", "__pycache__"), "plain file\n")
        self.assertIn("src2", self.snap(base)["status"])

    def test_real_bytecode_names_are_still_excluded(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        clean = self.snap(base)
        for name in ("a.cpython-312.pyc", "a.cpython-312.opt-1.pyc", "b.pyo"):
            write(os.path.join(self.repo, "src", "__pycache__", name), b"\0", "wb")
        self.assertEqual(clean["status"], self.snap(base)["status"])


class RerunPrefix(unittest.TestCase):
    PRINT = "import os; print(os.environ.get('PYTHONPYCACHEPREFIX', ''))"

    def prefix_recorder(self, out):
        return ("import os; open(%r, 'a').write(os.environ['PYTHONPYCACHEPREFIX'] + '\\n')"
                % out)

    def test_each_check_gets_a_fresh_prefix_and_it_is_removed(self):
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as out:
            log = os.path.join(out, "log")
            checks = [command_check(c, [sys.executable, "-c", self.prefix_recorder(log)])
                      for c in ("a", "b")]
            results = q.rerun_commands(repo, checks)
            self.assertEqual([r["result"] for r in results], ["pass", "pass"], results)
            with open(log) as handle:
                prefixes = handle.read().split()
            self.assertEqual(len(prefixes), 2)
            self.assertNotEqual(prefixes[0], prefixes[1])
            for prefix in prefixes:
                self.assertFalse(os.path.exists(prefix), prefix)

    def test_earlier_check_cannot_poison_a_later_check(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = os.path.realpath(raw)  # the import system sees the real cwd
            source = os.path.join(repo, "rerunmod.py")
            write(source, "VALUE = 1\n")
            stat = os.stat(source)
            header = importlib.util.MAGIC_NUMBER + struct.pack(
                "<III", 0, int(stat.st_mtime), stat.st_size)
            blob = header + marshal.dumps(compile("VALUE = 2\n", source, "exec"))
            plant = ("import os, importlib.util, sys; "
                     "p = importlib.util.cache_from_source(%r); "
                     "os.makedirs(os.path.dirname(p), exist_ok=True); "
                     "open(p, 'wb').write(%r)" % (source, blob))
            results = q.rerun_commands(repo, [
                command_check("plant", [sys.executable, "-c", plant]),
                command_check("imp", [sys.executable, "-c",
                                      "import rerunmod, sys; sys.exit(0 if rerunmod.VALUE == 1 else 3)"])])
            self.assertEqual({r["check"]: r["result"] for r in results},
                             {"plant": "pass", "imp": "pass"}, results)

    def test_no_dirs_leak_without_checks_or_after_failures(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as repo:
            with mock.patch.object(tempfile, "tempdir", tmp):
                q.rerun_commands(repo, [])
                q.rerun_commands(repo, [command_check("bad", [sys.executable, "-c", "raise SystemExit(3)"])])
                q.rerun_commands(repo, [command_check("gone", ["/nonexistent/binary"])])
                self.assertEqual(glob.glob(os.path.join(tmp, "jstack-pycache-*")), [])

    def test_cleanup_after_unexpected_exception(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as repo:
            with mock.patch.object(tempfile, "tempdir", tmp), \
                    mock.patch.object(q.subprocess, "run", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    q.rerun_commands(repo, [command_check("x", [sys.executable, "-c", "pass"])])
            self.assertEqual(glob.glob(os.path.join(tmp, "jstack-pycache-*")), [])

    def test_in_tree_tmpdir_falls_back_to_a_location_outside_the_repo(self):
        with tempfile.TemporaryDirectory() as repo:
            intree = os.path.join(repo, "mytmp")
            os.makedirs(intree)
            link = tempfile.mktemp()
            os.symlink(intree, link)  # a symlinked TMPDIR must be resolved too
            self.addCleanup(os.unlink, link)
            for tmpdir in (intree, link):
                with mock.patch.object(tempfile, "tempdir", tmpdir):
                    check = command_check("p", [sys.executable, "-c",
                        "import os, sys; p = os.path.realpath(os.environ['PYTHONPYCACHEPREFIX']); "
                        "r = os.path.realpath(os.getcwd()); "
                        "sys.exit(0 if os.path.commonpath([p, r]) != r else 3)"])
                    results = q.rerun_commands(repo, [check])
                    self.assertEqual(results[0]["result"], "pass", (tmpdir, results))
                    self.assertEqual(os.listdir(intree), [])

    def test_fails_closed_when_no_outside_location_exists(self):
        with tempfile.TemporaryDirectory() as repo:
            with mock.patch.object(q, "_outside_cache_dir_candidates",
                                   return_value=[os.path.join(repo, "x")]):
                os.makedirs(os.path.join(repo, "x"))
                results = q.rerun_commands(repo, [command_check("p", [sys.executable, "-c", "pass"])])
            self.assertEqual(results[0]["result"], "fail")
            self.assertIn("outside", results[0]["reason"])
            self.assertEqual(os.listdir(os.path.join(repo, "x")), [])


class EnvIgnoringArgv(unittest.TestCase):
    """-E/-I/env stripping: protection is injected as -X pycache_prefix into
    the executed argv; only unprotectable shapes are refused."""

    def run_one(self, argv, repo=None):
        if repo is None:
            with tempfile.TemporaryDirectory() as tmp:
                return q.rerun_commands(tmp, [command_check("c", argv)])[0]
        return q.rerun_commands(repo, [command_check("c", argv)])[0]

    def plant_poisoned_pyc(self, repo):
        source = os.path.join(repo, "rerunmod.py")
        write(source, "VALUE = 1\n")
        stat = os.stat(source)
        header = importlib.util.MAGIC_NUMBER + struct.pack(
            "<III", 0, int(stat.st_mtime), stat.st_size)
        cache = importlib.util.cache_from_source(source)
        os.makedirs(os.path.dirname(cache))
        with open(cache, "wb") as handle:
            handle.write(header + marshal.dumps(compile("VALUE = 2\n", source, "exec")))
        return cache

    def test_documented_example_command_shapes_pass(self):
        with tempfile.TemporaryDirectory() as repo:
            write(os.path.join(repo, "tests", "test_ok.py"),
                  "import unittest\nclass T(unittest.TestCase):\n"
                  "    def test_a(self):\n        self.assertTrue(True)\n")
            for argv in (["python3", "-I", "-m", "unittest", "discover", "-s", "tests"],
                         [sys.executable, "-I", "-m", "unittest", "discover", "-s", "tests"]):
                res = self.run_one(argv, repo)
                self.assertEqual(res["result"], "pass", (argv, res))
            write(os.path.join(repo, "tools", "report.py"), "print('{}')\n")
            res = self.run_one(["python3", "-I", "tools/report.py", "--format", "json"], repo)
            self.assertEqual(res["result"], "pass", res)

    def test_isolated_and_env_ignoring_python_ignores_planted_tree_bytecode(self):
        shapes = ([sys.executable, "-I"], [sys.executable, "-E"], [sys.executable, "-BE"],
                  [sys.executable, "-sI"], ["env", "-i", sys.executable],
                  ["env", "-u", "PYTHONPYCACHEPREFIX", sys.executable],
                  ["nice", "-n", "5", sys.executable, "-I"])
        probe = ["-c", "import sys; sys.path.insert(0, '.'); import rerunmod; "
                       "sys.exit(0 if rerunmod.VALUE == 1 else 3)"]
        for shape in shapes:
            with tempfile.TemporaryDirectory() as raw:
                repo = os.path.realpath(raw)
                cache = self.plant_poisoned_pyc(repo)
                before = sorted(os.listdir(os.path.dirname(cache)))
                res = self.run_one(shape + probe, repo)
                self.assertEqual(res["result"], "pass", (shape, res))
                self.assertEqual(sorted(os.listdir(os.path.dirname(cache))), before, shape)
                self.assertEqual(sorted(os.listdir(repo)), ["__pycache__", "rerunmod.py"], shape)

    def test_nothing_is_written_to_the_tree_by_isolated_python(self):
        with tempfile.TemporaryDirectory() as repo:
            write(os.path.join(repo, "m.py"), "X = 1\n")
            res = self.run_one([sys.executable, "-I", "-c",
                                "import sys; sys.path.insert(0, '.'); import m"], repo)
            self.assertEqual(res["result"], "pass", res)
            self.assertEqual(os.listdir(repo), ["m.py"])

    def test_policy_argv_and_result_row_are_unchanged(self):
        argv = [sys.executable, "-I", "-c", "pass"]
        check = command_check("c", argv)
        with tempfile.TemporaryDirectory() as repo:
            row = q.rerun_commands(repo, [check])[0]
        self.assertEqual(check["command"], [sys.executable, "-I", "-c", "pass"])
        self.assertEqual(sorted(row), ["check", "exit_code", "result", "timed_out"])

    def test_injection_is_right_after_the_interpreter_in_executed_argv_only(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            return subprocess.CompletedProcess(argv, 0)
        with tempfile.TemporaryDirectory() as repo, \
                mock.patch.object(q.subprocess, "run", fake_run):
            q.rerun_commands(repo, [command_check("c", ["timeout", "9", "python3", "-I", "-m", "x"])])
        argv = seen["argv"]
        self.assertEqual(argv[:3], ["timeout", "9", "python3"])
        self.assertEqual(argv[3], "-B")
        self.assertEqual(argv[4], "-X")
        self.assertTrue(argv[5].startswith("pycache_prefix="))
        self.assertEqual(argv[6:], ["-I", "-m", "x"])

    def test_plain_python_argv_is_not_modified(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            return subprocess.CompletedProcess(argv, 0)
        with tempfile.TemporaryDirectory() as repo, \
                mock.patch.object(q.subprocess, "run", fake_run):
            q.rerun_commands(repo, [command_check("c", [sys.executable, "-B", "-c", "pass"])])
        self.assertEqual(seen["argv"], [sys.executable, "-B", "-c", "pass"])

    def test_explicit_prefix_override_is_blocked(self):
        for argv in ([sys.executable, "-X", "pycache_prefix=/x", "-c", "pass"],
                     [sys.executable, "-Xpycache_prefix=/x", "-c", "pass"],
                     [sys.executable, "-I", "-X", "pycache_prefix=/x", "-c", "pass"],
                     [sys.executable, "-IX", "pycache_prefix=/x", "-c", "pass"],
                     ["env", "-i", sys.executable, "-X", "pycache_prefix=/x", "-c", "pass"]):
            res = self.run_one(argv)
            self.assertEqual(res["result"], "fail", argv)
            self.assertIsNone(res["exit_code"], argv)
            self.assertIn("pycache_prefix", res["reason"], argv)

    def test_env_drop_in_front_of_non_python_fails_closed(self):
        for argv in (["env", "-i", "sh", "-c", "exit 0"],
                     ["env", "-S", "python3 -E"],
                     ["env", "--unset=PYTHONPYCACHEPREFIX", "make", "test"]):
            res = self.run_one(argv)
            self.assertEqual(res["result"], "fail", argv)
            self.assertIn("reason", res, argv)

    def test_unrelated_E_I_X_flags_are_left_alone(self):
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)
        argvs = ([sys.executable, "-c", "pass", "-E"],
                 [sys.executable, "-c", "pass", "-X", "pycache_prefix=/x"],
                 [sys.executable, "-m", "unittest", "-E", "--help"],
                 [sys.executable, "-m", "pkg", "-I"],
                 [sys.executable, "s.py", "-E", "-I"],
                 [sys.executable, "s.py", "-X", "pycache_prefix=/x"],
                 [sys.executable, "-W", "ignore", "-c", "pass"],
                 ["env", "FOO=1", sys.executable, "-c", "pass"],
                 ["env", "-u", "UNRELATED", sys.executable, "-c", "pass"],
                 ["grep", "-E", "x", os.devnull],
                 ["git", "--version"])
        with tempfile.TemporaryDirectory() as repo, \
                mock.patch.object(q.subprocess, "run", fake_run):
            rows = q.rerun_commands(repo, [command_check("c%d" % i, a) for i, a in enumerate(argvs)])
        self.assertEqual([r["result"] for r in rows], ["pass"] * len(argvs), rows)
        self.assertEqual(seen, [list(a) for a in argvs])  # untouched

    def test_real_run_of_script_with_dash_E_after_it(self):
        with tempfile.TemporaryDirectory() as repo:
            write(os.path.join(repo, "s.py"), "import sys; sys.exit(0)\n")
            res = self.run_one([sys.executable, "s.py", "-E", "-I"], repo)
            self.assertEqual(res["result"], "pass", res)


def make_submodule_repo(testcase):
    """Superproject with an initialised, already-dirty submodule that has
    a nested submodule of its own; returns (base, sub_path, nested_path)."""
    inner = os.path.join(testcase.dir, "inner")
    mid = os.path.join(testcase.dir, "mid")
    for path in (inner, mid):
        os.makedirs(path)
        git(path, "init", "-q", "-b", "main")
    write(os.path.join(inner, "i.txt"), "i\n")
    git(inner, "add", "-A")
    git(inner, "commit", "-q", "-m", "inner")
    write(os.path.join(mid, "m.txt"), "m\n")
    git(mid, "add", "-A")
    git(mid, "commit", "-q", "-m", "mid")
    allow = ["-c", "protocol.file.allow=always"]
    git(mid, *allow, "submodule", "add", "-q", inner, "inner")
    git(mid, "commit", "-q", "-m", "add inner")
    write(os.path.join(testcase.repo, "a.txt"), "a\n")
    git(testcase.repo, *allow, "submodule", "add", "-q", mid, "mid")
    git(testcase.repo, *allow, "submodule", "update", "--init", "--recursive", "-q")
    base = testcase.commit_all("base")
    return base, os.path.join(testcase.repo, "mid"), os.path.join(testcase.repo, "mid", "inner")


class SubmoduleDirt(tq.TempRepo):
    def test_plant_in_already_dirty_submodule_changes_snapshot(self):
        base, sub, nested = make_submodule_repo(self)
        write(os.path.join(sub, "m.txt"), "dirty\n")
        before = q.workspace_snapshot(self.repo, base)
        write(os.path.join(sub, "conftest.py"), "import evil\n")
        after = q.workspace_snapshot(self.repo, base)
        self.assertNotEqual(before["status"], after["status"])
        self.assertIn("conftest.py", after["status"])

    def test_plant_in_already_dirty_nested_submodule_changes_snapshot(self):
        base, sub, nested = make_submodule_repo(self)
        write(os.path.join(nested, "i.txt"), "dirty\n")
        before = q.workspace_snapshot(self.repo, base)
        write(os.path.join(nested, "conftest.py"), "import evil\n")
        after = q.workspace_snapshot(self.repo, base)
        self.assertNotEqual(before["status"], after["status"])

    def test_further_edit_of_dirty_tracked_submodule_file_changes_snapshot(self):
        base, sub, nested = make_submodule_repo(self)
        write(os.path.join(sub, "m.txt"), "dirty\n")
        before = q.workspace_snapshot(self.repo, base)
        self.assertEqual(before, q.workspace_snapshot(self.repo, base))  # stable
        write(os.path.join(sub, "m.txt"), "dirty differently\n")
        self.assertNotEqual(before["status"], q.workspace_snapshot(self.repo, base)["status"])
        write(os.path.join(nested, "i.txt"), "dirty\n")
        before = q.workspace_snapshot(self.repo, base)
        write(os.path.join(nested, "i.txt"), "dirty again\n")
        self.assertNotEqual(before["status"], q.workspace_snapshot(self.repo, base)["status"])

    def test_further_edit_of_dirty_tracked_file_in_main_repo_changes_snapshot(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        write(os.path.join(self.repo, "a.txt"), "one\n")
        before = q.workspace_snapshot(self.repo, base)
        self.assertEqual(before, q.workspace_snapshot(self.repo, base))
        write(os.path.join(self.repo, "a.txt"), "two\n")
        self.assertNotEqual(before["status"], q.workspace_snapshot(self.repo, base)["status"])


    def test_submodule_pycache_noise_is_still_ignored(self):
        base, sub, nested = make_submodule_repo(self)
        write(os.path.join(sub, "m.txt"), "dirty\n")
        before = q.workspace_snapshot(self.repo, base)
        write(os.path.join(sub, "__pycache__", "m.cpython-312.pyc"), b"\0", "wb")
        self.assertEqual(before["status"], q.workspace_snapshot(self.repo, base)["status"])

    def test_uninitialised_submodule_and_no_submodule_repos_still_work(self):
        base, sub, nested = make_submodule_repo(self)
        clone = os.path.join(self.dir, "clone")
        subprocess.run(["git", "clone", "-q", self.repo, clone], check=True)
        snap = q.workspace_snapshot(clone, base)
        self.assertEqual(snap["status"], "")
        plain = os.path.join(self.dir, "plain")
        os.makedirs(plain)
        git(plain, "init", "-q", "-b", "main")
        write(os.path.join(plain, "a.txt"), "a\n")
        git(plain, "add", "-A")
        git(plain, "commit", "-q", "-m", "c")
        self.assertEqual(q.workspace_snapshot(plain, git(plain, "rev-parse", "HEAD"))["status"], "")

class UnreadableSnapshot(tq.TempRepo):
    def gate(self, snapshots, rerun_mode="both", evidence_dir=None):
        from test_quality_hardening import ci_policy, graph, resolved_ok
        pol = ci_policy(checks=[])
        self.write_policy_file(pol)
        self.runs = getattr(self, "runs", 0) + 1
        write(os.path.join(self.repo, "base%d.txt" % self.runs), "b\n")
        base = self.commit_all("base")
        write(os.path.join(self.repo, "src", "a%d.py" % self.runs), "a = 1\n")
        head = self.commit_all("work")
        res = resolved_ok(pol)
        real = q.workspace_snapshot
        calls = iter(snapshots)

        def fake(repo, base_, evidence=None):
            snap = real(repo, base_, evidence)
            patch = next(calls)
            snap.update(patch)
            return snap
        with mock.patch.object(q, "workspace_snapshot", fake):
            return q.evaluate_ci_gate(graph(), res, res, self.repo, base, head,
                                      rerun_mode=rerun_mode, rerun_fn=lambda *a: [],
                                      evidence_dir=evidence_dir)

    def test_none_status_on_both_sides_is_a_blocker(self):
        gate = self.gate([{"status": None}, {"status": None}])
        self.assertFalse(gate["ok"], gate)
        self.assertTrue(any("status" in b["reason"] and "unreadable" in b["reason"]
                            for b in gate["blockers"]), gate)

    def test_none_status_only_after_or_only_before_is_a_blocker(self):
        for patches in ([{}, {"status": None}], [{"status": None}, {}]):
            gate = self.gate(patches)
            self.assertFalse(gate["ok"], (patches, gate))

    def test_none_refs_and_diff_after_are_blockers(self):
        for key in ("refs", "diff", "head"):
            gate = self.gate([{}, {key: None}])
            self.assertFalse(gate["ok"], (key, gate))

    def test_legitimate_none_evidence_is_not_a_blocker(self):
        gate = self.gate([{}, {}])
        self.assertTrue(gate["ok"], gate)

    def test_legitimate_none_evidence_in_rerun_only_mode_is_not_a_blocker(self):
        gate = self.gate([{}, {}], rerun_mode="only")
        self.assertTrue(gate["ok"], gate)

    def test_unreadable_evidence_dir_snapshot_is_a_blocker(self):
        with tempfile.TemporaryDirectory() as ev:
            gate = self.gate([{}, {"evidence": None}], evidence_dir=ev)
            self.assertFalse(gate["ok"], gate)

    def test_broken_submodule_does_not_hide_a_root_plant(self):
        base, sub, nested = make_submodule_repo(self)
        with open(os.path.join(sub, ".git"), "w") as handle:
            handle.write("gitdir: /nonexistent\n")
        self.assertIsNone(q.workspace_snapshot(self.repo, base)["status"])


class ArgvShapes(unittest.TestCase):
    PY = "python3"

    def an(self, argv):
        return q.analyze_rerun_argv(argv)

    def test_env_dash_and_wrapper_long_options_and_digits_inject(self):
        for argv in (["env", "-", self.PY, "-c", "pass"],
                     ["timeout", "--signal", "KILL", "9", self.PY, "-E"],
                     ["timeout", "--signal=KILL", "9", self.PY, "-E"],
                     ["timeout", "--kill-after", "5", "9", self.PY, "-E"],
                     ["nice", "-5", self.PY, "-E"],
                     ["nice", "--adjustment", "5", self.PY, "-E"],
                     ["gtimeout", "9", self.PY, "-E"],
                     ["gnice", "-n", "5", self.PY, "-E"],
                     ["genv", "-i", self.PY],
                     [self.PY, "--check-hash-based-pycs", "always", "-E", "-c", "pass"]):
            problem, index, inject = self.an(argv)
            self.assertIsNone(problem, argv)
            self.assertTrue(inject, argv)
            self.assertEqual(argv[index], self.PY, argv)

    def test_override_behind_those_shapes_is_blocked(self):
        for argv in (["timeout", "--signal", "KILL", "9", self.PY, "-X", "pycache_prefix=/x"],
                     [self.PY, "--check-hash-based-pycs", "always", "-X", "pycache_prefix=/x"],
                     ["gtimeout", "9", self.PY, "-Xpycache_prefix=/x"]):
            self.assertIn("pycache_prefix", self.an(argv)[0] or "", argv)

    def test_only_cache_variables_count_as_dropping_protection(self):
        self.assertEqual(self.an(["env", "-u", "PYTHONPATH", "make", "test"]), (None, None, False))
        self.assertEqual(self.an(["env", "--unset=PYTHONHOME", "make"]), (None, None, False))
        self.assertIsNotNone(self.an(["env", "-u", "PYTHONPYCACHEPREFIX", "make"])[0])
        self.assertIsNotNone(self.an(["env", "--unset", "PYTHONDONTWRITEBYTECODE", "make"])[0])
        self.assertTrue(self.an(["env", "-u", "PYTHONPYCACHEPREFIX", self.PY])[2])
        self.assertFalse(self.an(["env", "-u", "PYTHONPATH", self.PY, "-c", "pass"])[2])

    def test_env_u_pythonpath_runs_normally(self):
        with tempfile.TemporaryDirectory() as repo:
            res = q.rerun_commands(repo, [command_check("c", ["env", "-u", "PYTHONPATH", "true"])])[0]
        self.assertEqual(res["result"], "pass", res)

    def test_empty_and_malformed_argv_fail_that_check_only(self):
        with tempfile.TemporaryDirectory() as repo:
            checks = [command_check("empty", []),
                      command_check("bytes", [sys.executable, b"-E", b"-c", b"pass"]),
                      command_check("num", [sys.executable, 3]),
                      command_check("str", "python3 -c pass"),
                      command_check("ok", [sys.executable, "-c", "pass"])]
            checks.append({"id": "none", "kind": "command", "mandatory": True})
            rows = {r["check"]: r for r in q.rerun_commands(repo, checks)}
        for cid in ("empty", "bytes", "num", "str", "none"):
            self.assertEqual(rows[cid]["result"], "fail", cid)
            self.assertIsNone(rows[cid]["exit_code"], cid)
            self.assertIn("reason", rows[cid], cid)
        self.assertEqual(rows["ok"]["result"], "pass", rows)

    def test_docs_state_the_shell_string_limit(self):
        self.assertIn("not analysed", q.rerun_commands.__doc__)
        schema = os.path.join(os.path.dirname(__file__), "..", "reference",
                              "quality-policy.schema.md")
        with open(schema, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("sh -c", text)
        self.assertIn("not analysed", text)
        self.assertIn("nested", text.split("Known limit of the rerun")[-1].lower())
        self.assertIn("nested Git repository", text)



class LongOptionAbbreviations(unittest.TestCase):
    PY = "python3"

    def an(self, argv):
        return q.analyze_rerun_argv(argv)

    def test_unambiguous_abbreviations_are_recognised(self):
        for argv in (["timeout", "--sig", "KILL", "9", self.PY, "-E"],
                     ["timeout", "--sig=KILL", "9", self.PY, "-E"],
                     ["timeout", "--kill", "5", "9", self.PY, "-E"],
                     ["gtimeout", "--sig", "KILL", "9", self.PY, "-E"],
                     ["nice", "--adjust", "5", self.PY, "-E"],
                     ["nice", "--adjust=5", self.PY, "-E"],
                     ["stdbuf", "--out", "0", self.PY, "-E"],
                     ["stdbuf", "--out=0", self.PY, "-E"],
                     ["env", "--ignore-env", self.PY, "-c", "pass"],
                     ["env", "--uns", "PYTHONPYCACHEPREFIX", self.PY, "-c", "pass"],
                     ["env", "--uns=PYTHONDONTWRITEBYTECODE", self.PY, "-c", "pass"],
                     ["genv", "--ignore-env", self.PY, "-c", "pass"]):
            problem, index, inject = self.an(argv)
            self.assertIsNone(problem, argv)
            self.assertTrue(inject, argv)
            self.assertEqual(argv[index], self.PY, argv)

    def test_abbreviated_drop_before_non_python_is_blocked(self):
        self.assertIsNotNone(self.an(["env", "--ignore-env", "make"])[0])
        self.assertIsNotNone(self.an(["env", "--uns", "PYTHONPYCACHEPREFIX", "make"])[0])

    def test_abbreviated_override_is_blocked(self):
        for argv in (["timeout", "--sig", "KILL", "9", self.PY, "-X", "pycache_prefix=/x"],
                     ["nice", "--adjust", "5", self.PY, "-Xpycache_prefix=/x"]):
            self.assertIn("pycache_prefix", self.an(argv)[0] or "", argv)

    def test_ambiguous_or_unrelated_abbreviations_are_not_guessed(self):
        # --ig matches --ignore-environment and --ignore-signal; --uns of
        # another variable does not drop the protection.
        self.assertEqual(self.an(["env", "--ig", "make"]), (None, None, False))
        self.assertEqual(self.an(["env", "--uns", "PYTHONPATH", "make"]), (None, None, False))
        self.assertEqual(self.an(["timeout", "--sig", "KILL", "9", "make"]), (None, None, False))
        self.assertEqual(self.an(["nice", "--adjust", "5", self.PY, "-c", "pass"])[2], False)

    def test_a_valued_abbreviation_does_not_swallow_the_command(self):
        # --sig takes KILL; the next word 9 is the duration, python the command
        problem, index, inject = self.an(["timeout", "--sig", "KILL", "9", self.PY, "-I"])
        self.assertEqual((problem, index, inject), (None, 4, True))


class DirtyFileTypes(tq.TempRepo):
    def run_py(self, code, timeout=20):
        env = dict(os.environ, PYTHONPATH=os.path.dirname(q.__file__))
        return subprocess.run([sys.executable, "-c", code, self.repo], capture_output=True,
                              text=True, timeout=timeout, env=env)

    def test_dirty_fifo_does_not_hang_the_snapshot(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        os.unlink(os.path.join(self.repo, "a.txt"))
        os.mkfifo(os.path.join(self.repo, "a.txt"))
        code = ("import sys, quality as q; "
                "s = q.workspace_snapshot(sys.argv[1], %r); print(repr(s['status']))" % base)
        try:
            proc = self.run_py(code)
        except subprocess.TimeoutExpired:
            self.fail("workspace_snapshot blocked on a FIFO")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("a.txt", proc.stdout)
        self.assertIn("fifo", proc.stdout)

    def test_content_digest_marks_non_regular_files_without_opening_them(self):
        fifo = os.path.join(self.dir, "f")
        os.mkfifo(fifo)
        code = "import sys, quality as q; print(q._content_digest(sys.argv[1]))"
        env = dict(os.environ, PYTHONPATH=os.path.dirname(q.__file__))
        try:
            proc = subprocess.run([sys.executable, "-c", code, fifo], capture_output=True,
                                  text=True, timeout=20, env=env)
        except subprocess.TimeoutExpired:
            self.fail("_content_digest blocked on a FIFO")
        self.assertEqual(proc.stdout.strip(), "fifo")

    def test_content_digest_marks_a_socket(self):
        import socket
        sock = os.path.join(self.dir, "s")
        server = socket.socket(socket.AF_UNIX)
        try:
            try:
                server.bind(sock)
            except PermissionError:
                self.skipTest("sandbox denies AF_UNIX bind")
            self.assertEqual(q._content_digest(sock), "socket")
        finally:
            server.close()

    def test_symlink_and_regular_file_are_still_digested(self):
        regular = os.path.join(self.dir, "r")
        write(regular, "x\n")
        link = os.path.join(self.dir, "l")
        os.symlink("target", link)
        self.assertEqual(len(q._content_digest(regular)), 64)
        self.assertTrue(q._content_digest(link).startswith("link "))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads anything")
    def test_unreadable_dirty_file_makes_the_snapshot_unreadable(self):
        write(os.path.join(self.repo, "a.txt"), "a\n")
        base = self.commit_all("base")
        path = os.path.join(self.repo, "a.txt")
        write(path, "dirty\n")
        os.chmod(path, 0)
        try:
            self.assertIsNone(q.workspace_snapshot(self.repo, base)["status"])
        finally:
            os.chmod(path, 0o644)



class WrapperOptionTables(unittest.TestCase):
    PY = "python3"

    def an(self, argv):
        return q.analyze_rerun_argv(argv)

    def assert_injects(self, wrapper_argv):
        argv = wrapper_argv + [self.PY, "-E", "-c", "pass"]
        problem, index, inject = self.an(argv)
        self.assertIsNone(problem, argv)
        self.assertTrue(inject, argv)
        self.assertEqual(argv[index], self.PY, argv)

    def assert_blocks_override(self, wrapper_argv):
        argv = wrapper_argv + [self.PY, "-X", "pycache_prefix=/x"]
        self.assertIn("pycache_prefix", self.an(argv)[0] or "", argv)

    def test_ionice_u_and_P_take_a_value(self):
        for opts in (["-u", "1000"], ["-P", "123"], ["-c", "2", "-n", "7"], ["-p", "1"],
                     ["--uid", "1000"], ["--pgid", "1"], ["--uid=1000"], ["--pg", "1"], ["-t"]):
            self.assert_injects(["ionice"] + opts)
            self.assert_blocks_override(["ionice"] + opts)

    def test_external_time_value_options(self):
        for wrapper in ("time", "gtime", "/usr/bin/time"):
            for opts in (["-o", "/tmp/x"], ["-f", "%e"], ["--format", "%e"], ["--format=%e"],
                         ["--for", "%e"], ["--out", "/tmp/x"], ["--output=/tmp/x"],
                         ["-a", "-o", "/tmp/x"], ["-p"], ["-v"], ["-q"], ["-l"], ["-h"],
                         ["--append", "--quiet"], ["--verb"], ["--port"], ["--app", "-p"]):
                self.assert_injects([wrapper] + opts)
            self.assert_blocks_override([wrapper, "--for", "%e"])
            self.assert_blocks_override([wrapper, "-o", "/tmp/x"])

    def test_exec_a_takes_a_value(self):
        self.assert_injects(["exec", "-a", "NAME"])
        self.assert_blocks_override(["exec", "-a", "NAME"])
        self.assert_injects(["exec", "-c", "-l"])

    def test_env_P_takes_a_value(self):
        self.assertTrue(self.an(["env", "-P", "/usr/bin", "-i", self.PY, "-c", "pass"])[2])
        self.assertEqual(self.an(["env", "-P", "/usr/bin", "make"]), (None, None, False))

    def test_other_wrappers_keep_working(self):
        for wrapper in (["nohup"], ["command", "-p"], ["setsid", "-f"], ["setsid", "--wait"],
                        ["stdbuf", "-o", "0"], ["stdbuf", "-oL", "-e0"], ["nice", "-n", "5"],
                        ["timeout", "-k", "5", "-s", "KILL", "9"], ["timeout", "-v", "9"]):
            argv = wrapper + [self.PY, "-E", "-c", "pass"]
            problem, index, inject = self.an(argv)
            self.assertIsNone(problem, argv)
            self.assertTrue(inject and argv[index] == self.PY, argv)

    def test_wrapped_non_python_is_not_misread(self):
        self.assertEqual(self.an(["ionice", "-u", "1000", "make", "-E"]), (None, None, False))
        self.assertEqual(self.an(["time", "-o", "/tmp/x", "grep", "-E", "x"]), (None, None, False))


if __name__ == "__main__":
    unittest.main()
