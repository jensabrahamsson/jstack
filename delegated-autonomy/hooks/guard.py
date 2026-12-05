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
import fnmatch
import json
import os
import re
import shlex
import sys

SHELLS = {"sh", "bash", "zsh", "dash"}
READERS = {"cat", "less", "more", "head", "tail", "bat", "grep", "rg", "sed", "awk",
           "cp", "mv", "strings", "xxd", "base64", "source", ".", "open", "scp", "curl"}
WRAPPERS = {"sudo", "command", "env", "nohup", "time", "exec", "xargs", "nice", "timeout"}
KEYWORDS = {"then", "do", "else", "{", "!", "if", "while", "until", "elif"}
SECRET_RE = re.compile(r"(\.config/.*\.env$|(^|/)id_(rsa|ed25519|ecdsa|dsa)$)")


def heredoc_delims(line):
    """Delimiters of `<<` heredocs outside quotes; `<<<` here-strings are ignored."""
    found, q, i = [], None, 0
    while i < len(line):
        c = line[i]
        if q:
            if c == q:
                q = None
            elif c == "\\" and q == '"':
                i += 1
        elif c in "'\"":
            q = c
        elif c == "\\":
            i += 1
        elif line.startswith("<<<", i):
            i += 3
            continue
        elif line.startswith("<<", i):
            m = re.match(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", line[i:])
            if m:
                found.append(m.group(1))
                i += m.end()
                continue
        i += 1
    return found


def feeds_interpreter(line):
    """True if a command on this line runs its stdin as code (sh/bash/zsh, python -, source)."""
    for seg in split_segments(line, heredocs=False):
        t = strip_prefix(seg)
        if not t:
            continue
        c = os.path.basename(t[0])
        if c in SHELLS and "-c" not in t[1:] or c in ("source", ".") \
                or c.startswith("python") and "-" in t[1:]:
            return True
    return False


def strip_heredocs(cmd):
    """Drop heredoc bodies (data), except bodies fed to a shell/python interpreter (commands)."""
    out, pending, keep = [], [], False
    for line in cmd.split("\n"):
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            elif keep:
                out.append(line)
            continue
        out.append(line)
        pending = heredoc_delims(line)
        keep = bool(pending) and feeds_interpreter(line)
    return "\n".join(out)


def split_segments(cmd, heredocs=True):
    """Split on ; & | newline outside quotes. Returns lists of tokens."""
    if heredocs:
        cmd = strip_heredocs(cmd)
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
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in WRAPPERS or t in KEYWORDS:
            i += 1
            if t in ("timeout", "nice"):
                while i < len(toks) and (toks[i].startswith("-") or re.match(r"^\d+[smhd]?$", toks[i])):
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


def dry_run(args, short_val, long_val):
    """True if -n/--dry-run is a standalone flag, not the value of an option like -o or -e."""
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a == "--":
            return False
        elif a == "--dry-run":
            return True
        elif a.startswith("--"):
            skip = a in long_val
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:]):
                if ch in short_val:
                    skip = j == len(a) - 2
                    break
                if ch == "n":
                    return True
    return False


ALL_PATHS = {".", "./", "*", "./*", ":/"}
DANGER_RM = {"*", ".", "..", "./", "../", "./*", "../*", "~", "~/", "/", "/*", "~/*", "$", "$PWD",
             "${PWD}", "$(pwd)", "`pwd`", "$PWD/", "${PWD}/", "$PWD/*", "${PWD}/*", ".*", "./.*"}


def expand(path, home):
    return os.path.expanduser(path.replace("${HOME}", home).replace("$HOME", home))


def is_secret(t, home):
    p = expand(t, home).replace(home, "~")
    return bool(SECRET_RE.search(p)) and not t.endswith(".pub")


def in_redirects(toks):
    """Targets of `< file`, `<file`, `cmd<file` (not `<<` heredocs/here-strings)."""
    out = []
    for i, t in enumerate(toks):
        if t in ("<", "0<"):
            if i + 1 < len(toks):
                out.append(toks[i + 1])
        elif "<" in t and "<<" not in t and not t.startswith("<("):
            tail = t.split("<", 1)[1]
            if tail:
                out.append(tail)
    return out


def is_jstack(t):
    """True if a path component is exactly `.jstack` (or a glob that matches it).
    `x.jstack.lock`, `notes.jstack.txt` and `~/.jstack-old` are not."""
    for comp in t.split("/"):
        if comp == ".jstack" or (comp.startswith(".j") and any(c in comp for c in "*?[")
                                        and fnmatch.fnmatchcase(".jstack", comp)):
            return True
    return False


def out_redirects(toks):
    out = []
    for i, t in enumerate(toks):
        m = re.match(r"^[0-9&]*>>?\|?(.*)$", t)
        if m and "<" not in t.split(">")[0]:
            target = m.group(1) or (toks[i + 1] if i + 1 < len(toks) else "")
            if target != "/dev/null" and not target.startswith("&"):
                out.append(target)
    return out


JSTACK_WRITERS = {"tee", "touch", "truncate", "rm", "chmod", "dd", "ln", "perl", "ruby", "node",
                  "python", "python3", "unlink", "shred"}
DEST_LAST = {"cp", "mv", "install", "rsync", "ln"}


def writes_jstack(toks, jcwd):
    """Heuristic: does this segment write inside ~/.jstack (incl. cd-relative, globs)?"""
    toks = strip_prefix(toks)
    if not toks:
        return False
    cmd, args = os.path.basename(toks[0]), toks[1:]
    mention = lambda t: is_jstack(t) or (jcwd and not t.startswith("-"))
    if any(mention(t) for t in out_redirects(toks)):
        return True
    if cmd in DEST_LAST:
        pos = [t for t in args if not t.startswith("-")]
        return bool(pos) and mention(pos[-1])
    if cmd == "sed" and has_flag(args, "i", ("--in-place",)):
        return any(is_jstack(t) for t in args) or jcwd
    if cmd in JSTACK_WRITERS or cmd.startswith("python"):
        return any(is_jstack(t) for t in args) or jcwd
    return False


def under_root(path, cwd, home):
    p = expand(path, home)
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


def check_segment(toks, cwd, home, depth=0, allowed=None, jcwd=False):
    for t in in_redirects(toks):
        if is_secret(t, home):
            return "reading secret files (~/.config/**/*.env, id_rsa) is blocked; ask the operator."
    if writes_jstack(toks, jcwd):
        return "allow-once is operator-only; the operator edits ~/.jstack/allow-once by hand."
    toks = strip_prefix(toks)
    if not toks:
        return None
    cmd = os.path.basename(toks[0])
    args = toks[1:]
    if cmd in SHELLS and "-c" in args and depth < 3:
        i = args.index("-c")
        if i + 1 < len(args):
            return check_command(args[i + 1], cwd, home, depth + 1, allowed)
    if cmd == "git":
        sub, a = git_parts(toks)
        if sub == "push":
            if dry_run(a, "o", ("--push-option", "--receive-pack", "--exec", "--repo", "--signed")):
                return None
            return "git push is reserved for the operator; ask them to push (or set JSTACK_ALLOW)."
        if sub == "reset" and "--hard" in a:
            return "git reset --hard destroys work; use a new commit or ask the operator."
        if sub == "clean" and has_flag(a, "f", ("--force",)) and not dry_run(a, "e", ("--exclude",)):
            return "git clean -f deletes untracked files; use git clean -n to preview, or ask the operator."
        if sub == "stash":
            return "git stash is forbidden (hides work); commit on a branch instead."
        if sub == "checkout" and any(x in ALL_PATHS for x in a):
            return "git checkout -- . discards all changes; name specific files or ask the operator."
        if sub == "restore" and any(x in ALL_PATHS for x in a) and not (
                "--staged" in a and "--worktree" not in a and "-W" not in a):
            return "git restore . discards all changes; name specific files or ask the operator."
    if cmd == "rm" and has_flag(args, "r", ("--recursive",)) or cmd == "rm" and has_flag(args, "R", ()):
        if has_flag(args, "f", ("--force",)):
            for t in args:
                if t.startswith("-"):
                    continue
                glob_in_root = any(c in os.path.basename(t) for c in "*?[") and \
                    bool(os.path.dirname(t)) and under_root(os.path.dirname(t), cwd, home)
                if t in DANGER_RM or re.match(r"^(\.{0,2}/)*\*+$", t) or under_root(t, cwd, home) \
                        or glob_in_root:
                    return "rm -rf on HOME, / or the repo root is blocked; remove a subdirectory instead."
    if cmd == "codex" and any(a.startswith("--dangerously-bypass") for a in args):
        return "codex --dangerously-bypass* is forbidden; run it sandboxed."
    if cmd == "agy" and not any(a in ("--help", "-h", "--version", "-v") for a in args):
        ok = any(a == "--mode=plan" for a in args) or any(
            a == "--mode" and i + 1 < len(args) and args[i + 1] == "plan" for i, a in enumerate(args))
        if not ok:
            return "agy must run with --mode plan."
    if cmd not in ("cat", "less", "more", "head", "tail", "grep", "rg", "ls", "bat") and any(
            ".jstack/allow-once" in t for t in toks):
        return "allow-once is operator-only; the operator edits ~/.jstack/allow-once by hand."
    if cmd == "dd":
        for t in args:
            if t.startswith("if=") and is_secret(t[3:], home):
                return "reading secret files (~/.config/**/*.env, id_rsa) is blocked; ask the operator."
    if cmd in READERS:
        for t in args:
            if not t.startswith("-") and is_secret(t, home):
                return "reading secret files (~/.config/**/*.env, id_rsa) is blocked; ask the operator."
    return None


def check_command(cmd, cwd, home, depth=0, allowed=None):
    """Return first reason for a blocked segment not allowed by `allowed(segtext)`."""
    segs = split_segments(cmd)
    jcwd = "/.jstack" in (cwd or "") or any(
        os.path.basename(strip_prefix(s_)[0]) in ("cd", "pushd") and any(is_jstack(t) for t in s_[1:])
        for s_ in segs if strip_prefix(s_))
    for seg in segs:
        reason = check_segment(seg, cwd, home, depth, allowed, jcwd)
        if reason and not (allowed and allowed(" ".join(seg))):
            return reason
    return None


def norm(s):
    return " ".join(s.split())


class Allowed:
    """Escape hatch. A marker line is consumed (commit) only if the whole command is allowed."""

    def __init__(self, home, env):
        self.allow = [norm(x) for x in env.get("JSTACK_ALLOW", "").split("|") if x.strip()]
        self.path = os.path.join(home, ".jstack", "allow-once")
        self.used = []

    def __call__(self, seg):
        c = norm(seg)
        if any(c.startswith(a) for a in self.allow):
            return True
        try:
            lines = open(self.path, encoding="utf-8").read().splitlines()
        except (OSError, ValueError):  # unreadable or non-UTF-8: nothing is allowed
            return False
        avail = list(lines)
        for u in self.used:
            if u in avail:
                avail.remove(u)
        for line in avail:
            if line.strip() and c.startswith(norm(line)):
                self.used.append(line)
                return True
        return False

    def commit(self):
        if not self.used:
            return
        try:
            lines = open(self.path, encoding="utf-8").read().splitlines()
            for u in self.used:
                if u in lines:
                    lines.remove(u)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
        except (OSError, ValueError):
            pass


def main():
    try:
        data = json.load(sys.stdin)
        if data.get("tool_name") not in (None, "Bash"):
            return 0
        cmd = data.get("tool_input", {}).get("command", "")
        home = os.environ.get("HOME", os.path.expanduser("~"))
        allowed = Allowed(home, os.environ)
        reason = check_command(cmd, data.get("cwd") or os.getcwd(), home, allowed=allowed)
        if not reason:
            allowed.commit()
    except Exception as e:  # safety net: never block on our own failure
        print(f"jstack guard: skipped ({type(e).__name__}: {e})", file=sys.stderr)
        return 0
    if reason:
        print(f"jstack guard: blocked. {reason} Operator override: JSTACK_ALLOW=\"<command prefix>\" "
              f"or a line in ~/.jstack/allow-once.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
