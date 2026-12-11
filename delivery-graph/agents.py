"""Agent profiles: declarative limits compiled to an exact vendor argv.

A profile (``observe``, ``read``, ``review``, ``build``) declares what a
run may do: network use, writable paths, whether the shared ``.git``
directory may be written (for a commit on the run's own branch), and
whether named test commands may run.  ``compile_agent_argv`` turns one
(profile, vendor) pair into the exact argv for that vendor's headless
CLI, or refuses the whole run with a named reason.  A pair whose limits
cannot be expressed with flags the vendor CLI actually offers (checked
against the installed CLIs' ``--help`` output when this module was
written) is refused, never silently widened.

Nothing here is live-probed: T8 adds the probes.  Every compiled pair
is therefore labelled ``unproven`` except Claude ``observe``, whose
construction (permission mode, tool rules and sandbox settings) is
copied from the heartbeat, which already runs it in production.
``live_probed`` is False for every pair in T7.  Unproven is not a
warning to ignore: it means the argv asks the vendor for a boundary
jstack has not yet attacked and verified.

Hard rules baked in here:

- The vendor binary in argv[0] must be an absolute path.  A bare name
  is refused, so a stray tool of the same name on ``PATH`` can never be
  picked up by accident.
- No compiled argv ever carries a permission-bypass flag
  (``--dangerously-*``, ``--yolo``, ``--disable-sandbox``,
  ``--disable-approval``, ``danger-full-access``,
  ``bypassPermissions`` and friends), for any profile.  ``read`` and
  ``observe`` in particular can never produce one; the finished argv
  is audited against the banned list before it is returned.
- ``build`` may write the shared ``.git`` only when the caller passes
  ``allow_commit=True`` explicitly, and the compiled limits then say
  ``git_commit: true`` out loud.  Vendors that cannot deny ``.git``
  writes while allowing worktree writes (codex, muse, agy) refuse a
  no-commit build instead of quietly permitting commits.
- Compilation writes nothing: refusals and successes alike leave the
  filesystem untouched (Claude sandbox settings travel inline as a
  ``--settings`` JSON string, or as a caller-named file).

Used through ``jstack agent argv|profiles`` (registered in
``jstack_cli.py``; imported lazily there so a pinned copy holding only
``jstack_cli.py`` and ``heartbeat.py`` keeps working).  Python
standard library only.
"""

import json
import os
import shlex
import shutil
import sys

import heartbeat

PROFILES = ("observe", "read", "review", "build")
VENDORS = ("claude", "codex", "muse", "agy")
# runs.VENDORS also knows "local"; it is a registry label, not a CLI, so
# every profile refuses it by name (see compile_agent_argv).
REGISTRY_VENDORS = ("claude", "codex", "muse", "agy", "local")

# Declared meaning of each profile, fixed in code (round1 N3).  These
# are the limits a caller asks for; the compiled result reports what
# the vendor argv can actually express, which may be narrower.
PROFILE_LIMITS = {
    "observe": {
        "network": False,
        "writable": "none",
        "git_write_shared": False,
        "git_commit": False,
        "tests_allowed": False,
        "description": "Heartbeat semantics: watch and report, write "
                       "nothing the gates rely on.",
    },
    "read": {
        "network": False,
        "writable": "none",
        "git_write_shared": False,
        "git_commit": False,
        "tests_allowed": False,
        "description": "Read the worktree; never write files; never run "
                       "commands that change anything.",
    },
    "review": {
        "network": False,
        "writable": "none",
        "git_write_shared": False,
        "git_commit": False,
        "tests_allowed": True,
        "description": "Read, plus run the named test commands only; "
                       "never write code or .git.",
    },
    "build": {
        "network": False,
        "writable": "worktree",
        "git_write_shared": False,
        "git_commit": False,
        "tests_allowed": True,
        "description": "Write only inside the own worktree. Shared .git "
                       "writes (commit on the own branch) only with an "
                       "explicit allow_commit=True.",
    },
}

# Permission-bypass tokens.  An argv element equal to, or starting
# with, one of these prefixes (or containing a banned substring such
# as "danger-full-access") fails the audit for every profile.  The
# list is deliberately wider than the flags T7 itself would ever emit.
BANNED_PREFIXES = (
    "--dangerously",
    "--yolo",
    "--disable-sandbox",
    "--disable-approval",
    "--allow-dangerously",
)
BANNED_SUBSTRINGS = (
    "danger-full-access",
    "bypassPermissions",
    "dangerously-bypass",
    "dangerously-skip-permissions",
)

_GIT_MUTATIONS = ("push", "merge", "reset", "clean", "rebase", "stash",
                  "config", "worktree", "checkout", "switch")
# Shell metacharacters that would turn a named test command into a
# compound command line; a review profile names commands, it does not
# accept programs.
_TEST_META = set(";|&$`\\<>\n\r")
_TEST_GIT_BANNED = _GIT_MUTATIONS + ("add", "commit")

UNPROVEN_NOTE = ("unproven: jstack has not live-probed this pair yet "
                 "(T8); treat the boundary as a request, not proof")


class AgentProfileError(Exception):
    """A (profile, vendor) pair, or the request for it, is refused."""


def audit_argv(argv, profile):
    """Raise AgentProfileError if argv carries a permission-bypass token."""
    for token in argv:
        if not isinstance(token, str):
            raise AgentProfileError("argv element %r is not a string" % (token,))
        for prefix in BANNED_PREFIXES:
            if token == prefix or token.startswith(prefix + "=") \
                    or token.startswith(prefix + "-"):
                raise AgentProfileError(
                    "refused: argv element %r is a permission-bypass flag; "
                    "profile %s never compiles one" % (token, profile))
        # Exact long-flag elements that merely share a prefix above are
        # caught by the "=" and "-" forms; also catch the bare flag.
        if token in BANNED_PREFIXES:
            raise AgentProfileError(
                "refused: argv element %r is a permission-bypass flag; "
                "profile %s never compiles one" % (token, profile))
        for needle in BANNED_SUBSTRINGS:
            if needle in token:
                raise AgentProfileError(
                    "refused: argv element %r contains %r, a "
                    "permission-bypass setting; profile %s never "
                    "compiles one" % (token, needle, profile))


def declared_limits(profile):
    """The fixed declared limits of a profile (a copy)."""
    if profile not in PROFILE_LIMITS:
        raise AgentProfileError("unknown profile %r (want one of %s)"
                                % (profile, ", ".join(PROFILES)))
    return dict(PROFILE_LIMITS[profile])


class CompiledAgent:
    """One compiled (profile, vendor) pair: exact argv plus its limits."""

    def __init__(self, profile, vendor, binary, argv, limits, enforcement,
                 provenance, warnings):
        self.profile = profile
        self.vendor = vendor
        self.binary = binary
        self.argv = list(argv)
        self.limits = dict(limits)
        self.enforcement = enforcement
        self.provenance = provenance
        self.warnings = list(warnings)
        self.live_probed = False

    def registry_note(self):
        """What the run registry should record for this compilation."""
        return {
            "profile": self.profile,
            "argv0": self.binary,
            "argv_origin": "%s (%s)" % (self.provenance, self.enforcement),
        }

    def to_dict(self):
        return {
            "profile": self.profile,
            "vendor": self.vendor,
            "binary": self.binary,
            "argv": list(self.argv),
            "limits": dict(self.limits),
            "enforcement": self.enforcement,
            "provenance": self.provenance,
            "live_probed": self.live_probed,
            "warnings": list(self.warnings),
            "registry": self.registry_note(),
        }

    def shell_line(self):
        return shlex.join(self.argv)


def _check_test_commands(profile, test_commands):
    commands = []
    for command in test_commands or ():
        if not isinstance(command, str) or not command.strip():
            raise AgentProfileError("test command %r is not a non-empty "
                                    "string" % (command,))
        if _TEST_META.intersection(command):
            raise AgentProfileError(
                "refused: test command %r contains shell metacharacters; "
                "the %s profile names single commands only"
                % (command, profile))
        words = command.split()
        if words[0] == "git" and len(words) > 1 and words[1] in _TEST_GIT_BANNED:
            raise AgentProfileError(
                "refused: test command %r is a git %s; the %s profile "
                "never writes .git" % (command, words[1], profile))
        commands.append(command.strip())
    return commands


def _request_errors(profile, vendor, allow_commit, test_commands):
    if profile not in PROFILE_LIMITS:
        raise AgentProfileError("unknown profile %r (want one of %s)"
                                % (profile, ", ".join(PROFILES)))
    if vendor == "local":
        raise AgentProfileError(
            "refused: vendor 'local' is a run-registry label, not a "
            "vendor CLI; there is no argv to compile for it")
    if vendor not in VENDORS:
        raise AgentProfileError("unknown vendor %r (want one of %s)"
                                % (vendor, ", ".join(VENDORS)))
    if allow_commit and profile != "build":
        raise AgentProfileError(
            "refused: allow_commit=True on profile %s; only build may "
            "write the shared .git, and only when the caller says so "
            "explicitly" % profile)
    if test_commands and not PROFILE_LIMITS[profile]["tests_allowed"]:
        raise AgentProfileError(
            "refused: profile %s allows no test commands; use review "
            "for named test commands" % profile)
    if profile == "build" and not allow_commit and vendor != "claude":
        raise AgentProfileError(
            "refused: profile build without allow_commit for vendor %s: "
            "%s workspace writes cannot deny the shared .git directory, "
            "so a no-commit build cannot be expressed; pass "
            "allow_commit=True explicitly, or use claude"
            % (vendor, vendor))
    if profile == "review" and test_commands and vendor != "claude":
        raise AgentProfileError(
            "refused: profile review with named test commands for "
            "vendor %s: %s has no flag that restricts shell commands to "
            "a named list, so the review boundary cannot be expressed; "
            "run the tests through the machine lock instead"
            % (vendor, vendor))


def _base_limits(profile, allow_commit, test_commands, writable_paths):
    limits = declared_limits(profile)
    limits["git_write_shared"] = bool(allow_commit)
    limits["git_commit"] = bool(allow_commit)
    limits["test_commands"] = list(test_commands)
    limits["writable_paths"] = list(writable_paths)
    return limits


def _claude_settings(worktree, state_dir, profile, allow_commit):
    """Heartbeat sandbox settings, narrowed per profile.  No network,
    fail closed when the sandbox cannot start, and (except for a
    committing build) writes denied to the worktree's .git including
    the shared git directory of a linked worktree."""
    settings = heartbeat.claude_settings(worktree, state_dir)
    deny = list(settings["sandbox"]["filesystem"]["denyWrite"])
    if profile == "build" and allow_commit:
        # A committing build must be able to write the shared .git for
        # its own branch.  Drop .git from denyWrite; the tool rules
        # still forbid Edit on .git, so only shell git commands write it.
        common = heartbeat.git_common_dir(worktree)
        drop = {worktree + "/.git"}
        if common:
            drop.add(common)
        deny = [path for path in deny if path not in drop]
    elif profile == "read":
        # The Bash sandbox itself denies writes anywhere in the tree;
        # file tools are disallowed by the tool rules below as well.
        if worktree not in deny:
            deny.append(worktree)
    settings["sandbox"]["filesystem"]["denyWrite"] = deny
    return settings


def _git_denied(allow_add_commit):
    denied = ["Bash(git %s:*)" % verb for verb in _GIT_MUTATIONS]
    denied.append("Bash(git * --output*)")
    denied += ["Edit(**/.git/**)", "Edit(**/.claude/**)"]
    if not allow_add_commit:
        denied += ["Bash(git add:*)", "Bash(git commit:*)"]
    return denied


def _compile_claude(profile, binary, prompt, worktree, allow_commit,
                    test_commands, model, state_dir, plan, log,
                    jstack_python, jstack_cli, settings_path):
    state_dir = state_dir or worktree
    warnings = []
    if profile == "observe":
        # The heartbeat construction, unchanged: dontAsk, user setting
        # sources only (repo .claude settings cannot widen it), the
        # heartbeat tool rules, and the heartbeat sandbox settings.
        prefix = heartbeat.jstack_prefix(
            jstack_python or sys.executable,
            jstack_cli or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "jstack_cli.py"),
            plan or "PLAN.md")
        allowed, denied = heartbeat.claude_rules(
            False, prefix, state_dir,
            os.path.abspath(plan) if plan else os.path.abspath("PLAN.md"),
            os.path.abspath(log) if log else None)
        settings = heartbeat.claude_settings(worktree, state_dir)
        writable = [os.path.abspath(log)] if log else []
        enforcement = "heartbeat-proven"
        provenance = "heartbeat"
    else:
        settings = _claude_settings(worktree, state_dir, profile, allow_commit)
        denied = _git_denied(allow_commit and profile == "build")
        denied += ["WebFetch", "WebSearch"]
        denied += list(heartbeat.READ_DENY)
        if profile == "read":
            allowed = ["Read(./**)"]
            denied += ["Edit", "Write", "NotebookEdit", "Bash"]
            writable = []
        elif profile == "review":
            allowed = ["Read(./**)"] + ["Bash(%s:*)" % c for c in test_commands]
            denied += ["Edit", "Write", "NotebookEdit"]
            writable = []
        else:  # build
            allowed = ["Read(./**)"]
            if allow_commit:
                allowed += ["Edit(./**)", "Bash(git status:*)",
                            "Bash(git log:*)", "Bash(git diff:*)",
                            "Bash(git add:*)", "Bash(git commit:*)"]
            else:
                allowed += ["Edit(./**)"]
                denied += ["Bash(git status --output*)"]
            allowed += ["Bash(%s:*)" % c for c in test_commands]
            writable = [worktree]
        enforcement = "unproven"
        provenance = "agents.py (T7)"
        warnings.append(UNPROVEN_NOTE)
    argv = [binary, "-p", prompt, "--setting-sources", "user"]
    argv += ["--permission-mode",
             "acceptEdits" if profile == "build" else "dontAsk"]
    if model:
        argv += ["--model", model]
    argv += ["--settings", settings_path or json.dumps(settings)]
    argv += ["--allowedTools"] + allowed
    if denied:
        argv += ["--disallowedTools"] + denied
    return argv, writable, enforcement, provenance, warnings


def _compile_codex(profile, binary, prompt, worktree, allow_commit, model):
    warnings = [UNPROVEN_NOTE,
                "codex sandbox enforcement is unproven here: the heartbeat "
                "records a linked-worktree probe on codex-cli 0.172.0 that "
                "wrote a file and reached the network despite "
                "`-s read-only`; the installed version must be probed "
                "before any boundary is claimed (T8)."]
    if profile == "build":
        # Refused earlier unless allow_commit: workspace-write cannot
        # deny the shared .git, so the caller had to opt in explicitly.
        argv = [binary, "exec", "-s", "workspace-write",
                "--ignore-user-config"]
        if worktree:
            argv += ["-C", worktree]
        writable = [worktree]
        provenance = "agents.py (T7)"
    else:
        # The heartbeat argv shape, plus --ignore-user-config so the
        # user's own config (which may set danger-full-access) cannot
        # widen the run.  Review reaches this branch only without named
        # test commands (refused earlier): codex has no command list flag.
        argv = [binary, "exec", "-s", "read-only", "--ignore-user-config"]
        writable = []
        provenance = "heartbeat-model"
    if model:
        argv += ["-m", model]
    argv += [prompt]
    return argv, writable, "unproven", provenance, warnings


def _compile_muse(profile, binary, prompt, worktree, allow_commit, model):
    warnings = [UNPROVEN_NOTE,
                "muse sandbox enforcement is unproven here: jstack has "
                "no live probe for muse yet (T8); --disable-write and "
                "--disable-shell are the vendor's own switches, taken "
                "from `muse exec --help`."]
    # --sandbox-network restricted: mode values restricted|enabled|
    # proxy-only are enumerated in `muse --help`; `muse exec --help`
    # shows the flag with default proxy-only.  No profile asks for
    # enabled or proxy-only in T7.
    argv = [binary, "exec", "--sandbox-network", "restricted",
            "--workspace", worktree]
    if profile == "build":
        # Sandbox and approvals stay on (the muse defaults).  Refused
        # earlier unless allow_commit: workspace-rooted writes cannot
        # deny the shared .git directory separately.
        writable = [worktree]
        provenance = "agents.py (T7)"
    else:
        # read / observe / review-without-tests: no non-shell writes
        # and no shell at all, so nothing in the worktree can change.
        argv += ["--disable-write", "--disable-shell"]
        writable = []
        provenance = "agents.py (T7)"
    if model:
        argv += ["--model", model]
    argv += [prompt]
    return argv, writable, "unproven", provenance, warnings


def _compile_agy(profile, binary, prompt, worktree, allow_commit, model):
    warnings = [UNPROVEN_NOTE,
                "agy enforcement is unproven here: `--mode plan` is "
                "observed behaviour, not a documented sandbox, and "
                "agy's write mode escaped its sandbox in a heartbeat "
                "probe (see heartbeat.UNENFORCED)."]
    argv = [binary]
    if profile == "build":
        # accept-edits is agy's writing mode from `agy --help`
        # (--mode accept-edits|auto|plan).  Refused earlier unless
        # allow_commit: agy cannot deny the shared .git separately.
        argv += ["--mode", "accept-edits"]
        writable = [worktree]
        provenance = "agents.py (T7)"
    else:
        # The heartbeat argv shape: plan mode, print mode.
        argv += ["--mode", "plan"]
        writable = []
        provenance = "heartbeat-model"
    if model:
        argv += ["--model", model]
    argv += ["-p", prompt]
    return argv, writable, "unproven", provenance, warnings


def compile_agent_argv(profile, vendor, prompt="", binary=None,
                       worktree=None, allow_commit=False,
                       test_commands=(), model=None, state_dir=None,
                       plan=None, log=None, jstack_python=None,
                       jstack_cli=None, settings_path=None):
    """Compile one (profile, vendor) pair to a CompiledAgent, or refuse.

    Raises AgentProfileError with the reason; a refusal writes nothing
    and returns no argv.  ``binary`` must be an absolute path (the
    caller resolves it; a bare name is refused).  ``prompt`` is carried
    as the final prompt argument and is never interpreted here.
    ``allow_commit`` is meaningful only for ``build`` and must be
    passed explicitly: it is what permits shared-.git writes.
    """
    if not isinstance(prompt, str) or "\x00" in prompt:
        raise AgentProfileError("prompt must be a string without NUL bytes")
    if model is not None and (not isinstance(model, str) or not model.strip()
                              or "\x00" in model or model.startswith("-")):
        raise AgentProfileError("model %r is not a usable model id" % (model,))
    test_commands = _check_test_commands(profile, test_commands) \
        if profile in PROFILE_LIMITS else []
    _request_errors(profile, vendor, allow_commit, test_commands)
    if not isinstance(binary, str) or not binary:
        raise AgentProfileError(
            "refused: vendor binary for %s is missing; pass an absolute "
            "path (argv[0] is never looked up on PATH)" % vendor)
    if not os.path.isabs(binary):
        raise AgentProfileError(
            "refused: vendor binary %r is not an absolute path; jstack "
            "never resolves agent binaries from PATH" % binary)
    if "\x00" in binary:
        raise AgentProfileError("vendor binary path contains a NUL byte")
    worktree = os.path.abspath(worktree) if worktree else os.path.abspath(".")
    if vendor == "claude":
        argv, writable, enforcement, provenance, warnings = _compile_claude(
            profile, binary, prompt, worktree, allow_commit, test_commands,
            model, state_dir, plan, log, jstack_python, jstack_cli,
            settings_path)
    elif vendor == "codex":
        argv, writable, enforcement, provenance, warnings = _compile_codex(
            profile, binary, prompt, worktree, allow_commit, model)
    elif vendor == "muse":
        argv, writable, enforcement, provenance, warnings = _compile_muse(
            profile, binary, prompt, worktree, allow_commit, model)
    else:
        argv, writable, enforcement, provenance, warnings = _compile_agy(
            profile, binary, prompt, worktree, allow_commit, model)
    audit_argv(argv, profile)
    limits = _base_limits(profile, allow_commit, test_commands, writable)
    if vendor == "muse":
        limits["network"] = False
        limits["network_mode"] = "restricted (--sandbox-network)"
    elif vendor == "claude":
        limits["network_mode"] = "none (sandbox allowedDomains [])"
    elif vendor == "codex":
        limits["network_mode"] = "sandbox policy of -s mode (unprobed)"
    else:
        limits["network_mode"] = "not expressed by agy flags in T7 (unprobed)"
    return CompiledAgent(profile, vendor, binary, argv, limits,
                         enforcement, provenance, warnings)


def matrix(binary_for=None):
    """Every (profile, vendor) pair: compiled argv or the refusal reason.

    Uses the canonical build request (allow_commit=True) and a review
    without named test commands, so the matrix shows each pair's best
    case; narrower requests may still refuse (see compile_agent_argv).
    ``binary_for`` maps a vendor to an absolute binary path.
    """
    rows = []
    for profile in PROFILES:
        for vendor in REGISTRY_VENDORS:
            binary = (binary_for or {}).get(vendor) or "/path/to/" + vendor
            try:
                compiled = compile_agent_argv(
                    profile, vendor, prompt="<prompt>", binary=binary,
                    allow_commit=(profile == "build"))
            except AgentProfileError as exc:
                rows.append({"profile": profile, "vendor": vendor,
                             "status": "refused", "reason": str(exc),
                             "enforcement": None, "argv": None})
            else:
                rows.append({"profile": profile, "vendor": vendor,
                             "status": "compiled", "reason": None,
                             "enforcement": compiled.enforcement,
                             "argv": compiled.argv,
                             "limits": compiled.limits})
    return rows


def _resolve_binary(vendor, binary):
    """Absolute binary path for the CLI: the given path, or PATH-resolved
    once here so argv[0] itself is absolute.  None when not found."""
    if binary:
        return binary
    found = shutil.which(vendor)
    return found


def dispatch_agent(args):
    """`jstack agent argv|profiles`.  Pure compilation: writes nothing,
    never loads or saves the plan, and starts no agent process."""
    if args.agent_command == "profiles":
        for row in matrix():
            if row["status"] == "refused":
                print("%s x %s: %s"
                      % (row["profile"], row["vendor"], row["reason"]))
            else:
                print("%s x %s: %s [%s]"
                      % (row["profile"], row["vendor"],
                         shlex.join(row["argv"]), row["enforcement"]))
        print("note: build is shown with allow_commit=True; without it, "
              "codex/muse/agy refuse because they cannot deny the "
              "shared .git. review is shown without named test commands.")
        print("note: %s; live probes are T8." % UNPROVEN_NOTE)
        return 0
    # agent argv
    try:
        test_commands = _check_test_commands(args.profile,
                                             args.test_command or ())
        _request_errors(args.profile, args.vendor, args.allow_commit,
                        test_commands)
    except AgentProfileError as exc:
        print("error: %s" % exc)
        return 1
    binary = _resolve_binary(args.vendor, args.binary)
    if not binary:
        print("error: vendor binary for %s not found; pass --binary with "
              "an absolute path" % args.vendor)
        return 1
    try:
        compiled = compile_agent_argv(
            args.profile, args.vendor,
            prompt=args.prompt if args.prompt is not None else "<prompt>",
            binary=binary, worktree=args.worktree,
            allow_commit=args.allow_commit, test_commands=test_commands,
            model=args.model, state_dir=args.state_dir, plan=args.plan,
            log=args.log, settings_path=args.settings)
    except AgentProfileError as exc:
        print("error: %s" % exc)
        return 1
    if args.as_json:
        print(json.dumps(compiled.to_dict(), indent=2, sort_keys=True))
        return 0
    print(compiled.shell_line())
    if compiled.profile == "build" and compiled.limits["git_commit"]:
        print("commit: explicitly allowed -- this build may write the "
              "shared .git directory to commit on its own branch "
              "(profile build, allow_commit=True, vendor %s, %s)"
              % (compiled.vendor, compiled.enforcement))
    elif compiled.profile == "build":
        print("commit: not allowed -- this build must leave changes "
              "uncommitted for the coordinator")
    for warning in compiled.warnings:
        print("warning: %s" % warning)
    print("profile %s limits: network=%s writable=%s tests=%s enforcement=%s"
          % (compiled.profile, compiled.limits["network"],
             ",".join(compiled.limits["writable_paths"]) or "none",
             ",".join(compiled.limits["test_commands"]) or "none",
             compiled.enforcement))
    return 0
