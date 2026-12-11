"""Tests for projects.py (machine-wide projects registry, T3).

Run: python3 -m unittest discover -s delivery-graph/tests

Every test uses a temporary HOME (or an explicit registry path in a
temporary directory): the real ~/.local/share/jstack is never
read or written here.
"""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import projects  # noqa: E402


class ProjectsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="projects-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.home)
        os.makedirs(self.repo)
        self.plan = os.path.join(self.repo, "PLAN.md")
        pathlib.Path(self.plan).write_text("# Test plan\n", encoding="utf-8")

    def registry_file(self):
        return projects.registry_path(home=self.home)

    def tree_digests(self, root):
        out = {}
        for directory, _subdirs, files in os.walk(root):
            for name in files:
                full = os.path.join(directory, name)
                out[os.path.relpath(full, root)] = hashlib.sha256(
                    pathlib.Path(full).read_bytes()).hexdigest()
        return out


class TestRegister(ProjectsCase):
    def test_register_writes_only_the_registry_file(self):
        """AC2: registration writes no file other than the registry,
        and the plan bytes are untouched."""
        before = self.tree_digests(self.tmp)
        entry = projects.register_project(self.plan, home=self.home)
        after = self.tree_digests(self.tmp)
        added = set(after) - set(before)
        self.assertEqual(added, {os.path.join("home", ".local", "share",
                                              "jstack", "projects.json")})
        for rel, digest in before.items():
            self.assertEqual(after[rel], digest, rel)
        self.assertTrue(entry["id"])
        self.assertEqual(entry["plan_path"], os.path.abspath(self.plan))
        self.assertEqual(entry["name"], "repo")
        data = json.loads(pathlib.Path(self.registry_file()).read_text())
        self.assertEqual(data["v"], 1)
        self.assertEqual([p["id"] for p in data["projects"]], [entry["id"]])

    def test_register_is_idempotent_per_plan(self):
        first = projects.register_project(self.plan, home=self.home)
        second = projects.register_project(self.plan, home=self.home,
                                           name="renamed")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(projects.list_projects(home=self.home)), 1)

    def test_register_refuses_invalid_paths_and_writes_nothing(self):
        """AC2: invalid plan paths are refused before any write."""
        for bad in (None, "", "   ", 42,
                    os.path.join(self.tmp, "missing", "PLAN.md"),
                    self.repo,  # a directory, not a file
                    self.registry_file()):
            with self.assertRaises(projects.ProjectError, msg=repr(bad)):
                projects.register_project(bad, home=self.home)
            self.assertFalse(os.path.exists(self.registry_file()), repr(bad))

    def test_register_refuses_to_overwrite_corrupt_registry(self):
        os.makedirs(os.path.dirname(self.registry_file()))
        pathlib.Path(self.registry_file()).write_text("{not json", encoding="utf-8")
        with self.assertRaises(projects.ProjectError):
            projects.register_project(self.plan, home=self.home)
        self.assertEqual(pathlib.Path(self.registry_file()).read_text(), "{not json")

    def test_registry_path_under_home(self):
        self.assertEqual(
            projects.registry_path(home="/h"),
            os.path.join("/h", ".local", "share", "jstack", "projects.json"))


class TestUnregisterAndList(ProjectsCase):
    def test_unregister_removes_only_that_project(self):
        other_plan = os.path.join(self.tmp, "other", "PLAN.md")
        os.makedirs(os.path.dirname(other_plan))
        pathlib.Path(other_plan).write_text("# other\n", encoding="utf-8")
        first = projects.register_project(self.plan, home=self.home)
        second = projects.register_project(other_plan, home=self.home)
        removed = projects.unregister_project(first["id"], home=self.home)
        self.assertEqual(removed["id"], first["id"])
        remaining = projects.list_projects(home=self.home)
        self.assertEqual([e["id"] for e in remaining], [second["id"]])

    def test_unregister_unknown_or_malformed_id_writes_nothing(self):
        projects.register_project(self.plan, home=self.home)
        before = pathlib.Path(self.registry_file()).read_bytes()
        for bad in ("no-such-id", "../PLAN.md", "a/b", "", None, 7):
            with self.assertRaises(projects.ProjectError, msg=repr(bad)):
                projects.unregister_project(bad, home=self.home)
        self.assertEqual(pathlib.Path(self.registry_file()).read_bytes(), before)

    def test_list_missing_registry_is_empty(self):
        self.assertEqual(projects.list_projects(home=self.home), [])
        registry = projects.read_registry(home=self.home)
        self.assertEqual(registry["corrupt"], 0)
        self.assertIsNone(registry["error"])


class TestTolerantRead(ProjectsCase):
    def test_broken_entries_are_carried_and_counted(self):
        good = projects.register_project(self.plan, home=self.home)
        other_plan = os.path.join(self.tmp, "other", "PLAN.md")
        os.makedirs(os.path.dirname(other_plan))
        pathlib.Path(other_plan).write_text("# other\n", encoding="utf-8")
        second = projects.register_project(other_plan, home=self.home)
        data = json.loads(pathlib.Path(self.registry_file()).read_text())
        data["projects"].append({"id": "broken-one"})          # no plan path
        data["projects"].append("not-an-object")                # wrong type
        data["projects"].append({"plan_path": other_plan})      # no id
        data["projects"].append({"id": second["id"],            # duplicate id
                                 "plan_path": other_plan})
        pathlib.Path(self.registry_file()).write_text(json.dumps(data))
        registry = projects.read_registry(home=self.home)
        self.assertEqual(registry["corrupt"], 4)
        by_id = {e["id"]: e for e in registry["projects"]}
        self.assertFalse(by_id[good["id"]]["broken"])
        self.assertTrue(by_id["broken-one"]["broken"])
        self.assertIn("no plan path", by_id["broken-one"]["error"])
        self.assertTrue(by_id[second["id"]]["broken"])  # the duplicate
        broken = [e for e in registry["projects"] if e["broken"]]
        self.assertEqual(len(broken), 4)

    def test_corrupt_json_reads_as_empty_with_error(self):
        os.makedirs(os.path.dirname(self.registry_file()))
        pathlib.Path(self.registry_file()).write_text("nope{", encoding="utf-8")
        registry = projects.read_registry(home=self.home)
        self.assertEqual(registry["projects"], [])
        self.assertEqual(registry["corrupt"], 1)
        self.assertIn("not valid JSON", registry["error"])


class TestProjectCli(ProjectsCase):
    def run_cli(self, argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            with contextlib.redirect_stdout(out):
                code = jc.main(argv)
        return code, out.getvalue()

    def test_register_list_unregister_via_cli(self):
        code, out = self.run_cli(["project", "register", self.plan])
        self.assertEqual(code, 0, out)
        self.assertIn("registered", out)
        self.assertTrue(os.path.isfile(self.registry_file()))
        code, out = self.run_cli(["project", "list"])
        self.assertEqual(code, 0, out)
        self.assertIn("repo", out)
        project_id = projects.list_projects(home=self.home)[0]["id"]
        code, out = self.run_cli(["project", "unregister", project_id])
        self.assertEqual(code, 0, out)
        self.assertEqual(projects.list_projects(home=self.home), [])

    def test_register_invalid_path_via_cli_exits_1_without_file(self):
        code, out = self.run_cli(
            ["project", "register", os.path.join(self.tmp, "nope.md")])
        self.assertEqual(code, 1)
        self.assertIn("error:", out)
        self.assertFalse(os.path.exists(self.registry_file()))

    def test_unregister_unknown_id_via_cli_exits_1(self):
        code, out = self.run_cli(["project", "unregister", "no-such-id"])
        self.assertEqual(code, 1)
        self.assertIn("error:", out)


if __name__ == "__main__":
    unittest.main()
