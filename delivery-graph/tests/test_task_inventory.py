"""Provenance is bounded by the recorded trees, never inferred from authorship."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "makeitso"


class TestInventory(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args]).decode().strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Local trial")
        self.git("config", "user.email", "test@example.invalid")
        for path in ("input.txt", "old.txt", "changed"):
            (self.repo / path).write_text(path)
        self.git("add", ".")
        self.git("commit", "-qm", "inputs")
        self.base = self.git("rev-parse", "HEAD")
        (self.repo / "copy").write_text("input.txt")
        (self.repo / "old.txt").unlink()
        (self.repo / "changed").write_text("replacement")
        (self.repo / "line\nbreak").write_text("case")
        self.git("add", "-A")
        self.git("commit", "-qm", "outputs")
        self.tip = self.git("rev-parse", "HEAD")
        self.task = dict(id="generate", status="in_progress", branch="main", traces_to=["R-1"], acceptance_criteria=["output"],
                         base_sha=self.base, tip_sha=self.tip, scope=["copy"])
        self.plan = self.repo / "PLAN.md"

    def run_cli(self, *args, status=0):
        graph = {"version":1, "tasks":[self.task]}
        body = "# Test\n\n```jstack-graph\n" + json.dumps(graph) + "\n```\n"
        self.plan.write_text(body)
        before = self.git("status", "--porcelain")
        p = subprocess.run([sys.executable, CLI, "--plan", self.plan, "inventory", "generate", *args],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, status, (p.stdout, p.stderr))
        self.assertEqual(self.plan.read_text(), body)
        self.assertEqual(self.git("status", "--porcelain"), before)
        return p

    def test_exact_copy_rename_sensitive_names_and_moved_branch(self):
        self.git("commit", "-qm", "moved", "--allow-empty")
        data = json.loads(self.run_cli().stdout)
        self.assertEqual(data["tip_sha"], self.tip)
        self.assertEqual(set(data["inputs"]), {"input.txt", "changed", "old.txt"})
        changed = {item["path"]: item for item in data["changes"]}
        self.assertEqual(changed["copy"]["matching_input_paths"], ["input.txt"])
        self.assertEqual(changed["old.txt"]["change"], "deleted")
        self.assertEqual(changed["changed"]["change"], "modified")
        self.assertEqual(changed["line\nbreak"]["change"], "added")

    def test_independent_inputs_detect_extra_missing_and_changed_objects(self):
        expected = self.repo / "pinned.json"
        entries = {path: dict(mode="100644", type="blob", oid=self.git("rev-parse", self.base+":"+path))
                   for path in ("input.txt", "changed", "old.txt")}
        expected.write_text(json.dumps(entries))
        self.assertEqual(json.loads(self.run_cli("--expected-inputs", expected).stdout)["input_mismatches"], [])
        entries["new"] = entries.pop("old.txt")
        entries["changed"]["mode"] = "100755"
        expected.write_text(json.dumps(entries))
        p = self.run_cli("--expected-inputs", expected, status=1)
        self.assertEqual(json.loads(p.stdout)["input_mismatches"], ["changed", "new", "old.txt"])

    def test_invalid_or_duplicate_pin_is_never_an_empty_allowlist(self):
        path = self.repo / "pinned.json"
        for value in ('{"f":1,"f":2}', '[]', 'invalid'):
            path.write_text(value)
            self.assertNotIn("Traceback", self.run_cli("--expected-inputs", path, status=1).stderr)

    def test_recorded_commits_required_in_order(self):
        for base, tip in ((self.base, None), (self.tip, self.base), (self.base, "f"*40),
                          (self.base, self.git("rev-parse", self.tip+"^{tree}"))):
            self.task.update(base_sha=base, tip_sha=tip)
            p = self.run_cli(status=1)
            self.assertNotIn("Traceback", p.stderr)


if __name__ == "__main__":
    unittest.main()
