#!/usr/bin/env python3
"""Makeitso optional safety net: Claude Code PreToolUse hook for Bash.

Reads the hook JSON on stdin ({"tool_name", "tool_input": {"command"}, "cwd"}).
Blocks (exit 2, reason on stderr) only a short list of commands the Makeitso
skills already forbid. Everything else exits 0 silently. On any internal
error it allows and warns on stderr: this is a safety net, not a gate.

Operator escape hatch (never set by the agent):
  JSTACK_ALLOW="git push|git stash list"   env var in the shell that started Claude
  ~/.jstack/allow-once                      one command prefix per line; a matching line is consumed

Limits: a shell tree parse resolves literal assignments and recurses into
command/process substitutions, subshells, function bodies, eval and sh -c.
Quoted strings are data (echo "git push" passes). Commands that cannot be
resolved literally are flagged (blocked when JSTACK_GUARD_STRICT=1); parse
errors block only in strict mode and fall back to segment splitting otherwise.
Scripts on disk and sourced files are not followed.
Conditional state and loops are analysed approximately: the main walk reads
all branches in sequence, and a small bounded second pass (_path_block) tries
some single execution paths. It can only add a block for a concrete forbidden
command, so a command hidden behind an untried path stays unnoticed.
"""
import fnmatch
import itertools
import json
import os
import posixpath
import re
import shlex
import sys

SHELLS = {"sh", "bash", "zsh", "dash"}
READERS = {"cat", "less", "more", "head", "tail", "bat", "grep", "rg", "sed", "awk",
           "cp", "mv", "strings", "xxd", "base64", "source", ".", "open", "scp", "curl"}
WRAPPERS = {"sudo", "command", "env", "nohup", "time", "exec", "xargs", "nice", "timeout", "builtin"}
KEYWORDS = {"then", "do", "else", "{", "!", "if", "while", "until", "elif"}
SECRET_RE = re.compile(r"(\.config/.*\.env$|(^|/)id_((rsa|ed25519|ecdsa|dsa)(_sk)?)$)")


def heredoc_delims(line):
    """Delimiters of `<<` heredocs outside quotes, arithmetic expansions
    and comments; `<<<` here-strings are ignored."""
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
        elif line.startswith("$((", i) or (line.startswith("((", i)
                and (i == 0 or line[i - 1] in " \t;|&(")):
            try:
                _, i = _capture_paren(line, i + 1 if c == "$" else i, 1)
            except ShellParseError:
                break
            continue
        elif line.startswith("${", i):
            try:
                _, i = _capture_brace(line, i)
            except ShellParseError:
                break
            continue
        elif c == "#" and (i == 0 or line[i - 1] in " \t;|&("):
            break
        elif line.startswith("<<<", i):
            i += 3
            continue
        elif line.startswith("<<", i):
            j = i + 2
            if j < len(line) and line[j] == "-":
                j += 1
            while j < len(line) and line[j] in " \t":
                j += 1
            delim, k, has_delim = [], j, False
            while k < len(line) and line[k] not in " \t\r\n;&|()<>":
                has_delim = True
                if line[k] in "'\"":
                    end = line.find(line[k], k + 1)
                    if end < 0:
                        has_delim = False
                        break
                    delim.append(line[k + 1:end])
                    k = end + 1
                elif line[k] == "\\" and k + 1 < len(line):
                    delim.append(line[k + 1])
                    k += 2
                else:
                    delim.append(line[k])
                    k += 1
            if has_delim:
                found.append("".join(delim))
                i = k
                continue
        i += 1
    return found


def _resolve_var_refs(word, env):
    """word with every $VAR/${VAR} replaced from env, or None if any part
    cannot be resolved literally."""
    out = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                 lambda m: env[m.group(1) or m.group(2)]
                 if (m.group(1) or m.group(2)) in env else "\0", word)
    if "\0" in out or "$" in out:
        return None
    return out


def _seg_assignments(seg, env):
    """(name, resolved value or None, plus) for leading assignments in seg."""
    out = []
    for tok in seg:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$", tok, re.S)
        if not m:
            break
        out.append((m.group(1), _resolve_var_refs(m.group(3), env), bool(m.group(2))))
    return out


def _record_assignments(assigns, env):
    for name, val, plus in assigns:
        if val is not None and plus and name in env:
            env[name] += val
        elif val is not None:
            env[name] = val
        else:
            env.pop(name, None)


def feeds_interpreter(line, env=None, funcs=None):
    """True if a command on this line runs its stdin as code (sh/bash/zsh,
    python -, source), resolving literal assignments in env (including
    assignments earlier on the same line) and tracked function names."""
    env = dict(env or {})
    for seg in split_segments(line, heredocs=False):
        _record_assignments(_seg_assignments(seg, env), env)
        split = _find_env_split([{"kind": "word", "raw": tok, "res": tok, "parts": None}
                                   for tok in seg])
        if split is not None and split["value"] \
                and feeds_interpreter(split["value"], env, funcs):
            return True
        t = strip_prefix(seg)
        if t and t[0] == "function":
            # `function NAME { sh; }` (no parens): the body commands
            # follow the name and the opening brace in this segment.
            t = t[1:]
            if t:
                t = t[1:]
            while t and t[0] == "{":
                t = t[1:]
        if not t:
            continue
        c0 = _resolve_var_refs(t[0], env)
        if c0 is None or not c0.split():
            continue
        c = os.path.basename(c0.split()[0])
        if funcs and c in funcs:
            return True
        if c in SHELLS and "-c" not in t[1:] or c in ("source", ".") \
                or c.startswith("python") and (
                    "-" in t[1:] or any(_is_stdin_path(tok, None) for tok in t[1:])):
            return True
    return False


def strip_heredocs(cmd):
    """Drop heredoc bodies (data), except bodies fed to a shell/python interpreter (commands)."""
    out, pending, keep = [], [], False
    env, funcs = {}, set()
    awaiting_func, func_stack, brace_depth, paren_depth = None, [], 0, 0
    for line in cmd.split("\n"):
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            elif keep:
                out.append(line)
            continue
        out.append(line)
        toks_flat = [tok for seg in split_segments(line, heredocs=False) for tok in seg]
        has_open_brace = "{" in toks_flat
        defs = [(m.group(1) or m.group(2),
                 "brace" if m.group(0).rstrip().endswith("{") else "subs")
                for m in re.finditer(
            r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(\s*\))?\s*(?:\{|\()"
            r"|\b([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*(?:\{|\()", line)]
        if awaiting_func and (has_open_brace or line.lstrip().startswith("(")):
            defs.append((awaiting_func,
                         "subs" if line.lstrip().startswith("(") else "brace"))
            awaiting_func = None
        elif awaiting_func and line.strip() and not line.strip().startswith("#"):
            awaiting_func = None
        if (defs or func_stack) and feeds_interpreter(line, env):
            funcs.update(name for name, _kind in defs)
            funcs.update(name for name, _base, _kind in func_stack)
        pre_brace, pre_paren = brace_depth, paren_depth
        brace_depth += sum(tok.count("{") - tok.count("}") for tok in toks_flat)
        try:
            ptoks = tokenize(line)
            paren_depth += sum(t == ("OP", "(") for t in ptoks) \
                - sum(t == ("OP", ")") for t in ptoks)
        except ShellParseError:
            paren_depth += line.count("(") - line.count(")")
        for name, kind in defs:
            func_stack.append([name, pre_brace if kind == "brace" else pre_paren, kind])
        while func_stack:
            _name, base, kind = func_stack[-1]
            if (brace_depth if kind == "brace" else paren_depth) > base:
                break
            func_stack.pop()
        if not defs:
            m = re.search(r"(?:^|[;|&]\s*)(?:function\s+([A-Za-z_][A-Za-z0-9_]*)"
                          r"\s*(?:\(\s*\))?|([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\))"
                          r"\s*(?:#.*)?$", line)
            if m:
                awaiting_func = m.group(1) or m.group(2)
        pending = heredoc_delims(line)
        keep = bool(pending) and feeds_interpreter(line, env, funcs)
        for seg in split_segments(line, heredocs=False):
            assigns = _seg_assignments(seg, env)
            if assigns and len(assigns) == len(seg):
                _record_assignments(assigns, env)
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


# --- Shell tree parser -----------------------------------------------------
# Replaces segment splitting as the producer of segments: tokenize and parse a
# tree (commands, assignments, redirections, subshells, brace groups, function
# definitions), walk it in source order resolving literal assignments, and emit
# effective segments in the token shape check_segment() already eats. Anything
# the walker cannot prove literal is recorded as unresolvable (see
# check_command); unparseable input raises ShellParseError.


class ShellParseError(Exception):
    pass


_MAX_INPUT = 65536
_MAX_TOKENS = 4096
_MAX_NODES = 2048
_MAX_RECORDS = 4096
_MAX_RESOLVED = 65536
_MAX_DEPTH = 8
_EOF_TOK = ("EOF", None)


class _Budget:
    """One shared work budget for a whole hook invocation.

    Tokens, parser nodes, emitted walk records and resolved-value
    characters are charged here across every nested parse
    (substitutions, eval, -c) and walk, so repeated nested work cannot
    reset the caps per parse. Exceeding any cap raises ShellParseError.
    Also caches, per function-definition node, the variable names its
    body assigns (see _func_assigned).

    `src` identifies the source command being walked and `subs` counts the
    texts parsed while walking it; _Parser derives each node's `src` from
    them and its token position, so re-walking a command yields equal keys
    (see Allowed). `branchy` notes whether the path pass has anything to
    add; `path` is that pass's current path, None in the main walk.
    """

    __slots__ = ("tokens", "nodes", "records", "resolved_chars", "func_cache",
                 "lit_steps", "fx_steps", "src", "subs", "branchy", "path",
                 "text")

    def __init__(self):
        self.tokens = 0
        self.nodes = 0
        self.records = 0
        self.resolved_chars = 0
        self.func_cache = {}
        self.lit_steps = 0
        self.fx_steps = 0
        self.src, self.subs = (), 0
        self.branchy = False
        self.path = None
        self.text = None  # the whole command without its heredoc data

    def next_scope(self):
        self.subs += 1
        return (self.src, self.subs)

    def tokenize(self, text, base_depth):
        return tokenize(text, base_depth, self)

    def charge_tokens(self):
        self.tokens += 1
        if self.tokens > _MAX_TOKENS:
            raise ShellParseError("too many tokens")

    def charge_nodes(self):
        self.nodes += 1
        if self.nodes > _MAX_NODES:
            raise ShellParseError("too many nodes")

    def charge_records(self):
        self.records += 1
        if self.records > _MAX_RECORDS:
            raise ShellParseError("too many records")

    def charge_resolved(self, length):
        if length > _MAX_RESOLVED:
            raise ShellParseError("resolved value too long")
        self.resolved_chars += length
        if self.resolved_chars > _MAX_RESOLVED:
            raise ShellParseError("resolved values too long in total")


def _capture_backtick(text, i):
    """i at a backtick; return (unescaped source, index past closing backtick)."""
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "`":
            raw = text[i + 1:j]
            out, k = [], 0
            while k < len(raw):
                if raw[k] == "\\" and k + 1 < len(raw) and raw[k + 1] in "`$\\":
                    out.append(raw[k + 1])
                    k += 2
                else:
                    out.append(raw[k])
                    k += 1
            return "".join(out), j + 1
        j += 1
    raise ShellParseError("unterminated backtick")


def _capture_brace(text, i):
    """i at `$` of `${`; return (raw spelling, index past matching `}`)."""
    j, depth = i + 2, 1
    while j < len(text):
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            k = text.find("'", j + 1)
            if k < 0:
                raise ShellParseError("unterminated quote in expansion")
            j = k + 1
            continue
        if c == '"':
            j += 1
            while j < len(text) and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= len(text):
                raise ShellParseError("unterminated quote in expansion")
            j += 1
            continue
        if c == "`":
            _, j = _capture_backtick(text, j)
            continue
        if text.startswith("${", j):
            depth += 1
            j += 2
            continue
        if c == "}":
            depth -= 1
            if depth == 0:
                return text[i:j + 1], j + 1
        j += 1
    raise ShellParseError("unterminated ${...}")


def _capture_paren(text, open_i, depth):
    """open_i at the `(` of a substitution; return (source, index past `)`).

    Paren counting with a quote/backtick mode stack. `depth` is this
    substitution's nesting level (base + 1 from the caller); nested `$(`
    beyond _MAX_DEPTH raises at once, so `$(` repeated fails fast.
    """
    if depth > _MAX_DEPTH:
        raise ShellParseError("substitution nesting too deep")
    start, j, nested = open_i + 1, open_i + 1, depth
    paren = []       # (is_substitution, mode to restore on pop)
    mode_stack = []  # mode to restore when a quote/backtick closes
    mode = None
    while j < len(text):
        c = text[j]
        if mode == "'":
            if c == "'":
                mode = mode_stack.pop()
            j += 1
            continue
        if mode == "`":
            if c == "\\":
                j += 2
                continue
            if c == "`":
                mode = mode_stack.pop()
            j += 1
            continue
        if mode == '"':
            if c == "\\" and j + 1 < len(text) and text[j + 1] in '$`"\\\n':
                j += 2
                continue
            if c == '"':
                mode = mode_stack.pop()
                j += 1
                continue
            if c == "`":
                mode_stack.append('"')
                mode = "`"
                j += 1
                continue
            if c == "$" and text.startswith("$(", j):
                if text.startswith("$(", j) and j + 2 < len(text) and text[j + 2] == "(":
                    paren.append((False, None))
                    paren.append((False, None))
                    j += 3
                    continue
                nested += 1
                if nested > _MAX_DEPTH:
                    raise ShellParseError("substitution nesting too deep")
                paren.append((True, '"'))
                mode = None
                j += 2
                continue
            j += 1
            continue
        # unquoted
        if c == "\\":
            j += 2
            continue
        if c in "'\"`":
            mode_stack.append(None)
            mode = c
            j += 1
            continue
        if c == "$" and text.startswith("$(", j):
            if j + 2 < len(text) and text[j + 2] == "(":
                paren.append((False, None))
                paren.append((False, None))
                j += 3
                continue
            nested += 1
            if nested > _MAX_DEPTH:
                raise ShellParseError("substitution nesting too deep")
            paren.append((True, None))
            j += 2
            continue
        if c == "(":
            paren.append((False, None))
            j += 1
            continue
        if c == ")":
            if not paren:
                return text[start:j], j + 1
            is_sub, restore = paren.pop()
            if is_sub:
                nested -= 1
            mode = restore
            j += 1
            continue
        j += 1
    raise ShellParseError("unterminated $(")


def _scan_dollar(text, i, parts, base_depth, quoted=False):
    """Scan one $-expansion at i, append its part, return next index.

    The part records whether it appeared inside double quotes, which the
    walker needs for word splitting of unquoted resolved values.
    """
    if text.startswith("$(", i):
        if i + 2 < len(text) and text[i + 2] == "(":
            _, j = _capture_paren(text, i + 1, base_depth + 1)
            parts.append(("exp", text[i:j], quoted))
            return j
        src, j = _capture_paren(text, i + 1, base_depth + 1)
        parts.append(("cmdsub", src, quoted))
        return j
    if text.startswith("${", i):
        raw, j = _capture_brace(text, i)
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", raw[2:-1]):
            parts.append(("var", raw[2:-1], raw, quoted))
        else:
            parts.append(("exp", raw, quoted))
        return j
    m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)", text[i:])
    if m:
        parts.append(("var", m.group(1), m.group(0), quoted))
        return i + m.end()
    if i + 1 < len(text) and (text[i + 1].isalnum() or text[i + 1] in "@*#?$!-"):
        parts.append(("exp", text[i:i + 2], quoted))
        return i + 2
    parts.append(("lit", "$"))
    return i + 1


_ANSI_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"',
                 "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "v": "\v"}


def _scan_ansi_c(text, i, parts):
    """Scan a $'...' ANSI-C quoted run at i; append the decoded literal part."""
    j, out = i + 2, []
    while j < len(text):
        c = text[j]
        if c == "'":
            parts.append(("lit", "".join(out)))
            return j + 1
        if c == "\\" and j + 1 < len(text):
            nxt = text[j + 1]
            if nxt in _ANSI_ESCAPES:
                out.append(_ANSI_ESCAPES[nxt])
                j += 2
                continue
            if nxt == "x":
                k = j + 2
                while k < len(text) and k < j + 4 and text[k] in "0123456789abcdefABCDEF":
                    k += 1
                if k > j + 2:
                    out.append(chr(int(text[j + 2:k], 16)))
                else:
                    out.append("x")
                j = k if k > j + 2 else j + 2
                continue
            if nxt in "uU":
                width = 4 if nxt == "u" else 8
                k = j + 2
                while k < len(text) and k < j + 2 + width and text[k] in "0123456789abcdefABCDEF":
                    k += 1
                if k > j + 2:
                    out.append(chr(int(text[j + 2:k], 16) & 0x10FFFF))
                else:
                    out.append(nxt)
                j = k if k > j + 2 else j + 2
                continue
            if nxt in "01234567":
                k = j + 1
                while k < len(text) and k < j + 4 and text[k] in "01234567":
                    k += 1
                out.append(chr(int(text[j + 1:k], 8) & 0xFF))
                j = k
                continue
            if nxt == "\n":
                j += 2
                continue
            out.append(nxt)
            j += 2
            continue
        out.append(c)
        j += 1
    raise ShellParseError("unterminated $'...'")


def _scan_dq(text, i, parts, base_depth):
    """Scan a double-quoted run at i (opening quote); append parts, return next."""
    i += 1
    lit = []
    while i < len(text):
        c = text[i]
        if c == '"':
            parts.append(("lit", "".join(lit)))
            return i + 1
        if c == "\\":
            if i + 1 < len(text) and text[i + 1] in '$`"\\\n':
                if text[i + 1] != "\n":
                    lit.append(text[i + 1])
                i += 2
            else:
                lit.append("\\")
                i += 1
            continue
        if c == "$":
            if lit:
                parts.append(("lit", "".join(lit)))
                lit = []
            i = _scan_dollar(text, i, parts, base_depth, quoted=True)
            continue
        if c == "`":
            if lit:
                parts.append(("lit", "".join(lit)))
                lit = []
            src, i = _capture_backtick(text, i)
            parts.append(("backtick", src, True))
            continue
        lit.append(c)
        i += 1
    raise ShellParseError("unterminated double quote")


def _scan_word(text, i, base_depth):
    """Scan one word at i; return (WORD token, next index)."""
    parts, lit = [], []

    def flush():
        if lit:
            parts.append(("lit", "".join(lit)))
            lit.clear()

    while i < len(text):
        c = text[i]
        if c in " \t\r\n;&|()":
            break
        if c in "<>" and text.startswith(c + "(", i):
            flush()
            src, i = _capture_paren(text, i + 1, base_depth + 1)
            parts.append(("procsub", c, src, False))
            continue
        if c in "<>":
            break
        if c == "'":
            flush()
            k = text.find("'", i + 1)
            if k < 0:
                raise ShellParseError("unterminated single quote")
            parts.append(("lit", text[i + 1:k]))
            i = k + 1
            continue
        if c == '"':
            flush()
            i = _scan_dq(text, i, parts, base_depth)
            continue
        if c == "\\":
            if i + 1 < len(text) and text[i + 1] == "\n":
                i += 2
            elif i + 1 < len(text):
                lit.append(text[i + 1])
                i += 2
            else:
                lit.append("\\")
                i += 1
            continue
        if c == "$" and text.startswith("$'", i):
            flush()
            i = _scan_ansi_c(text, i, parts)
            continue
        if c == "$" and text.startswith('$"', i):
            flush()
            i = _scan_dq(text, i + 1, parts, base_depth)
            continue
        if c == "$":
            flush()
            i = _scan_dollar(text, i, parts, base_depth)
            continue
        if c == "`":
            flush()
            src, i = _capture_backtick(text, i)
            parts.append(("backtick", src, False))
            continue
        lit.append(c)
        i += 1
    flush()
    return ("WORD", parts), i


def _redir_at(text, i, fd=""):
    """Parse a redirection operator at i; return (REDIR token, next index).

    Token is ("REDIR", op, fused) where fused is the whole `<<EOF` spelling
    for heredocs (no following target word) and None otherwise.
    """
    if text.startswith("<<<", i):
        return ("REDIR", fd + "<<<", None), i + 3
    if text.startswith("<<", i):
        j = i + 2
        op = "<<"
        if j < len(text) and text[j] == "-":
            op = "<<-"
            j += 1
        while j < len(text) and text[j] in " \t":
            j += 1
        delim = []
        while j < len(text) and text[j] not in " \t\r\n;&|()<>":
            if text[j] in "'\"":
                k = text.find(text[j], j + 1)
                if k < 0:
                    raise ShellParseError("unterminated quote in heredoc delimiter")
                delim.append(text[j + 1:k])
                j = k + 1
            elif text[j] == "\\" and j + 1 < len(text):
                delim.append(text[j + 1])
                j += 2
            else:
                delim.append(text[j])
                j += 1
        if delim:
            return ("REDIR", fd + op, fd + op + "".join(delim)), j
        return ("REDIR", fd + op, None), j
    for op in ("<>", "<&", ">&", ">>", ">"):
        if text.startswith(op, i):
            j = i + len(op)
            if op in (">", ">>") and j < len(text) and text[j] == "|":
                op += "|"
                j += 1
            return ("REDIR", fd + op, None), j
    if text[i] == "<":
        return ("REDIR", fd + "<", None), i + 1
    raise ShellParseError("bad redirection")


def tokenize(text, base_depth=0, budget=None):
    toks = []
    if budget is None:
        budget = _Budget()
    # `{` and `}` are operators only in reserved-word position: at command
    # start (start of input, or after a separator, opener or keyword) and
    # standing alone as a word. Elsewhere they are ordinary word characters,
    # so `echo {a,b}.txt` stays a plain word.
    cmd_start = True
    after_function = False
    redir_target = False
    cmd_words = {"then", "do", "else", "elif", "if", "while", "until", "!",
                 "time", "coproc", "for", "select", "case"}

    def emit(tok):
        toks.append(tok)
        budget.charge_tokens()

    def emit_word(tok):
        nonlocal cmd_start, after_function, redir_target
        emit(tok)
        if redir_target:
            redir_target = False
            return
        if after_function:
            after_function = False
            cmd_start = True
            return
        lit = _lit_text(tok[1]) if tok[0] == "WORD" else None
        if cmd_start and lit == "function":
            after_function = True
            return
        if cmd_start and lit in cmd_words:
            return
        if cmd_start and lit is not None and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", lit):
            return
        cmd_start = False

    def emit_op(val):
        nonlocal cmd_start
        emit(("OP", val))
        if val == "{":
            cmd_start = True
        elif val == "}":
            cmd_start = False
        elif val == ")":
            cmd_start = len(toks) >= 3 and toks[-3][0] == "WORD" \
                and toks[-2] == ("OP", "(")
        else:
            cmd_start = True

    def emit_redir(tok):
        nonlocal redir_target
        emit(tok)
        redir_target = tok[2] is None

    i = 0
    while i < len(text):
        c = text[i]
        if c in " \t\r":
            i += 1
            continue
        if c == "\\" and i + 1 < len(text) and text[i + 1] == "\n":
            i += 2
            continue
        if c == "\n":
            emit_op("\n")
            i += 1
            continue
        if c == "#":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        m = re.match(r"\d+(?=[<>])", text[i:]) if c.isdigit() else None
        if m:
            tok, i = _redir_at(text, i + m.end(), m.group(0))
            emit_redir(tok)
            continue
        if c in "<>" and not text.startswith(c + "(", i):
            tok, i = _redir_at(text, i)
            emit_redir(tok)
            continue
        if c == "&" and text.startswith("&>", i):
            if text.startswith("&>>", i):
                emit_redir(("REDIR", "&>>", None))
                i += 3
            else:
                emit_redir(("REDIR", "&>", None))
                i += 2
            continue
        if text.startswith(";;&", i):
            emit_op(";;&")
            i += 3
            continue
        if text.startswith(";;", i):
            emit_op(";;")
            i += 2
            continue
        if text.startswith(";&", i):
            emit_op(";&")
            i += 2
            continue
        if text.startswith("&&", i):
            emit_op("&&")
            i += 2
            continue
        if text.startswith("||", i):
            emit_op("||")
            i += 2
            continue
        if text.startswith("|&", i):
            emit_op("|&")
            i += 2
            continue
        if text.startswith("((", i):
            # Arithmetic text as one word token (a C-style for header or an
            # arithmetic command); substitutions inside it are found by
            # recursing into the expansion part.
            _, j = _capture_paren(text, i, base_depth + 1)
            emit_word(("WORD", [("exp", text[i:j], False)]))
            i = j
            continue
        if c in ";&|()":
            emit_op(c)
            i += 1
            continue
        if c in "{}":
            nxt = text[i + 1] if i + 1 < len(text) else ""
            standalone = nxt == "" or nxt in " \t\r\n;&|()<>"
            if cmd_start and not redir_target and standalone:
                emit_op(c)
                i += 1
                continue
        tok, i = _scan_word(text, i, base_depth)
        if tok[1]:
            emit_word(tok)
    return toks


def _lit_text(parts):
    """Joined literal text of a word, or None if it has non-literal parts."""
    if parts and all(p[0] == "lit" for p in parts):
        return "".join(p[1] for p in parts)
    return None


def split_assignment(parts):
    """(name, value_parts, is_append) if the word is NAME=value-shaped."""
    if not parts or parts[0][0] != "lit":
        return None
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$", parts[0][1], re.S)
    if not m:
        return None
    return m.group(1), [("lit", m.group(3))] + list(parts[1:]), bool(m.group(2))


class _Node(tuple):
    """A tree node that may run or contain commands; `src` is its key."""


class _Parser:
    """Recursive descent over tokens; keywords are structural (flattened).

    In the path pass (budget.path set) a conditional construct instead
    yields only the code of the branch the path picks, as one group."""

    def __init__(self, toks, base_depth=0, budget=None):
        self.toks, self.pos = toks, 0
        self.base = base_depth
        self.budget = budget if budget is not None else _Budget()
        self.path = self.budget.path
        self.scope = self.budget.next_scope()

    def node(self, *items):
        node = _Node(items)
        node.src = (self.scope, self.pos)
        return node

    def peek(self, k=0):
        i = self.pos + k
        return self.toks[i] if i < len(self.toks) else _EOF_TOK

    def take(self):
        t = self.peek()
        self.pos += 1
        return t

    def count(self):
        self.budget.charge_nodes()

    def word_text(self, tok):
        return _lit_text(tok[1]) if tok[0] == "WORD" else None

    def expect_op(self, val):
        if self.peek() != ("OP", val):
            raise ShellParseError(f"expected {val!r}")
        self.take()

    def expect_word(self, val):
        if self.word_text(self.peek()) != val:
            raise ShellParseError(f"expected {val!r}")
        self.take()

    def parse_program(self):
        items = self.parse_list(set(), set(), self.base)
        if self.peek()[0] != "EOF":
            raise ShellParseError("trailing tokens")
        return items

    def parse_list(self, stop_ops, stop_words, depth):
        items = []
        succeeded, runs = True, True
        while True:
            while self.peek()[0] == "OP" and self.peek()[1] in (";", "&", "\n", "&&", "||"):
                op = self.take()[1]
                if op in ("&&", "||"):
                    self.budget.branchy = True
                if self.path is not None:
                    if op != "\n" or runs:
                        runs = op not in ("&&", "||") or succeeded == (op == "&&")
                elif op == "&&":
                    # What follows may not run: effects after this point
                    # are uncertain in a function call's effects.
                    items.append(("cond",))
                elif op == "||":
                    # An alternative: the previous command's effects may
                    # or may not have happened.
                    items.append(("cond", "alt"))
            t = self.peek()
            if t[0] == "EOF":
                break
            if t[0] == "OP" and t[1] in stop_ops:
                break
            if t[0] == "OP" and t[1] in (")", "}", ";;", ";&", ";;&"):
                raise ShellParseError(f"unmatched {t[1]!r}")
            if self.word_text(t) in stop_words:
                break
            elems, piped = self.parse_pipeline(depth)
            node_items = [("pipeline", elems)] if piped else elems
            if self.peek() == ("OP", "&"):
                # A background command runs in a subshell: its state
                # changes do not reach the rest of the list.
                node_items = [self.node("subshell", node_items, [])]
            if self.path is None:
                items.extend(node_items)
                continue
            if runs:
                items.extend(node_items)
            if self.peek() in (("OP", "&&"), ("OP", "||")):
                status = self.path.status(node_items)
                succeeded = status if runs else succeeded
            else:
                # The list ends here: what follows runs regardless.
                succeeded = runs = True
        return items

    def parse_pipeline(self, depth):
        elems = self.parse_command(depth)
        piped = False
        while self.peek()[0] == "OP" and self.peek()[1] in ("|", "|&"):
            self.take()
            piped = True
            while self.peek() == ("OP", "\n"):
                self.take()
            elems = elems + self.parse_command(depth)
        return elems, piped

    def parse_command(self, depth):
        if depth > _MAX_DEPTH:
            raise ShellParseError("nesting too deep")
        coproc = False
        while self.word_text(self.peek()) in ("!", "time", "coproc"):
            kw = self.word_text(self.peek())
            self.take()
            if kw == "time":
                wt = self.word_text(self.peek())
                if wt is not None and wt.startswith("-"):
                    self.take()
            elif kw == "coproc":
                coproc = True
                # The path pass reads the coprocess as a subshell.
                self.budget.branchy = True
                if self.path is not None and self.word_text(self.peek(1)) == "{":
                    # `coproc NAME {`: the main walk warns that it cannot
                    # parse this; a path may still find what it holds.
                    self.toks[self.pos + 1] = ("OP", "{")
                if self.peek()[0] == "WORD" and self.peek(1)[0] == "OP" \
                        and self.peek(1)[1] in ("{", "("):
                    self.take()
        if coproc and self.path is not None:
            # A coprocess runs in a subshell: its state changes never
            # reach the rest of the list. Only the additive path pass reads
            # it so; the main walk keeps the 646e518 reading (state leaks),
            # so a coprocess never weakens the floor and both readings count.
            return [self.node("subshell", self.parse_command_body(depth), [])]
        return self.parse_command_body(depth)

    def parse_command_body(self, depth):
        t = self.peek()
        if t[0] == "EOF":
            raise ShellParseError("unexpected end of input")
        if t == ("OP", "("):
            self.take()
            self.count()
            prog = self.parse_list({")"}, set(), depth + 1)
            self.expect_op(")")
            return [self.node("subshell", prog, self.parse_redirects())]
        if t == ("OP", "{"):
            self.take()
            self.count()
            prog = self.parse_list({"}"}, set(), depth + 1)
            self.expect_op("}")
            return [self.node("brace", prog, self.parse_redirects())]
        if t[0] == "OP":
            raise ShellParseError(f"unmatched {t[1]!r}")
        if t[0] == "REDIR":
            return [self.parse_simple()]
        lit = self.word_text(t)
        if lit == "if":
            return self.parse_if(depth)
        if lit in ("while", "until"):
            self.take()
            cond = self.parse_list(set(), {"do"}, depth + 1)
            return self.loop([], cond, self.parse_do(depth))
        if lit in ("for", "select"):
            return self.parse_for(depth)
        if lit == "case":
            return self.parse_case(depth)
        if lit == "function":
            self.take()
            if self.peek()[0] != "WORD":
                raise ShellParseError("function needs a name")
            name = self.word_text(self.take())
            if self.peek() == ("OP", "(") and self.peek(1) == ("OP", ")"):
                self.take()
                self.take()
            self.count()
            return self.func(name, depth)
        if lit == "[[":
            return [self.parse_test()]
        if lit in ("then", "do", "else", "elif", "fi", "done", "esac"):
            raise ShellParseError(f"stray {lit!r}")
        if t[0] == "WORD" and len(t[1]) == 1 and t[1][0][0] == "exp" \
                and t[1][0][1].startswith("(("):
            # Standalone arithmetic command (( ... )): data words whose
            # substitutions still recurse; a first assignment invalidates.
            self.take()
            self.count()
            nodes = []
            m = re.match(r"\(\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", t[1][0][1])
            if m:
                nodes.append(("forvar", [("lit", m.group(1))]))
            nodes.append(self.node("datawords", [t[1]]))
            return [self.node("brace", nodes, self.parse_redirects())]
        if lit and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", lit) \
                and self.peek(1) == ("OP", "(") and self.peek(2) == ("OP", ")"):
            self.take()
            self.take()
            self.take()
            while self.peek() == ("OP", "\n"):
                self.take()
            self.count()
            return self.func(lit, depth)
        return [self.parse_simple()]

    def func(self, name, depth):
        self.budget.branchy = True
        return [("func", name, ("programlist", self.parse_command(depth + 1)))]

    def parse_do(self, depth):
        self.expect_word("do")
        body = self.parse_list(set(), {"done"}, depth + 1)
        self.expect_word("done")
        return body

    def group(self, nodes):
        """The straight-line code a path picked from a compound command."""
        return [self.node("brace", nodes, self.parse_redirects())]

    def loop(self, init, cond, body):
        """A while/until/C-style loop. On a path: three rounds, or none."""
        self.budget.branchy = True
        if self.path is None:
            return init + cond + [("cond",)] + body
        rounds = 3 if self.path.choose(2) == 0 else 0
        return self.group(init + (cond + body) * rounds + cond)

    def parse_if(self, depth):
        self.take()  # if
        self.budget.branchy = True
        conds, bodies, word = [], [], "elif"
        while word == "elif":
            if conds:
                self.take()
            conds.append(self.parse_list(set(), {"then", "elif", "else", "fi"}, depth + 1))
            self.expect_word("then")
            bodies.append(self.parse_list(set(), {"elif", "else", "fi"}, depth + 1))
            word = self.word_text(self.peek())
        last = []
        if word == "else":
            self.take()
            last = self.parse_list(set(), {"fi"}, depth + 1)
        self.expect_word("fi")
        if self.path is not None:
            k = self.path.choose(len(bodies) + 1)
            nodes = [n for c in conds[:k + 1] for n in c]
            return self.group(nodes + (bodies + [last])[k])
        nodes = conds[0] + [("cond",)] + bodies[0]
        for c, body in zip(conds[1:], bodies[1:]):
            nodes += [("cond", "alt")] + c + body
        if word == "else":
            nodes += [("cond", "alt")] + last
        return nodes

    def parse_for(self, depth):
        self.take()  # for / select
        self.count()
        if self.peek()[0] != "WORD":
            raise ShellParseError("for needs a variable word")
        first = self.peek()
        if len(first[1]) == 1 and first[1][0][0] == "exp" \
                and first[1][0][1].startswith("(("):
            # C-style for ((init; cond; step)): the arithmetic text is data
            # (substitutions inside it still recurse via the exp part).
            self.take()
            nodes = []
            m = re.match(r"\(\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", first[1][0][1])
            if m:
                nodes.append(("forvar", [("lit", m.group(1))]))
            nodes.append(self.node("datawords", [first[1]]))
            while self.peek()[0] == "OP" and self.peek()[1] in (";", "\n", "&"):
                self.take()
            return self.loop(nodes, [], self.parse_do(depth))
        data = [self.take()[1]]
        while self.peek()[0] == "WORD":
            data.append(self.take()[1])
        while self.peek()[0] == "OP" and self.peek()[1] in (";", "\n", "&"):
            self.take()
        self.budget.branchy = True
        nodes = [("forvar", data[0]), self.node("datawords", data)]
        body = self.parse_do(depth)
        if self.path is None:
            return nodes + [("cond",)] + body
        # On a path: one word's round and then the last word's, or (if
        # the list may expand to nothing) no round at all.
        words, name = data[2:], _lit_text(data[0])
        k = self.path.choose(len(words) + (not words or None in map(_lit_text, words)))
        if k < len(words) and name:
            for w in [words[k]] + ([words[-1]] if k < len(words) - 1 else []):
                if any(c in (_lit_text(w) or "") for c in "*?[{"):
                    nodes.append(("forvar", data[0]))
                else:
                    assign = _Node(("cmd", [("assign", (name, w, False))], [], []))
                    assign.src = nodes[1].src  # the same source words
                    nodes.append(assign)
                nodes += body
        return self.group(nodes)

    def parse_case(self, depth):
        self.take()  # case
        self.count()
        if self.peek()[0] != "WORD":
            raise ShellParseError("case needs a subject word")
        self.budget.branchy = True
        nodes = [self.node("datawords", [self.take()[1]])]
        arms, default = [], False
        if self.word_text(self.peek()) == "in":
            self.take()
        while True:
            while self.peek() == ("OP", "\n") or self.peek() == ("OP", ";"):
                self.take()
            if self.peek()[0] == "EOF":
                raise ShellParseError("unterminated case")
            if self.word_text(self.peek()) == "esac":
                self.take()
                break
            if self.peek() == ("OP", "("):
                self.take()
            pat = []
            while self.peek()[0] != "EOF" and self.peek() != ("OP", ")"):
                t = self.take()
                if t[0] == "WORD":
                    pat.append(t[1])
                elif t[0] == "OP":
                    pat.append([("lit", t[1])])
                else:
                    pat.append([("lit", t[1])])
            self.expect_op(")")
            nodes.append(self.node("datawords", pat))
            default = default or [("lit", "*")] in pat
            body = self.parse_list({";;", ";&", ";;&"}, {"esac"}, depth + 1)
            falls = self.peek() in (("OP", ";&"), ("OP", ";;&"))
            if self.peek()[0] == "OP" and self.peek()[1] in (";;", ";&", ";;&"):
                self.take()
            arms.append((body, falls))
            if self.path is None:
                nodes += [("cond", "alt")] + body
        if self.path is None:
            return nodes
        for body, falls in arms[self.path.choose(len(arms) + (not default)):]:
            nodes += body
            if not falls:
                break
        return self.group(nodes)

    def parse_test(self):
        self.take()  # [[
        self.count()
        words = [[("lit", "[[")]]
        while True:
            t = self.peek()
            if t[0] == "EOF":
                raise ShellParseError("unterminated [[")
            if self.word_text(t) == "]]":
                words.append(t[1])
                self.take()
                break
            if t[0] == "WORD":
                words.append(t[1])
            elif t[0] == "OP":
                words.append([("lit", t[1])])
            else:
                words.append([("lit", t[1])])
            self.take()
        return self.node("cmd", [], words, self.parse_redirects())

    def parse_redirects(self):
        redirs = []
        while self.peek()[0] == "REDIR":
            redirs.append(self.parse_redirect())
        return redirs

    def parse_redirect(self):
        _, op, fused = self.take()
        if fused is not None:
            return (op, None, fused)
        if self.peek()[0] != "WORD":
            raise ShellParseError("redirection without a target")
        return (op, self.take()[1], None)

    def parse_simple(self):
        self.count()
        assignments, words, redirs = [], [], []
        seen_word = False
        while True:
            t = self.peek()
            if t[0] == "REDIR":
                redirs.append(self.parse_redirect())
                continue
            if t[0] != "WORD":
                break
            if not seen_word and split_assignment(t[1]) and self.peek(1) == ("OP", "("):
                name = split_assignment(t[1])[0]
                self.take()
                self.take()
                elems = []
                while self.peek()[0] == "WORD":
                    elems.append(self.take()[1])
                self.expect_op(")")
                assignments.append(("array", name, elems))
                continue
            self.take()
            if not seen_word:
                sp = split_assignment(t[1])
                if sp:
                    assignments.append(("assign", sp))
                    continue
            seen_word = True
            words.append(t[1])
        if not assignments and not words and not redirs:
            raise ShellParseError("empty command")
        return self.node("cmd", assignments, words, redirs)


def _parse_only(text, base_depth=0, budget=None):
    if len(text) > _MAX_INPUT:
        raise ShellParseError("input too long")
    if budget is None:
        budget = _Budget()
    return _Parser(budget.tokenize(text, base_depth), base_depth, budget).parse_program()


class _State:
    __slots__ = ("env", "jcwd", "funcs", "func_meta", "ifs_changed", "stdin_pending",
                 "pipe_literal", "cwd", "cwd_unsure", "fds")

    def __init__(self, env, jcwd, funcs=None, func_meta=None, ifs_changed=False,
                 stdin_pending=None, pipe_literal=None, cwd=None):
        self.env, self.jcwd = env, jcwd
        # Tracked working directory (absolute, normalised); None once a
        # `cd` target cannot be resolved.
        self.cwd = cwd
        # True once a conditional/short-circuit region was passed: later
        # cd targets are no longer certain.
        self.cwd_unsure = False
        self.funcs = funcs if funcs is not None else {}
        # name -> (ifs_changed at definition, body has unquoted expansion)
        self.func_meta = func_meta if func_meta is not None else {}
        # True once this scope assigned IFS (walk-tracked): after that
        # point an unquoted resolved expansion cannot be split on the
        # default IFS, so it is unresolvable instead.
        self.ifs_changed = ifs_changed
        # (target parts, env snapshot) of a literal here-string from an
        # upstream pipeline element, not yet consumed by a shell.
        self.stdin_pending = stdin_pending
        # Literal stdout (echo/printf, or a pass-through of it) of an
        # upstream pipeline element, for xargs/source consumers.
        self.pipe_literal = pipe_literal
        # fd -> `>(...)` target set by `exec N> >(...)`; only the path
        # pass tracks it. Replaced, never mutated.
        self.fds = {}

    def copy(self):
        new = _State(dict(self.env), self.jcwd, dict(self.funcs),
                     dict(self.func_meta), self.ifs_changed, self.stdin_pending,
                     self.pipe_literal, self.cwd)
        new.cwd_unsure = self.cwd_unsure
        new.fds = self.fds
        return new


_POSITIONAL_RE = re.compile(r"^\$(?:\{([0-9]+|[@*#])\}|([0-9@*#]))$")
_ARGS_KEY = "\0args"
# Further hidden env keys, so that every copy of env carries them; only the
# path pass reads them.
_FUNC_KEY = "\0func"    # this code runs inside a function
_LOCAL_KEY = "\0local "  # + NAME: NAME is a local of this function


def _exp_value(p, env):
    """Value of a `$1`/`${1}`/`$@`/`$*`/`$#` expansion part from the
    positional parameters set in env, else None."""
    if p[0] != "exp":
        return None
    m = _POSITIONAL_RE.match(p[1])
    if not m:
        return None
    return env.get(m.group(1) or m.group(2))


def _set_positional(env, args):
    """Set the positional parameters in env from a list of call
    arguments (None entries are unresolved); args None clears them."""
    for k in [k for k in env if k.isdigit() or k in ("@", "*", "#", _ARGS_KEY)]:
        del env[k]
    if args is None:
        return
    for n in range(1, max(9, len(args)) + 1):
        if n <= len(args):
            if args[n - 1] is not None:
                env[str(n)] = args[n - 1]
        else:
            env[str(n)] = ""
    env["#"] = str(len(args))
    if all(a is not None for a in args):
        env["@"] = env["*"] = " ".join(args)
    env[_ARGS_KEY] = json.dumps(args)


def _shift_positional(env, count):
    """Apply `shift COUNT` to the positional parameters in env."""
    try:
        args = json.loads(env[_ARGS_KEY])
        n = int(count) if count is not None else 1
        if n < 0:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        _set_positional(env, None)
        return
    _set_positional(env, args[n:])


def _apply_set(env, args):
    """Apply `set ARGS` (None entries are unresolved) to the positional
    parameters in env, for the path pass."""
    i, given = 0, False
    while i < len(args) and args[i] is not None and args[i][:1] in ("-", "+"):
        word = args[i]
        i += 2 if "o" in word[1:] and not word.startswith("--") else 1
        if word in ("-", "--"):
            given = word == "--"
            break
    if given or i < len(args):
        _set_positional(env, args[i:])


def _enter_function(env):
    """Mark env (a copy) as that of a function body about to run."""
    for k in [k for k in env if k.startswith(_LOCAL_KEY)]:
        del env[k]
    env[_FUNC_KEY] = "1"


def _uses_positional(node, cache):
    """True if a tree reads positional parameters or runs `shift`."""
    key = ("positional", id(node))
    hit = cache.get(key)
    if hit is not None and hit[0] is node:
        return hit[1]
    found, stack = False, [node]
    while stack and not found:
        cur = stack.pop()
        if isinstance(cur, tuple) and cur and cur[0] == "exp" and len(cur) > 1 \
                and isinstance(cur[1], str) and _POSITIONAL_RE.match(cur[1]):
            found = True
        elif isinstance(cur, tuple) and len(cur) == 2 and cur == ("lit", "shift"):
            found = True
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    # The cache keeps a reference to the node so its id cannot be reused
    # by a freed temporary.
    cache[key] = (node, found)
    return found


def _resolve_word(parts, env, budget=None):
    """Literal value of a word through the env, or None if any part is unknown.

    The resolved length is charged to the shared budget (when given)
    before the string is built, so a value blowup raises ShellParseError
    instead of allocating ever-larger strings.
    """
    out, total = [], 0
    for p in parts:
        if p[0] == "lit":
            out.append(p[1])
            total += len(p[1])
        elif p[0] == "var":
            if p[1] not in env:
                return None
            out.append(env[p[1]])
            total += len(env[p[1]])
        else:
            val = _exp_value(p, env)
            if val is None:
                return None
            out.append(val)
            total += len(val)
    if budget is not None:
        budget.charge_resolved(total)
    return "".join(out)


def _part_quoted(p):
    """Whether an expansion part appeared inside double quotes."""
    if p[0] in ("var", "procsub"):
        return bool(p[3]) if len(p) > 3 else False
    if p[0] in ("exp", "cmdsub", "backtick"):
        return bool(p[2]) if len(p) > 2 else False
    return False


def _has_unquoted_expansion(parts):
    return any(p[0] in ("var", "exp", "cmdsub", "backtick", "procsub")
               and not _part_quoted(p) for p in parts)


def _split_resolved(parts, env):
    """Fields of a resolvable word after splitting unquoted expansions on
    the default IFS (space, tab, newline), or None if not resolvable.
    Quoted parts and literal text glue to the current field. Runs in time
    linear in the resolved length: separator runs are found with one
    regex scan and each field is joined once. (The caller has already
    charged the resolved length to the budget via _resolve_word.)"""
    fields, cur, has = [], [], False
    for p in parts:
        if p[0] == "lit":
            cur.append(p[1])
            has = True
        elif p[0] == "var":
            if p[1] not in env:
                return None
            val = env[p[1]]
            if _part_quoted(p):
                cur.append(val)
                has = True
            else:
                pos = 0
                for m in re.finditer(r"[ \t\n]+", val):
                    seg = val[pos:m.start()]
                    if seg:
                        cur.append(seg)
                        has = True
                    if has:
                        fields.append("".join(cur))
                        cur, has = [], False
                    pos = m.end()
                seg = val[pos:]
                if seg:
                    cur.append(seg)
                    has = True
        else:
            val = _exp_value(p, env)
            if val is None:
                return None
            if _part_quoted(p):
                cur.append(val)
                has = True
            else:
                pos = 0
                for m in re.finditer(r"[ \t\n]+", val):
                    seg = val[pos:m.start()]
                    if seg:
                        cur.append(seg)
                        has = True
                    if has:
                        fields.append("".join(cur))
                        cur, has = [], False
                    pos = m.end()
                seg = val[pos:]
                if seg:
                    cur.append(seg)
                    has = True
    if has:
        fields.append("".join(cur))
    return fields


def _read_target_names(cmd, vals):
    """Variable names assigned by a read/mapfile/readarray argument list
    (texts): options and their values are skipped, so `read -p '? ' IFS`
    yields IFS."""
    names = []
    if cmd == "read":
        value_opts = {"-p", "-n", "-N", "-t", "-u", "-d", "-i"}
        i = 0
        while i < len(vals):
            a = vals[i]
            if a == "-a" and i + 1 < len(vals):
                names.append(vals[i + 1])
                i += 2
            elif a in value_opts and i + 1 < len(vals):
                i += 2
            elif a.startswith("-") and a != "-":
                i += 1
            else:
                names.append(a)
                i += 1
    else:
        value_opts = {"-d", "-n", "-O", "-s", "-u", "-C", "-c"}
        positional, i = None, 0
        while i < len(vals):
            a = vals[i]
            if a in value_opts and i + 1 < len(vals):
                i += 2
            elif a.startswith("-") and a != "-":
                i += 1
            else:
                positional = a
                break
        names.append(positional or "MAPFILE")
    return names


def _invalidate_read(cmd, args, state):
    """Mark variables assigned by read/mapfile/readarray as unknown."""
    vals = [_emit_text(e) for e in args if e["kind"] == "word"]
    for n in _read_target_names(cmd, vals):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n or ""):
            state.env.pop(n, None)


def _printf_v_names(texts):
    """Variable names assigned by `printf -v` in an argument text list.
    The scan stops at the first non-option argument (the format string),
    so a `-v` after the format is data, not an option."""
    names = []
    j = 0
    while j < len(texts):
        a = texts[j]
        if a == "--":
            break
        if a == "-v" and j + 1 < len(texts):
            names.append(texts[j + 1])
            j += 2
            continue
        if a.startswith("-v") and len(a) > 2:
            names.append(a[2:])
            j += 1
            continue
        if a.startswith("-") and a not in ("", "-"):
            j += 1
            continue
        break
    return names


def _invalidate_printf(args, state):
    """Mark variables assigned by printf -v as unknown."""
    vals = [_emit_text(e) for e in args if e["kind"] == "word"]
    for n in _printf_v_names(vals):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n or ""):
            state.env.pop(n, None)
            if n == "IFS":
                state.ifs_changed = True


def _word_text_for_scan(w, env, budget):
    lit = _lit_text(w)
    if lit is not None:
        return lit
    res = _resolve_word(w, env, budget)
    return res if res is not None else ""


def _command_assigns_ifs(assignments, words, env, budget, texts=None):
    """True if this simple command assigns IFS in a form the walker can
    see: a plain or prefix NAME=value assignment, an
    export/local/declare/typeset/readonly argument, a read/mapfile/
    readarray target named IFS, or printf -v IFS. Quoted data such as
    `echo 'IFS='` never reaches here as an assignment. Callers that
    already resolved each word pass texts so each word is charged to
    the budget only once."""
    for a in assignments:
        if a[0] == "assign" and a[1][0] == "IFS":
            return True
        if a[0] == "array" and a[1] == "IFS":
            return True
    if texts is None:
        texts = [_word_text_for_scan(w, env, budget) for w in words]
    i = 0
    while i < len(texts):
        t = texts[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", t):
            i += 1
            continue
        base = os.path.basename(t)
        if base in WRAPPERS:
            i += 1
            if base == "exec":
                while i < len(texts) and texts[i].startswith("-") and texts[i] != "-":
                    step = 2 if texts[i] == "-a" else 1
                    i += step
            continue
        break
    if i >= len(texts):
        return False
    cmd = os.path.basename(texts[i])
    rest_texts = texts[i + 1:]
    if cmd in ("export", "local", "declare", "typeset", "readonly"):
        for w in words[i + 1:]:
            sp = split_assignment(w)
            if sp and sp[0] == "IFS":
                return True
        return False
    if cmd == "printf":
        return "IFS" in _printf_v_names(rest_texts)
    if cmd in ("read", "mapfile", "readarray"):
        return "IFS" in _read_target_names(cmd, rest_texts)
    return False


def _has_global_flag(words):
    """True if a leading option word of a local/declare command has -g."""
    for w in words[1:]:
        lit = _lit_text(w)
        if lit is None or lit == "--":
            break
        if lit.startswith("-") and lit != "-":
            if "g" in lit[1:]:
                return True
            continue
        break
    return False


def _collected_assigned(node, out, local_out=None):
    """Statically collect variable names assigned anywhere in a node tree.
    Names assigned only through `local`/`declare` without -g go to
    local_out; every other assignment form (plain, export, read,
    printf -v, for) goes to out, so a name with any such assignment is
    never subtracted as a local even if a local form also appears."""
    if isinstance(node, (list, tuple)):
        if node and node[0] == "forvar":
            name = _lit_text(node[1])
            if name:
                out.add(name)
        if len(node) == 4 and node[0] == "cmd":
            for a in node[1]:
                if a[0] == "assign":
                    out.add(a[1][0])
                elif a[0] == "array":
                    out.add(a[1])
            words = node[2]
            if words:
                first = _lit_text(words[0])
                rest = words[1:]
                while first in ("builtin", "command") and len(words) > 1:
                    idx = 1
                    while idx < len(words):
                        w = _lit_text(words[idx])
                        if w == "--" or (first == "command" and w == "-p"):
                            idx += 1
                            continue
                        break
                    if idx >= len(words):
                        break
                    first = _lit_text(words[idx])
                    rest = words[idx + 1:]
                    words = words[idx:]
                if first in ("export", "local", "declare", "typeset", "readonly"):
                    is_local = (first in ("local", "declare")
                                and not _has_global_flag(words))
                    target = local_out if (is_local and local_out is not None) else out
                    for w in rest:
                        sp = split_assignment(w)
                        if sp:
                            target.add(sp[0])
                        elif first in ("local", "declare"):
                            lit = _lit_text(w)
                            if lit and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", lit):
                                target.add(lit)
                elif first in ("read", "mapfile", "readarray"):
                    for w in rest:
                        lit = _lit_text(w)
                        if lit and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", lit):
                            out.add(lit)
                    if first in ("mapfile", "readarray") and len(rest) < 1:
                        out.add("MAPFILE")
                elif first == "printf":
                    texts = [_lit_text(w) or "" for w in rest]
                    for n in _printf_v_names(texts):
                        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n or ""):
                            out.add(n)
        for child in node:
            _collected_assigned(child, out, local_out)
    return out


def _func_assigned(node, budget):
    """Names a call to the function defined by node may assign in the
    caller (excluding its locals), cached per definition node on the
    shared budget so each call costs O(names), not a body rewalk. The
    cache keeps a reference to the node so its id cannot be reused."""
    if budget is None:
        budget = _Budget()
    hit = budget.func_cache.get(id(node))
    if hit is not None and hit[0] is node:
        return hit[1]
    assigned, locals_ = set(), set()
    _collected_assigned(node, assigned, locals_)
    # A name assigned only through local/declare without -g never lands
    # in `assigned`; a name with any other assignment stays there even
    # when a local form also appears, so no subtraction is needed.
    result = frozenset(assigned)
    budget.func_cache[id(node)] = (node, result)
    return result


def _node_has_unquoted_expansion(node):
    """True if any word part in the tree is an unquoted expansion."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (list, tuple)):
            if cur and isinstance(cur[0], str) \
                    and cur[0] in ("var", "exp", "cmdsub", "backtick", "procsub") \
                    and not _part_quoted(cur):
                return True
            stack.extend(cur)
    return False


def _scan_shell_options(args):
    """Scan shell option words the way Bash parses them, letter by
    letter in each short cluster. Returns (code entry, code string or
    None, fused, stdin is code, has script file). A word starting with
    `-` or `+` (other than a lone `-`, `--` or `+`) is a short cluster:
    each `o` or `O` consumes the next separate word as its value, a
    cluster containing `c` takes the first later non-option word as
    the code string, and a cluster containing `s` reads stdin as
    code so no later word is a script file (the sign does not change
    `c` or `s`). `--rcfile` and
    `--init-file` consume the next word; other `--long` words are
    options. `--` ends options; after it the first later word is
    still the code string when `c` was seen, and stdin is still code
    when `s` was seen, while with neither a word after `--` never
    counts as a script file, so such a shell still flags a
    here-string. An empty word is a non-option word. A fused
    `-cSTRING` word whose text
    after `c` is not all letters keeps the earlier-round meaning:
    the rest of that word is the code and the next word is $0."""
    seen_c = seen_s = has_script = options_end = False
    script_entry = None
    pending = 0
    for e in args:
        if e["kind"] != "word":
            continue
        text = _emit_text(e)
        if pending > 0:
            pending -= 1
            continue
        if options_end:
            if seen_c:
                return (e, e["res"], False, False, False, None)
            if seen_s:
                return (None, None, False, True, False, None)
            continue
        if text == "--":
            options_end = True
            continue
        if text in ("--rcfile", "--init-file"):
            pending += 1
            continue
        if text.startswith("--"):
            continue
        if (text.startswith("-") or text.startswith("+")) \
                and text not in ("-", "+"):
            cluster = text[1:]
            if len(cluster) > 1 and cluster[0] == "c" \
                    and not cluster[1:].isalpha():
                code = e["res"][2:] if e["res"] is not None else None
                return (e, code, True, False, False, None)
            for ch in cluster:
                if ch in "oO":
                    pending += 1
                elif ch == "c":
                    seen_c = True
                elif ch == "s":
                    seen_s = True
            continue
        if text in ("-", "+"):
            continue
        if seen_c:
            return (e, e["res"], False, False, False, None)
        if seen_s:
            return (None, None, False, True, False, None)
        has_script = True
        script_entry = e
        break
    stdin_is_code = seen_s or (not seen_c and not has_script)
    return (None, None, False, stdin_is_code, has_script, script_entry)


def _shell_has_script_arg(args):
    """True if a shell invocation names a script file, so it does not
    read stdin as code. See _scan_shell_options."""
    return _scan_shell_options(args)[4]


def _raw_word(parts):
    out = []
    for p in parts:
        if p[0] == "lit":
            out.append(p[1])
        elif p[0] == "var":
            out.append(p[2])
        elif p[0] == "exp":
            out.append(p[1])
        elif p[0] == "cmdsub":
            out.append("$(" + p[1] + ")")
        elif p[0] == "backtick":
            out.append("`" + p[1] + "`")
        else:
            out.append(p[1] + "(" + p[2] + ")")
    return "".join(out)


def _walk_source(src, state, records, code_depth, nest_depth, budget=None):
    if budget is None:
        budget = _Budget()
    prog = _parse_only(src, nest_depth + 1, budget)
    child = state.copy()
    child.fds = {}
    try:
        _walk_program(prog, child, records, code_depth, nest_depth + 1, budget)
    except _PathEnd:
        pass


def _recurse_exp_text(raw, state, records, code_depth, nest_depth, budget):
    """Recurse into substitutions nested in ${...} / $((...)) text.

    Scans the expansion spelling for $( ), backticks and <( ) / >( )
    outside single quotes and walks each source like a top-level
    substitution. A $(( arithmetic opener is stepped over so a $( )
    inside the arithmetic text is found on its own.
    """
    if budget is not None and budget.path is not None:
        budget.spend(len(raw) // 64)  # paths rescan shared text on every visit
    mode, i = None, 0
    while i < len(raw):
        c = raw[i]
        if mode == "'":
            if c == "'":
                mode = None
            i += 1
            continue
        if mode == '"':
            if c == "\\":
                i += 2
                continue
            if c == '"':
                mode = None
                i += 1
                continue
        else:
            if c == "\\":
                i += 2
                continue
            if c == "'":
                mode = "'"
                i += 1
                continue
            if c == '"':
                mode = '"'
                i += 1
                continue
        if c == "`":
            src, i = _capture_backtick(raw, i)
            _walk_source(src, state, records, code_depth, nest_depth, budget)
            continue
        if c == "$" and raw.startswith("$(", i):
            if raw.startswith("$((", i):
                i += 3
                continue
            src, i = _capture_paren(raw, i + 1, nest_depth + 1)
            _walk_source(src, state, records, code_depth, nest_depth, budget)
            continue
        if c in "<>" and raw.startswith(c + "(", i):
            src, i = _capture_paren(raw, i + 1, nest_depth + 1)
            _walk_source(src, state, records, code_depth, nest_depth, budget)
            continue
        i += 1


def _recurse_parts(parts, state, records, code_depth, nest_depth, budget=None):
    if budget is None:
        budget = _Budget()
    for p in parts:
        if p[0] in ("cmdsub", "backtick"):
            _walk_source(p[1], state, records, code_depth, nest_depth, budget)
        elif p[0] == "procsub":
            _walk_source(p[2], state, records, code_depth, nest_depth, budget)
        elif p[0] == "exp":
            _recurse_exp_text(p[1], state, records, code_depth, nest_depth, budget)


def _recurse_redirects(redirs, state, records, code_depth, nest_depth, budget=None):
    for _op, target, _fused in redirs:
        if target is not None:
            _recurse_parts(target, state, records, code_depth, nest_depth, budget)


def _walk_program(items, state, records, code_depth, nest_depth, budget=None):
    if budget is None:
        budget = _Budget()
    for node in items:
        _walk_node(node, state, records, code_depth, nest_depth, budget)


def _herestring_targets(node):
    """All here-string targets carried by a node, searching plain
    commands and subshell/brace elements (not function definitions)."""
    if isinstance(node, list):
        out = []
        for child in node:
            out.extend(_herestring_targets(child))
        return out
    if not (isinstance(node, tuple) and node):
        return []
    if len(node) == 4 and node[0] == "cmd":
        redirs = node[3]
        return [target for op, target, _fused in redirs
                if target is not None and op.lstrip("0123456789") == "<<<"]
    if node[0] in ("subshell", "brace") and len(node) == 3:
        out = [target for op, target, _fused in node[2]
               if target is not None and op.lstrip("0123456789") == "<<<"]
        out.extend(_herestring_targets(node[1]))
        return out
    if node[0] in ("pipeline", "programlist") and len(node) == 2:
        return _herestring_targets(node[1])
    return []


def _target_var_names(parts):
    """Variable names a here-string target word expands."""
    names = set()
    for p in parts:
        if p[0] == "var":
            names.add(p[1])
        elif p[0] == "exp":
            names.update(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", p[1]))
    return names


def _element_has_eval(node, env=None):
    """True if any simple command in the tree runs `eval` in command
    position (after a `builtin`/`command` wrapper and its `-p`/`--`
    words). The command word is resolved through env (the element
    child's env after the walk); a command word that resolves to
    `eval`, or cannot be resolved, counts as `eval`."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (list, tuple)):
            if len(cur) == 4 and cur[0] == "cmd" and cur[2]:
                words = cur[2]

                def first_field(idx):
                    fields = _split_resolved(words[idx], env) \
                        if env is not None else None
                    if fields:
                        return fields[0]
                    lit = _lit_text(words[idx])
                    if lit is not None:
                        return lit
                    return None

                i = 0
                while i < len(words):
                    text = first_field(i)
                    if text is None:
                        return True
                    if os.path.basename(text) in ("builtin", "command"):
                        i += 1
                        while i < len(words):
                            opt = first_field(i)
                            if opt is None:
                                return True
                            if opt in ("-p", "--"):
                                i += 1
                                continue
                            break
                        continue
                    break
                if i < len(words):
                    text = first_field(i)
                    if text is None or os.path.basename(text) == "eval":
                        return True
            stack.extend(cur)
    return False


def _pipeline_pending(elem, child_state):
    """(target parts, env snapshot) if this pipeline element carries a
    here-string redirect, to be fed to a downstream shell; else None.
    A None env snapshot marks the pending string unresolvable: the
    element carries more than one here-string target, contains an
    `eval` anywhere, or a subshell/brace element reassigns a variable
    the target uses, so the child env after the whole element cannot
    resolve it. (Heredoc bodies
    upstream of a shell are kept as code by the strip_heredocs pre-pass,
    so they need no pending entry.)"""
    targets = _herestring_targets(elem)
    if not targets:
        return None
    target = targets[0]
    if len(targets) > 1:
        return (target, None, "here")
    if _element_has_eval(elem, child_state.env):
        return (target, None, "here")
    if isinstance(elem, tuple) and elem and elem[0] in ("subshell", "brace") \
            and len(elem) == 3:
        used = _target_var_names(target)
        if used:
            assigned = set()
            _collected_assigned(elem, assigned)
            if used & assigned:
                return (target, None, "here")
    return (target, dict(child_state.env), "here")


class _Snap(dict):
    """Env snapshot of a pending stdin entry; `funcs` carries the known
    function table so a `<(f)` feed can resolve a function's output."""
    funcs = None


def _snapshot(env, funcs):
    snap = _Snap(env)
    snap.funcs = dict(funcs) if funcs else None
    return snap


def _stdin_pending_from_redirs(redirs, env, funcs=None):
    """(target parts, env snapshot, kind) if these redirects feed stdin
    as code (a here-string, or `< <(procsub)`); else None."""
    for op, target, _fused in redirs:
        if target is not None and op.lstrip("0123456789").endswith("<<<"):
            return (target, dict(env), "here")
    for op, target, _fused in redirs:
        if target is not None and op.lstrip("0123456789") == "<" \
                and len(target) == 1 and target[0][0] == "procsub":
            return (target, _snapshot(env, funcs), "procsub")
    return None


def _printf_escapes(text, args, b_mode=False):
    """printf format with %s/%d/%i/%b/%% and backslash escapes, or None.

    Returns (text, args used, stopped). Backslash escapes follow bash
    printf: the simple escapes, \\xHH (1-2 hex digits), and octal
    \\nnn (1-3 digits in the format; in a %b argument a leading 0
    allows up to 3 further digits, so \\040 and \\0101 resolve).
    \\c stops all output. In %b mode `%` is literal."""
    simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "a": "\a",
              "b": "\b", "e": "\x1b", "f": "\f", "v": "\v", "'": "'", '"': '"'}
    out, ai, i = [], 0, 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "c":
                return "".join(out), ai, True
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "x":
                j = i + 2
                while j < len(text) and j < i + 4 and text[j] in "0123456789abcdefABCDEF":
                    j += 1
                if j == i + 2:
                    return None
                out.append(chr(int(text[i + 2:j], 16) & 0xFF))
                i = j
                continue
            if nxt in "01234567":
                width = 4 if b_mode and nxt == "0" else 3
                j = i + 1
                while j < len(text) and j < i + 1 + width and text[j] in "01234567":
                    j += 1
                out.append(chr(int(text[i + 1:j], 8) & 0xFF))
                i = j
                continue
            return None
        elif c == "%" and not b_mode and i + 1 < len(text):
            spec = text[i + 1]
            if spec == "%":
                out.append("%")
            elif spec in "sdbi":
                arg = args[ai] if ai < len(args) else ""
                ai += 1
                if spec in "di":
                    try:
                        out.append(str(int(arg)))
                    except (TypeError, ValueError):
                        return None
                elif spec == "b":
                    val = _printf_escapes(arg, [], b_mode=True)
                    if val is None:
                        return None
                    out.append(val[0])
                    if val[2]:
                        return "".join(out), ai, True
                else:
                    out.append(arg)
            else:
                return None
            i += 2
        elif c == "%" and not b_mode:
            return None
        else:
            out.append(c)
            i += 1
    return "".join(out), ai, False


_ECHO_FLAGS_RE = re.compile(r"^-[neE]+$")


def _echo_decode(text, octal_zero_only):
    """Backslash escapes of `echo -e`: the simple escapes, \\xHH,
    \\0NNN (and \\NNN when `octal_zero_only` is false, as zsh and some
    shells do) and \\c, which stops all output. Unknown escapes stay."""
    simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "a": "\a",
              "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "v": "\v"}
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c != "\\" or i + 1 >= len(text):
            out.append(c)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt == "c":
            break
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif nxt == "x":
            j = i + 2
            while j < len(text) and j < i + 4 and text[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i + 2:
                out.append("\\x")
                i += 2
            else:
                out.append(chr(int(text[i + 2:j], 16) & 0xFF))
                i = j
        elif nxt in "01234567" and (nxt == "0" or not octal_zero_only):
            start = i + 2 if nxt == "0" else i + 1
            j = start
            while j < len(text) and j < start + 3 and text[j] in "01234567":
                j += 1
            out.append(chr(int(text[start:j] or "0", 8) & 0xFF))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _echo_printf_output(cmd, args):
    """Literal stdout of echo/printf with resolved args; else None.

    echo's escape handling differs by shell (bash needs -e, sh/dash and
    zsh decode without it, -E turns it off), so when the text holds a
    backslash the result is the raw text plus every decoding, one per
    line: a command hidden by any of them is seen."""
    if cmd == "echo":
        newline = True
        while args and _ECHO_FLAGS_RE.match(args[0]):
            newline = newline and "n" not in args[0]
            args = args[1:]
        text = " ".join(args)
        if "\\" in text:
            variants = [text]
            for zero_only in (True, False):
                dec = _echo_decode(text, zero_only)
                if dec not in variants:
                    variants.append(dec)
            text = "\n".join(variants)
        return text + ("\n" if newline else "")
    if cmd == "printf" and args:
        fmt, rest = args[0], args[1:]
        out = _printf_escapes(fmt, rest)
        if out is None:
            return None
        text, used, stopped = out
        while used < len(rest) and not stopped:
            out = _printf_escapes(fmt, rest[used:])
            if out is None or out[1] == 0:
                return None
            text += out[0]
            used += out[1]
            stopped = out[2]
        return text
    return None


def _procsub_output(parts, env, budget=None, funcs=None, nest=0):
    """Literal stdout of a `<(cmd)` substitution: echo/printf, groups,
    sequences, pipelines, cat/tee of them and known function calls,
    threaded like a top-level pipe; None if not literally known."""
    if len(parts) != 1 or parts[0][0] != "procsub":
        return None
    if nest >= _MAX_LIT_DEPTH:
        return _OUT_UNRESOLVED
    try:
        prog = _parse_only(parts[0][2], 0, budget)
    except ShellParseError:
        return None
    if funcs is None:
        funcs = getattr(env, "funcs", None)
    out = _node_literal_output(prog, env, budget, None, funcs, 0, nest + 1)
    return None if out is _OUT_UNRESOLVED and nest == 0 else out


_OUT_UNRESOLVED = object()
_MAX_LIT_DEPTH = 6
_MAX_LIT_STEPS = 256


def _lit_pending(literal, env):
    """Pending stdin entry for an upstream literal output; an
    unresolvable output (_OUT_UNRESOLVED) yields an unresolvable one."""
    if literal is _OUT_UNRESOLVED:
        return ([("lit", "")], None, "here")
    return ([("lit", literal)], dict(env), "here")


def _consume_stdin(pending, state, records, mark, raw_text, res_text,
                   code_depth, nest_depth, budget):
    """Walk a pending stdin-as-code value as commands. True if unresolvable."""
    target, penv, kind = pending
    if penv is None:
        return True
    hs_val = _procsub_output(target, penv, budget) if kind == "procsub" \
        else _resolve_word(target, penv, budget)
    if hs_val is _OUT_UNRESOLVED:
        return True
    if hs_val is None or code_depth >= 3:
        return True
    _walk_program(_parse_only(hs_val, nest_depth, budget), state.copy(),
                  records, code_depth + 1, nest_depth, budget)
    for rec in records[mark:]:
        rec["extra"] += [raw_text, res_text]
    return False


def _pending_literal(pending, budget):
    """Literal text of a stdin pending entry, or None if unresolvable."""
    target, penv, kind = pending
    if penv is None:
        return None
    return _procsub_output(target, penv, budget) if kind == "procsub" \
        else _resolve_word(target, penv, budget)


_STDIN_PATH_RE = re.compile(
    r"^/(?:dev/stdin|dev/fd/\d+|proc/(?:self|thread-self|\d+)/fd/\d+)$")
_STDIN_REL_RE = re.compile(r"^(?:stdin|\d+|fd/\d+|self/fd/\d+|thread-self/fd/\d+)$")
_NOCWD = object()


def _is_stdin_path(text, cwd=_NOCWD):
    """True if a path names stdin: /dev/stdin, /dev/fd/N or
    /proc/self/fd/N for any N (including zero-padded spellings), after
    collapsing repeated slashes and `.`/`..` components. A relative
    path is resolved against `cwd` (the tracked working directory); an
    unknown cwd (None) matches the relative spellings that could name
    stdin from /dev, /dev/fd or /proc; `_NOCWD` ignores relative paths."""
    if not text:
        return False
    if not text.startswith("/"):
        if cwd is _NOCWD:
            return False
        if cwd is None:
            return _STDIN_REL_RE.match(posixpath.normpath(text)) is not None
        text = cwd + "/" + text
    norm = posixpath.normpath(text)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return _STDIN_PATH_RE.match(norm) is not None


def _cd_cwd(cwd, cd_args, is_cd):
    """Working directory after `cd ARGS` (`pushd` and the rest give
    None, unknown); None when the target cannot be resolved."""
    if not is_cd or len(cd_args) != 1 or cd_args[0]["res"] is None:
        return None
    target = cd_args[0]["res"]
    if not target or target.startswith("~") or any(c in target for c in "*?["):
        return None
    if not target.startswith("/"):
        if cwd is None:
            return None
        target = cwd + "/" + target
    norm = posixpath.normpath(target)
    return "/" + norm.lstrip("/")


def _entry_is_stdin_script(entry, cwd=_NOCWD):
    """True if a script-arg entry names stdin: a `<(...)` process
    substitution word, /dev/stdin, /dev/fd/N, or /proc/self/fd/N."""
    if entry is None or entry.get("kind") != "word":
        return False
    parts = entry.get("parts") or []
    if any(p[0] == "procsub" and p[1] == "<" for p in parts):
        return True
    return _is_stdin_path(_emit_text(entry), cwd)


def _join_out(outs):
    result = None
    for o in outs:
        if o is None:
            continue
        if o is _OUT_UNRESOLVED or result is _OUT_UNRESOLVED:
            result = _OUT_UNRESOLVED
        else:
            result = o if result is None else result + o
    if isinstance(result, str) and len(result) > _MAX_RESOLVED:
        return _OUT_UNRESOLVED
    return result


def _apply_assign_env(env, assign, budget):
    """Apply one `assign` item of an assignment-only command to env."""
    if assign[0] != "assign":
        return
    name, vparts, plus = assign[1]
    val = _resolve_word(vparts, env, budget)
    if val is None:
        env.pop(name, None)
    elif plus and name in env:
        env[name] = env[name] + val
    elif plus:
        env.pop(name, None)
    else:
        env[name] = val


def _call_args(words, env, budget):
    """Resolved call arguments of a function call (None where a word
    cannot be resolved); `"$@"` and unquoted expansions split into
    fields."""
    args = []
    for w in words:
        fields = _at_fields(w, env, budget.path is not None)
        if fields is None and _has_unquoted_expansion(w):
            fields = _split_resolved(w, env)
        if fields is not None:
            args.extend(fields)
            continue
        args.append(_resolve_word(w, env, budget))
    return args


def _at_fields(parts, env, on_path=False):
    """The separate arguments of a lone `"$@"` word, else None. On a
    path an unquoted `$@` is split further, as bash does."""
    parts = [p for p in parts if p != ("lit", "")]
    if on_path and parts and not _part_quoted(parts[0]):
        return None
    if len(parts) == 1 and parts[0][0] == "exp" and parts[0][1] in ("$@", "${@}") \
            and _ARGS_KEY in env:
        try:
            args = json.loads(env[_ARGS_KEY])
        except ValueError:
            return None
        if all(a is not None for a in args):
            return list(args)
    return None


_MAX_PROCSUB_NEST = 6
_DECL_BUILTINS = ("local", "declare", "typeset", "export", "readonly")


def _redir_split(op):
    """(fd digits, operator) of a redirect operator spelling."""
    base = op.lstrip("0123456789")
    return op[:len(op) - len(base)], base


def _is_stdout_procsub(redir):
    """True for a stdout redirect to an output process substitution."""
    op, target, _fused = redir
    if target is None:
        return False
    fd, base = _redir_split(op)
    return base in (">", ">>", ">|", "&>", "&>>") and fd in ("", "1") \
        and len(target) == 1 and target[0][0] == "procsub" and target[0][1] == ">"


def _redir_io(redirs, env, budget, funcs, depth, nest):
    """(stdout diverted, stdin overridden, stdin literal) for a command's
    redirects. A stdout redirect to a file/fd/procsub diverts the pipe;
    `< <(...)` and `<<<` replace stdin with a literal, other input
    redirects replace it with an unknown source."""
    diverted, overridden, lit = False, False, None
    for op, target, _fused in redirs:
        fd, base = _redir_split(op)
        if target is None:
            continue
        if base in (">", ">>", ">|", "&>", "&>>", "<>") and fd in ("", "1"):
            diverted = True
        elif base == ">&" and fd in ("", "1"):
            if _resolve_word(target, env, budget) != "1":
                diverted = True
        elif base == "<" and fd in ("", "0"):
            overridden = True
            if len(target) == 1 and target[0][0] == "procsub" and target[0][1] == "<":
                lit = _procsub_output(target, env, budget, funcs, nest)
            else:
                lit = None
        elif base == "<<<" and fd in ("", "0"):
            overridden = True
            val = _resolve_word(target, env, budget)
            lit = None if val is None else val + "\n"
    return diverted, overridden, lit


def _bash_reading(head, is_global, env, budget):
    """bash and zsh read two declarations differently: a `local` outside a
    function (bash: an error, zsh: assigns) and a `declare -g` of a name
    that is local here (bash: sets the hidden global, zsh: the visible
    local). The main walk assigns in both cases; True if this one is such
    a case and the current path takes bash's reading."""
    if budget.path is None or not (
            is_global or head == "local" and _FUNC_KEY not in env):
        return False
    budget.path.differs = True
    return not budget.path.zsh


def _apply_decl(env, words, budget, local_saved, frames=()):
    """Apply a local/declare/typeset/export/readonly command's
    assignments to env. Names declared local are saved (once) in
    `local_saved` (name -> (had, value)) so the caller can restore them
    when the function returns; `declare -g` and export/readonly assign
    globals. Unresolvable values leave the name unknown. In bash's
    reading (see _bash_reading) `declare -g` sets the global saved by the
    outermost of the active calls' `frames`."""
    head = _lit_text(words[0])
    if head == "local" and _bash_reading(head, False, env, budget):
        return
    flags = []
    for w in words[1:]:
        lit = _lit_text(w)
        if lit is not None and lit.startswith("-") and len(lit) > 1:
            flags.append(lit)
    is_local = head in ("local", "declare", "typeset") \
        and not any("g" in f[1:] for f in flags)
    for w in words[1:]:
        lit = _lit_text(w)
        if lit is not None and lit.startswith(("-", "+")) and len(lit) > 1:
            continue
        sp = split_assignment(w)
        if sp:
            name = sp[0]
        elif lit is not None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", lit):
            name = lit
        else:
            continue
        mark = _LOCAL_KEY + name
        if is_local and local_saved is not None and name not in local_saved:
            local_saved[name] = (name in env, env.get(name))
        if sp and mark in env and _bash_reading(head, _has_global_flag(words), env, budget):
            frame = next((f for f in frames if name in f), None)
            if frame is not None:
                val = _resolve_word(sp[1], env, budget)
                if sp[2] and val is not None:
                    val = frame[name][1] + val if frame[name][0] else None
                frame[name] = (val is not None, val)
            continue
        if sp:
            _apply_assign_env(env, ("assign", sp), budget)
        elif is_local:
            env[name] = ""
        if is_local and _FUNC_KEY in env:
            env[mark] = "1"


def _cat_words_output(words, env, budget, funcs, depth, nest, stdin):
    """Output of `cat WORDS`: its stdin for no file argument or `-`, the
    literal output of each `<(...)` argument, and nothing known for a
    plain file; the known pieces concatenate."""
    pieces, any_file_arg = [], False
    for w in words:
        parts = [p for p in w if p != ("lit", "")]
        if len(parts) == 1 and parts[0][0] == "procsub" and parts[0][1] == "<":
            pieces.append(_procsub_output(parts, env, budget, funcs, nest))
            any_file_arg = True
            continue
        val = _resolve_word(w, env, budget)
        if val is not None and val.startswith("-") and val != "-":
            continue
        if val == "-":
            pieces.append(stdin)
            any_file_arg = True
            continue
        any_file_arg = True
    if not any_file_arg:
        return stdin
    return _join_out(pieces)


def _node_literal_output(node, env, budget, prev=None, funcs=None, depth=0, nest=0,
                         inplace=False):
    """Literal stdout of a pipeline element or command list: echo/printf,
    a cat/tee pass-through of its stdin (cat also of file arguments that
    are `<(...)` substitutions), a group/subshell/sequence (the
    concatenation of its commands' output), a pipeline (threaded
    element to element), or a call of a known function (its body).
    Within a sequence, assignments, declarations, shift, function
    definitions and the side effects of function calls are applied to
    env/funcs as they would run.
    None if the output is not literally known; _OUT_UNRESOLVED if
    function recursion/work limits stopped the evaluation."""
    if isinstance(node, list):
        # A command list: sequential, so the outputs concatenate.
        if not inplace:
            env = dict(env)
            funcs = dict(funcs) if funcs else {}
        elif funcs is None:
            funcs = {}
        outs = []
        local_saved = {}
        for child in node:
            if isinstance(child, tuple) and len(child) == 3 and child[0] == "func":
                if child[1]:
                    funcs[child[1]] = child[2]
                continue
            if isinstance(child, tuple) and len(child) == 2 and child[0] == "forvar":
                name = _lit_text(child[1])
                if name:
                    env.pop(name, None)
                continue
            if isinstance(child, tuple) and len(child) == 4 and child[0] == "cmd" \
                    and not child[2] and child[1]:
                for a in child[1]:
                    _apply_assign_env(env, a, budget)
                continue
            if isinstance(child, tuple) and len(child) == 4 and child[0] == "cmd" \
                    and child[2] and not child[3]:
                first = _lit_text(child[2][0])
                if first == "shift":
                    count = None
                    if len(child[2]) > 1:
                        count = _resolve_word(child[2][1], env, budget)
                        if count is None:
                            count = "x"
                    _shift_positional(env, count)
                    continue
                if first == "set" and budget.path is not None:
                    _apply_set(env, _call_args(child[2][1:], env, budget))
                    continue
                if first in _DECL_BUILTINS:
                    _apply_decl(env, child[2], budget, local_saved)
                    continue
                if first == "unset":
                    for w in child[2][1:]:
                        lit = _lit_text(w)
                        if lit and not lit.startswith("-"):
                            env.pop(lit, None)
                    continue
            if isinstance(child, tuple) and len(child) == 3 and child[0] == "brace" \
                    and not child[2]:
                outs.append(_node_literal_output(child[1], env, budget, prev, funcs,
                                                 depth, nest, True))
                continue
            outs.append(_node_literal_output(child, env, budget, prev, funcs, depth,
                                             nest))
            if isinstance(child, tuple) and len(child) == 4 and child[0] == "cmd" \
                    and child[2]:
                head = _resolve_word(child[2][0], env, budget)
                if head is not None and head in funcs:
                    fst = _State(env, False, funcs)
                    _call_effects(fst, head, _call_args(child[2][1:], env, budget),
                                  budget)
        return _join_out(outs)
    if not (isinstance(node, tuple) and node):
        return None
    if node[0] == "pipeline" and len(node) == 2:
        cur = prev
        for child in node[1]:
            cur = _node_literal_output(child, env, budget, cur, funcs, depth, nest)
        return cur
    if node[0] == "programlist" and len(node) == 2:
        return _node_literal_output(node[1], env, budget, prev, funcs, depth, nest)
    if node[0] in ("subshell", "brace") and len(node) == 3:
        div, over, lit = _redir_io(node[2], env, budget, funcs, depth, nest)
        if div:
            return None
        return _node_literal_output(node[1], env, budget, lit if over else prev,
                                    funcs, depth, nest)
    if len(node) == 4 and node[0] == "cmd":
        _kind, assignments, words, redirs = node
        if not words:
            return None
        div, over, lit = _redir_io(redirs, env, budget, funcs, depth, nest)
        if div:
            return None
        stdin = lit if over else prev
        head = _resolve_word(words[0], env, budget)
        if head is None:
            return _OUT_UNRESOLVED if depth > 0 else None
        if funcs and head in funcs:
            budget.lit_steps += 1
            if depth >= _MAX_LIT_DEPTH or budget.lit_steps > _MAX_LIT_STEPS:
                return _OUT_UNRESOLVED
            fenv = dict(env)
            _set_positional(fenv, _call_args(words[1:], env, budget))
            _enter_function(fenv)
            return _node_literal_output(funcs[head], fenv, budget, stdin, funcs,
                                        depth + 1, nest)
        base = os.path.basename(head)
        if base == "cat":
            return _cat_words_output(words[1:], env, budget, funcs, depth, nest, stdin)
        vals = [head] + [_resolve_word(w, env, budget) for w in words[1:]]
        if any(v is None for v in vals):
            # Inside a known function a literal echo/printf that cannot
            # be resolved leaves the function's output unknown.
            if depth > 0 and base in ("echo", "printf"):
                return _OUT_UNRESOLVED
            return None
        cmd, args = os.path.basename(vals[0]), vals[1:]
        if cmd == "tee":
            return stdin
        return _echo_printf_output(cmd, args)
    return None


_MAX_FX_STEPS = 4000
_MAX_FX_DEPTH = 6
_POSITIONAL_KEYS = ("@", "*", "#", _ARGS_KEY, _FUNC_KEY)


class _PathEnd(Exception):
    """`exit` or `return` ended the straight-line code of a path."""


class _FxLimit(Exception):
    """Effect evaluation of a function call hit a work/depth limit."""


class _Fx:
    __slots__ = ("env", "funcs", "cwd", "jcwd", "uncertain", "saved", "ifs", "new_funcs",
                 "frames")

    def __init__(self, state):
        self.env = dict(state.env)
        self.funcs = dict(state.funcs)
        self.cwd, self.jcwd = state.cwd, state.jcwd
        self.uncertain = False
        self.saved = {}
        self.ifs = False
        self.new_funcs = {}
        # The saved locals of the active calls, outermost first.
        self.frames = []


def _is_positional_key(k):
    return k.isdigit() or k in _POSITIONAL_KEYS or k.startswith(_LOCAL_KEY)


def _fx_unset(cx, name):
    cx.env.pop(name, None)
    if name == "IFS":
        cx.ifs = True


def _fx_assign(cx, name, val, plus, local=False):
    """Assign (or make unknown) one variable of a call's effects."""
    if local and name not in cx.saved:
        cx.saved[name] = (name in cx.env, cx.env.get(name))
    if name == "IFS":
        cx.ifs = True
    if cx.uncertain or val is None:
        cx.env.pop(name, None)
    elif plus:
        if name in cx.env:
            cx.env[name] = cx.env[name] + val
        else:
            cx.env.pop(name, None)
    else:
        cx.env[name] = val


def _fx_call(cx, body, args, budget, depth):
    """Run a function body's effects in cx with its own positional
    parameters and locals, restoring the caller's afterwards."""
    if depth >= _MAX_FX_DEPTH:
        raise _FxLimit
    saved_pos = {k: v for k, v in cx.env.items() if _is_positional_key(k)}
    saved_locals, saved_unc = cx.saved, cx.uncertain
    cx.saved = {}
    cx.frames.append(cx.saved)
    _set_positional(cx.env, args)
    _enter_function(cx.env)
    try:
        _fx_run(body, cx, budget, depth)
    except _PathEnd:
        pass
    finally:
        cx.frames.pop()
        for name, (had, val) in cx.saved.items():
            if had:
                cx.env[name] = val
            else:
                cx.env.pop(name, None)
        cx.saved = saved_locals
        cx.uncertain = saved_unc
        for k in [k for k in cx.env if _is_positional_key(k)]:
            del cx.env[k]
        cx.env.update(saved_pos)


def _fx_run(node, cx, budget, depth):
    budget.fx_steps += 1
    if budget.fx_steps > _MAX_FX_STEPS:
        raise _FxLimit
    if isinstance(node, list):
        for child in node:
            _fx_run(child, cx, budget, depth)
        return
    if not (isinstance(node, tuple) and node):
        return
    kind = node[0]
    if kind == "programlist" and len(node) == 2:
        _fx_run(node[1], cx, budget, depth)
    elif kind == "brace" and len(node) == 3:
        _fx_run(node[1], cx, budget, depth)
    elif kind == "cond":
        cx.uncertain = True
    elif kind == "func":
        if node[1]:
            cx.funcs[node[1]] = node[2]
            cx.new_funcs[node[1]] = node[2]
    elif kind == "forvar":
        name = _lit_text(node[1])
        if name:
            _fx_unset(cx, name)
    elif kind == "cmd" and len(node) == 4:
        _fx_cmd(node, cx, budget, depth)
    # subshell, pipeline (elements run in subshells) and data words have
    # no effect on the caller's state.


def _fx_cmd(node, cx, budget, depth):
    _k, assigns, words, _redirs = node
    if not words:
        for a in assigns:
            if a[0] == "assign":
                name, vparts, plus = a[1]
                _fx_assign(cx, name, _resolve_word(vparts, cx.env, budget), plus)
            else:
                _fx_unset(cx, a[1])
        return
    fields = _call_args(words, cx.env, budget)
    i = 0
    while i < len(fields) and fields[i] in ("builtin", "command"):
        i += 1
        while i < len(fields) and fields[i] in ("-p", "--"):
            i += 1
    if i >= len(fields):
        return
    head = fields[i]
    if head is None:
        # An unresolvable command word may be a cd, an assignment, a
        # function: nothing about the state is known any more.
        cx.cwd = None
        cx.env.clear()
        return
    args = fields[i + 1:]
    lit_words = words[i:] if i < len(words) else words
    if head in cx.funcs:
        _fx_call(cx, cx.funcs[head], args, budget, depth + 1)
    elif head in ("cd", "pushd"):
        targets = [a for a in args if a is None or not a.startswith("-")]
        text = targets[0] if targets else None
        if head == "cd" and "-" not in args and not cx.uncertain:
            cx.cwd = _cd_cwd(cx.cwd, [{"res": t} for t in targets], True)
        else:
            cx.cwd = None
        jc = is_jstack(text) if text is not None else True
        cx.jcwd = cx.jcwd or jc if cx.uncertain or head != "cd" else jc
    elif head == "popd":
        cx.cwd = None
    elif head == "shift":
        if len(args) > 1 or (args and args[0] is None) or cx.uncertain:
            _set_positional(cx.env, None)
        else:
            _shift_positional(cx.env, args[0] if args else None)
    elif head == "set" and budget.path is not None:
        _apply_set(cx.env, args)
    elif head in _DECL_BUILTINS:
        env_before = dict(cx.env)
        _apply_decl(cx.env, lit_words, budget, cx.saved, cx.frames)
        for name in set(cx.env) | set(env_before):
            if cx.env.get(name) != env_before.get(name):
                if name == "IFS":
                    cx.ifs = True
                if cx.uncertain:
                    cx.env.pop(name, None)
        if any(_lit_text(w) == "IFS" or (split_assignment(w) or ("",))[0] == "IFS"
               for w in lit_words[1:]):
            cx.ifs = True
    elif head == "unset":
        for a in args:
            if a and not a.startswith("-"):
                _fx_unset(cx, a)
    elif head in ("read", "mapfile", "readarray", "printf", "getopts"):
        names = set()
        _collected_assigned(node, names)
        for name in names:
            _fx_unset(cx, name)
        if head in ("mapfile", "readarray"):
            _fx_unset(cx, "MAPFILE")
    elif head in ("eval", "source", ".", "exec"):
        cx.cwd = None
        cx.env.clear()
        cx.ifs = True
    elif budget.path is not None and head in ("exit", "return"):
        raise _PathEnd(head)


def _static_summary(body, cache):
    """(may change cwd or run unknown code, names of nested function
    definitions) of a function body, cached per definition node."""
    key = ("fxsummary", id(body))
    hit = cache.get(key)
    if hit is not None and hit[0] is body:
        return hit[1]
    cwd_unk, env_unk, defs, calls, stack = False, False, [], set(), [body]
    while stack:
        cur = stack.pop()
        if isinstance(cur, tuple) and len(cur) == 3 and cur[0] == "func":
            if cur[1]:
                defs.append((cur[1], cur[2]))
        if isinstance(cur, tuple) and len(cur) == 4 and cur[0] == "cmd" and cur[2]:
            head = _lit_text(cur[2][0])
            if head is None or head in ("eval", "source", ".", "exec"):
                cwd_unk = env_unk = True
            elif head in ("cd", "pushd", "popd", "builtin", "command"):
                cwd_unk = True
            else:
                calls.add(head)
        if isinstance(cur, (list, tuple)):
            stack.extend(cur)
    result = (cwd_unk, env_unk, tuple(defs), frozenset(calls))
    cache[key] = (body, result)
    return result


def _fx_fallback(state, fname, budget):
    """The effects of a call cannot be tracked: forget what the call
    (and every function it may call) can change instead of keeping
    stale values."""
    seen, queue = set(), [fname]
    while queue:
        name = queue.pop()
        if name in seen or name not in state.funcs:
            continue
        seen.add(name)
        body = state.funcs[name]
        for var in _func_assigned(body, budget):
            state.env.pop(var, None)
            if var == "IFS":
                state.ifs_changed = True
        cwd_unk, env_unk, defs, calls = _static_summary(body, budget.func_cache)
        if cwd_unk:
            state.cwd = None
            state.jcwd = True
        if env_unk:
            state.env.clear()
        for dname, dbody in defs:
            state.funcs[dname] = dbody
            queue.append(dname)
        queue.extend(calls)


def _call_effects(state, fname, args, budget):
    """Apply the side effects of a plain call of function `fname` to
    state: cwd, variables, function definitions (locals and the
    caller's positional parameters are restored). Effects that cannot
    be tracked (limits, conditional bodies, unresolvable commands)
    leave the affected state unknown, never stale."""
    body = state.funcs.get(fname)
    if body is None:
        return
    cx = _Fx(state)
    cx.uncertain = False
    budget.fx_steps += 1
    try:
        if budget.fx_steps > _MAX_FX_STEPS:
            raise _FxLimit
        _fx_call(cx, body, args, budget, 0)
    except _FxLimit:
        _fx_fallback(state, fname, budget)
        return
    state.env.clear()
    state.env.update(cx.env)
    for name, fbody in cx.new_funcs.items():
        state.funcs[name] = fbody
        state.func_meta[name] = (state.ifs_changed, _node_has_unquoted_expansion(fbody))
    state.cwd, state.jcwd = cx.cwd, cx.jcwd
    if state.cwd_unsure:
        state.cwd = None
    if cx.ifs:
        state.ifs_changed = True


def _python_reads_stdin(args):
    """True if a python invocation reads its program from stdin: `-`
    as the first positional argument, or no script/-c/-m at all."""
    options_end, i = False, 0
    while i < len(args):
        e = args[i]
        if e["kind"] != "word":
            i += 1
            continue
        text = _emit_text(e)
        if options_end:
            return text == "-"
        if text == "--":
            options_end = True
            i += 1
            continue
        if text == "-":
            return True
        if text.startswith("--"):
            if "=" not in text and text[2:] == "check-hash-based-pycs":
                i += 2
            else:
                i += 1
            continue
        if text.startswith("-") and len(text) > 1:
            cluster, skip_next = text[1:], False
            for pos, ch in enumerate(cluster):
                if ch in "cm":
                    return False
                if ch in "WXJ":
                    if pos == len(cluster) - 1:
                        skip_next = True
                    break
            i += 2 if skip_next else 1
            continue
        return False
    return True


def _python_script_entry(args):
    """First positional (script) entry of a python invocation, or None
    when there is none or -c/-m supplies the program instead."""
    options_end, i = False, 0
    while i < len(args):
        e = args[i]
        if e["kind"] != "word":
            i += 1
            continue
        text = _emit_text(e)
        if options_end:
            return e
        if text == "--":
            options_end = True
            i += 1
            continue
        if text.startswith("--"):
            if "=" not in text and text[2:] == "check-hash-based-pycs":
                i += 2
            else:
                i += 1
            continue
        if text.startswith("-") and len(text) > 1:
            cluster, skip_next = text[1:], False
            for pos, ch in enumerate(cluster):
                if ch in "cm":
                    return None
                if ch in "WXJ":
                    if pos == len(cluster) - 1:
                        skip_next = True
                    break
            i += 2 if skip_next else 1
            continue
        return e
    return None


def _source_first_arg(args):
    """First file argument entry of a source/. invocation, skipping
    its options (-p takes a separate value in bash)."""
    i = 0
    while i < len(args):
        e = args[i]
        if e["kind"] != "word":
            i += 1
            continue
        text = _emit_text(e)
        if text == "--":
            return args[i + 1] if i + 1 < len(args) else None
        if text.startswith("-") and text != "-":
            if text == "-p":
                i += 2
            elif text.startswith("-") and not text.startswith("--") \
                    and "p" in text[1:] and text.rindex("p") == len(text) - 2:
                i += 2
            else:
                i += 1
            continue
        return e
    return None


def _unresolvable_record(records, budget, text):
    budget.charge_records()
    records.append({"raw": [text], "resolved": [text], "unresolvable": True,
                    "jcwd": False, "extra": [], "src": budget.src})


def _feed_sink(text, literal, state, records, code_depth, nest_depth, budget,
               raw_text, res_text):
    """Walk the program of an output process substitution `>(text)` as
    receiving `literal` on stdin. An unknown literal (None) is not
    checked, like any unresolved pipe; an unresolvable one (the
    _OUT_UNRESOLVED marker) or the depth limit is flagged."""
    if literal is None:
        return
    if code_depth >= 3:
        _unresolvable_record(records, budget, ">(" + text + ")")
        return
    child = state.copy()
    child.stdin_pending = None
    child.pipe_literal = literal
    mark = len(records)
    _walk_program(_parse_only(text, nest_depth, budget), child, records,
                  code_depth + 1, nest_depth, budget)
    for rec in records[mark:]:
        rec["extra"] += [raw_text, res_text]


def _group_sinks(node, state, records, code_depth, nest_depth, budget):
    """Feed a group/subshell's literal output to its `> >(...)` redirects."""
    sinks = [r for r in node[2] if _is_stdout_procsub(r)]
    if not sinks:
        return
    prev = state.pipe_literal
    if prev is None and state.stdin_pending is not None:
        prev = _pending_literal(state.stdin_pending, budget)
    kept = [r for r in node[2] if not _is_stdout_procsub(r)]
    literal = _node_literal_output((node[0], node[1], kept), state.env, budget, prev,
                                   state.funcs)
    text = "(group)"
    for r in sinks:
        _feed_sink(r[1][0][2], literal, state, records, code_depth, nest_depth,
                   budget, text, text)


def _wired_redirs(redirs, state, budget):
    """(redirs, fds) with fd duplication applied, for the path pass: fds
    maps each fd that reaches a `>(...)` to that target, starting from
    the exec redirects in state. If stdout reaches one that way, the
    returned redirs send stdout there directly."""
    fds = dict(state.fds)
    for op, target, _fused in redirs:
        fd, base = _redir_split(op)
        if target is None or base[:1] not in (">", "&"):
            continue
        sink = target if len(target) == 1 and target[0][:2] == ("procsub", ">") else None
        if base == ">&":
            sink = fds.get(_resolve_word(target, state.env, budget))
        for n in ("1", "2") if base.startswith("&") else (fd or "1",):
            fds[n] = sink
    if fds.get("1") is not None and not any(_is_stdout_procsub(r) for r in redirs):
        redirs = [r for r in redirs if _redir_split(r[0])[1][:1] not in (">", "&")]
        redirs.append((">", fds["1"], None))
    return redirs, fds


def _walk_node(node, state, records, code_depth, nest_depth, budget=None):
    if budget is None:
        budget = _Budget()
    if budget.path is not None:
        budget.visit()
    outer = budget.src, budget.subs
    if isinstance(node, _Node):
        budget.src, budget.subs = node.src, 0
    try:
        _walk_kind(node, state, records, code_depth, nest_depth, budget)
    finally:
        budget.src, budget.subs = outer


def _walk_kind(node, state, records, code_depth, nest_depth, budget):
    kind = node[0]
    on_path = budget.path is not None
    if kind == "pipeline":
        # The first element inherits stdin fed to the enclosing group,
        # subshell or function call.
        pending = state.stdin_pending
        pipe_literal = state.pipe_literal
        for elem in node[1]:
            child = state.copy()
            child.stdin_pending = pending
            child.pipe_literal = pipe_literal
            if elem is not node[1][-1]:
                child.fds = {}
            try:
                _walk_node(elem, child, records, code_depth, nest_depth, budget)
            except _PathEnd:
                pass
            pipe_literal = _node_literal_output(elem, child.env, budget, pipe_literal,
                                                funcs=child.funcs)
            new_pending = _pipeline_pending(elem, child)
            if new_pending is not None:
                pending = new_pending
            elif pending is not None and child.stdin_pending is None:
                # This element was a shell that consumed the pending
                # here-string; downstream elements see its stdout.
                pending = None
            # Otherwise the element passes stdin through (e.g. tee), so
            # an upstream here-string still reaches a later shell.
    elif kind == "programlist":
        _walk_program(node[1], state.copy(), records, code_depth, nest_depth, budget)
    elif kind == "cmd":
        _walk_simple(node, state, records, code_depth, nest_depth, budget)
    elif kind == "subshell":
        _recurse_redirects(node[2], state, records, code_depth, nest_depth, budget)
        child = state.copy()
        pend = _stdin_pending_from_redirs(node[2], state.env, state.funcs)
        if pend is not None:
            child.stdin_pending = pend
        if on_path:
            redirs, child.fds = _wired_redirs(node[2], state, budget)
            node = (kind, node[1], redirs)
        try:
            _walk_program(node[1], child, records, code_depth, nest_depth, budget)
        except _PathEnd:
            pass
        _group_sinks(node, state, records, code_depth, nest_depth, budget)
    elif kind == "brace":
        _recurse_redirects(node[2], state, records, code_depth, nest_depth, budget)
        pend = _stdin_pending_from_redirs(node[2], state.env, state.funcs)
        saved = state.stdin_pending
        if pend is not None:
            state.stdin_pending = pend
        if on_path and node[2]:
            redirs, fds = _wired_redirs(node[2], state, budget)
            node = (kind, node[1], redirs)
            outer_fds, state.fds = state.fds, fds
        _walk_program(node[1], state, records, code_depth, nest_depth, budget)
        if on_path and node[2]:
            state.fds = outer_fds
        state.stdin_pending = saved
        _group_sinks(node, state, records, code_depth, nest_depth, budget)
    elif kind == "func":
        if node[1]:
            state.funcs[node[1]] = node[2]
            state.func_meta[node[1]] = (
                state.ifs_changed, _node_has_unquoted_expansion(node[2]))
        if not on_path:  # a path checks the body at each call instead
            _walk_node(node[2], state.copy(), records, code_depth, nest_depth, budget)
    elif kind == "cond":
        # An alternative branch (`||`, else/elif, case clause) follows:
        # which cd ran, and so the cwd, is no longer certain.
        if len(node) > 1:
            state.cwd = None
            state.cwd_unsure = True
    elif kind == "forvar":
        name = _lit_text(node[1])
        if name:
            state.env.pop(name, None)
            if name == "IFS":
                state.ifs_changed = True
    elif kind == "datawords":
        for w in node[1]:
            _recurse_parts(w, state, records, code_depth, nest_depth, budget)


def _entry(raw, res, kind, parts=None):
    return {"raw": raw, "res": res, "kind": kind, "parts": parts}


def _emit_text(e):
    return e["res"] if e["res"] is not None else e["raw"]


def _effective_index(aw):
    """Index of the effective command entry in assign/word entries, or None."""
    texts = [_emit_text(e) for e in aw]
    i, prev_wrapper = 0, False
    while i < len(aw):
        e = aw[i]
        if e["kind"] == "assign":
            i += 1
            prev_wrapper = False
            continue
        text = _emit_text(e)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", e["raw"]):
            i += 1
            prev_wrapper = False
            continue
        base = os.path.basename(text)
        if base in WRAPPERS:
            i = _skip_wrapper_options(texts, i + 1, base)
            prev_wrapper = True
            continue
        if text.startswith("-") and prev_wrapper:
            i += 1
            continue
        if base in KEYWORDS:
            i += 1
            prev_wrapper = False
            continue
        break
    return i if i < len(aw) else None


def _find_c_code(args):
    """(entry, code string or None, fused) for a shell -c argument, if
    any. Uses the shared option scanner, so a `c` anywhere in a short
    cluster takes the next non-option word as code."""
    entry, code, fused, _stdin, _script, _script_entry = _scan_shell_options(args)
    return entry, code, fused


def _wrapper_bases(aw, eff_idx):
    """Wrapper basenames traversed to reach aw[eff_idx], in order."""
    texts = [_emit_text(e) for e in aw]
    bases, i, prev_wrapper = [], 0, False
    while i < len(aw) and i < eff_idx:
        e = aw[i]
        if e["kind"] == "assign":
            i += 1
            prev_wrapper = False
            continue
        text = texts[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", e["raw"]):
            i += 1
            prev_wrapper = False
            continue
        base = os.path.basename(text)
        if base in WRAPPERS:
            bases.append(base)
            i = _skip_wrapper_options(texts, i + 1, base)
            prev_wrapper = True
            continue
        if text.startswith("-") and prev_wrapper:
            i += 1
            continue
        if base in KEYWORDS:
            i += 1
            prev_wrapper = False
            continue
        break
    return bases


def _xargs_has_arg_file(texts, start):
    """True if xargs options at texts[start:] include -a/--arg-file,
    so the utility's arguments come from that file, not stdin."""
    i = start
    while i < len(texts):
        t = texts[i]
        if t == "--":
            return False
        if t.startswith("--"):
            if _long_candidates(t[2:].split("=", 1)[0], "xargs") == ["arg-file"]:
                return True
            i += 2 if _long_takes_value(t, "xargs") else 1
            continue
        if t.startswith("-") and len(t) > 1:
            skip_next = False
            for pos, ch in enumerate(t[1:]):
                if ch == "a":
                    return True
                if ch in "dEILnPs":
                    if pos == len(t) - 2:
                        skip_next = True
                    break
            i += 2 if skip_next else 1
            continue
        break
    return False


def _xargs_replace_str(texts, start, eff_idx):
    """The replace string of xargs options texts[start:eff_idx] (-I{},
    -I {}, -i, --replace={}), or None if not in replace mode. A bare
    --replace defaults to {} without consuming the next word."""
    i = start
    while i < eff_idx:
        t = texts[i]
        if t == "--":
            return None
        if t.startswith("--"):
            name, eq, val = t[2:].partition("=")
            if _long_candidates(name, "xargs") == ["replace"]:
                return val if eq and val else "{}"
            i += 2 if _long_takes_value(t, "xargs") else 1
            continue
        if t.startswith("-") and len(t) > 1:
            cluster, skip_next = t[1:], False
            for pos, ch in enumerate(cluster):
                if ch == "I":
                    rest = cluster[pos + 1:]
                    if rest:
                        return rest
                    return texts[i + 1] if i + 1 < eff_idx else "{}"
                if ch == "i":
                    rest = cluster[pos + 1:]
                    return rest if rest else "{}"
                if ch in "adELnPs":
                    skip_next = pos == len(cluster) - 1
                    break
            i += 2 if skip_next else 1
            continue
        return None
    return None


def _xargs_repl_sensitive(repl, eff_base, texts):
    """True if an unknown stdin word substituted for `repl` could
    change what the utility does dangerously: it fills a git
    subcommand slot, or any argument of a shell/python/eval/rm/xargs
    utility. A plain data utility (echo {}) is not sensitive."""
    if eff_base is None:
        return False
    if not any(repl in t for t in texts):
        return False
    if eff_base in SHELLS or eff_base.startswith("python") \
            or eff_base in ("eval", "rm", "xargs"):
        return True
    if eff_base == "git":
        for t in texts[1:]:
            if t.startswith("-"):
                continue
            return repl in t
    return False


_UNRESOLVED = object()


def _apply_value(sp, state, budget=None, val=_UNRESOLVED):
    name, vparts, plus = sp
    if val is _UNRESOLVED:
        val = _resolve_word(vparts, state.env, budget)
    if plus:
        if val is not None and name in state.env:
            state.env[name] = state.env[name] + val
        else:
            state.env.pop(name, None)
    elif val is not None:
        state.env[name] = val
    else:
        state.env.pop(name, None)


def _walk_simple(node, state, records, code_depth, nest_depth, budget=None):
    if budget is None:
        budget = _Budget()
    _, assignments, words, redirs = node
    for a in assignments:
        if a[0] == "assign":
            _recurse_parts(a[1][1], state, records, code_depth, nest_depth, budget)
        else:
            for elem in a[2]:
                _recurse_parts(elem, state, records, code_depth, nest_depth, budget)
    for w in words:
        _recurse_parts(w, state, records, code_depth, nest_depth, budget)
    _recurse_redirects(redirs, state, records, code_depth, nest_depth, budget)
    if budget.path is not None:
        redirs, fds = _wired_redirs(redirs, state, budget)
        if [_lit_text(w) for w in words] in (["exec"], ["exec", "--"]):
            state.fds = fds
    ifs_unres = False

    # Resolve each assignment and word once: the resolutions feed the
    # IFS scan, the entries and _apply_value, so each word is charged
    # to the resolved-character budget only once.
    entries, assign_info, assign_vals = [], [], []
    for a in assignments:
        if a[0] == "assign":
            name, vparts, plus = a[1]
            raw = f"{name}{'+' if plus else ''}={_raw_word(vparts)}"
            val = _resolve_word(vparts, state.env, budget)
            res = f"{name}{'+' if plus else ''}={val}" if val is not None else None
            entries.append(_entry(raw, res, "assign", vparts))
            assign_info.append(a[1])
            assign_vals.append(val)
        else:
            raw = a[1] + "=(" + " ".join(_raw_word(e) for e in a[2]) + ")"
            entries.append(_entry(raw, None, "assign"))
            assign_info.append(None)
            assign_vals.append(None)
    word_res = [_resolve_word(w, state.env, budget) for w in words]
    scan_texts = [res if res is not None else "" for res in word_res]
    if _command_assigns_ifs(assignments, words, state.env, budget, scan_texts):
        state.ifs_changed = True
    for w, res in zip(words, word_res):
        raw = _raw_word(w)
        at_fields = _at_fields(w, state.env, budget.path is not None) \
            if res is not None else None
        if at_fields is not None:
            for idx, f in enumerate(at_fields):
                entries.append(_entry(raw if idx == 0 else "", f, "word", w))
            if not at_fields and budget.path is None:
                entries.append(_entry(raw, "", "word", w))
        elif res is not None and _has_unquoted_expansion(w):
            if state.ifs_changed:
                # IFS was assigned earlier in this scope: the split
                # points are unknown, so keep one token and flag it.
                ifs_unres = True
                entries.append(_entry(raw, res, "word", w))
            else:
                fields = _split_resolved(w, state.env) or []
                for idx, f in enumerate(fields):
                    entries.append(_entry(raw if idx == 0 else "", f, "word", w))
        else:
            entries.append(_entry(raw, res, "word", w))
    for op, target, fused in redirs:
        if fused is not None:
            entries.append(_entry(fused, fused, "redir"))
        elif op.endswith(">&") or op.endswith("<&"):
            raw = op + _raw_word(target)
            val = _resolve_word(target, state.env, budget)
            entries.append(_entry(raw, op + val if val is not None else None, "redir"))
        else:
            entries.append(_entry(op, op, "redir"))
            entries.append(_entry(_raw_word(target), _resolve_word(target, state.env, budget),
                                  "redir", target))

    aw = [e for e in entries if e["kind"] in ("assign", "word")]
    eff_idx = _effective_index(aw)
    eff = aw[eff_idx] if eff_idx is not None else None
    eff_base = os.path.basename(_emit_text(eff)) if eff is not None else None
    # Snapshot texts before the branches below blank code entries
    # (shell -c, eval); the xargs branch builds its utility command
    # from the arguments as written.
    aw_texts = [_emit_text(e) for e in aw]
    unres = False
    if eff is not None:
        globbed = any(c in eff["res"] for c in "*?") if eff["res"] is not None else False
        bracketed = eff["res"] is not None and "[" in eff["res"] and "]" in eff["res"] \
            and eff["res"] not in ("[", "[[")
        if eff["res"] is None or globbed or bracketed:
            unres = True
    if ifs_unres:
        unres = True

    raw_text = " ".join(e["raw"] for e in entries)
    res_text = " ".join(_emit_text(e) for e in entries)
    mark = len(records)
    env_split_handled = False
    split = _find_env_split(aw)
    if split is not None:
        # env's -S/--split-string value is a command string (plus any
        # following words appended to it): walk it as code.
        env_split_handled = True
        following = [e for e in aw[split["next"]:] if e["kind"] == "word"]
        if split["value"] is None or code_depth >= 3 \
                or any(e["res"] is None for e in following):
            unres = True
        else:
            code_str = " ".join([split["value"]]
                                + [shlex.quote(e["res"]) for e in following])
            _walk_program(_parse_only(code_str, nest_depth, budget), state.copy(),
                          records, code_depth + 1, nest_depth, budget)
            for rec in records[mark:]:
                rec["extra"] += [raw_text, res_text]
        if split["value_entry"] is not None:
            split["value_entry"]["raw"] = split["value_entry"]["res"] = ""
        else:
            split["option_entry"]["raw"] = split["option_entry"]["res"] = ""
        for e in following:
            e["raw"] = e["res"] = ""
    if not env_split_handled and eff is not None and eff_base in SHELLS:
        args = aw[eff_idx + 1:]
        code_entry, code_str, fused_c = _find_c_code(args)
        if code_entry is not None:
            if code_str is None or code_depth >= 3:
                unres = True
            else:
                _walk_program(_parse_only(code_str, nest_depth, budget), state.copy(),
                              records, code_depth + 1, nest_depth, budget)
                for rec in records[mark:]:
                    rec["extra"] += [raw_text, res_text]
            if fused_c:
                code_entry["raw"] = code_entry["res"] = "-c"
                # The word after a fused -c is $0, not code: emit a blank
                # code token so the old -c path in check_segment stops there.
                for idx, e in enumerate(entries):
                    if e is code_entry:
                        entries.insert(idx + 1, _entry("", "", "word"))
                        break
            else:
                code_entry["raw"] = code_entry["res"] = ""
        elif _shell_has_script_arg(args) and not _entry_is_stdin_script(
                _scan_shell_options(args)[5], state.cwd):
            # A shell given a script file does not read stdin as code,
            # unless the script names stdin itself (/dev/stdin,
            # /dev/fd/0, or a <(...) word), which is code from stdin.
            state.stdin_pending = None
        else:
            # A shell with no -c reading stdin as code runs it: its own
            # <<< target or < <(procsub), a literal <<< fed by an
            # upstream pipeline element (cat <<< '...' | sh), or stdin
            # fed to an enclosing brace group/subshell/function call.
            # A stdin-named script argument (<(...) word) is code too,
            # as is a literal upstream pipeline output named via
            # /dev/stdin or /dev/fd/0.
            script_entry = _scan_shell_options(args)[5]
            own_pending = _stdin_pending_from_redirs(redirs, state.env, state.funcs)
            if script_entry is not None and _entry_is_stdin_script(script_entry, state.cwd) \
                    and any(p[0] == "procsub" for p in (script_entry.get("parts") or [])):
                state.stdin_pending = None
                proc_pend = (script_entry["parts"], _snapshot(state.env, state.funcs), "procsub")
                if _consume_stdin(proc_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif own_pending is not None:
                state.stdin_pending = None
                if _consume_stdin(own_pending, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif state.stdin_pending is not None:
                pend = state.stdin_pending
                state.stdin_pending = None
                if _consume_stdin(pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif script_entry is not None and _entry_is_stdin_script(script_entry, state.cwd) \
                    and state.pipe_literal is not None:
                lit_pend = _lit_pending(state.pipe_literal, state.env)
                state.pipe_literal = None
                if _consume_stdin(lit_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif state.pipe_literal is not None:
                # A bare shell (no script file) runs a literal upstream
                # pipeline output (echo/printf, through cat/tee) as code.
                lit_pend = _lit_pending(state.pipe_literal, state.env)
                state.pipe_literal = None
                if _consume_stdin(lit_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
    elif eff is not None and eff_base == "eval":
        args = aw[eff_idx + 1:]
        if args:
            if any(e["res"] is None for e in args) or code_depth >= 3:
                unres = True
            else:
                code_str = " ".join(e["res"] for e in args)
                # eval runs in the current shell: share the env, so its
                # assignments persist for later commands.
                _walk_program(_parse_only(code_str, nest_depth, budget), state,
                              records, code_depth + 1, nest_depth, budget)
                for rec in records[mark:]:
                    rec["extra"] += [raw_text, res_text]
            for e in args:
                e["raw"] = e["res"] = ""
    elif not env_split_handled and eff is not None and eff_base in ("source", "."):
        # `source`/`." naming stdin (/dev/stdin, /dev/fd/0, a <(...)
        # word), or fed stdin by a redirect with no file argument,
        # runs stdin as code; a plain script file is not followed.
        args = aw[eff_idx + 1:]
        arg_entry = _source_first_arg(args)
        if arg_entry is None or _entry_is_stdin_script(arg_entry, state.cwd):
            own_pending = _stdin_pending_from_redirs(redirs, state.env, state.funcs)
            if arg_entry is not None and any(
                    p[0] == "procsub" for p in (arg_entry.get("parts") or [])):
                state.stdin_pending = None
                proc_pend = (arg_entry["parts"], _snapshot(state.env, state.funcs), "procsub")
                if _consume_stdin(proc_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif own_pending is not None:
                state.stdin_pending = None
                if _consume_stdin(own_pending, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif state.stdin_pending is not None:
                pend = state.stdin_pending
                state.stdin_pending = None
                if _consume_stdin(pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif arg_entry is not None and state.pipe_literal is not None:
                lit_pend = _lit_pending(state.pipe_literal, state.env)
                state.pipe_literal = None
                if _consume_stdin(lit_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
    elif not env_split_handled and eff is not None and eff_base.startswith("python"):
        # `python -` (or a bare python with no script) reading stdin
        # via <<< or < <(...) runs it as code, like the heredoc form.
        # A stdin-named script argument (/dev/stdin, /dev/fd/N,
        # /proc/self/fd/N, or a <(...) word) is code from stdin too,
        # as is a literal upstream pipeline output.
        py_args = aw[eff_idx + 1:]
        script_entry = _python_script_entry(py_args)
        own_pending = _stdin_pending_from_redirs(redirs, state.env, state.funcs)
        if script_entry is not None and _entry_is_stdin_script(script_entry, state.cwd) \
                and any(p[0] == "procsub" for p in (script_entry.get("parts") or [])):
            state.stdin_pending = None
            proc_pend = (script_entry["parts"], _snapshot(state.env, state.funcs), "procsub")
            if _consume_stdin(proc_pend, state, records, mark, raw_text,
                              res_text, code_depth, nest_depth, budget):
                unres = True
        elif _python_reads_stdin(py_args) or (
                script_entry is not None and _entry_is_stdin_script(script_entry, state.cwd)):
            if own_pending is not None:
                state.stdin_pending = None
                if _consume_stdin(own_pending, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif state.stdin_pending is not None:
                pend = state.stdin_pending
                state.stdin_pending = None
                if _consume_stdin(pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True
            elif state.pipe_literal is not None:
                lit_pend = _lit_pending(state.pipe_literal, state.env)
                state.pipe_literal = None
                if _consume_stdin(lit_pend, state, records, mark, raw_text,
                                  res_text, code_depth, nest_depth, budget):
                    unres = True

    if not env_split_handled and eff is not None and "xargs" in _wrapper_bases(aw, eff_idx):
        # xargs appends stdin words to its utility command. With a
        # literal stdin, check the constructed command; a bare `git`
        # utility (subcommand only on stdin) with no literal stdin
        # cannot be checked and is unresolvable.
        util_args = [e for e in aw[eff_idx + 1:] if e["kind"] == "word"]
        texts_all = aw_texts
        util_texts = [texts_all[i] for i, e in enumerate(aw)
                      if i > eff_idx and e["kind"] == "word"]
        xargs_idx = next(i for i, e in enumerate(aw)
                         if _emit_text(e) and os.path.basename(_emit_text(e)) == "xargs")
        bare_git = eff_base == "git" and git_parts(
            [texts_all[eff_idx]] + util_texts)[0] is None
        if _xargs_has_arg_file(texts_all, xargs_idx + 1):
            if bare_git:
                unres = True
        else:
            own_pending = _stdin_pending_from_redirs(redirs, state.env, state.funcs)
            has_file_redir = any(op.lstrip("0123456789") == "<"
                                 for op, target, _f in redirs if target is not None)
            if own_pending is not None:
                literal = _pending_literal(own_pending, budget)
                state.stdin_pending = None
                known = True
            elif state.stdin_pending is not None:
                literal = _pending_literal(state.stdin_pending, budget)
                state.stdin_pending = None
                known = True
            elif state.pipe_literal is not None:
                literal = None if state.pipe_literal is _OUT_UNRESOLVED \
                    else state.pipe_literal
                known = True
            else:
                literal, known = None, False
            repl = _xargs_replace_str(texts_all, xargs_idx + 1, eff_idx)
            if known and literal is not None:
                state.pipe_literal = None
                if repl is not None:
                    # Replace mode substitutes each stdin line for the
                    # replace string in the utility arguments: build
                    # and check one command per line.
                    lines = [ln.strip() for ln in literal.splitlines()]
                    lines = [ln for ln in lines if ln]
                    if lines:
                        if any(e["res"] is None for e in util_args) \
                                or code_depth >= 3:
                            unres = True
                        else:
                            head_texts = [texts_all[eff_idx]] + util_texts
                            for ln in lines:
                                if any(repl in a for a in head_texts):
                                    code_str = " ".join(
                                        shlex.quote(a.replace(repl, ln))
                                        for a in head_texts)
                                else:
                                    code_str = " ".join(
                                        [shlex.quote(a) for a in head_texts]
                                        + [shlex.quote(w) for w in ln.split()])
                                lmark = len(records)
                                _walk_program(_parse_only(code_str, nest_depth, budget),
                                              state.copy(), records, code_depth + 1,
                                              nest_depth, budget)
                                for rec in records[lmark:]:
                                    rec["extra"] += [raw_text, res_text]
                elif literal.split():
                    if any(e["res"] is None for e in util_args) or code_depth >= 3:
                        unres = True
                    else:
                        head = " ".join([texts_all[eff_idx]] + util_texts)
                        code_str = head + " " + " ".join(
                            shlex.quote(w) for w in literal.split())
                        _walk_program(_parse_only(code_str, nest_depth, budget),
                                      state.copy(), records, code_depth + 1,
                                      nest_depth, budget)
                        for rec in records[mark:]:
                            rec["extra"] += [raw_text, res_text]
            elif repl is not None and _xargs_repl_sensitive(
                    repl, eff_base, [texts_all[eff_idx]] + util_texts):
                unres = True
            elif bare_git and (known or has_file_redir or state.pipe_literal is not None
                               or own_pending is not None
                               or state.stdin_pending is not None):
                unres = True
            elif bare_git and eff_idx is not None:
                # No literal stdin in the command text at all: the
                # subcommand would come from inherited stdin.
                unres = True

    # Environment and jcwd updates for later segments in this scope.
    if not words and assignments:
        for sp, val in zip(assign_info, assign_vals):
            if sp is not None:
                _apply_value(sp, state, budget, val=val)
    elif eff is not None and eff_base == "local" \
            and _bash_reading(eff_base, False, state.env, budget):
        pass
    elif eff is not None and eff_base in _DECL_BUILTINS:
        flags = [e["raw"] for e in itertools.takewhile(
            lambda e: e["raw"].startswith("-"), aw[eff_idx + 1:])]
        is_global = any("g" in f for f in flags)
        is_local = eff_base in ("local", "declare", "typeset") and not is_global \
            and _FUNC_KEY in state.env
        for e in aw[eff_idx + 1:]:
            if e["kind"] != "word" or e["raw"].startswith(("-", "+")):
                continue
            sp = split_assignment(e["parts"]) if e["parts"] else None
            mark = _LOCAL_KEY + (sp[0] if sp else e["raw"])
            if sp and mark in state.env \
                    and _bash_reading(eff_base, is_global, state.env, budget):
                continue
            if is_local:
                state.env[mark] = "1"
            if sp:
                prefix = f"{sp[0]}{'+' if sp[2] else ''}="
                if e["res"] is not None and e["res"].startswith(prefix):
                    _apply_value(sp, state, budget, val=e["res"][len(prefix):])
                elif e["res"] is None:
                    _apply_value(sp, state, budget, val=None)
                else:
                    _apply_value(sp, state, budget)
    elif eff is not None and eff_base == "shift":
        shift_args = [e for e in aw[eff_idx + 1:] if e["kind"] == "word"]
        if len(shift_args) > 1 or (shift_args and shift_args[0]["res"] is None):
            _set_positional(state.env, None)
        else:
            _shift_positional(state.env, shift_args[0]["res"] if shift_args else None)
    elif eff is not None and eff_base == "set" and budget.path is not None:
        _apply_set(state.env, [e["res"] for e in aw[eff_idx + 1:] if e["kind"] == "word"])
    elif eff is not None and eff_base in ("read", "mapfile", "readarray"):
        _invalidate_read(eff_base, aw[eff_idx + 1:], state)
    elif eff is not None and eff_base == "printf":
        _invalidate_printf(aw[eff_idx + 1:], state)

    pending_call = None
    if eff is not None and _emit_text(eff) in state.funcs:
        # A called function may assign anything its body assigns
        # (excluding names assigned only through local/declare without
        # -g); the name set is cached per definition. If IFS changed
        # after the definition but before this call, unquoted expansions
        # in the body split under the new IFS, so the call is
        # unresolvable when the body has any.
        fname = _emit_text(eff)
        was_ifs_changed = state.ifs_changed
        call_args = [e["res"] for e in aw[eff_idx + 1:] if e["kind"] == "word"]
        pending_call = fname
        meta = state.func_meta.get(fname)
        if meta is not None and was_ifs_changed and not meta[0] and meta[1]:
            unres = True
        # A call fed stdin as code (its own <<< or < <(procsub), or
        # stdin from an enclosing group/pipeline) re-walks the body so
        # a shell in it sees that stdin, as at the definition walk.
        call_pending = _stdin_pending_from_redirs(redirs, state.env, state.funcs) \
            or state.stdin_pending
        uses_pos = _uses_positional(state.funcs[fname], budget.func_cache)
        if (call_pending is not None or state.pipe_literal is not None
                or uses_pos or budget.path is not None) and eff_base not in SHELLS:
            if code_depth >= 3:
                unres = True
            else:
                fchild = state.copy()
                fchild.stdin_pending = call_pending
                fchild.pipe_literal = state.pipe_literal
                _set_positional(fchild.env, call_args)
                _enter_function(fchild.env)
                fmark = len(records)
                try:
                    _walk_program(state.funcs[fname][1], fchild, records,
                                  code_depth + 1, nest_depth, budget)
                except _PathEnd as end:
                    if end.args[0] == "exit":
                        raise
                finally:
                    for rec in records[fmark:]:
                        rec["extra"] += [raw_text, res_text]
                state.fds = fchild.fds

    jcwd_before = state.jcwd
    if eff is not None and eff_base in ("cd", "pushd"):
        cd_args = [e for e in aw[eff_idx + 1:]
                   if e["kind"] == "word" and not e["raw"].startswith("-")]
        state.jcwd = is_jstack(_emit_text(cd_args[0])) if cd_args else False
        state.cwd = None if state.cwd_unsure \
            else _cd_cwd(state.cwd, cd_args, eff_base == "cd")
    if pending_call is not None:
        # A plain call's cwd, variable and function changes reach the
        # caller (pipeline elements and subshells run on state copies).
        _call_effects(state, pending_call, call_args, budget)

    # Output process substitutions are code sinks: `cmd > >(sh)` and
    # `... | tee >(sh)` feed the command's/the stream's literal stdout
    # to the substitution's program.
    sink_texts = []
    for r in redirs:
        if _is_stdout_procsub(r):
            sink_texts.append((r[1][0][2], "redir"))
    if eff is not None and eff_base == "tee":
        for w in words:
            parts = [q for q in w if q != ("lit", "")]
            if len(parts) == 1 and parts[0][0] == "procsub" and parts[0][1] == ">":
                sink_texts.append((parts[0][2], "tee"))
    if sink_texts:
        stdin_lit = state.pipe_literal
        if stdin_lit is None and state.stdin_pending is not None:
            stdin_lit = _pending_literal(state.stdin_pending, budget)
        kept = [r for r in redirs if not _is_stdout_procsub(r)]
        if eff_base == "tee":
            div, over, lit = _redir_io(kept, state.env, budget, state.funcs, 0, 0)
            sink_lit = None if div else (lit if over else stdin_lit)
            if any(kind == "redir" for _t, kind in sink_texts):
                sink_lit = _node_literal_output(
                    ("cmd", assignments, words, kept), state.env, budget, stdin_lit,
                    state.funcs)
        else:
            sink_lit = _node_literal_output(
                ("cmd", assignments, words, kept), state.env, budget, stdin_lit,
                state.funcs)
        for text, _kind in sink_texts:
            _feed_sink(text, sink_lit, state, records, code_depth, nest_depth, budget,
                       raw_text, res_text)

    if entries:
        budget.charge_records()
        records.append({
            "raw": [e["raw"] for e in entries],
            "resolved": [_emit_text(e) for e in entries],
            "unresolvable": unres,
            "jcwd": jcwd_before,
            "extra": [],
            "src": budget.src,
        })
    if budget.path is not None and eff_base in ("exit", "return") and not redirs \
            and eff_base not in state.funcs:
        raise _PathEnd(eff_base)


def _parse_and_walk(text, cwd, code_depth, budget=None, records=None):
    if budget is None:
        budget = _Budget()
    prog = _parse_only(text, 0, budget)
    if records is None:
        records = []
    start = posixpath.normpath(cwd) if cwd and cwd.startswith("/") else None
    _walk_program(prog, _State({}, "/.jstack" in (cwd or ""), cwd=start),
                  records, code_depth, 0, budget)
    return records


def _allowed_any(allowed, rec):
    texts = [" ".join(rec["raw"]), " ".join(rec["resolved"])] + rec["extra"]
    return allowed(*dict.fromkeys(texts), src=rec["src"])


_WRAPPER_VALUE_OPTS = {
    # wrapper basename -> (short option letters taking a value, long names taking a value)
    "env": ("uCS", ("unset", "chdir", "split-string")),
    "sudo": ("ugphrTtCD", ("user", "group", "host", "prompt", "role", "type",
                            "close-from", "chdir", "command-timeout", "umask")),
    "timeout": ("sk", ("signal", "kill-after")),
    "nice": ("n", ("adjustment",)),
    # GNU xargs: --eof[=E], --replace[=R] and --max-lines[=N] take their
    # value only through `=`; a following word is the utility, not a value.
    "xargs": ("adEILnPs", ("arg-file", "delimiter", "lines",
                            "max-args", "max-procs", "max-chars")),
    "time": ("of", ("format", "output")),
    "exec": ("a", ()),
    "command": ("", ()),
    "builtin": ("", ()),
    "nohup": ("", ()),
}

# All long names per wrapper (value-taking and flag), for resolving
# GNU unambiguous abbreviations: an abbreviation counts only when it
# prefixes exactly one known long name.
_WRAPPER_LONG_OPTS = {
    "env": ("unset", "chdir", "split-string", "ignore-environment", "debug",
            "help", "version"),
    "sudo": ("user", "group", "host", "prompt", "role", "type", "close-from",
             "chdir", "command-timeout", "umask", "help", "version", "validate",
             "non-interactive", "background", "preserve-env", "list", "edit",
             "remove-timestamp", "reset-timestamp", "set-home", "stdin", "bell",
             "askpass", "login", "shell", "detach", "fork", "hide-prompt"),
    "timeout": ("signal", "kill-after", "preserve-status", "verbose", "help",
                "version"),
    "nice": ("adjustment", "help", "version"),
    "xargs": ("arg-file", "delimiter", "eof", "replace", "lines", "max-args",
              "max-procs", "max-chars", "max-lines", "null", "no-run-if-empty",
              "verbose", "interactive", "exit", "open-tty", "help", "version"),
    "time": ("format", "output", "help", "version", "portable", "verbose",
             "quiet", "append"),
    "exec": (),
    "command": (),
    "builtin": (),
    "nohup": ("help", "version"),
}


def _long_candidates(name, base):
    """Known long option names of `base` matching `name`: the exact
    name if present, else every name `name` is a prefix of."""
    universe = _WRAPPER_LONG_OPTS.get(base)
    if universe is None:
        universe = _WRAPPER_VALUE_OPTS.get(base, ("", ()))[1]
    exact = [o for o in universe if o == name]
    return exact or [o for o in universe if name and o.startswith(name)]


def _long_takes_value(tok, base):
    """True if a `--long` token (no `=` value) is a known value-taking
    option of `base`, by exact name or unambiguous abbreviation."""
    if "=" in tok or not tok[2:]:
        return False
    cand = _long_candidates(tok[2:], base)
    long_vals = _WRAPPER_VALUE_OPTS.get(base, ("", ()))[1]
    return len(cand) == 1 and cand[0] in long_vals


def _find_env_split(aw):
    """Split-string info for an `env` in the wrapper chain of aw (entries
    with kind/raw/res), else None. Takes the env at the head of the
    chain (after assignments and other wrappers); its value is either
    the separate following entry or fused into the option token.
    Returns {"value": str or None (unresolvable), "value_entry": entry
    or None, "option_entry": entry, "next": index just past the value}.
    For plain-text callers entries carry raw == res, so the value is
    the literal text."""
    texts = [_emit_text(e) for e in aw]
    i = 0
    while i < len(aw):
        e = aw[i]
        if e["kind"] == "assign":
            i += 1
            continue
        base = os.path.basename(texts[i])
        if base not in WRAPPERS:
            return None
        if base != "env":
            i = _skip_wrapper_options(texts, i + 1, base)
            continue
        j = i + 1
        while j < len(aw):
            t = texts[j]
            if t == "--":
                return None
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", t):
                j += 1
                continue
            if t.startswith("--"):
                if "=" in t:
                    name, val = t[2:].split("=", 1)
                    if _long_candidates(name, "env") == ["split-string"]:
                        return {"value": val if aw[j]["res"] is not None else None,
                                "value_entry": None, "option_entry": aw[j],
                                "next": j + 1}
                    j += 1
                    continue
                if _long_candidates(t[2:], "env") == ["split-string"]:
                    if j + 1 >= len(aw):
                        return {"value": None, "value_entry": None,
                                "option_entry": aw[j], "next": j + 1}
                    ve = aw[j + 1]
                    return {"value": ve["res"], "value_entry": ve,
                            "option_entry": aw[j], "next": j + 2}
                j += 2 if _long_takes_value(t, "env") else 1
                continue
            if t.startswith("-") and t != "-":
                cluster, skip_next, found = t[1:], False, None
                for pos, ch in enumerate(cluster):
                    if ch == "S":
                        if pos < len(cluster) - 1:
                            found = {"value": texts[j][pos + 2:]
                                     if aw[j]["res"] is not None else None,
                                     "value_entry": None, "option_entry": aw[j],
                                     "next": j + 1}
                        elif j + 1 < len(aw):
                            ve = aw[j + 1]
                            found = {"value": ve["res"], "value_entry": ve,
                                     "option_entry": aw[j], "next": j + 2}
                        else:
                            found = {"value": None, "value_entry": None,
                                     "option_entry": aw[j], "next": j + 1}
                        break
                    if ch in "uC":
                        if pos == len(cluster) - 1:
                            skip_next = True
                        break
                if found is not None:
                    return found
                j += 2 if skip_next else 1
                continue
            break
        # This env has no -S before its command: continue the chain
        # at the command word (j), which may itself be a wrapper.
        i = j
    return None


def _skip_wrapper_options(toks, i, base):
    """Index past wrapper `base`'s options at toks[i:], skipping the
    separate value word of known value-taking options (env -u FOO,
    sudo -u user, timeout --signal KILL) and timeout's duration."""
    short_vals, long_vals = _WRAPPER_VALUE_OPTS.get(base, ("", ()))
    while i < len(toks):
        t = toks[i]
        if t == "--":
            return i + 1
        if t == "-":
            i += 1
            continue
        if t.startswith("--"):
            i += 2 if _long_takes_value(t, base) else 1
            continue
        if t.startswith("-") and len(t) > 1:
            cluster = t[1:]
            takes_next = any(ch in short_vals and pos == len(cluster) - 1
                             for pos, ch in enumerate(cluster))
            i += 2 if takes_next else 1
            continue
        if base == "timeout" and re.match(r"^\d+(\.\d+)?[smhd]?$", t):
            return i + 1
        break
    return i


def strip_prefix(toks):
    i = 0
    while i < len(toks):
        t = toks[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in WRAPPERS or t in KEYWORDS:
            i += 1
            if t in WRAPPERS:
                i = _skip_wrapper_options(toks, i, t)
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


def check_segment(toks, cwd, home, depth=0, allowed=None, jcwd=False, strict=False, _budget=None):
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
            return check_command(args[i + 1], cwd, home, depth + 1, allowed, strict, _budget)[0]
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


def check_command(cmd, cwd, home, depth=0, allowed=None, strict=False, _budget=None):
    """Return (reason, warnings): first block not allowed by `allowed(segtext)`,
    plus at most one default-mode warning line (parse error or unresolvable).

    The main walk's result stands. Only where it does not block may the
    path pass add a block; it returns a reason or None, nothing else."""
    budget = _budget if _budget is not None else _Budget()
    reason, warnings = _check_walk(cmd, cwd, home, depth, allowed, strict, budget)
    if reason is None and depth == 0 and len(cmd) <= _MAX_INPUT \
            and (budget.branchy or re.search(r">\(|\b(?:set|local)\b", cmd)):
        reason = _path_block(cwd, home, allowed, strict, budget)
    return reason, [] if reason else warnings


_MAX_PATH_WORK = 2500
_MAX_PATH_VISITS = 20000


class _PathWorkSpent(Exception):
    """The path pass used up its work budget."""


class _PathBudget(_Budget):
    """The path pass's own budget, shared by all the paths it tries. The
    more the main walk did, the less is left, so the total stays bounded."""

    __slots__ = ("work", "visits", "token_cache")

    def __init__(self, main):
        super().__init__()
        self.work = main.nodes + main.records
        self.visits = 0
        self.token_cache = {}

    def visit(self):
        """Paths share nodes (a loop's rounds are the same objects), so
        node visits have their own bound besides the parsed nodes."""
        self.visits += 1
        if self.visits > _MAX_PATH_VISITS:
            raise _PathWorkSpent

    def spend(self, n):
        self.work += n
        if self.work > _MAX_PATH_WORK:
            raise _PathWorkSpent

    def tokenize(self, text, base_depth):
        key = (text, base_depth)
        if key not in self.token_cache:
            self.spend(len(text) // 16)
            self.token_cache[key] = tokenize(text, base_depth, self)
        self.spend(len(self.token_cache[key]) // 16)
        return self.token_cache[key]

    def charge_nodes(self):
        self.spend(1)

    def charge_records(self):
        self.spend(3)

    def charge_resolved(self, length):
        super().charge_resolved(length)
        self.spend(length // 256)


class _Path:
    """The branch to take at each conditional construct, in parse order:
    number `base` everywhere, except `value` at construct `index`. `zsh`
    selects that shell's reading; `differs` notes that it matters."""

    def __init__(self, base, index=None, value=0, zsh=False):
        self.base, self.index, self.value, self.zsh = base, index, value, zsh
        self.sizes = []
        self.differs = False

    def choose(self, n):
        self.sizes.append(n)
        at_index = len(self.sizes) - 1 == self.index
        return min(self.value if at_index else self.base, n - 1)

    def status(self, nodes):
        """Whether an `&&`/`||` operand succeeds."""
        node = nodes[-1] if nodes else ()
        word = _lit_text(node[2][0]) if len(node) == 4 and node[2] else None
        if word in ("true", ":", "false"):
            return word != "false"
        return self.choose(2) == 0


def _paths():
    """Each picked path, and once more as zsh reads it where that differs."""
    for path in _picks():
        yield path
        if path.differs:
            yield _Path(path.base, path.index, path.value, zsh=True)


def _picks():
    """Paths to try: the same branch number everywhere, then one
    construct deviating from all-last (one branch taken, the others
    skipped) and from all-first."""
    first = _Path(0)
    yield first
    sizes = first.sizes
    last = max(sizes, default=1) - 1
    for base in range(1, last + 1):
        yield _Path(base)
    for i, n in enumerate(sizes):
        for value in range(n):
            for base in dict.fromkeys((last, 0)):
                if value != min(base, n - 1):
                    yield _Path(base, i, value)


def _path_block(cwd, home, allowed, strict, main):
    """Additive pass: a reason to block if one straight-line execution
    path of main.text holds a concrete forbidden command, else None. A path that
    cannot be parsed or resolved counts for nothing, and any failure or a
    spent budget ends the pass with None: it never warns."""
    try:
        budget, seen = _PathBudget(main), set()
        for budget.path in _paths():
            budget.src, budget.subs = (), 0
            records = []
            try:
                _parse_and_walk(main.text, cwd, 0, budget, records)
            except (ShellParseError, _PathEnd):
                pass  # the commands before that point still ran
            for rec in records:
                key = (rec["src"], rec["jcwd"], *rec["resolved"])
                if key in seen:
                    continue
                seen.add(key)
                # Never strict here: the pass adds a block only for a
                # concrete forbidden command, never for unresolvable text.
                reason = check_segment(rec["resolved"], cwd, home, 0, allowed,
                                       rec["jcwd"], False, budget)
                if reason and not (allowed and _allowed_any(allowed, rec)):
                    return reason
    except Exception:  # includes _PathWorkSpent and RecursionError
        pass
    return None


def _check_walk(cmd, cwd, home, depth, allowed, strict, budget):
    """The main analysis: (reason, warnings) as for check_command."""
    # Length check before heredoc stripping and before the fallback scan:
    # an over-long input is a parse error and never reaches either pass.
    if len(cmd) > _MAX_INPUT:
        if strict:
            return "command could not be parsed; blocked in strict mode.", []
        return None, ["warning: command could not be parsed; allowed in default mode."]
    try:
        text = strip_heredocs(cmd)
        if depth == 0:
            budget.text = text
        records = _parse_and_walk(text, cwd, depth, budget)
    except (ShellParseError, RecursionError):
        budget.branchy = True  # the path pass may still read a part
        if strict:
            return "command could not be parsed; blocked in strict mode.", []
        segs = split_segments(cmd)
        jcwd = "/.jstack" in (cwd or "") or any(
            os.path.basename(strip_prefix(s_)[0]) in ("cd", "pushd") and any(is_jstack(t) for t in s_[1:])
            for s_ in segs if strip_prefix(s_))
        for seg in segs:
            reason = check_segment(seg, cwd, home, depth, allowed, jcwd, strict, budget)
            if reason and not (allowed and allowed(" ".join(seg))):
                return reason, []
        return None, ["warning: command could not be parsed; allowed in default mode."]
    first_unres = None
    for rec in records:
        reason = check_segment(rec["resolved"], cwd, home, depth, allowed, rec["jcwd"], strict, budget)
        if reason:
            if allowed and _allowed_any(allowed, rec):
                continue
            return reason, []
        if rec["unresolvable"] and first_unres is None:
            first_unres = rec
    if first_unres is not None:
        if allowed and _allowed_any(allowed, first_unres):
            return None, []
        if strict:
            return ("unresolvable command cannot be checked; name the command literally "
                    "or run without JSTACK_GUARD_STRICT."), []
        return None, ["warning: unresolvable command; allowed in default mode."]
    return None, []


def norm(s):
    return " ".join(s.split())


class Allowed:
    """Escape hatch. A marker line is consumed (commit) only if the whole command is allowed.

    A line is used once per source command: the checks may meet the same
    command (`src`) several times, for example in a function and its call."""

    def __init__(self, home, env):
        self.allow = [norm(x) for x in env.get("JSTACK_ALLOW", "").split("|") if x.strip()]
        self.path = os.path.join(home, ".jstack", "allow-once")
        self.used = []
        self.by_src = {}

    def __call__(self, *texts, src=None):
        texts = [norm(t) for t in texts]
        if any(c.startswith(a) for c in texts for a in self.allow + self.by_src.get(src, [])):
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
            if line.strip() and any(c.startswith(norm(line)) for c in texts):
                self.used.append(line)
                if src is not None:
                    self.by_src.setdefault(src, []).append(norm(line))
                return True
        return False

    def commit(self):
        """Consume used marker lines; False if the marker file cannot be
        rewritten, so the caller fails closed instead of silently
        re-authorizing the same line forever."""
        if not self.used:
            return True
        try:
            lines = open(self.path, encoding="utf-8").read().splitlines()
            for u in self.used:
                if u in lines:
                    lines.remove(u)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
        except (OSError, ValueError):
            return False
        return True


def main():
    try:
        data = json.load(sys.stdin)
        if data.get("tool_name") not in (None, "Bash"):
            return 0
        cmd = data.get("tool_input", {}).get("command", "")
        home = os.environ.get("HOME", os.path.expanduser("~"))
        allowed = Allowed(home, os.environ)
        strict = os.environ.get("JSTACK_GUARD_STRICT") == "1"
        reason, warnings = check_command(cmd, data.get("cwd") or os.getcwd(), home,
                                         allowed=allowed, strict=strict)
        if not reason and not allowed.commit():
            reason = "allow-once marker could not be consumed; blocked fail-closed."
    except Exception as e:  # safety net: never block on our own failure
        print(f"makeitso guard: skipped ({type(e).__name__}: {e})", file=sys.stderr)
        return 0
    if reason:
        print(f"makeitso guard: blocked. {reason} Operator override: JSTACK_ALLOW=\"<command prefix>\" "
              f"or a line in ~/.jstack/allow-once.", file=sys.stderr)
        return 2
    for w in warnings:
        print(f"makeitso guard: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
