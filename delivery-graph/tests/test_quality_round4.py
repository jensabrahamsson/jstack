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
    def run_one(self, argv):
        with tempfile.TemporaryDirectory() as repo:
            return q.rerun_commands(repo, [command_check("c", argv)])[0]

    def test_python_flags_that_ignore_the_environment_are_blocked(self):
        for argv in ([sys.executable, "-E", "-c", "pass"],
                     [sys.executable, "-I", "-c", "pass"],
                     [sys.executable, "-BE", "-c", "pass"],
                     [sys.executable, "-sE", "-m", "json.tool", "--help"],
                     ["python3", "-Ic", "pass"],
                     ["/usr/bin/env", "python3", "-E", "-c", "pass"],
                     ["env", "-S", "python3 -E"],
                     ["nice", "-n", "5", "python3", "-E", "-c", "pass"],
                     ["timeout", "30", "python3.12", "-I", "x.py"]):
            res = self.run_one(argv)
            self.assertEqual(res["result"], "fail", argv)
            self.assertIsNone(res["exit_code"], argv)
            self.assertIn("environment", res["reason"], argv)

    def test_env_stripping_wrappers_are_blocked(self):
        for argv in (["env", "-i", sys.executable, "-c", "pass"],
                     ["env", "-u", "PYTHONPYCACHEPREFIX", sys.executable, "-c", "pass"],
                     ["env", "--unset=PYTHONDONTWRITEBYTECODE", sys.executable, "-c", "pass"],
                     ["env", "--ignore-environment", sys.executable, "-c", "pass"],
                     ["env", "PYTHONPYCACHEPREFIX=/x", sys.executable, "-c", "pass"],
                     ["env", "-iu", "X", sys.executable, "-c", "pass"]):
            res = self.run_one(argv)
            self.assertEqual(res["result"], "fail", argv)
            self.assertIn("environment", res["reason"], argv)

    def test_unrelated_E_and_I_flags_are_not_false_positives(self):
        for argv in ([sys.executable, "-c", "pass", "-E"],            # script arg
                     [sys.executable, "-c", "import sys; sys.exit(0)", "-I"],
                     [sys.executable, "-m", "unittest", "-E", "--help"],
                     [sys.executable, "-B", "-c", "pass"],
                     [sys.executable, "-W", "ignore", "-c", "pass"],
                     [sys.executable, "-X", "dev", "-c", "pass"],
                     ["env", "FOO=1", sys.executable, "-c", "pass"],
                     ["env", "-u", "UNRELATED", sys.executable, "-c", "pass"],
                     ["grep", "-E", "x", os.devnull],                 # other tool
                     ["sh", "-c", "exit 0"],
                     ["git", "--version"]):
            res = self.run_one(argv)
            if argv[0] == "grep":
                self.assertNotIn("reason", res, argv)  # ran (exit 1), not blocked
                self.assertEqual(res["exit_code"], 1)
                continue
            self.assertEqual(res["result"], "pass", (argv, res))

    def test_script_named_with_dash_E_flag_after_script_is_not_blocked(self):
        with tempfile.TemporaryDirectory() as repo:
            write(os.path.join(repo, "s.py"), "import sys; sys.exit(0)\n")
            res = q.rerun_commands(repo, [command_check("c", [sys.executable, "s.py", "-E", "-I"])])[0]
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

    def test_further_edit_of_dirty_tracked_submodule_file_changes_snapshot_or_is_stable(self):
        base, sub, nested = make_submodule_repo(self)
        a = q.workspace_snapshot(self.repo, base)
        b = q.workspace_snapshot(self.repo, base)
        self.assertEqual(a, b)  # clean, unchanged submodules are stable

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


if __name__ == "__main__":
    unittest.main()
