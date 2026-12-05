#!/usr/bin/env python3
"""jstack optional safety net: Claude Code PreToolUse hook for Bash.

Reads the hook JSON on stdin ({"tool_name", "tool_input": {"command"}, "cwd"}).
Blocks (exit 2, reason on stderr) only a short list of commands the jstack
skills already forbid. Everything else exits 0 silently. On any internal
error it allows and warns on stderr: this is a safety net, not a gate.

Operator escape hatch (never set by the agent):
  JSTACK_ALLOW="git push|git stash list"   env var in the shell that started Claude
  ~/.jstack/allow-once                      one command prefix per line; a matching line is consumed

Limits: static token matching. Quoted strings are data (echo "git push" passes).
Variable expansion, eval, and scripts that run forbidden commands are not seen.
"""
import json
import os
import re
import shlex
import sys

SHELLS = {"sh", "bash", "zsh", "dash"}
READERS = {"cat", "less", "more", "head", "tail", "bat", "grep", "rg", "sed", "awk",
           "cp", "mv", "strings", "xxd", "base64", "source", ".", "open", "scp", "curl"}
WRAPPERS = {"sudo", "command", "env", "nohup", "time", "exec", "xargs"}
SECRET_RE = re.compile(r"(\.config/.*\.env$|(^|/)id_(rsa|ed25519|ecdsa|dsa)$)")


def split_segments(cmd):
    """Split on ; & | newline outside quotes. Returns lists of tokens."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        toks = cmd.split()
    segs, cur = [], []
    for t in toks:
        if t and set(t) <= set(";&|()\n"):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def strip_prefix(toks):
    i = 0
    while i < len(toks):
        t = toks[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in WRAPPERS:
            i += 1
        elif t.startswith("-") and i > 0 and toks[i - 1] in WRAPPERS:
            i += 1
        else:
            break
    return toks[i:]


def git_parts(toks):
    """Return (subcommand, args) skipping git global options."""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            return t, toks[i + 1:]
    return None, []


def has_flag(args, short, long_):
    for a in args:
        if a == "--":
            break
        if a in long_ or (a.startswith("-") and not a.startswith("--") and short in a[1:]):
            return True
    return False


def under_root(path, cwd, home):
    p = os.path.expanduser(path.replace("$HOME", home))
    p = os.path.realpath(os.path.join(cwd or ".", p))
    if p in (home, "/", os.path.realpath(home)):
        return True
    d = os.path.realpath(cwd or ".")
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return p == d
        nd = os.path.dirname(d)
        if nd == d:
            return False
        d = nd


def check_segment(toks, cwd, home, depth=0):
    toks = strip_prefix(toks)
    if not toks:
        return None
    cmd = os.path.basename(toks[0])
    args = toks[1:]
    if cmd in SHELLS and "-c" in args and depth < 3:
        i = args.index("-c")
        if i + 1 < len(args):
            return check_command(args[i + 1], cwd, home, depth + 1)
    if cmd == "git":
        sub, a = git_parts(toks)
        if sub == "push":
            if has_flag(a, "n", ("--dry-run",)):
                return None
            return "git push is reserved for the operator; ask them to push (or set JSTACK_ALLOW)."
        if sub == "reset" and "--hard" in a:
            return "git reset --hard destroys work; use a new commit or ask the operator."
        if sub == "clean" and has_flag(a, "f", ("--force",)) and not has_flag(a, "n", ("--dry-run",)):
            return "git clean -f deletes untracked files; use git clean -n to preview, or ask the operator."
        if sub == "stash":
            return "git stash is forbidden (hides work); commit on a branch instead."
        if sub == "checkout" and ("--" in a and a[a.index("--") + 1:] in (["."], ["*"]) or a == ["."]):
            return "git checkout -- . discards all changes; name specific files or ask the operator."
        if sub == "restore" and any(x in (".", "*") for x in a) and not (
                "--staged" in a and "--worktree" not in a and "-W" not in a):
            return "git restore . discards all changes; name specific files or ask the operator."
    if cmd == "rm" and has_flag(args, "r", ("--recursive",)) or cmd == "rm" and has_flag(args, "R", ()):
        if has_flag(args, "f", ("--force",)):
            for t in args:
                if not t.startswith("-") and under_root(t, cwd, home):
                    return "rm -rf on HOME, / or the repo root is blocked; remove a subdirectory instead."
    if cmd == "codex" and any(a.startswith("--dangerously-bypass") for a in args):
        return "codex --dangerously-bypass* is forbidden; run it sandboxed."
    if cmd == "agy":
        ok = any(a == "--mode=plan" for a in args) or any(
            a == "--mode" and i + 1 < len(args) and args[i + 1] == "plan" for i, a in enumerate(args))
        if not ok:
            return "agy must run with --mode plan."
    if cmd in READERS:
        for t in args:
            if not t.startswith("-") and SECRET_RE.search(os.path.expanduser(t).replace(home, "~")):
                if not t.endswith(".pub"):
                    return "reading secret files (~/.config/**/*.env, id_rsa) is blocked; ask the operator."
    return None


def check_command(cmd, cwd, home, depth=0):
    for seg in split_segments(cmd):
        reason = check_segment(seg, cwd, home, depth)
        if reason:
            return reason
    return None


def norm(s):
    return " ".join(s.split())


def escaped(cmd, home, env):
    allow = [norm(x) for x in env.get("JSTACK_ALLOW", "").split("|") if x.strip()]
    c = norm(cmd)
    if any(c.startswith(a) for a in allow):
        return True
    path = os.path.join(home, ".jstack", "allow-once")
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return False
    for i, line in enumerate(lines):
        if line.strip() and c.startswith(norm(line)):
            del lines[i]
            try:
                with open(path, "w") as f:
                    f.write("\n".join(lines) + ("\n" if lines else ""))
            except OSError:
                pass
            return True
    return False


def main():
    try:
        data = json.load(sys.stdin)
        if data.get("tool_name") not in (None, "Bash"):
            return 0
        cmd = data.get("tool_input", {}).get("command", "")
        home = os.environ.get("HOME", os.path.expanduser("~"))
        reason = check_command(cmd, data.get("cwd") or os.getcwd(), home)
    except Exception as e:  # safety net: never block on our own failure
        print(f"jstack guard: skipped ({type(e).__name__}: {e})", file=sys.stderr)
        return 0
    if reason and not escaped(cmd, home, os.environ):
        print(f"jstack guard: blocked. {reason} Operator override: JSTACK_ALLOW=\"<command prefix>\" "
              f"or a line in ~/.jstack/allow-once.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
