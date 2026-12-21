"""Boundary tests for the vendor-neutral plugin core (T20).

Run: python3 -m unittest discover -s delivery-graph/tests

T20-AC1: the core runs ``validate``, ``status``, ``run list``,
``msg list``, ``cockpit --html`` and an MCP read with a temporary
empty HOME and no host installed. "No host" is made real here, not
assumed: the subprocess PATH holds only a symlink to ``git``, so no
``claude``, ``codex``, ``muse`` or ``agy`` binary can be found, and
the temporary HOME starts empty (no ``.claude``, ``.codex`` or
``.gemini``). Everything still passes, and no host directory is
created in the temporary HOME.

T20-AC4 is pinned here too: ``jstack version --json`` must name every
surface with an owner module that exists and a version, and the
README must name the same surfaces.
"""

import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(SKILL)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402

CLI = os.path.join(SKILL, "makeitso")
MCP_SERVER = os.path.join(SKILL, "mcp_server.py")
HOST_DIRS = (".claude", ".codex", ".gemini")


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R1"],
        "acceptance_criteria": ["AC1"], "blocked_by": [],
        "scope": ["src/%s/" % tid.lower()], "status": "ready",
        "branch": None, "base_sha": None, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


def graph(*tasks):
    return {"version": 1, "questions": [], "tasks": list(tasks)}


class CoreBoundary(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        # PATH with git only: no claude/codex/muse/agy binary exists
        # for any subprocess this test spawns, so "no host installed"
        # is enforced by the environment, not by assumption.
        self.bindir = os.path.join(self.dir, "bin")
        os.makedirs(self.bindir)
        git_bin = shutil.which("git")
        self.assertIsNotNone(git_bin, "git is required to build the fixture")
        os.symlink(git_bin, os.path.join(self.bindir, "git"))
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "f.txt"), "w") as handle:
            handle.write("base\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        g = graph(task("T1"),
                  task("T2", blocked_by=["T1"], status="blocked"))
        self.plan = os.path.join(self.repo, "PLAN.md")
        with open(self.plan, "w") as handle:
            handle.write("# Plan\n\n%s\nplaceholder\n%s\n\n"
                         "```jstack-graph\n%s\n```\n"
                         % (jc.VIEW_START, jc.VIEW_END,
                            json.dumps(g, indent=2)))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def env(self):
        return {"HOME": self.home, "PATH": self.bindir,
                "TMPDIR": self.dir}

    def git(self, *args):
        proc = subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t",
             "-c", "user.email=t@t"] + list(args),
            capture_output=True, text=True, env=self.env())
        self.assertEqual(proc.returncode, 0, (args, proc.stdout, proc.stderr))
        return proc.stdout.strip()

    def run_core(self, *argv):
        proc = subprocess.run(
            [sys.executable, CLI, "--plan", self.plan] + list(argv),
            capture_output=True, text=True, env=self.env(),
            cwd=self.repo, timeout=60)
        return proc.returncode, proc.stdout + proc.stderr

    def assert_no_host_dirs(self):
        for name in HOST_DIRS:
            self.assertFalse(
                os.path.exists(os.path.join(self.home, name)),
                "core created host directory %s in a fresh HOME" % name)

    def test_core_runs_with_no_host_installed(self):
        # T20-AC1: every named core surface, empty HOME, git-only PATH.
        code, text = self.run_core("validate")
        self.assertEqual(code, 0, text)
        self.assertIn("valid: 2 tasks", text)

        code, text = self.run_core("status")
        self.assertEqual(code, 0, text)
        self.assertIn("T1", text)

        code, text = self.run_core("run", "list")
        self.assertEqual(code, 0, text)

        code, text = self.run_core("msg", "list")
        self.assertEqual(code, 0, text)

        html_path = os.path.join(self.dir, "cockpit.html")
        code, text = self.run_core("cockpit", "--html", html_path)
        self.assertEqual(code, 0, text)
        with open(html_path, encoding="utf-8") as handle:
            page = handle.read()
        self.assertIn("T1", page)

        self.assert_no_host_dirs()
        self.assert_mcp_read()

    def assert_mcp_read(self):
        proc = subprocess.Popen(
            [sys.executable, MCP_SERVER, "--plan", self.plan],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=self.env(), cwd=self.repo)
        try:
            def request(rid, method, params=None):
                line = json.dumps({
                    "jsonrpc": "2.0", "id": rid, "method": method,
                    "params": params or {}}) + "\n"
                proc.stdin.write(line.encode("utf-8"))
                proc.stdin.flush()
                fd = proc.stdout.fileno()
                ready, _, _ = select.select([fd], [], [], 30)
                self.assertTrue(ready, "MCP server did not answer %s" % method)
                response = json.loads(proc.stdout.readline().decode("utf-8"))
                self.assertEqual(response["id"], rid, response)
                return response

            started = time.time()
            init = request(1, "initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {}, "clientInfo": {"name": "t20-test"}})
            self.assertLess(time.time() - started, 30)
            info = init["result"]["serverInfo"]
            self.assertEqual(info["version"], jc.CORE_VERSION)

            listed = request(2, "tools/list")
            names = {tool["name"] for tool in listed["result"]["tools"]}
            self.assertIn("jstack_validate", names)

            called = request(3, "tools/call", {
                "name": "jstack_validate", "arguments": {}})
            result = called["result"]
            self.assertFalse(result.get("isError"), result)
            text = "".join(part.get("text", "")
                           for part in result["content"]
                           if part.get("type") == "text")
            self.assertIn("valid: 2 tasks", text)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)

    def test_version_surface(self):
        if not os.path.exists(os.path.join(REPO_ROOT, "README.md")):
            self.skipTest("vendored copy: the jstack repo root is not present")
        code, text = self.run_core("--version")
        self.assertEqual(code, 0, text)
        self.assertIn("makeitso %s" % jc.CORE_VERSION, text)

        code, text = self.run_core("version")
        self.assertEqual(code, 0, text)
        self.assertIn(jc.CORE_VERSION, text)

        code, text = self.run_core("version", "--json")
        self.assertEqual(code, 0, text)
        capabilities = json.loads(text)
        self.assertEqual(capabilities["version"], jc.CORE_VERSION)
        names = {surface["name"] for surface in capabilities["surfaces"]}
        for required in ("cli", "graph", "run registry",
                         "projects registry", "message queue",
                         "machine lock", "cockpit", "mcp server",
                         "mcp protocol"):
            self.assertIn(required, names)
        for surface in capabilities["surfaces"]:
            owner = surface["owner"]
            path = os.path.join(REPO_ROOT, owner)
            if not os.path.exists(path):
                path = os.path.join(SKILL, owner)
            self.assertTrue(os.path.exists(path),
                            "surface %r owner %r not found on disk"
                            % (surface["name"], owner))
            if surface["kind"] == "core":
                self.assertIsNotNone(
                    surface["version"],
                    "core surface %r must carry a version" % surface["name"])
        self.assert_no_host_dirs()

    def test_readme_names_every_surface(self):
        # T20-AC4: the documented table and the machine-readable
        # surface cannot drift apart without this test failing.
        if not os.path.exists(os.path.join(REPO_ROOT, "README.md")):
            self.skipTest("vendored copy: the jstack repo root is not present")
        with open(os.path.join(REPO_ROOT, "README.md"),
                  encoding="utf-8") as handle:
            readme = handle.read()
        for surface in jc.core_capabilities()["surfaces"]:
            self.assertIn(surface["name"], readme)
            self.assertIn(surface["owner"], readme)
        self.assertIn("makeitso version --json", readme)
        self.assertIn("makeitso --version", readme)


if __name__ == "__main__":
    unittest.main()
