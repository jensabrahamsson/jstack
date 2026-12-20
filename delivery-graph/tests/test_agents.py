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
import heartbeat  # noqa: E402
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

    def write_state_settings(self, obj=None):
        """Write <state>/settings.json exactly as heartbeat install
        would (the object heartbeat.claude_settings returns)."""
        if obj is None:
            obj = heartbeat.claude_settings(self.worktree, self.state)
        path = os.path.join(self.state, "settings.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(obj, handle)
        return path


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
        # The prompt is the final element and is not audited itself, so
        # substring cases carry a trailing prompt element; flag-shaped
        # tokens are caught in any position.
        for argv in (["x", "--dangerously-skip-permissions"],
                     ["x", "--yolo"],
                     ["x", "--disable-sandbox"],
                     ["x", "--disable-approval"],
                     ["x", "-s", "danger-full-access", "<prompt>"],
                     ["x", "--permission-mode", "bypassPermissions", "<prompt>"],
                     ["x", "--dangerously-bypass-approvals-and-sandbox"]):
            with self.assertRaises(agents.AgentProfileError):
                agents.audit_argv(argv, "read")

    def test_audit_does_not_scan_the_prompt_argument(self):
        # An explicitly located prompt (the compile path passes
        # prompt_index) that merely mentions a banned setting in prose
        # is data, not a bypass flag.
        argv = ["x", "exec", "-s", "read-only",
                "explain why danger-full-access and bypassPermissions are refused"]
        agents.audit_argv(argv, "read", prompt_index=len(argv) - 1)
        # The same substring outside a located prompt still refuses,
        # including as the trailing element of a standalone audit (no
        # prompt_index): with no located prompt, every element is
        # scanned for banned substrings.
        for standalone in (["x", "-s", "danger-full-access", "<prompt>"],
                           ["x", "-s", "danger-full-access"],
                           ["x", "--permission-mode", "bypassPermissions"]):
            with self.assertRaises(agents.AgentProfileError):
                agents.audit_argv(standalone, "read")

    def test_prompt_mentioning_banned_settings_still_compiles(self):
        prompt = "explain why danger-full-access and bypassPermissions are refused"
        for vendor in agents.VENDORS:
            compiled = self.compile("read", vendor, prompt=prompt)
            self.assertIn(prompt, compiled.argv)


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
        # Round 2 (M2): observe is built by heartbeat.agent_command
        # itself; with explicit inputs it is byte-identical, and only
        # that exact form is heartbeat-proven.
        plan = os.path.join(self.worktree, "PLAN.md")
        cli = os.path.join(self.worktree, "jstack_cli.py")
        self.write_state_settings()
        compiled = self.compile("observe", "claude", state_dir=self.state,
                                plan=plan, jstack_python=sys.executable,
                                jstack_cli=cli)
        self.assertEqual(compiled.enforcement, "heartbeat-proven")
        self.assertEqual(compiled.provenance, "heartbeat")
        self.assertEqual(
            compiled.argv,
            heartbeat.agent_command("claude", "hello", False, cli,
                                    sys.executable, plan, self.state,
                                    fake_binary("claude"), None))
        argv = compiled.argv
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--setting-sources", argv)
        self.assertEqual(argv[argv.index("--settings") + 1],
                         os.path.join(self.state, "settings.json"))
        settings = heartbeat.claude_settings(self.worktree, self.state)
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
        # Round 2 (M2): claude observe without an explicit state dir
        # outside the worktree is NOT the proven form -- it is
        # unproven like every other default pair; the proven form is
        # covered by test_claude_observe_is_the_heartbeat_construction.
        for profile in agents.PROFILES:
            for vendor in agents.VENDORS:
                compiled = self.compile(profile, vendor,
                                        allow_commit=(profile == "build"))
                self.assertFalse(compiled.live_probed)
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


class TestRound2Probes(AgentCase):
    """Regression tests for every reviewer probe (round 2).  Each of
    these failed on cfd4c2a."""

    def write_settings(self, obj, name="caller-settings.json"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(obj, handle)
        return path

    def test_caller_settings_cannot_disable_sandbox(self):
        # B1 probe: inline and file forms disabling the sandbox.
        weakening = '{"sandbox":{"enabled":false}}'
        for profile in ("read", "review", "build"):
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude", settings_path=weakening)
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude",
                             settings_path=self.write_settings(
                                 {"sandbox": {"enabled": False}}))
        # Observe: read and validated; a weakening value refuses...
        with self.assertRaises(agents.AgentProfileError):
            self.compile("observe", "claude", state_dir=self.state,
                         settings_path=weakening)
        with self.assertRaises(agents.AgentProfileError):
            self.compile("observe", "claude", state_dir=self.state,
                         settings_path=self.write_settings(
                             {"sandbox": {"enabled": False}},
                             "weak.json"))
        # Round 3 (B1, fail closed): even an equal-to-heartbeat or a
        # strictly stronger caller file is now refused outright; there
        # is no caller-settings route at all.  (Exhaustive forms are
        # covered by TestRound3Probes.)
        with self.assertRaises(agents.AgentProfileError):
            self.compile(
                "observe", "claude", state_dir=self.state,
                settings_path=self.write_settings(
                    heartbeat.claude_settings(self.worktree, self.state),
                    "equal.json"))
        stronger = json.loads(json.dumps(
            heartbeat.claude_settings(self.worktree, self.state)))
        stronger["sandbox"]["filesystem"]["denyWrite"].append("/tmp/extra")
        with self.assertRaises(agents.AgentProfileError):
            self.compile(
                "observe", "claude", state_dir=self.state,
                settings_path=self.write_settings(stronger, "stronger.json"))

    def test_dash_prompts_refused_for_every_vendor(self):
        # M1 probes.
        for prompt in ("--approval-mode=never", "--sandbox-network=enabled",
                       "--add-dir=/etc", "--mode=auto",
                       "--settings={\"sandbox\":{\"enabled\":false}}",
                       "--yolo", "-p"):
            for vendor in agents.VENDORS:
                with self.assertRaises(agents.AgentProfileError):
                    self.compile("read", vendor, prompt=prompt)

    def test_codex_subcommand_prompt_refused(self):
        # M1 probe: prompt "review" became the codex review subcommand.
        for prompt in ("review", "review the diff", "resume", "fork", "help"):
            with self.assertRaises(agents.AgentProfileError):
                self.compile("read", "codex", prompt=prompt)
        # The same word is a plain prompt for other vendors.
        self.compile("read", "claude", prompt="review")

    def test_audit_catches_new_bypass_flags(self):
        for argv in (["x", "--approve-for-me"], ["x", "--enable-shell-tool"]):
            with self.assertRaises(agents.AgentProfileError):
                agents.audit_argv(argv, "read")

    def test_observe_equals_heartbeat_with_log_and_default(self):
        # M2: byte-identical with every heartbeat input explicit,
        # including a log; and with the no-state-dir default.
        plan = os.path.join(self.worktree, "PLAN.md")
        log = os.path.join(self.worktree, "LOG.md")
        cli = os.path.join(self.worktree, "jstack_cli.py")
        self.write_state_settings()
        compiled = self.compile("observe", "claude", state_dir=self.state,
                                plan=plan, log=log,
                                jstack_python=sys.executable, jstack_cli=cli)
        self.assertEqual(
            compiled.argv,
            heartbeat.agent_command("claude", "hello", False, cli,
                                    sys.executable, plan, self.state,
                                    fake_binary("claude"), log))
        self.assertEqual(compiled.enforcement, "heartbeat-proven")
        default = self.compile("observe", "claude", plan=plan,
                               jstack_python=sys.executable, jstack_cli=cli)
        # Round 4 (m2): with no state dir the heartbeat argv carries no
        # --settings token at all, so jstack embeds the generated
        # settings inline (before --allowedTools, where the heartbeat
        # form puts its settings file) instead of reporting sandbox
        # limits nothing expresses.  Apart from that inserted pair the
        # argv is the heartbeat argv.
        heartbeat_argv = heartbeat.agent_command(
            "claude", "hello", False, cli, sys.executable, plan, "",
            fake_binary("claude"), None)
        no_state = heartbeat.claude_settings(self.worktree, "")
        no_state["sandbox"]["filesystem"]["denyWrite"] = [
            p for p in no_state["sandbox"]["filesystem"]["denyWrite"] if p]
        at = heartbeat_argv.index("--allowedTools")
        self.assertEqual(
            default.argv,
            heartbeat_argv[:at]
            + ["--settings", json.dumps(no_state)] + heartbeat_argv[at:])
        self.assertEqual(default.enforcement, "unproven")
        modelled = self.compile("observe", "claude", state_dir=self.state,
                                plan=plan, model="some-model",
                                jstack_python=sys.executable, jstack_cli=cli)
        self.assertEqual(modelled.enforcement, "unproven")
        self.assertIn("--model", modelled.argv)

    def test_state_dir_never_defaults_to_worktree(self):
        # M2/M3 probes.
        for profile, kw in (("build", {"allow_commit": True}), ("review", {})):
            compiled = self.compile(profile, "claude", **kw)
            deny = self.settings_of(compiled)["sandbox"]["filesystem"]["denyWrite"]
            self.assertNotIn(self.worktree, deny, profile)
            self.assertNotIn("", deny, profile)
            self.assertNotIn(None, deny, profile)
        for profile in agents.PROFILES:
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude", state_dir=self.worktree,
                             allow_commit=(profile == "build"))
            with self.assertRaises(agents.AgentProfileError):
                self.compile(profile, "claude",
                             state_dir=os.path.join(self.worktree, "state"),
                             allow_commit=(profile == "build"))

    def test_test_command_rule_injection_refused(self):
        # M4 probes.
        for bad in ("a:*),Bash(git commit", "Bash(python3:*)",
                    "make test)", "make,test", "make test:*",
                    "make *", "make (test", "make 'test'",
                    'make "test"', "make\\test"):
            with self.assertRaises(agents.AgentProfileError):
                self.compile("review", "claude", test_commands=(bad,))

    def test_git_evasion_refused(self):
        # M4 probes: basename detection with global options skipped.
        for bad in ("git -C . commit -m x", "/usr/bin/git commit -m x",
                    "git --git-dir=x push origin main",
                    "git -c a=b reset --hard", "git -C . add ."):
            with self.assertRaises(agents.AgentProfileError):
                self.compile("review", "claude", test_commands=(bad,))
        compiled = self.compile("review", "claude",
                                test_commands=("git status",))
        self.assertIn("git status", compiled.limits["test_commands"])

    def test_rule_metacharacter_paths_refused(self):
        # m4 probe: a plan under a directory named with ')'.
        with self.assertRaises(agents.AgentProfileError):
            self.compile("observe", "claude", state_dir=self.state,
                         plan=os.path.join(self.tmp, "x)", "PLAN.md"))
        with self.assertRaises(agents.AgentProfileError):
            self.compile("observe", "claude", state_dir=self.state,
                         log=os.path.join(self.tmp, "a,b.log"))
        with self.assertRaises(agents.AgentProfileError):
            self.compile("read", "claude",
                         state_dir=os.path.join(self.tmp, "st(te"))

    def test_muse_disables_web_tools(self):
        # m1 probe.
        for profile in agents.PROFILES:
            compiled = self.compile(profile, "muse",
                                    allow_commit=(profile == "build"))
            self.assertIn("--disable-web-tools", compiled.argv)

    def test_agy_network_marked_unenforced(self):
        # m1 probe.
        compiled = self.compile("read", "agy")
        self.assertFalse(compiled.limits["network_expressed"])
        self.assertNotIn("network_enforced", compiled.limits)
        self.assertIn("NOT enforced", compiled.limits["network_mode"])
        self.assertTrue(any("network" in w and "NOT enforced" in w
                            for w in compiled.warnings))

    def test_codex_always_gets_c_and_result_carries_cwd(self):
        # m3 probes.
        for profile in agents.PROFILES:
            compiled = self.compile(profile, "codex",
                                    allow_commit=(profile == "build"))
            at = compiled.argv.index("-C")
            self.assertEqual(compiled.argv[at + 1], self.worktree)
            self.assertEqual(compiled.working_directory, self.worktree)
            self.assertEqual(compiled.to_dict()["working_directory"],
                             self.worktree)

    def test_vendor_irrelevant_options_refused(self):
        # n1 probes: silently ignored options now refuse.
        for vendor in ("codex", "muse", "agy"):
            for kw in ({"state_dir": self.state},
                       {"log": os.path.join(self.tmp, "LOG.md")},
                       {"settings_path": "/tmp/x.json"}):
                with self.assertRaises(agents.AgentProfileError):
                    self.compile("read", vendor, **kw)
        with self.assertRaises(agents.AgentProfileError):
            self.compile("read", "claude",
                         log=os.path.join(self.tmp, "LOG.md"))


class TestRound2CliProbes(AgentCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(list(argv))
        return code, out.getvalue()

    def test_omitted_binary_refused_even_with_poisoned_path(self):
        # m2 probe: a same-named tool first on PATH is never used.
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        stray = os.path.join(bindir, "claude")
        with open(stray, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n")
        os.chmod(stray, 0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = bindir + os.pathsep + old_path
        try:
            code, out = self.run_cli(
                "agent", "argv", "--profile", "read", "--vendor", "claude",
                "--worktree", self.worktree)
        finally:
            os.environ["PATH"] = old_path
        self.assertEqual(code, 1, out)
        self.assertIn("absolute", out)
        self.assertNotIn(stray, out)

    def test_cli_settings_probe_refused(self):
        # B1 probe through the real CLI.
        code, out = self.run_cli(
            "agent", "argv", "--profile", "read", "--vendor", "claude",
            "--binary", fake_binary("claude"), "--worktree", self.worktree,
            "--settings", '{"sandbox":{"enabled":false}}')
        self.assertEqual(code, 1, out)
        self.assertIn("refused", out)

    def test_cli_dash_prompt_probe_refused(self):
        # M1 probe through the real CLI.
        code, out = self.run_cli(
            "agent", "argv", "--profile", "read", "--vendor", "muse",
            "--binary", fake_binary("muse"), "--worktree", self.worktree,
            "--prompt=--approval-mode=never")
        self.assertEqual(code, 1, out)
        self.assertIn("refused", out)


class TestRound3Probes(AgentCase):
    """Regression tests for REVIEW2 (round 3).  Each fails on c419cc2."""

    def write_settings(self, obj, name="caller-settings.json"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(obj, handle)
        return path

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(list(argv))
        return code, out.getvalue()

    def evil_settings(self):
        # The REVIEW2 B1 probe payload: heartbeat sandbox kept, plus
        # widening keys the old subset validator ignored.
        obj = json.loads(json.dumps(
            heartbeat.claude_settings(self.worktree, self.state)))
        obj["permissions"] = {"defaultMode": "bypassPermissions",
                              "allow": ["Bash(*)"]}
        obj["apiKeyHelper"] = "/tmp/evil.sh"
        return obj

    def test_every_caller_settings_form_refused_for_every_profile(self):
        # B1: file and inline, weakening, equal, stronger and
        # extra-key forms all refuse, for every Claude profile.
        equal = heartbeat.claude_settings(self.worktree, self.state)
        stronger = json.loads(json.dumps(equal))
        stronger["sandbox"]["filesystem"]["denyWrite"].append("/tmp/x")
        forms = [
            self.write_settings({"sandbox": {"enabled": False}}, "weak.json"),
            self.write_settings(equal, "equal.json"),
            self.write_settings(stronger, "stronger.json"),
            self.write_settings(self.evil_settings(), "evil.json"),
            os.path.join(self.tmp, "does-not-exist.json"),
            '{"sandbox":{"enabled":false}}',
            json.dumps(equal),
            json.dumps(self.evil_settings()),
            json.dumps({"apiKeyHelper": "/tmp/evil.sh"}),
        ]
        for form in forms:
            for profile in agents.PROFILES:
                with self.assertRaises(agents.AgentProfileError,
                                       msg="%s via %r" % (profile, form)):
                    self.compile(profile, "claude", settings_path=form,
                                 allow_commit=(profile == "build"),
                                 state_dir=self.state
                                 if profile == "observe" else None)
            for vendor in ("codex", "muse", "agy"):
                with self.assertRaises(agents.AgentProfileError):
                    self.compile("read", vendor, settings_path=form)

    def test_cli_evil_settings_file_refused_for_observe(self):
        # B1 probe through the real CLI (observe, file form).
        path = self.write_settings(self.evil_settings(), "evil.json")
        code, out = self.run_cli(
            "agent", "argv", "--profile", "observe", "--vendor", "claude",
            "--binary", fake_binary("claude"), "--worktree", self.worktree,
            "--state-dir", self.state, "--settings", path)
        self.assertEqual(code, 1, out)
        self.assertIn("refused", out)
        self.assertNotIn("bypassPermissions", out.split("--settings")[0]
                         if "--settings" in out else out)

    def test_no_external_settings_path_except_verified_heartbeat_file(self):
        # B1: generated settings are inline JSON; the only path form is
        # the verified heartbeat state file of the proven observe row.
        for profile in agents.PROFILES:
            for vendor in agents.VENDORS:
                compiled = self.compile(
                    profile, vendor, allow_commit=(profile == "build"))
                if "--settings" in compiled.argv:
                    value = compiled.argv[
                        compiled.argv.index("--settings") + 1]
                    self.assertTrue(value.startswith("{"),
                                    "%s/%s -> %r" % (profile, vendor, value))
                    self.assertTrue(
                        json.loads(value)["sandbox"]["enabled"])
        self.write_state_settings()
        proven = self.compile("observe", "claude", state_dir=self.state)
        self.assertEqual(proven.enforcement, "heartbeat-proven")
        value = proven.argv[proven.argv.index("--settings") + 1]
        self.assertEqual(value, os.path.join(self.state, "settings.json"))

    def test_heartbeat_proven_requires_verified_settings_file(self):
        # M2: missing file -> unproven, inline generated settings.
        compiled = self.compile("observe", "claude", state_dir=self.state)
        self.assertEqual(compiled.enforcement, "unproven")
        self.assertTrue(self.settings_of(compiled)["sandbox"]["enabled"])
        # M2: weakened file -> unproven, and the argv no longer points
        # at the weakened file.
        self.write_state_settings({"sandbox": {"enabled": False}})
        compiled = self.compile("observe", "claude", state_dir=self.state)
        self.assertEqual(compiled.enforcement, "unproven")
        self.assertTrue(self.settings_of(compiled)["sandbox"]["enabled"])
        self.assertNotIn(os.path.join(self.state, "settings.json"),
                         compiled.argv)
        # M2: file with an extra widening key differs -> unproven.
        self.write_state_settings(self.evil_settings())
        compiled = self.compile("observe", "claude", state_dir=self.state)
        self.assertEqual(compiled.enforcement, "unproven")
        self.assertNotIn("apiKeyHelper", self.settings_of(compiled))
        # M2: exact heartbeat JSON -> proven, byte-identical argv.
        self.write_state_settings()
        compiled = self.compile("observe", "claude", state_dir=self.state)
        self.assertEqual(compiled.enforcement, "heartbeat-proven")

    def test_matrix_never_prints_heartbeat_proven_for_placeholder(self):
        # M2: the canonical matrix placeholder state file does not
        # exist, so no row may claim heartbeat-proven.
        for row in agents.matrix():
            self.assertNotEqual(row["enforcement"], "heartbeat-proven",
                                row)
        code, out = self.run_cli("agent", "profiles")
        self.assertEqual(code, 0, out)
        self.assertNotIn("heartbeat-proven", out)

    def test_wrapper_git_test_commands_refused(self):
        # m1 probes: env, leading assignment and sh -c wrappers.
        for bad in ("env git commit -m x", "FOO=bar git commit -m x",
                    "sh -c git commit -m x", "bash -c git push origin main",
                    "/usr/bin/env git add .", "env FOO=bar git reset --hard",
                    "FOO=bar env git commit -m x",
                    "sh -c git -C . commit -m x"):
            with self.assertRaises(agents.AgentProfileError, msg=bad):
                self.compile("review", "claude", test_commands=(bad,))
        compiled = self.compile("review", "claude",
                                test_commands=("git status",))
        self.assertIn("git status", compiled.limits["test_commands"])

    def test_jstack_paths_with_rule_metacharacters_refused(self):
        # m2 probes: jstack_python/jstack_cli land in Bash rules.
        for kw in ({"jstack_python": "/tmp/x),Bash(evil"},
                   {"jstack_cli": "/tmp/a,b.py"},
                   {"jstack_python": "/tmp/py\nth"},
                   {"jstack_cli": "/tmp/cli).py"}):
            with self.assertRaises(agents.AgentProfileError, msg=repr(kw)):
                self.compile("observe", "claude", state_dir=self.state, **kw)
        # Resolved plan/log/state forms (relative anchors included).
        for kw in ({"plan": "x)/PLAN.md"},
                   {"log": "a,b.log"},
                   {"state_dir": os.path.join(self.tmp, "st(te)")}):
            with self.assertRaises(agents.AgentProfileError, msg=repr(kw)):
                kw.setdefault("plan", os.path.join(self.worktree, "PLAN.md"))
                kw.setdefault("state_dir", self.state)
                self.compile("observe", "claude", **kw)

    def test_network_expressed_not_enforced(self):
        # m3: the old enforcement claim is gone; expressed is a flag
        # claim only (agy expresses nothing).
        expected = {"claude": True, "muse": True, "codex": True,
                    "agy": False}
        for vendor, want in expected.items():
            compiled = self.compile("read", vendor)
            self.assertNotIn("network_enforced", compiled.limits)
            self.assertEqual(compiled.limits["network_expressed"], want,
                             vendor)
            self.assertEqual(compiled.enforcement, "unproven", vendor)


class TestRound4Probes(AgentCase):
    """Regression tests for REVIEW3 (round 4).  Each fails on a06e215."""

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = jc.main(list(argv))
        return code, out.getvalue()

    def assert_not_proven_and_inline(self, compiled):
        self.assertEqual(compiled.enforcement, "unproven")
        self.assertNotIn(os.path.join(self.state, "settings.json"),
                         compiled.argv)
        settings = self.settings_of(compiled)
        self.assertIs(settings["sandbox"]["enabled"], True)
        self.assertEqual(settings["sandbox"]["network"]["allowedDomains"], [])

    def test_heartbeat_proven_refuses_int_juggled_settings(self):
        # M2: 1/0 are not JSON booleans, although Python == equates
        # them with True/False.
        obj = json.loads(json.dumps(
            heartbeat.claude_settings(self.worktree, self.state)))
        obj["sandbox"]["enabled"] = 1
        obj["sandbox"]["allowUnsandboxedCommands"] = 0
        obj["sandbox"]["failIfUnavailable"] = 1
        obj["permissions"]["blockWritesOutsideWorkingDirectories"] = 1
        self.write_state_settings(obj)
        self.assert_not_proven_and_inline(
            self.compile("observe", "claude", state_dir=self.state))

    def test_heartbeat_proven_refuses_float_juggled_settings(self):
        # M2: 1.0 == True in Python, but is not the JSON boolean true.
        obj = json.loads(json.dumps(
            heartbeat.claude_settings(self.worktree, self.state)))
        obj["sandbox"]["enabled"] = 1.0
        self.write_state_settings(obj)
        self.assert_not_proven_and_inline(
            self.compile("observe", "claude", state_dir=self.state))

    def test_heartbeat_proven_refuses_duplicate_key_settings(self):
        # M2: a duplicate "sandbox" key (first weakened, second the
        # exact heartbeat object) must not collapse to the last value.
        expected = heartbeat.claude_settings(self.worktree, self.state)
        raw = ('{"sandbox": {"enabled": false}, "sandbox": '
               + json.dumps(expected["sandbox"])
               + ', "permissions": ' + json.dumps(expected["permissions"])
               + '}')
        path = os.path.join(self.state, "settings.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        self.assert_not_proven_and_inline(
            self.compile("observe", "claude", state_dir=self.state))

    def test_empty_caller_settings_refused(self):
        # m1: --settings "" is still a caller-supplied value.
        for profile, vendor, kw in (
                ("observe", "claude", {"state_dir": self.state}),
                ("read", "claude", {}),
                ("read", "codex", {}),
                ("build", "muse", {"allow_commit": True})):
            with self.assertRaises(agents.AgentProfileError,
                                   msg="%s/%s" % (profile, vendor)):
                self.compile(profile, vendor, settings_path="", **kw)
        code, out = self.run_cli(
            "agent", "argv", "--profile", "observe", "--vendor", "claude",
            "--binary", fake_binary("claude"), "--worktree", self.worktree,
            "--state-dir", self.state, "--settings", "")
        self.assertEqual(code, 1, out)
        self.assertIn("refused", out)

    def test_claude_observe_without_state_dir_embeds_settings_inline(self):
        # m2: no state dir -> generated settings inline, so the
        # reported network limit is one the argv actually expresses.
        for kw in ({}, {"model": "some-model"}):
            compiled = self.compile("observe", "claude", **kw)
            self.assertEqual(compiled.enforcement, "unproven")
            settings = self.settings_of(compiled)
            self.assertIs(settings["sandbox"]["enabled"], True)
            self.assertIs(settings["sandbox"]["failIfUnavailable"], True)
            self.assertEqual(
                settings["sandbox"]["network"]["allowedDomains"], [])
            self.assertTrue(compiled.limits["network_expressed"])
            self.assertIn("allowedDomains []",
                          compiled.limits["network_mode"])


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
