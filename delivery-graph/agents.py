"""Agent profiles: declarative limits compiled to an exact vendor argv.

Vendor adapter, not core (T20): this module is the per-vendor argv
compiler the core's agent profiles surface lists. It is the one place
vendor CLI flags live; the vendor-neutral core never assumes them.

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
is therefore labelled ``unproven`` except Claude ``observe`` compiled
through ``heartbeat.agent_command`` itself, with an explicit state dir
outside the worktree, no model override, and a verified
``<state_dir>/settings.json`` file whose JSON equals
``heartbeat.claude_settings(worktree, state_dir)``; that one form is
byte-identical to the heartbeat argv for the same inputs.
``live_probed`` is False for every pair in T7, that one included.
Unproven is not a warning to ignore: it means the argv asks the vendor
for a boundary jstack has not yet attacked and verified.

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
  filesystem untouched.  A caller-supplied ``--settings`` is refused
  for every profile and every vendor, in file form and inline form
  alike: jstack generates the Claude sandbox settings itself and
  embeds them inline as validated JSON, never as a path to a file
  that can change after compilation.  The one exception is the
  heartbeat-proven Claude ``observe`` form, which keeps the exact
  heartbeat argv pointing at ``<state_dir>/settings.json`` only after
  that file has been read and verified against
  ``heartbeat.claude_settings`` under strict, type-aware canonical
  JSON equality (duplicate keys refused); every other observe form
  embeds the generated JSON inline -- replacing that path, or, with
  no state dir, inserting it where the heartbeat argv puts none --
  and is labelled ``unproven``.  An empty ``--settings ""`` is a
  caller-supplied value like any other and refuses.
- The prompt is never placed where the vendor CLI can parse it as a
  flag: a prompt starting with ``-`` is refused for every vendor (no
  vendor ``--help`` here proves a ``--`` separator), and a codex
  prompt whose first word is a codex subcommand (``review``,
  ``resume``, ``fork``, ``help``) is refused as well.
- The git-verb check on named test commands is a convenience, not a
  boundary: it refuses plain and wrapper (``env``, leading
  assignment, ``sh -c``) git mutations so an obvious commit cannot be
  named as a test, but a determined wrapper can evade any name check.
  The boundary is the Claude sandbox ``.git`` deny in the generated
  settings, not this check.
- ``state_dir`` never defaults to the worktree (that would deny
  writes to the whole worktree); for non-heartbeat profiles no state
  dir is passed unless the caller names one outside the worktree.
- The caller must run the compiled argv with its working directory
  inside the worktree until T13 owns execution; the compiled result
  carries that directory as ``working_directory``.

Used through ``jstack agent argv|profiles`` (registered in
``jstack_cli.py``; imported lazily there so a pinned copy holding only
``jstack_cli.py`` and ``heartbeat.py`` keeps working).  Python
standard library only.
"""

import json
import os
import re
import shlex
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
    "--approve-for-me",
    "--enable-shell-tool",
)
BANNED_SUBSTRINGS = (
    "danger-full-access",
    "bypassPermissions",
    "dangerously-bypass",
    "dangerously-skip-permissions",
)

_GIT_MUTATIONS = ("push", "merge", "reset", "clean", "rebase", "stash",
                  "config", "worktree", "checkout", "switch")
# A named test command becomes a Claude ``Bash(<cmd>:*)`` allow rule,
# so anything that could break out of that one rule is refused:
# shell metacharacters and the rule metacharacters ``(``, ``)``, ``,``,
# ``:`` and ``*`` can never appear.  Commands are validated against a
# strict allowlist pattern (words of letters, digits and a few safe
# punctuation marks, joined by single spaces), never a denylist.
_TEST_ALLOWED = re.compile(
    r"[A-Za-z0-9_+\-./=@%]+(?: [A-Za-z0-9_+\-./=@%]+)*\Z")
_TEST_GIT_BANNED = _GIT_MUTATIONS + ("add", "commit")
# Git global options that take a separate value word, skipped when
# looking for the git verb (``git -C . commit`` is still a commit).
_GIT_GLOBAL_VALUE_OPTS = ("-C", "-c", "--git-dir", "--work-tree",
                          "--namespace", "--super-prefix")
# Codex subcommands (codex exec --help): a prompt whose first word is
# one of these would be parsed as the subcommand, not the prompt.
_CODEX_SUBCOMMANDS = ("review", "resume", "fork", "help")
# Characters that would let a path break out of a Claude tool rule
# such as ``Read(//path)`` or ``Edit(//path)``.
_RULE_META = set("(),\n\r")

UNPROVEN_NOTE = ("unproven: jstack has not live-probed this pair yet "
                 "(T8); treat the boundary as a request, not proof")


class AgentProfileError(Exception):
    """A (profile, vendor) pair, or the request for it, is refused."""


def audit_argv(argv, profile, prompt_index=None):
    """Raise AgentProfileError if argv carries a permission-bypass token.

    The prompt argument itself is data, not a flag: it is never scanned
    for banned substrings, so a prompt that merely mentions e.g.
    ``danger-full-access`` in prose still compiles (a prompt that could
    be parsed as a flag is refused separately, in compile_agent_argv).
    ``prompt_index`` names the prompt element; when it is not given, the
    final element is the prompt (the codex/muse/agy argv shape), which
    is likewise exempt from the substring scan. Prefix (flag-shaped)
    checks still apply to an unlocated final element."""
    argv = list(argv)
    if prompt_index is None:
        prompt_index = len(argv) - 1 if argv else None
        located = False
    else:
        located = True
    for index, token in enumerate(argv):
        if not isinstance(token, str):
            raise AgentProfileError("argv element %r is not a string" % (token,))
        if located and index == prompt_index:
            continue  # the prompt argument itself is never audited
        for prefix in BANNED_PREFIXES:
            if token == prefix or token.startswith(prefix + "=") \
                    or token.startswith(prefix + "-"):
                raise AgentProfileError(
                    "refused: argv element %r is a permission-bypass flag; "
                    "profile %s never compiles one" % (token, profile))
        if index == prompt_index:
            continue  # final prompt element: no banned-substring scan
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
                 provenance, warnings, working_directory=None):
        self.profile = profile
        self.vendor = vendor
        self.binary = binary
        self.argv = list(argv)
        self.limits = dict(limits)
        self.enforcement = enforcement
        self.provenance = provenance
        self.warnings = list(warnings)
        self.live_probed = False
        # Who sets the cwd: the caller must run the argv inside the
        # worktree until T13 owns execution (codex also gets -C).
        self.working_directory = working_directory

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
            "working_directory": self.working_directory,
            "registry": self.registry_note(),
        }

    def shell_line(self):
        return shlex.join(self.argv)


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_WRAPPERS = ("sh", "bash", "zsh")


def _unwrap_command(words):
    """Strip simple wrappers (leading ``VAR=x`` assignments, ``env``,
    and a shell ``-c``) so the wrapped command is visible.  This is a
    convenience scan, not a boundary: only these plain forms are
    unwrapped, and the Claude sandbox ``.git`` deny is the boundary."""
    words = list(words)
    while words:
        head = words[0]
        if _ASSIGNMENT.match(head):
            words = words[1:]
            continue
        base = os.path.basename(head)
        if base == "env":
            words = words[1:]
            # Skip env's own flags and assignments (``env -i FOO=x``,
            # ``env -u NAME git ...``); a flag taking a separate value
            # word (``-u``, ``--unset``, ``-C``) skips that word too.
            while words and (_ASSIGNMENT.match(words[0])
                             or words[0].startswith("-")):
                flag = words[0]
                words = words[1:]
                if "=" not in flag and flag in ("-u", "--unset", "-C"):
                    words = words[1:]
            continue
        if base in _SHELL_WRAPPERS and len(words) > 1 \
                and words[1] == "-c":
            words = words[2:]
            continue
        break
    return words


def _git_verb(words):
    """The git verb in a command, or None.  Detected by basename of the
    first word (``/usr/bin/git`` counts) with git global options
    skipped (``git -C . commit``, ``git --git-dir=x commit``), after
    unwrapping ``env``, leading assignments and ``sh -c``.  A
    convenience check only, not a boundary (see module docstring)."""
    words = _unwrap_command(words)
    if not words or os.path.basename(words[0]) != "git":
        return None
    index = 1
    while index < len(words) and words[index].startswith("-"):
        if "=" not in words[index] and words[index] in _GIT_GLOBAL_VALUE_OPTS:
            index += 1  # also skip the option's separate value word
        index += 1
    return words[index] if index < len(words) else None


def _check_test_commands(profile, test_commands):
    commands = []
    for command in test_commands or ():
        if not isinstance(command, str) or not command.strip():
            raise AgentProfileError("test command %r is not a non-empty "
                                    "string" % (command,))
        stripped = command.strip()
        if not _TEST_ALLOWED.match(stripped):
            raise AgentProfileError(
                "refused: test command %r is not a plain named command; "
                "it must match [A-Za-z0-9_./=@%%+- and single spaces] "
                "only (no shell or rule metacharacters such as ; | & "
                "$ ` ( ) , : * < > quotes or backslashes); the %s "
                "profile names single commands only"
                % (command, profile))
        verb = _git_verb(stripped.split())
        if verb in _TEST_GIT_BANNED:
            raise AgentProfileError(
                "refused: test command %r is a git %s; the %s profile "
                "never writes .git (this name check is a convenience, "
                "not a boundary; the Claude sandbox .git deny is)"
                % (command, verb, profile))
        commands.append(stripped)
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


def _is_inside(path, root):
    """True when absolute ``path`` is ``root`` or below it."""
    path = os.path.realpath(path)
    root = os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def _check_rule_path(label, path):
    """Refuse a path that carries Claude rule metacharacters; such a
    path inside ``Read(...)``/``Edit(...)`` would break out of the rule."""
    if path is None:
        return
    if not isinstance(path, str) or not path or "\x00" in path \
            or _RULE_META.intersection(path):
        raise AgentProfileError(
            "refused: %s path %r contains rule metacharacters "
            "('(', ')', ',' or a newline); it cannot be placed in a "
            "Claude tool rule safely" % (label, path))


def _heartbeat_settings(worktree, state_dir):
    """``heartbeat.claude_settings`` with no state entry when no state
    dir is given (never the worktree, never an empty or null entry)."""
    settings = heartbeat.claude_settings(worktree, state_dir or "")
    filesystem = settings["sandbox"]["filesystem"]
    filesystem["denyWrite"] = [p for p in filesystem["denyWrite"] if p]
    return settings


def _refuse_caller_settings(settings_path):
    """Refuse any caller-supplied ``--settings`` (file or inline), for
    every profile and vendor.  There is no merge or strengthen route:
    jstack generates the settings itself and embeds them inline."""
    if settings_path is not None:
        raise AgentProfileError(
            "refused: caller-supplied --settings %r; jstack generates "
            "the Claude sandbox settings itself and embeds them inline "
            "as validated JSON, so no caller settings value (file or "
            "inline) is accepted for any profile" % (settings_path,))


def _object_without_duplicates(pairs):
    """``object_pairs_hook`` that refuses duplicate JSON keys instead
    of silently keeping the last value."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key %r" % (key,))
        obj[key] = value
    return obj


def _canonical_json(obj):
    """Strict, type-aware canonical JSON: ``1``/``1.0`` dump unlike
    ``true``, so numbers can never pose as booleans (or vice versa)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _heartbeat_file_verified(worktree, state):
    """True only when ``<state>/settings.json`` exists, parses as JSON
    with no duplicate keys, and is strictly JSON-equal to
    ``heartbeat.claude_settings(worktree, state)`` under canonical
    ``json.dumps(..., sort_keys=True, separators=(",", ":"))`` on both
    sides (Python ``==`` would equate ``1``/``1.0`` with ``True``).
    Returns (verified, reason).  A missing, unreadable, unparsable,
    duplicate-keyed or weakened file is never verified."""
    path = os.path.join(state, "settings.json")
    expected = heartbeat.claude_settings(worktree, state)
    try:
        with open(path, encoding="utf-8") as handle:
            candidate = json.load(
                handle, object_pairs_hook=_object_without_duplicates)
    except OSError as exc:
        return False, ("settings file %s cannot be read (%s)"
                       % (path, exc))
    except ValueError as exc:
        return False, ("settings file %s is not valid strict JSON (%s)"
                       % (path, exc))
    if _canonical_json(candidate) != _canonical_json(expected):
        return False, ("settings file %s differs from "
                       "heartbeat.claude_settings(worktree, state_dir)"
                       % path)
    return True, "verified"


def _claude_settings(worktree, state_dir, profile, allow_commit):
    """Heartbeat sandbox settings, narrowed per profile.  No network,
    fail closed when the sandbox cannot start, and (except for a
    committing build) writes denied to the worktree's .git including
    the shared git directory of a linked worktree.  ``state_dir`` is
    passed only when the caller named one (outside the worktree,
    checked by the caller of this helper); it never defaults to the
    worktree, so ``build``/``review`` denyWrite never contains the
    worktree itself (``read`` adds it deliberately, below)."""
    settings = _heartbeat_settings(worktree, state_dir)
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


def _compile_claude_observe(binary, prompt, worktree, model, state_dir,
                            plan, log, jstack_python, jstack_cli,
                            settings_path):
    """Claude ``observe`` by calling ``heartbeat.agent_command``
    directly.  ``heartbeat-proven`` is granted only when that exact
    construction is returned unchanged: an explicit state dir outside
    the worktree, no model override, and ``<state_dir>/settings.json``
    read back and verified JSON-equal to
    ``heartbeat.claude_settings(worktree, state_dir)``.  Every other
    form is ``unproven`` and, when a state dir makes the heartbeat argv
    point at a settings file path, that path is replaced with the
    generated settings embedded inline as JSON, so no unverified file
    can widen the run; with no state dir (where the heartbeat argv
    carries no ``--settings`` at all) the generated settings are
    embedded inline in its place, so the reported sandbox limits are
    actually expressed.  Any caller ``--settings`` refuses outright.
    Relative plan/log paths anchor at the worktree, not the cwd; a
    relative ``state_dir`` anchors at the cwd (``os.path.abspath``)."""
    _refuse_caller_settings(settings_path)
    warnings = []
    state = os.path.abspath(state_dir) if state_dir else ""
    plan_arg = plan or "PLAN.md"
    if not os.path.isabs(plan_arg):
        plan_arg = os.path.join(worktree, plan_arg)
    log_arg = None
    if log:
        log_arg = log if os.path.isabs(log) else os.path.join(worktree, log)
    # Every path that lands inside a heartbeat Bash/tool rule is
    # metacharacter-checked on its resolved form (m2).
    _check_rule_path("plan", os.path.abspath(plan_arg))
    _check_rule_path("log", os.path.abspath(log_arg) if log_arg else None)
    _check_rule_path("state_dir", state or None)
    _check_rule_path("jstack_python", jstack_python)
    _check_rule_path("jstack_cli", jstack_cli)
    argv = heartbeat.agent_command(
        "claude", prompt, False,
        cli=jstack_cli or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "jstack_cli.py"),
        python=jstack_python or sys.executable,
        plan=plan_arg, state_dir=state, agent_bin=binary, log=log_arg)
    writable = [os.path.abspath(log_arg)] if log_arg else []
    verified, verify_reason = (False, "no state dir given")
    if state and model:
        verify_reason = "model override present"
    if state and not model:
        verified, verify_reason = _heartbeat_file_verified(worktree, state)
    proven = bool(state) and not model and verified
    if model:
        at = argv.index("--allowedTools")
        argv = argv[:at] + ["--model", model] + argv[at:]
    if state and not proven and "--settings" in argv:
        # Fail closed: never leave the argv pointing at a settings file
        # jstack has not verified (missing, weakened, differing, or a
        # model override changing the construction).  Embed the
        # generated settings inline instead.
        argv[argv.index("--settings") + 1] = json.dumps(
            _heartbeat_settings(worktree, state))
    elif not proven and "--settings" not in argv:
        # No state dir: the heartbeat argv carries no --settings token
        # at all, so no sandbox settings are expressed -- yet the
        # reported limits claim them.  Embed the generated settings
        # inline where the heartbeat form puts its settings file, so
        # the reported limits are true for this form too.
        at = argv.index("--allowedTools")
        argv = (argv[:at]
                + ["--settings", json.dumps(
                    _heartbeat_settings(worktree, state))]
                + argv[at:])
    if proven:
        return argv, writable, "heartbeat-proven", "heartbeat", warnings
    warnings.append(UNPROVEN_NOTE)
    warnings.append(
        "claude observe here is not the verified heartbeat construction "
        "(explicit state dir outside the worktree, no model override, "
        "and <state_dir>/settings.json verified equal to "
        "heartbeat.claude_settings required; here: %s), so it is "
        "labelled unproven, not heartbeat-proven, and the generated "
        "settings are embedded inline (replacing any settings file "
        "path, or inserted where no state dir gives none)."
        % verify_reason)
    return argv, writable, "unproven", "heartbeat-model", warnings


def _compile_claude(profile, binary, prompt, worktree, allow_commit,
                    test_commands, model, state_dir, plan, log,
                    jstack_python, jstack_cli, settings_path):
    _refuse_caller_settings(settings_path)
    warnings = []
    if profile == "observe":
        return _compile_claude_observe(
            binary, prompt, worktree, model, state_dir, plan, log,
            jstack_python, jstack_cli, settings_path)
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
    argv += ["--settings", json.dumps(settings)]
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
    # -C for every profile: the worktree rooting is explicit in the
    # argv, not left to the caller's cwd (codex exec --help: -C/--cd).
    if worktree:
        argv += ["-C", worktree]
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
    # enabled or proxy-only in T7.  --disable-web-tools (muse exec
    # --help: "Disable web tools for this run") turns off the agent's
    # own web tools for every profile, like the shell network limit.
    argv = [binary, "exec", "--sandbox-network", "restricted",
            "--disable-web-tools", "--workspace", worktree]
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
                "probe (see heartbeat.UNENFORCED).",
                "agy network-off is NOT enforced: no flag in "
                "`agy --help` expresses a network limit, so the "
                "declared network=False limit is unenforced for agy "
                "pairs (see limits.network_expressed=False).",
                "agy has no worktree flag: the caller must run this "
                "argv with its working directory inside the worktree."]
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
    as the final prompt argument, never parsed here: a prompt starting
    with ``-`` is refused for every vendor (no vendor ``--help`` proves
    a ``--`` separator, so a dash-leading prompt could be parsed as a
    flag), and a codex prompt whose first word is a codex subcommand
    is refused.  ``allow_commit`` is meaningful only for ``build`` and
    must be passed explicitly: it is what permits shared-.git writes.
    A caller-supplied ``--settings`` (file or inline JSON) is refused
    for every profile and vendor.  Vendor-irrelevant options
    (``--log``/``--state-dir`` for non-Claude vendors, ``--log``
    outside Claude ``observe``) are refused, never silently ignored.
    ``state_dir`` must, when given, be outside the worktree; it never
    defaults to the worktree.  A relative ``state_dir`` anchors at the
    cwd, while relative plan/log paths anchor at the worktree.
    """
    if not isinstance(prompt, str) or "\x00" in prompt:
        raise AgentProfileError("prompt must be a string without NUL bytes")
    if prompt.startswith("-"):
        raise AgentProfileError(
            "refused: prompt %r starts with '-'; it would sit in "
            "option position and could be parsed as a vendor flag "
            "(no vendor --help proves a '--' separator)" % prompt)
    if vendor == "codex" and prompt.split() \
            and prompt.split()[0] in _CODEX_SUBCOMMANDS:
        raise AgentProfileError(
            "refused: prompt %r starts with the codex subcommand %r; "
            "codex would run that subcommand instead of taking the "
            "prompt" % (prompt, prompt.split()[0]))
    # B1 (fail closed): no caller settings value, for any pair.
    _refuse_caller_settings(settings_path)
    if vendor != "claude":
        for label, value in (("--log", log),
                             ("--state-dir", state_dir),
                             ("jstack_python", jstack_python),
                             ("jstack_cli", jstack_cli)):
            if value:
                raise AgentProfileError(
                    "refused: %s is a Claude-only option and is "
                    "irrelevant to vendor %s; refusing it instead of "
                    "silently ignoring it" % (label, vendor))
    elif profile != "observe":
        if log:
            raise AgentProfileError(
                "refused: --log on profile %s; only Claude observe "
                "takes a heartbeat log path" % profile)
        if jstack_python or jstack_cli:
            raise AgentProfileError(
                "refused: jstack_python/jstack_cli on profile %s; "
                "only Claude observe takes them" % profile)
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
    if state_dir and _is_inside(state_dir, worktree):
        raise AgentProfileError(
            "refused: state_dir %r is inside the worktree %r; the "
            "sandbox would deny writes to the worktree itself.  "
            "state_dir never defaults to the worktree: pass a state "
            "dir outside it, or none" % (state_dir, worktree))
    if vendor == "claude":
        _check_rule_path("plan", plan)
        _check_rule_path("log", log)
        _check_rule_path("state_dir", state_dir)
        _check_rule_path("worktree", worktree)
        # m2: jstack_python/jstack_cli flow into heartbeat Bash rules,
        # and the resolved absolute plan/log/state paths are what the
        # rules actually carry, so every one is checked too.  Relative
        # plan/log anchor at the worktree; a relative state_dir anchors
        # at the cwd.
        _check_rule_path("jstack_python", jstack_python)
        _check_rule_path("jstack_cli", jstack_cli)
        resolved_plan = plan if (plan and os.path.isabs(plan)) \
            else os.path.join(worktree, plan or "PLAN.md")
        _check_rule_path("plan", os.path.abspath(resolved_plan))
        if log:
            resolved_log = log if os.path.isabs(log) \
                else os.path.join(worktree, log)
            _check_rule_path("log", os.path.abspath(resolved_log))
        if state_dir:
            _check_rule_path("state_dir", os.path.abspath(state_dir))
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
    # The prompt sits after "-p" (claude, agy) or as the final element
    # (codex, muse); either way it is data and is not audited itself.
    prompt_at = argv.index("-p") + 1 if "-p" in argv else len(argv) - 1
    audit_argv(argv, profile, prompt_index=prompt_at)
    limits = _base_limits(profile, allow_commit, test_commands, writable)
    # m3: network_expressed says only that a flag asks for the limit;
    # nothing in T7 is live-probed as enforced until T8.
    if vendor == "muse":
        limits["network"] = False
        limits["network_mode"] = ("restricted (--sandbox-network), "
                                  "web tools disabled (--disable-web-tools)")
        limits["network_expressed"] = True
    elif vendor == "claude":
        limits["network_mode"] = "none (sandbox allowedDomains [])"
        limits["network_expressed"] = True
    elif vendor == "codex":
        limits["network_mode"] = "sandbox policy of -s mode (unprobed)"
        limits["network_expressed"] = True  # expressed by -s, unprobed
    else:
        # Declared network=False, but no agy flag expresses it: the
        # claim next to the limit is that it is NOT enforced.
        limits["network_mode"] = ("NOT enforced for agy: no agy flag "
                                  "expresses network-off in T7 (unprobed)")
        limits["network_expressed"] = False
    return CompiledAgent(profile, vendor, binary, argv, limits,
                         enforcement, provenance, warnings,
                         working_directory=worktree)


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
                    allow_commit=(profile == "build"),
                    # Canonical Claude observe: the heartbeat form with
                    # an explicit state dir outside the (default cwd)
                    # worktree.  The placeholder state file does not
                    # exist, so this row is unproven (never proven for
                    # a placeholder path) and its settings are inline.
                    state_dir=("/path/to/claude-state"
                               if (profile, vendor) == ("observe", "claude")
                               else None))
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
    """The CLI binary: only the caller's absolute ``--binary`` counts.
    Omitting it or giving a relative path returns None (refused by the
    caller); there is deliberately no PATH lookup, so a stray tool of
    the same name on PATH can never be picked up."""
    if binary and os.path.isabs(binary):
        return binary
    return None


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
        print("error: refused: --binary %r is missing or not an "
              "absolute path; jstack never resolves agent binaries "
              "from PATH -- pass --binary with an absolute path"
              % (args.binary,))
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
    print("note: run this argv with its working directory inside %s "
          "(working_directory); the caller sets the cwd until T13 "
          "owns execution" % compiled.working_directory)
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
