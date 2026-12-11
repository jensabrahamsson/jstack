"""Tests for agents.py (T7 agent profiles).

Run: python3 -m unittest discover -s delivery-graph/tests

All binaries are fake absolute paths; no vendor CLI is ever executed.
HOME is a temp directory per test.  Compilation must write nothing:
refusals leave the temp tree untouched, and a plan file passed to the
CLI keeps its exact bytes.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import agents  # noqa: E402
import jstack_cli as jc  # noqa: E402

BANNED = ("--dangerously", "--yolo", "--disable-sandbox",
          "--disable-approval", "danger-full-access", "bypassPermissions")


def fake_binary(vendor):
    return "/fake/agents-test/bin/" + vendor


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jstack-agents-")
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp
        self.worktree = os.path.join(self.tmp, "wt")
        os.makedirs(self.worktree)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def compile(self, profile, vendor, **kw):
        kw.setdefault("binary", fake_binary(vendor))
        kw.setdefault("worktree", self.worktree)
        kw.setdefault("prompt", "hello")
        return agents.compile_agent_argv(profile, vendor, **kw)

    def tree(self):
        found = []
        for root, _dirs, files in os.walk(self.tmp):
            for name in files:
                found.append(os.path.relpath(os.path.join(root, name), self.tmp))
        return sorted(found)

    def settings_of(self, compiled):
        argv = compiled.argv
        return json.loads(argv[argv.index("--settings") + 1])


class TestMatrix(AgentCase):
    def test_every_pair_compiles_or_refuses_with_reason(self):
        for row in agents.matrix():
            self.assertIn(row["profile"], agents.PROFILES)
            self.assertIn(row["vendor"], agents.REGISTRY_VENDORS)
            if row["status"] == "refused":
                self.assertTrue(row["reason"], row)
                self.assertIsNone(row["argv"])
            else:
                self.assertTrue(row["argv"], row)

    def test_local_vendor_refused_for_every_profile(self):
        for profile in agents.PROFILES:
            with self.assertRaises(agents.AgentProfileError) as caught:
                self.compile(profile, "local")
            self.assertIn("local", str(caught.exception))

    def test_unknown_profile_and_vendor_refused(self):
        with self.assertRaises(agents.AgentProfileError):
            self.compile("bogus", "claude")
        with self.assertRaises(agents.AgentProfileError):
            self.compile("read", "bogus")

    def test_canonical_requests(self):
        # AC1: each pair, under its canonical request (build with an
        # explicit commit opt-in, review without named commands),
        # compiles to one exact argv starting at the absolute binary.
        for profile in agents.PROFILES:
            for vendor in agents.VENDORS:
                compiled = self.compile(
                    profile, vendor,
                    allow_commit=(profile == "build"))
                self.assertEqual(compiled.argv[0], fake_binary(vendor))
                self.assertEqual(compiled.profile, profile)
                self.assertEqual(compiled.vendor, vendor)


class TestNoBypass(AgentCase):
    def test_read_and_observe_never_bypass(self):
        # AC2.
        for profile in ("observe", "read"):
            for vendor in agents.VENDORS:
                compiled = self.compile(profile, vendor)
                for token in compiled.argv:
                    for banned in BANNED:
                        self.assertNotIn(banned, token,
                                         "%s/%s produced %r" % (profile, vendor, token))

    def test_no_profile_ever_bypasses(self):
        for profile in agents.PROFILES:
            for vendor in agents.VENDORS:
                compiled = self.compile(profile, vendor,
                                        allow_commit=(profile == "build"))
                for token in compiled.argv:
                    for banned in BANNED:
                        self.assertNotIn(banned, token)

    def test_audit_catches_bypass_tokens(self):
        for argv in (["x", "--dangerously-skip-permissions"],
                     ["x", "--yolo"],
                     ["x", "--disable-sandbox"],
                     ["x", "--disable-approval"],
                     ["x", "-s", "danger-full-access"],
                     ["x", "--permission-mode", "bypassPermissions"],
                     ["x", "--dangerously-bypass-approvals-and-sandbox"]):
            with self.assertRaises(agents.AgentProfileError):
                agents.audit_argv(argv, "read")


class TestBuildCommit(AgentCase):
    def test_build_without_commit_opt_in_refuses_unclaudeable_vendors(self):
        for vendor in ("codex", "muse", "agy"):
            with self.assertRaises(agents.AgentProfileError) as caught:
                self.compile("build", vendor)
            self.assertIn("allow_commit", str(caught.exception))

    def test_build_claude_without_commit_denies_git(self):
        compiled = self.compile("build", "claude")
        self.assertFalse(compiled.limits["git_commit"])
        self.assertFalse(compiled.limits["git_write_shared"])
        deny = self.settings_of(compiled)["sandbox"]["filesystem"]["denyWrite"]
        self.assertIn(self.worktree + "/.git", deny)
        denied = compiled.argv[compiled.argv.index("--disallowedTools") + 1:]
        self.assertIn("Bash(git commit:*)", denied)
        self.assertIn("Bash(git add:*)", denied)

    def test_build_with_commit_says_so_explicitly(self):
        # AC3.
        for vendor in agents.VENDORS:
            compiled = self.compile("build", vendor, allow_commit=True)
            self.assertTrue(compiled.limits["git_commit"], vendor)
            self.assertTrue(compiled.limits["git_write_shared"], vendor)
        claude = self.compile("build", "claude", allow_commit=True)
        deny = self.settings_of(claude)["sandbox"]["filesystem"]["denyWrite"]
        self.assertNotIn(self.worktree + "/.git", deny)
        allowed = claude.argv[claude.argv.index("--allowedTools") + 1:
                              claude.argv.index("--disallowedTools")]
        self.assertIn("Bash(git commit:*)", allowed)
        # File tools still cannot edit .git even on a committing build.
        denied = claude.argv[claude.argv.index("--disallowedTools") + 1:]
        self.assertIn("Edit(**/.git/**)", denied)

    def test_allow_commit_on_non_build_refused(self):
        for profile in ("observe", "read", "review"):
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude", allow_commit=True)


class TestReviewProfile(AgentCase):
    def test_review_claude_allows_named_tests_only(self):
        compiled = self.compile(
            "review", "claude",
            test_commands=("python3 -m unittest discover -s delivery-graph/tests",))
        allowed = compiled.argv[compiled.argv.index("--allowedTools") + 1:
                                compiled.argv.index("--disallowedTools")]
        self.assertIn("Bash(python3 -m unittest discover -s delivery-graph/tests:*)",
                      allowed)
        denied = compiled.argv[compiled.argv.index("--disallowedTools") + 1:]
        self.assertIn("Edit", denied)
        self.assertIn("Write", denied)
        self.assertFalse(compiled.limits["git_commit"])
        self.assertEqual(compiled.limits["writable_paths"], [])

    def test_review_with_tests_refused_for_other_vendors(self):
        for vendor in ("codex", "muse", "agy"):
            with self.assertRaises(agents.AgentProfileError) as caught:
                self.compile("review", vendor, test_commands=("make test",))
            self.assertIn("named test commands", str(caught.exception))

    def test_test_command_with_shell_syntax_refused(self):
        for bad in ("make test && git commit -m x", "make test; rm -rf .",
                    "git commit -m x", "git push origin main", ""):
            with self.assertRaises(agents.AgentProfileError):
                self.compile("review", "claude", test_commands=(bad,))

    def test_tests_on_observe_or_read_refused(self):
        for profile in ("observe", "read"):
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude", test_commands=("make test",))


class TestVendorArgv(AgentCase):
    def test_claude_observe_is_the_heartbeat_construction(self):
        compiled = self.compile("observe", "claude", state_dir=self.state,
                                plan=os.path.join(self.worktree, "PLAN.md"))
        self.assertEqual(compiled.enforcement, "heartbeat-proven")
        self.assertEqual(compiled.provenance, "heartbeat")
        argv = compiled.argv
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--setting-sources", argv)
        settings = self.settings_of(compiled)
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertTrue(settings["sandbox"]["failIfUnavailable"])
        self.assertEqual(settings["sandbox"]["network"]["allowedDomains"], [])
        self.assertIn(self.worktree + "/.git",
                      settings["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(self.state,
                      settings["sandbox"]["filesystem"]["denyWrite"])

    def test_claude_read_is_unproven_despite_dontask(self):
        compiled = self.compile("read", "claude")
        self.assertEqual(compiled.enforcement, "unproven")
        self.assertFalse(compiled.live_probed)

    def test_codex_read_and_build_modes(self):
        read = self.compile("read", "codex")
        self.assertEqual(read.argv[1:3], ["exec", "-s"])
        self.assertEqual(read.argv[3], "read-only")
        self.assertIn("--ignore-user-config", read.argv)
        build = self.compile("build", "codex", allow_commit=True)
        self.assertIn("workspace-write", build.argv)

    def test_muse_read_restricts_network_and_writes(self):
        read = self.compile("read", "muse")
        self.assertIn("--disable-write", read.argv)
        self.assertIn("--disable-shell", read.argv)
        at = read.argv.index("--sandbox-network")
        self.assertEqual(read.argv[at + 1], "restricted")
        build = self.compile("build", "muse", allow_commit=True)
        self.assertNotIn("--disable-write", build.argv)
        self.assertNotIn("--disable-shell", build.argv)
        self.assertNotIn("--yolo", build.argv)

    def test_agy_modes(self):
        self.assertEqual(self.compile("observe", "agy").argv[1:],
                         ["--mode", "plan", "-p", "hello"])
        build = self.compile("build", "agy", allow_commit=True)
        self.assertIn("accept-edits", build.argv)


class TestUnproven(AgentCase):
    def test_every_pair_labelled_unproven_except_heartbeat_observe(self):
        # AC4: unproven in code (enforcement + live_probed + warnings).
        for profile in agents.PROFILES:
            for vendor in agents.VENDORS:
                compiled = self.compile(profile, vendor,
                                        allow_commit=(profile == "build"))
                self.assertFalse(compiled.live_probed)
                if (profile, vendor) == ("observe", "claude"):
                    self.assertEqual(compiled.enforcement, "heartbeat-proven")
                else:
                    self.assertEqual(compiled.enforcement, "unproven",
                                     "%s/%s" % (profile, vendor))
                    self.assertTrue(compiled.warnings)


class TestRefusalsWriteNothing(AgentCase):
    def test_refusals_write_no_files(self):
        before = self.tree()
        for profile, vendor, kw in (
                ("build", "codex", {}),
                ("review", "muse", {"test_commands": ("make test",)}),
                ("bogus", "claude", {}),
                ("read", "local", {})):
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, vendor, **kw)
        self.assertEqual(self.tree(), before)

    def test_relative_binary_refused(self):
        with self.assertRaises(agents.AgentProfileError) as caught:
            agents.compile_agent_argv("read", "claude", prompt="hi",
                                      binary="claude", worktree=self.worktree)
        self.assertIn("absolute", str(caught.exception))
        with self.assertRaises(agents.AgentProfileError):
            agents.compile_agent_argv("read", "claude", prompt="hi",
                                      binary=None, worktree=self.worktree)

    def test_declared_limits(self):
        self.assertFalse(agents.declared_limits("read")["tests_allowed"])
        self.assertTrue(agents.declared_limits("review")["tests_allowed"])
        self.assertFalse(agents.declared_limits("build")["git_commit"])
        with self.assertRaises(agents.AgentProfileError):
            agents.declared_limits("bogus")


class TestCli(AgentCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(list(argv))
        return code, out.getvalue()

    def test_argv_json_and_plan_bytes_unchanged(self):
        plan = os.path.join(self.worktree, "PLAN.md")
        original = b"sentinel-plan-bytes\n"
        with open(plan, "wb") as handle:
            handle.write(original)
        code, out = self.run_cli(
            "--plan", plan, "agent", "argv", "--profile", "read",
            "--vendor", "muse", "--binary", fake_binary("muse"),
            "--worktree", self.worktree, "--prompt", "hello", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data["argv"][0], fake_binary("muse"))
        self.assertEqual(data["enforcement"], "unproven")
        self.assertFalse(data["live_probed"])
        self.assertEqual(data["registry"]["profile"], "read")
        self.assertEqual(data["registry"]["argv0"], fake_binary("muse"))
        self.assertIn("unproven", data["registry"]["argv_origin"])
        with open(plan, "rb") as handle:
            self.assertEqual(handle.read(), original)

    def test_argv_refusal_exit1_and_writes_nothing(self):
        before = self.tree()
        code, out = self.run_cli(
            "agent", "argv", "--profile", "build", "--vendor", "codex",
            "--binary", fake_binary("codex"), "--worktree", self.worktree)
        self.assertEqual(code, 1)
        self.assertIn("refused", out)
        self.assertIn("allow_commit", out)
        self.assertEqual(self.tree(), before)

    def test_argv_relative_binary_refused(self):
        code, out = self.run_cli(
            "agent", "argv", "--profile", "read", "--vendor", "claude",
            "--binary", "claude")
        self.assertEqual(code, 1)
        self.assertIn("absolute", out)

    def test_argv_build_commit_spelled_out(self):
        code, out = self.run_cli(
            "agent", "argv", "--profile", "build", "--vendor", "claude",
            "--binary", fake_binary("claude"), "--worktree", self.worktree,
            "--allow-commit", "--prompt", "hi")
        self.assertEqual(code, 0, out)
        self.assertIn("commit: explicitly allowed", out)

    def test_profiles_lists_every_pair(self):
        code, out = self.run_cli("agent", "profiles")
        self.assertEqual(code, 0, out)
        for profile in agents.PROFILES:
            for vendor in list(agents.VENDORS) + ["local"]:
                self.assertIn("%s x %s:" % (profile, vendor), out)
        self.assertIn("unproven", out)


class TestPinnedCopyStillValidates(AgentCase):
    def test_two_file_copy_imports_and_validates_without_agents(self):
        # Mirror T2-AC5: a directory with only jstack_cli.py and
        # heartbeat.py still validates (agent dispatch is unreachable
        # there, and the import stays lazy).
        pinned = os.path.join(self.tmp, "pinned")
        os.makedirs(pinned)
        for name in ("jstack_cli.py", "heartbeat.py"):
            shutil.copy(os.path.join(SKILL, name), os.path.join(pinned, name))
        plan = os.path.join(pinned, "PLAN.md")
        with open(plan, "w", encoding="utf-8") as handle:
            handle.write("# T\n\n```jstack-graph\n"
                         + json.dumps({"version": 1, "tasks": []})
                         + "\n```\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(["--plan", plan, "validate"])
        self.assertEqual(code, 0, out.getvalue())


if __name__ == "__main__":
    unittest.main()
