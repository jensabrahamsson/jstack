"""Read-only cockpit server and snapshot collector (single project).

Core module (T20), with two optional adapter instruments: the quota
probes for ``muse usage --json`` / ``agy usage --json`` and the agy
observed-context projection degrade to unknown when the vendor
binary or ``agy_adapter`` is absent. No other surface here assumes a
host is installed.

The cockpit is an instrument panel over the existing truth, never a
second source of status: the plan graph and the CLI gates in
``jstack_cli.py`` decide every task state, the run registry carries
claims only, and git shows mechanical state. Nothing here writes the
plan or the registry; the only file this module ever writes is the
explicit ``--html`` export. Brief, report and log *contents* are never
collected: a run contributes only path, size and a truncated hash for
its declared context files, and the heartbeat log contributes only
whitelisted tick fields (time, outcome, exit, sha, mode).

Refresh is tiered (R4), not a fixed poll of heavy sources: the browser
polls ``/api/snapshot.json`` every ``POLL_SECONDS`` (120 by default,
``--poll-seconds`` on the CLI) and pauses while the tab is hidden; the
snapshot's ``poll_seconds`` is the single source of truth the page
timer and the displayed interval both read. The server caches the
plan, registry and heartbeat
files by signature (mtime and size), git per collection at most every
``GIT_TTL_SECONDS`` (or on manual refresh), and quota every
``QUOTA_TTL_SECONDS``. Every subprocess runs with a timeout at low
priority, git collection is sequential under one lock, and the age of
each source is reported in the snapshot. Unknown is a state of its
own, shown as "unknown" (grey), never as 0 and never as green.

Security shape: bind the literal ``127.0.0.1`` only, ``GET``/``HEAD``
only (anything else is 405), a strict ``Host`` check, no CORS, a
``default-src 'self'`` content policy (nonce for the page's own
inline style and script), no external resources, and an exact path
allowlist: ``/``, ``/api/snapshot.json`` and ``/healthz`` for one
project, plus — in machine-wide mode (``cockpit --all``) —
``/api/overview.json`` and ``/p/<registry-id>/`` with its
``/p/<registry-id>/api/snapshot.json``. No request path is ever
turned into a filesystem path: a project id is only a registry key.

Collectors take an injectable ``runner`` and clock so tests never run
real vendor commands, never touch the network beyond an ephemeral
loopback port, and can prove the cache cadence with a fake clock. A
runner is a callable taking an argv list (optionally a ``timeout``
keyword) and returning ``(returncode, stdout)``; a completed-process
object or ``None`` is also accepted. This module is imported lazily
by ``jstack_cli.py`` so the pinned heartbeat copy (only
``jstack_cli.py`` and ``heartbeat.py``) keeps working without it.
Python standard library only.
"""

import copy
import datetime
import errno
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

DEFAULT_PORT = 7654
POLL_SECONDS = 120
POLL_SECONDS_MIN = 1
POLL_SECONDS_MAX = 86400


def validate_poll_seconds(value):
    """Return `value` as a valid browser poll interval in seconds.

    The poll interval is a page-refresh cadence only: it is kept
    separate from the git and quota cache lifetimes and never forces
    them. Refuses non-integers and out-of-range values.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("poll seconds must be an integer number of seconds")
    if not POLL_SECONDS_MIN <= value <= POLL_SECONDS_MAX:
        raise ValueError(
            "poll seconds must be between %d and %d"
            % (POLL_SECONDS_MIN, POLL_SECONDS_MAX))
    return value
GIT_TTL_SECONDS = 45
QUOTA_TTL_SECONDS = 300
GIT_TIMEOUT_SECONDS = 10
QUOTA_TIMEOUT_SECONDS = 3
SCHEDULER_TIMEOUT_SECONDS = 5
QUIET_MINUTES = 15

UNKNOWN_WORD = "unknown"

# Keys that must never appear anywhere in a snapshot. Kept as data so
# tests can assert the invariant over the whole document.
FORBIDDEN_KEYS = frozenset({
    "brief_text", "prompt", "prompts", "env", "environment_variables",
    "token", "tokens", "secret", "secrets", "password", "content",
    "brief", "report", "argv0", "vendor_session_id",
})

_TICK_RE = re.compile(
    r"^(?P<at>\S+)(?:\s+outcome=(?P<outcome>\S+))?"
    r"(?:\s+exit=(?P<exit>\S+))?(?:\s+sha=(?P<sha>\S+))?"
    r"(?:\s+mode=(?P<mode>\S+))?")

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


# --------------------------------------------------------------------------
# Runner and clock plumbing
# --------------------------------------------------------------------------

def default_runner(cmd, timeout=5):
    """Run `cmd` with a timeout at low priority; return (rc, stdout).

    Low priority is `nice -n 10` when available, so a cockpit refresh
    never competes with a builder. Stderr is discarded: vendor and git
    diagnostics must not leak into the snapshot.
    """
    argv = list(cmd)
    nice = shutil.which("nice")
    if nice and argv and argv[0] != "nice":
        argv = [nice, "-n", "10"] + argv
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return proc.returncode, proc.stdout or ""


def _run_cmd(runner, cmd, timeout=5):
    """Call an injectable runner and normalize to (rc_or_None, stdout)."""
    try:
        try:
            result = runner(list(cmd), timeout=timeout)
        except TypeError:
            result = runner(list(cmd))
    except Exception:
        return None, ""
    if result is None:
        return None, ""
    if isinstance(result, tuple) and len(result) == 2:
        rc, out = result
        return rc, out if isinstance(out, str) else ""
    rc = getattr(result, "returncode", None)
    out = getattr(result, "stdout", "") or ""
    return rc, out if isinstance(out, str) else ""


def _resolve_now(now):
    """Accept a datetime, an epoch float, a callable returning either,
    or None (real UTC now). Always returns an aware UTC datetime."""
    value = now() if callable(now) else now
    if value is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    if isinstance(value, datetime.datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = _parse_iso(value)
        if parsed is None:
            return datetime.datetime.now(datetime.timezone.utc)
    else:
        return datetime.datetime.now(datetime.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _iso(moment):
    return moment.astimezone(datetime.timezone.utc).isoformat() if moment else None


def _short(sha):
    return sha[:7] if isinstance(sha, str) and sha else None


def _as_list(value):
    return list(value) if isinstance(value, list) else []


def _clean_str(value):
    return value if isinstance(value, str) else None


# --------------------------------------------------------------------------
# Plan-graph helpers (mirror jstack_cli semantics; import lazily)
# --------------------------------------------------------------------------

def _cli():
    """Return the sibling jstack_cli module, or None when unavailable."""
    try:
        import jstack_cli
        return jstack_cli
    except Exception:
        return None


def _heartbeat_mod():
    try:
        import heartbeat
        return heartbeat
    except Exception:
        return None


def _agy_mod():
    """Return the sibling agy_adapter module, or None. The cockpit
    works without it: every agy instrument then stays unknown."""
    try:
        import agy_adapter
        return agy_adapter
    except Exception:
        return None


def _unknown_agy(reason):
    """The all-unknown agy observation shape (mirrors agy_adapter)."""
    return {
        "source": "agy-adapter", "status": "unknown", "reason": reason,
        "model": None, "workspace": None, "cwd": None,
        "started_at": None, "ended_at": None,
        "conversation_status": None, "termination_reason": None,
        "last_step_status": None, "tool_calls": None,
        "files_read": None, "files_edited": None,
        "skills_loaded": None, "skills_invoked": None,
        "skills_invoked_note": (
            "unknown - invoked skills not found in agy storage; "
            "loaded skills are reported separately"),
        "token_usage": None, "command_cwds": None,
    }


def _project_agy(obs):
    """Defence-in-depth projection of one adapter observation.

    Rebuilds the dict from whitelisted keys with cleaned scalars, so
    even a misbehaving adapter cannot smuggle extra fields (or
    conversation text) into the snapshot.
    """
    if not isinstance(obs, dict):
        return _unknown_agy("unknown")

    def strings(value):
        if not isinstance(value, list):
            return None
        return [v[:4096] for v in value
                if isinstance(v, str)][:512]

    def counts(value):
        if not isinstance(value, dict):
            return None
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and isinstance(item, int) \
                    and not isinstance(item, bool):
                out[key[:128]] = item
        return out or None

    usage = obs.get("token_usage")
    usage_out = None
    if isinstance(usage, dict):
        usage_out = {key: usage.get(key) for key in (
            "steps_with_usage", "input_tokens", "output_tokens",
            "cache_write_tokens", "cache_read_tokens",
            "thinking_output_tokens", "response_output_tokens")}
        usage_out = {k: v for k, v in usage_out.items()
                     if isinstance(v, int) and not isinstance(v, bool)}
        usage_out = usage_out or None
    status = obs.get("status") if obs.get("status") in ("ok", "unknown") \
        else "unknown"
    projected = {
        "source": "agy-adapter",
        "status": status,
        "model": _clean_str(obs.get("model")),
        "workspace": _clean_str(obs.get("workspace")),
        "cwd": _clean_str(obs.get("cwd")),
        "started_at": _clean_str(obs.get("started_at")),
        "ended_at": _clean_str(obs.get("ended_at")),
        "conversation_status": _clean_str(obs.get("conversation_status")),
        "termination_reason": _clean_str(obs.get("termination_reason")),
        "last_step_status": _clean_str(obs.get("last_step_status")),
        "tool_calls": counts(obs.get("tool_calls")),
        "files_read": strings(obs.get("files_read")),
        "files_edited": strings(obs.get("files_edited")),
        "skills_loaded": strings(obs.get("skills_loaded")),
        "skills_invoked": None,
        "skills_invoked_note": _clean_str(obs.get("skills_invoked_note"))
        or "unknown - invoked skills not found in agy storage; "
           "loaded skills are reported separately",
        "token_usage": usage_out,
        "command_cwds": strings(obs.get("command_cwds")),
    }
    if status != "ok":
        projected["reason"] = _clean_str(obs.get("reason")) or "unknown"
        for key in ("model", "workspace", "cwd", "started_at", "ended_at",
                    "conversation_status", "termination_reason",
                    "last_step_status", "tool_calls", "files_read",
                    "files_edited", "skills_loaded", "token_usage",
                    "command_cwds"):
            projected[key] = None
    return projected


def _integration_branch(graph, task=None):
    if task and isinstance(task.get("integration_branch"), str) \
            and task["integration_branch"].strip():
        return task["integration_branch"]
    value = (graph or {}).get("integration_branch")
    return value if isinstance(value, str) and value.strip() else "main"


def _delivery_branch(graph):
    value = (graph or {}).get("delivery_branch")
    return value if isinstance(value, str) and value.strip() else "main"


def _frontier(graph, repo=None):
    cli = _cli()
    if cli is not None:
        try:
            return list(cli.ready_tasks(graph, repo=repo))
        except Exception:
            pass
    by_id = {t.get("id"): t for t in _as_list((graph or {}).get("tasks"))
             if isinstance(t, dict)}
    questions = {q.get("id"): q for q in _as_list((graph or {}).get("questions"))
                 if isinstance(q, dict)}
    def satisfied(dep):
        if dep in questions:
            return bool(questions[dep].get("answered"))
        task = by_id.get(dep)
        return bool(task) and task.get("status") in ("integrated", "verified", "done")
    ready = []
    for task in _as_list((graph or {}).get("tasks")):
        if not isinstance(task, dict):
            continue
        if task.get("status") in ("blocked", "ready") and \
                all(satisfied(d) for d in _as_list(task.get("blocked_by"))):
            ready.append(task["id"])
    return ready


def _file_sig(path):
    """(mtime_ns, size) for `path`, or None when it cannot be stat'ed."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _dir_sig(directory):
    """Cheap registry signature: sorted (name, mtime_ns, size) entries."""
    if not directory or not os.path.isdir(directory):
        return None
    entries = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((entry.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    return tuple(sorted(entries))


def _slug_for(repo):
    hb = _heartbeat_mod()
    if hb is not None and hasattr(hb, "slug_for"):
        try:
            return hb.slug_for(repo)
        except Exception:
            pass
    import hashlib
    real = os.path.realpath(repo)
    base = re.sub(r"[^a-z0-9]+", "-", os.path.basename(real).lower()).strip("-") or "repo"
    return "%s-%s" % (base, hashlib.sha1(real.encode()).hexdigest()[:8])


def _is_full_sha(value):
    return bool(isinstance(value, str) and _SHA_RE.match(value))


# --------------------------------------------------------------------------
# Git collection (sequential, argv only, no fetch, timeout per command)
# --------------------------------------------------------------------------

def _git(runner, repo, *args, no_optional_locks=False):
    argv = ["git", "-C", repo]
    if no_optional_locks:
        # Global option, before the subcommand: git must not refresh
        # or rewrite the index while the cockpit only reads.
        argv.append("--no-optional-locks")
    argv += list(args)
    return _run_cmd(runner, argv, timeout=GIT_TIMEOUT_SECONDS)


def _branch_head(runner, repo, branch):
    if not repo or not branch:
        return None
    rc, out = _git(runner, repo, "rev-parse", "--verify", branch)
    return out.strip().lower() if rc == 0 and out.strip() else None


def _is_commit(runner, repo, sha):
    """A full 40-hex SHA that names a commit in repo (never a ref name)."""
    if not _is_full_sha(sha):
        return False
    rc, _out = _git(runner, repo, "cat-file", "-e", "%s^{commit}" % sha)
    return rc == 0


def _norm_sha(value):
    return value.lower() if isinstance(value, str) else value


def _count(runner, repo, spec):
    rc, out = _git(runner, repo, "rev-list", "--count", spec)
    if rc != 0:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def _left_right(runner, repo, left, right):
    rc, out = _git(runner, repo, "rev-list", "--left-right", "--count",
                   "%s...%s" % (left, right))
    if rc != 0:
        return None, None
    parts = out.split()
    if len(parts) != 2:
        return None, None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None, None


def _ancestor(runner, repo, older, newer):
    if not older or not newer:
        return False
    rc, _out = _git(runner, repo, "merge-base", "--is-ancestor", older, newer)
    return rc == 0


def _parse_worktrees(text):
    """Parse `git worktree list --porcelain`, keeping HEAD too."""
    out, current = [], {}
    for line in text.splitlines() + [""]:
        if not line:
            if current:
                out.append(current)
            current = {}
        elif line.startswith("worktree "):
            current["path"] = line[len("worktree "):]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch refs/heads/"):
            current["branch"] = line[len("branch refs/heads/"):]
        elif line == "detached":
            current["branch"] = None
            current["detached"] = True
    return out


def _merged_state(graph, task, repo, runner, branch, head):
    """Merged verdict ported guard-for-guard from
    ``jstack_cli.is_merged``, over the injectable runner.

    Returns (merged_bool, reason) with the same boolean verdicts as
    the CLI gate: landed-record guards (real commits, tip tied to the
    task, base containment), reviewed-commit guards (real commits,
    review differs from base, base containment, recorded tip, branch
    head), zero-own-commits guards, then the ancestor and
    ``git cherry`` heuristics. The CLI's ``merge-tree`` heuristic is
    the one omission: ``merge-tree --write-tree`` writes git objects,
    which a strictly read-only cockpit must not do.
    """
    if not repo or not branch:
        return False, "no git repo or no branch recorded"
    status = task.get("status")
    if status == "done":
        target = _delivery_branch(graph)
    else:
        target = _integration_branch(graph, task)
    head = _norm_sha(head) if head is not None else _branch_head(runner, repo, branch)
    base = _norm_sha(task.get("base_sha"))
    landed = task.get("landed") if isinstance(task.get("landed"), dict) else {}
    if landed.get("landing_sha"):
        landing = _norm_sha(landed.get("landing_sha"))
        tip = _norm_sha(landed.get("tip_sha"))
        if not _is_commit(runner, repo, landing):
            return False, "landing_sha %r is not a full SHA of a commit in this repository" % (landing,)
        if not _is_commit(runner, repo, tip) or tip == base:
            return False, "landed.tip_sha %r must be a commit of the task's own work" % (tip,)
        if base and (landing == base or not _ancestor(runner, repo, base, landing)):
            return False, "landing commit %s does not build on base %s" % (landing, base)
        if head is not None:
            if tip and tip != head:
                return False, "branch tip moved after landing (%s != %s)" % (head, tip)
        else:
            if not _ancestor(runner, repo, tip, landing):
                return False, ("branch %s removed and tip %s is not contained in landing %s "
                               "(squash landings need the branch until done)" % (branch, tip, landing))
        if _ancestor(runner, repo, landing, target):
            note = "" if head is not None else " (branch %s already removed)" % branch
            return True, "landed record: %s is in %s%s" % (landing, target, note)
        return False, "landing commit %s is not an ancestor of %s" % (landing, target)
    review = task.get("review") if isinstance(task.get("review"), dict) else {}
    review_sha = _norm_sha(review.get("sha"))
    tip = _norm_sha(task.get("tip_sha"))
    if (_is_commit(runner, repo, review_sha) and _is_commit(runner, repo, base)
            and review_sha != base
            and _ancestor(runner, repo, base, review_sha)
            and (not tip or tip == review_sha)
            and (head is None or head == review_sha)):
        if _ancestor(runner, repo, review_sha, target):
            return True, "reviewed commit %s is in %s" % (review_sha, target)
    if head is None:
        return False, "branch %s not found" % branch
    target_head = _branch_head(runner, repo, target)
    if target_head and head == target_head:
        return False, "branch has zero own commits; never treated as merged"
    if _is_commit(runner, repo, base):
        own = _count(runner, repo, "%s..%s" % (base, head))
        if own == 0:
            return False, "branch has zero own commits beyond base %s; never treated as merged" % base
    if _ancestor(runner, repo, branch, target):
        return True, "git heuristic: branch is an ancestor of %s" % target
    rc, out = _git(runner, repo, "cherry", target, branch)
    if rc == 0 and not any(line.startswith("+") for line in out.splitlines()):
        return True, "git heuristic: git cherry shows no unmerged commits"
    return False, "no landed record and no git heuristic proves it merged"


def _branch_git_state(graph, task, repo, runner, branch, head):
    """Integration/upstream counts, own commits and merged verdict
    for one branch. ``rev-list --left-right --count A...B`` prints
    (commits only in A, commits only in B), so for ``branch...upstream``
    the left count is ahead and the right count is behind."""
    state = {
        "ahead_integration": None, "behind_integration": None,
        "own_commits": None, "upstream": None, "upstream_ahead": None,
        "upstream_behind": None, "merged": None, "merged_reason": None,
    }
    left, right = _left_right(runner, repo,
                              _integration_branch(graph, task), branch)
    state["ahead_integration"] = right if left is not None else None
    state["behind_integration"] = left
    base = task.get("base_sha") if isinstance(task, dict) else None
    if _is_full_sha(base):
        state["own_commits"] = _count(runner, repo, "%s..%s" % (base, branch))
    rc6, out6 = _git(runner, repo, "rev-parse", "--verify",
                     "%s@{upstream}" % branch)
    if rc6 == 0 and out6.strip():
        ahead, behind = _left_right(runner, repo, branch,
                                    "%s@{upstream}" % branch)
        state["upstream_ahead"] = ahead
        state["upstream_behind"] = behind
        state["upstream"] = (
            "%s ahead / %s behind (against last known upstream)" % (ahead, behind)
            if ahead is not None else "upstream present, counts unknown")
    else:
        state["upstream"] = "no upstream - not pushed (last known state)"
    merged, reason = _merged_state(graph, task or {}, repo, runner, branch, head)
    state["merged"] = merged
    state["merged_reason"] = reason
    return state


def collect_git(graph, repo, runner=None, now=None):
    """Collect branch tips, worktrees and per-task git state.

    Sequential by construction: one command at a time, no fetch, no
    parallelism. Missing repo or failed commands degrade to explicit
    ``None`` (unknown), never to invented zeros where the distinction
    matters: counts that cannot be read stay ``None``.
    """
    runner = runner or default_runner
    graph = graph if isinstance(graph, dict) else {"tasks": []}
    tasks = [t for t in _as_list(graph.get("tasks")) if isinstance(t, dict)]
    result = {
        "available": False,
        "repo_head": None,
        "branch_heads": {},
        "worktrees": [],
        "tasks": {},
        "error": None,
    }
    if not repo:
        result["error"] = "no git repo"
        return result
    rc, out = _git(runner, repo, "rev-parse", "--verify", "HEAD")
    if rc != 0:
        result["error"] = "git rev-parse HEAD failed"
        return result
    result["available"] = True
    result["repo_head"] = out.strip() or None

    branch_heads = {}
    for task in tasks:
        branch = task.get("branch")
        if not isinstance(branch, str) or not branch:
            continue
        rc2, out2 = _git(runner, repo, "rev-parse", "--verify", branch)
        branch_heads[branch] = out2.strip() if rc2 == 0 and out2.strip() else None

    rc3, out3 = _git(runner, repo, "worktree", "list", "--porcelain")
    raw_wts = _parse_worktrees(out3) if rc3 == 0 else []
    wt_by_branch = {}
    for wt in raw_wts:
        if wt.get("branch"):
            wt_by_branch.setdefault(wt["branch"], wt)

    worktrees = []
    for wt in raw_wts:
        path = wt.get("path") or ""
        branch = wt.get("branch")
        entry = {
            "path": path, "branch": branch, "head": wt.get("head"),
            "uncommitted": None, "head_time": None,
            "ahead_integration": None, "behind_integration": None,
            "own_commits": None, "upstream": None, "upstream_ahead": None,
            "upstream_behind": None, "merged": None, "merged_reason": None,
            "task": None,
        }
        rc4, out4 = _git(runner, path, "status", "--porcelain",
                         no_optional_locks=True)
        if rc4 == 0:
            entry["uncommitted"] = len([l for l in out4.splitlines() if l.strip()])
        rc5, out5 = _git(runner, path, "log", "-1", "--format=%ct")
        if rc5 == 0:
            try:
                entry["head_time"] = datetime.datetime.fromtimestamp(
                    int(out5.strip()), datetime.timezone.utc).isoformat()
            except (ValueError, OSError, OverflowError):
                entry["head_time"] = None
        owner = next((t for t in tasks if t.get("branch") == branch), None)
        if owner is not None:
            entry["task"] = owner.get("id")
        if branch and entry["head"]:
            entry.update(_branch_git_state(graph, owner or {}, repo, runner,
                                           branch, entry["head"]))
        worktrees.append(entry)

    for task in tasks:
        tid = task.get("id")
        branch = task.get("branch")
        wt = wt_by_branch.get(branch) if branch else None
        entry = next((w for w in worktrees if w.get("task") == tid), None)
        info = {
            "real_tip": branch_heads.get(branch) if branch else None,
            "worktree_path": wt.get("path") if wt else task.get("worktree"),
            "uncommitted": entry["uncommitted"] if entry else None,
            "own_commits": entry["own_commits"] if entry else None,
            "ahead_integration": entry["ahead_integration"] if entry else None,
            "behind_integration": entry["behind_integration"] if entry else None,
            "upstream": entry["upstream"] if entry else None,
            "upstream_ahead": entry["upstream_ahead"] if entry else None,
            "upstream_behind": entry["upstream_behind"] if entry else None,
            "merged": entry["merged"] if entry else None,
            "merged_reason": entry["merged_reason"] if entry else None,
        }
        if entry is None and branch and info["real_tip"]:
            # Branch known but checked out nowhere: merged and upstream
            # state still come from git, not from a worktree entry.
            info.update(_branch_git_state(graph, task, repo, runner,
                                          branch, info["real_tip"]))
            info["uncommitted"] = None
        result["tasks"][tid] = info
    result["branch_heads"] = branch_heads
    result["worktrees"] = worktrees
    return result


def _restart_warnings(graph, git, repo):
    """Same checks as jstack_cli.restart_warnings, over collected git.

    Reimplemented over the collector output so the fake-runner path
    never spawns a second, uncached git sweep. Wording mirrors the CLI.
    """
    warnings = []
    tasks = [t for t in _as_list(graph.get("tasks")) if isinstance(t, dict) and t.get("id")]
    by_branch, by_worktree = {}, {}
    for task in tasks:
        if task.get("status") in ("ready", "in_progress", "review", "repairing"):
            if task.get("branch"):
                by_branch.setdefault(task["branch"], []).append(task["id"])
            if task.get("worktree"):
                by_worktree.setdefault(task["worktree"], []).append(task["id"])
    for branch, ids in by_branch.items():
        if len(ids) > 1:
            warnings.append("duplicate in-flight branch %s used by %s; "
                            "a restart must not start it twice" % (branch, ", ".join(ids)))
    for path, ids in by_worktree.items():
        if len(ids) > 1:
            warnings.append("duplicate worktree %s used by %s" % (path, ", ".join(ids)))
    if not git or not git.get("available"):
        return warnings
    heads = git.get("branch_heads") or {}
    wt_by_branch = {w["branch"]: w["path"] for w in git.get("worktrees") or []
                    if w.get("branch")}
    dirty = {w["branch"]: w.get("uncommitted") for w in git.get("worktrees") or []
             if w.get("branch")}
    for task in tasks:
        tid, status, branch = task["id"], task.get("status"), task.get("branch")
        if status == "in_progress":
            if branch and heads.get(branch) is None:
                warnings.append("%s: in_progress but branch %s does not exist; "
                                "work may be lost or not started" % (tid, branch))
            if branch and branch not in wt_by_branch:
                warnings.append("%s: in_progress but no worktree holds %s; "
                                "builder may have died (inspect before relaunching)"
                                % (tid, branch))
            if task.get("worktree") and not os.path.isdir(task["worktree"]):
                warnings.append("%s: recorded worktree %s is missing" % (tid, task["worktree"]))
        if status in ("blocked", "ready") and branch:
            head = heads.get(branch)
            if head:
                if task.get("tip_sha") and task["tip_sha"] != head:
                    warnings.append("%s: saved tip %s != branch head %s; "
                                    "branch moved since the plan was written"
                                    % (tid, task["tip_sha"], head))
                    continue
                if task.get("tip_sha"):
                    continue
                info = (git.get("tasks") or {}).get(tid) or {}
                ahead = info.get("own_commits")
                if ahead == 0:
                    wt = wt_by_branch.get(branch)
                    if dirty.get(branch):
                        warnings.append("%s: %s and worktree %s holds %s with uncommitted "
                                        "changes; do not start a duplicate"
                                        % (tid, status, wt, branch))
                    continue
                base_label = ("base " + task["base_sha"][:8]
                              if isinstance(task.get("base_sha"), str)
                              and task.get("base_sha")
                              else _integration_branch(graph, task))
                warnings.append("%s: %s but branch %s already exists "
                                "(%s commits beyond %s); do not start a duplicate"
                                % (tid, status, branch,
                                   ahead if ahead is not None else "?", base_label))
        if status in ("integrated", "verified", "done"):
            if branch and branch in wt_by_branch:
                warnings.append("%s: %s but worktree %s still holds branch %s; "
                                "remove the worktree and branch now (never reuse it for another task)"
                                % (tid, status, wt_by_branch[branch], branch))
            elif task.get("worktree") and os.path.isdir(task["worktree"]):
                warnings.append("%s: %s but recorded worktree %s still exists; remove it now"
                                % (tid, status, task["worktree"]))
            elif branch and heads.get(branch) is not None:
                warnings.append("%s: %s but branch %s still exists; delete it once the landing "
                                "commit is in the integration branch" % (tid, status, branch))
        if status in ("review", "in_progress", "repairing") and branch and task.get("tip_sha"):
            head = heads.get(branch)
            if head and head != task["tip_sha"]:
                warnings.append("%s: branch %s moved: saved tip %s, current head %s"
                                % (tid, branch, task["tip_sha"], head))
    return warnings


# --------------------------------------------------------------------------
# Heartbeat collection (files by signature; scheduler via runner)
# --------------------------------------------------------------------------

def _parse_tick(line):
    """Whitelisted tick fields only; never the raw line."""
    match = _TICK_RE.match(line.strip())
    if not match:
        return None
    data = {k: v for k, v in match.groupdict().items() if v is not None}
    if "exit" in data:
        try:
            data["exit"] = int(data["exit"])
        except ValueError:
            pass
    return data


def _scheduler_cmd(repo, uid=None):
    label = "com.jstack.heartbeat." + _slug_for(repo)
    if sys.platform == "darwin":
        return ["launchctl", "print", "gui/%d/%s" % (uid or os.getuid(), label)]
    timer = label + ".timer"
    return ["systemctl", "--user", "is-active", timer]


def _heartbeat_time_fields(raw, moment, pid_alive=None):
    """Time-derived heartbeat fields, recomputed from raw cached
    values on every snapshot.

    An expired heartbeat stops ticking, so its files stop changing
    and an mtime cache would freeze ``expired`` and session freshness
    forever. The Collector caches only the raw fields and applies
    this function with the current moment on each poll.
    """
    expired = None
    if raw.get("effective_ts"):
        expired = raw["effective_ts"] <= moment.timestamp()
    session_live = None
    stamp = _parse_iso(raw.get("session_stamp"))
    if stamp:
        ttl = raw.get("session_ttl", 3600)
        try:
            fresh = (moment - stamp).total_seconds() <= float(ttl)
        except (TypeError, ValueError):
            fresh = False
        alive = fresh
        pid = raw.get("session_pid")
        if fresh and isinstance(pid, int) and not isinstance(pid, bool):
            if pid_alive is not None:
                alive = bool(pid_alive(pid))
            else:
                try:
                    os.kill(pid, 0)
                except OSError:
                    alive = False
        session_live = bool(alive)
    elif raw.get("session_exists") and not raw.get("session_parsed"):
        session_live = False
    next_tick = None
    last_at = _parse_iso(raw.get("last_tick_at"))
    if last_at and raw.get("interval_seconds"):
        next_tick = (last_at + datetime.timedelta(
            seconds=raw["interval_seconds"])).isoformat()
    return {"expired": expired, "session_live": session_live,
            "next_tick_approx": next_tick}


def collect_heartbeat(graph, repo, home=None, runner=None, now=None,
                      pid_alive=None):
    """Heartbeat state from graph + state-dir files. No file contents
    beyond config JSON and whitelisted tick fields are collected;
    ``last-run.out`` contributes size and mtime only."""
    runner = runner or default_runner
    moment = _resolve_now(now)
    home = home or os.path.expanduser("~")
    result = {
        "installed": False, "id": None, "scheduler": None,
        "interval_seconds": None, "until": None, "effective_until": None,
        "expired": None, "scheduler_loaded": None,
        "session_live": None, "run_lock_pid": None,
        "last_tick": None, "next_tick_approx": None,
        "recent_ticks": [], "last_run_out": None, "state_dir": None,
        "source": None,
    }
    rec = graph.get("heartbeat") if isinstance(graph, dict) else None
    if not repo:
        result["source"] = "no repo"
        return result
    state = os.path.join(home, ".local", "share", "jstack", "heartbeat",
                         _slug_for(repo))
    result["state_dir"] = state
    cfg = None
    cfg_path = os.path.join(state, "heartbeat.json")
    try:
        with open(cfg_path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            cfg = loaded
    except (OSError, ValueError):
        cfg = None
    graph_rec = rec if isinstance(rec, dict) else {}
    result["id"] = _clean_str(cfg.get("id")) if cfg else _clean_str(graph_rec.get("id"))
    result["scheduler"] = _clean_str(cfg.get("scheduler")) if cfg else \
        _clean_str(graph_rec.get("scheduler"))
    interval = (cfg or {}).get("interval_seconds") or graph_rec.get("interval_seconds")
    result["interval_seconds"] = interval if isinstance(interval, int) \
        and not isinstance(interval, bool) else None
    until = (cfg or {}).get("until") or graph_rec.get("until")
    result["until"] = _clean_str(until)
    result["source"] = "heartbeat.json" if cfg else (
        "graph heartbeat object" if graph_rec else None)
    result["installed"] = bool(cfg or graph_rec)
    raw = {"effective_ts": None, "session_stamp": None, "session_ttl": 3600,
           "session_pid": None, "session_exists": False,
           "session_parsed": False, "last_tick_at": None,
           "interval_seconds": None}
    if cfg:
        hb = _heartbeat_mod()
        limit = None
        if hb is not None and hasattr(hb, "effective_limit"):
            try:
                limit = hb.effective_limit(cfg.get("until", ""), state)
            except Exception:
                limit = None
        if limit is None:
            parsed_until = _parse_iso(result["until"])
            limit = parsed_until.timestamp() if parsed_until else None
        if limit:
            raw["effective_ts"] = limit
            result["effective_until"] = datetime.datetime.fromtimestamp(
                limit, datetime.timezone.utc).isoformat()
    ticks = []
    try:
        with open(os.path.join(state, "heartbeat.log"), encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    tick = _parse_tick(line)
                    if tick:
                        ticks.append(tick)
    except OSError:
        ticks = []
    result["recent_ticks"] = ticks[-10:]
    result["last_tick"] = ticks[-1] if ticks else None
    raw["last_tick_at"] = ticks[-1].get("at") if ticks else None
    raw["interval_seconds"] = result["interval_seconds"]
    info_path = os.path.join(state, "session.lock", "info.json")
    raw["session_exists"] = os.path.exists(info_path)
    try:
        with open(info_path, encoding="utf-8") as handle:
            info = json.load(handle)
        if isinstance(info, dict):
            raw["session_parsed"] = True
            raw["session_stamp"] = _clean_str(info.get("ts"))
            raw["session_ttl"] = info.get("ttl_seconds", 3600)
            raw["session_pid"] = info.get("pid")
    except (OSError, ValueError, TypeError):
        pass
    result.update(_heartbeat_time_fields(raw, moment, pid_alive=pid_alive))
    result["_hb_raw"] = raw
    try:
        with open(os.path.join(state, "run.lock", "pid"), encoding="utf-8") as handle:
            text = handle.read().strip()
        result["run_lock_pid"] = int(text) if text.isdigit() else None
    except (OSError, ValueError):
        result["run_lock_pid"] = None
    out_path = os.path.join(state, "last-run.out")
    sig = _file_sig(out_path)
    if sig:
        result["last_run_out"] = {
            "bytes": sig[1],
            "modified_at": datetime.datetime.fromtimestamp(
                sig[0] / 1e9, datetime.timezone.utc).isoformat(),
        }
    if result["installed"]:
        rc, _out = _run_cmd(runner, _scheduler_cmd(repo),
                            timeout=SCHEDULER_TIMEOUT_SECONDS)
        result["scheduler_loaded"] = (rc == 0) if rc is not None else None
    return result


# --------------------------------------------------------------------------
# Quota collection (account-level only; failure is unknown, never red)
# --------------------------------------------------------------------------

def _unknown_quota(source):
    return {"source": source, "status": "unknown",
            "window_used_percent": None, "weekly_used_percent": None,
            "window_resets_at": None, "weekly_resets_at": None,
            "buckets": None, "min_remaining_fraction": None}


def _find_key(obj, wanted):
    """First value for any of `wanted` keys, depth-first; None if absent."""
    if isinstance(obj, dict):
        for key in wanted:
            if key in obj:
                return obj[key]
        for value in obj.values():
            found = _find_key(value, wanted)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, wanted)
            if found is not None:
                return found
    return None


def _find_buckets(obj):
    if isinstance(obj, dict):
        if isinstance(obj.get("buckets"), list):
            return obj["buckets"]
        for value in obj.values():
            found = _find_buckets(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_buckets(item)
            if found is not None:
                return found
    return None


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def collect_quota(runner=None, cache=None, now=None):
    """Muse and Agy account quota via their usage commands.

    Round-2 choice for the ``collect_quota(runner, cache, now)``
    contract: a dict ``cache`` is honoured. When it holds ``data``
    younger than ``QUOTA_TTL_SECONDS`` (the R4 five-minute quota
    cadence, which overrides the older draft text), the cached data
    is returned without running any vendor command. The Collector
    keeps its own cache with its configured TTL and passes no dict;
    standalone callers pass one dict and reuse it. Any failure,
    timeout or unexpected shape yields ``unknown`` per vendor.
    """
    runner = runner or default_runner
    moment = _resolve_now(now)
    if isinstance(cache, dict) and isinstance(cache.get("data"), dict):
        fetched = cache.get("fetched_at")
        fetched_moment = _resolve_now(fetched) if fetched is not None else None
        if fetched_moment is not None and fetched is not None and \
                (moment - fetched_moment).total_seconds() < QUOTA_TTL_SECONDS:
            return copy.deepcopy(cache["data"])
    result = {
        "muse": _unknown_quota("muse usage --json"),
        "agy": _unknown_quota("agy usage --json"),
        "claude": _unknown_quota(None),
        "codex": _unknown_quota(None),
    }
    rc, out = _run_cmd(runner, ["muse", "usage", "--json"],
                       timeout=QUOTA_TIMEOUT_SECONDS)
    if rc == 0 and out:
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if isinstance(data, dict):
            allowance = data.get("allowance") if isinstance(data.get("allowance"), dict) else data
            window = allowance.get("window") if isinstance(allowance, dict) else None
            weekly = allowance.get("weekly") if isinstance(allowance, dict) else None
            w_pct = _number(_find_key(window, ("usedPercent", "used_percent"))) \
                if isinstance(window, dict) else None
            wk_pct = _number(_find_key(weekly, ("usedPercent", "used_percent"))) \
                if isinstance(weekly, dict) else None
            if w_pct is None:
                w_pct = _number(_find_key(allowance, ("windowUsedPercent",)))
            if wk_pct is None:
                wk_pct = _number(_find_key(allowance, ("weeklyUsedPercent",)))
            if w_pct is not None or wk_pct is not None:
                result["muse"] = {
                    "source": "muse usage --json", "status": "ok",
                    "window_used_percent": w_pct, "weekly_used_percent": wk_pct,
                    "window_resets_at": _clean_str(_find_key(window, ("resetsAt", "resets_at", "resetAt"))),
                    "weekly_resets_at": _clean_str(_find_key(weekly, ("resetsAt", "resets_at", "resetAt"))),
                    "buckets": None, "min_remaining_fraction": None,
                }
    rc, out = _run_cmd(runner, ["agy", "usage", "--json"],
                       timeout=QUOTA_TIMEOUT_SECONDS)
    if rc == 0 and out:
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        buckets = _find_buckets(data) if data is not None else None
        if buckets:
            parsed = []
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                frac = _number(_find_key(bucket, ("remaining_fraction", "remainingFraction", "remaining")))
                parsed.append({
                    "name": _clean_str(_find_key(bucket, ("name", "id", "group"))),
                    "remaining_fraction": frac,
                    "reset_time": _clean_str(_find_key(bucket, ("reset_time", "resetsAt", "resetAt"))),
                })
            fracs = [p["remaining_fraction"] for p in parsed
                     if p["remaining_fraction"] is not None]
            if fracs:
                result["agy"] = {
                    "source": "agy usage --json", "status": "ok",
                    "window_used_percent": None, "weekly_used_percent": None,
                    "window_resets_at": None, "weekly_resets_at": None,
                    "buckets": parsed, "min_remaining_fraction": min(fracs),
                }
    if isinstance(cache, dict):
        cache.update({"data": copy.deepcopy(result), "fetched_at": moment})
    return result


# --------------------------------------------------------------------------
# Runs: whitelist projection (claims only, never file contents)
# --------------------------------------------------------------------------

def _project_run(record, moment, pid_alive=None, head_times=None, agy=None):
    """Project one registry record to its cockpit shape.

    Only whitelisted scalar fields survive. Declared context files
    contribute path, byte count and the first 12 hash characters;
    brief and report paths, argv0 and the vendor session id are
    dropped. Observed context and observed skills stay ``None``
    (not observed). Liveness is derived here and never written back.
    """
    try:
        import runs as runs_mod
        state, reason = runs_mod.run_liveness(record, now=moment, pid_alive=pid_alive)
        shown_status = record.get("status")
        if state == "dead" and shown_status in ("starting", "running"):
            shown_status = "lost"
    except Exception:
        state, reason, shown_status = "unknown", "liveness unavailable", record.get("status")
    started = _parse_iso(record.get("started_at"))
    ended = _parse_iso(record.get("ended_at"))
    runtime = None
    if started:
        end = ended or moment
        runtime = max(0, int((end - started).total_seconds()))
    last_seen = _parse_iso(record.get("last_seen_at")) or started
    quiet = None
    if state == "live":
        activity = last_seen
        head_time = (head_times or {}).get(record.get("worktree"))
        if head_time and (activity is None or head_time > activity):
            activity = head_time
        if activity:
            quiet = int((moment - activity).total_seconds() // 60)
    declared = []
    for entry in _as_list(record.get("context_files_declared")):
        if not isinstance(entry, dict):
            continue
        sha = entry.get("sha256") if isinstance(entry.get("sha256"), str) else ""
        declared.append({
            "path": _clean_str(entry.get("path")),
            "bytes": entry.get("bytes") if isinstance(entry.get("bytes"), int) else None,
            "sha256_12": sha[:12] or None,
        })
    return {
        "run_id": _clean_str(record.get("run_id")),
        "task": _clean_str(record.get("task")),
        "role": _clean_str(record.get("role")),
        "vendor": _clean_str(record.get("vendor")),
        "model_requested": _clean_str(record.get("model_requested")),
        "model_observed": _clean_str(record.get("model_observed"))
        or (agy.get("model") if isinstance(agy, dict) else None),
        "effort": _clean_str(record.get("effort")),
        "profile": _clean_str(record.get("profile")),
        "pid": record.get("pid") if isinstance(record.get("pid"), int) else None,
        "worktree": _clean_str(record.get("worktree")),
        "branch": _clean_str(record.get("branch")),
        "base_sha": _clean_str(record.get("base_sha")),
        "status": shown_status,
        "liveness": state,
        "liveness_detail": reason,
        "started_at": _clean_str(record.get("started_at")),
        "ended_at": _clean_str(record.get("ended_at")),
        "exit_code": record.get("exit_code") if isinstance(record.get("exit_code"), int) else None,
        "last_seen_at": _clean_str(record.get("last_seen_at")),
        "runtime_seconds": runtime,
        "quiet_minutes": quiet,
        "attempt": record.get("attempt") if isinstance(record.get("attempt"), int) else None,
        "parent_run": _clean_str(record.get("parent_run")),
        "skills_declared": [s for s in _as_list(record.get("skills_declared"))
                           if isinstance(s, str)],
        "skills_observed": None,
        "context_declared": declared,
        "context_observed": None,
        "context_observed_note": "Not observed. The registry records declared context; "
                                 "no vendor reports which files the agent actually read.",
        "sandbox_claim": None,
        # Agy observed context (T16), present only for agy runs.
        # skills_observed above stays None: agy proves skills *loaded*,
        # never skills *invoked*, and the two are never merged.
        "agy": _project_agy(agy) if record.get("vendor") == "agy"
        else None,
    }


def _quality_mod():
    try:
        import quality
        return quality
    except Exception:
        return None


def _quality_entry(e, mandatory):
    return {"check": _clean_str(e.get("check")), "kind": _clean_str(e.get("kind")),
            "failure_class": _clean_str(e.get("failure_class")),
            "stage": _clean_str(e.get("stage")), "mandatory": mandatory,
            "state": _clean_str(e.get("state")) or "blocked",
            "reason": _clean_str(e.get("reason")) or ""}


def _quality_review_info(task, check_id):
    best = None
    for rec in _as_list(task.get("quality_reviews")):
        if isinstance(rec, dict) and rec.get("check_id") == check_id:
            best = rec
    return ({"sha": _clean_str(best.get("sha")), "runner": _clean_str(best.get("runner")),
             "run_id": _clean_str(best.get("run_id"))} if best else None)


def _next_step(entry):
    if entry.get("failure_class") == "infrastructure":
        return "restore the runner or fix its input, then retry"
    if entry.get("failure_class") == "integration":
        return "isolate the failing combination before repair"
    state, cid = entry.get("state"), entry.get("check")
    if entry.get("kind") == "review":
        return {"missing": "run review %s" % cid,
                "stale": "re-run review %s on the current revision" % cid}.get(
                    state, "fix findings, then re-run review %s" % cid)
    return {"missing": "run verification %s" % cid,
            "stale": "re-run verification %s" % cid,
            "untrusted": "re-run verification %s via the CLI" % cid}.get(
                state, "repair the code, then re-run verification %s" % cid)


def collect_schedule(graph, repo):
    """Project only scheduling decisions. Commands and raw plan data stay out."""
    cli, quality = _cli(), _quality_mod()
    if not cli or not quality or not repo:
        return None
    import schedule
    resolved = quality.resolve_policy(repo)
    key = resolved.get("hash")
    plan = schedule.build(
        graph, resolved.get("policy"), resolved, "", repo,
        lambda dep, task: cli.blocker_satisfied(graph, dep, task, key),
        repair_errors=cli.repair_errors, max_review_rounds=cli._limit(graph, "max_review_rounds"),
        transition_guard=cli.transition_errors, design_guard=cli.verification_design_gate,
        start_errors=lambda g, t: cli.start_guard_errors(g, t, key))
    fields = ("kind", "check", "failure_class", "waiting_on", "question", "evidence")
    return {"start_wave": plan["start_wave"], "operator": plan["operator"],
            "deferred": list(plan["deferred"]),
            "actions": {e["task"]: [{k: a[k] for k in fields if k in a}
                                    for a in e["actions"]] for e in plan["tasks"]}}


def collect_quality(graph, repo):
    """Read-only quality view built from the gate's own functions.

    Returns None when there is no policy, so the snapshot of a project
    without a policy is unchanged.
    """
    quality = _quality_mod()
    if quality is None or not repo or not isinstance(graph, dict):
        return None
    try:
        resolved = quality.resolve_policy(repo)
        if resolved.get("state") == "absent":
            return None
        policy = resolved.get("policy")
        out = {"policy_hash": _clean_str(resolved.get("hash")),
               "policy_state": resolved.get("state"),
               "candidate_sha": _clean_str(graph.get("candidate_sha")),
               "candidate": None, "tasks": {}, "counts": {"blocked": 0}}
        if resolved.get("state") != "ok" or not isinstance(policy, dict):
            out["policy_errors"] = [str(e) for e in resolved.get("errors") or []][:5]
            return out
        lookup = quality.registry_lookup(repo)
        blocked = 0
        cand_states = []
        for task in _as_list(graph.get("tasks")):
            if not isinstance(task, dict) or not task.get("id"):
                continue
            res = quality.evaluate_checks(graph, policy, resolved, task, repo=repo,
                                          run_lookup=lookup)
            by_id = {c.get("id"): c for c in quality.applicable_checks(graph, policy, task)}
            checks = [_quality_entry(e, True) for e in res["blockers"] if e.get("check")]
            checks += [_quality_entry(e, False) for e in res["advisory"]
                       if e.get("kind") != "finding" and e.get("check")]
            for cid in res["satisfied"]:
                c = by_id.get(cid) or {}
                checks.append(_quality_entry({"check": cid, "kind": c.get("kind"),
                                              "stage": c.get("stage"), "state": "pass"},
                                             bool(c.get("mandatory"))))
            other = [_clean_str(e.get("reason")) for e in res["blockers"] if not e.get("check")]
            for c in checks:
                c["review"] = (_quality_review_info(task, c["check"])
                               if c["kind"] == "review" else None)
                if c["stage"] == "candidate":
                    cand_states.append(c["state"])
            bad = [c for c in checks if c["mandatory"] and c["state"] != "pass"]
            rounds = task.get("review_rounds")
            repair = task.get("repair") if isinstance(task.get("repair"), dict) else {}
            attempts = [a for a in _as_list(repair.get("attempts")) if isinstance(a, dict)]
            priority = quality.review_priority(graph, task, res["blockers"])
            failed = priority["signals"]["failed_verifications"]
            if bad or other:
                first = (bad[0]["check"] + ": " + bad[0]["reason"]) if bad else other[0]
                why = "blocked because %s" % first
                nxt = _next_step(bad[0]) if bad else "resolve the reported blocker"
                if any(b["kind"] == "readiness" for b in res["blockers"]):
                    nxt = "confirm required decisions and artifacts with the operator"
            else:
                why, nxt = "no quality blocker", "none"
            blocked += len(bad) + len(other)
            out["tasks"][task["id"]] = {
                "checks": checks, "other_blockers": other,
                "failed_verifications": failed, "risk": priority,
                "review_rounds": rounds if isinstance(rounds, int) else 0,
                "repair_attempts": len(attempts),
                "summary": why, "next": nxt}
        out["review_order"] = sorted(out["tasks"], key=lambda tid: (-out["tasks"][tid]["risk"]["score"], tid))
        out["counts"] = {"blocked": blocked}
        if cand_states:
            out["candidate"] = {"pass": all(s == "pass" for s in cand_states),
                                "states": sorted(set(cand_states))}
        return out
    except Exception as exc:
        return {"policy_state": "error", "policy_errors": [str(exc)[:200]],
                "tasks": {}, "counts": {"blocked": 0}, "candidate": None,
                "candidate_sha": None}


def _project_task(task, git_info):
    review = task.get("review") if isinstance(task.get("review"), dict) else None
    verifications = []
    for ver in _as_list(task.get("verifications")):
        if not isinstance(ver, dict):
            continue
        # A record is shown as CLI-run only when it passes full
        # cli-run validation in jstack_cli; a claimed cli-run record
        # that fails validation is shown as invalid, never CLI-run.
        cli_mod = _cli()
        if cli_mod is not None:
            kind_label = cli_mod.verification_kind_label(ver)
        elif ver.get("kind") == "cli-run" or ver.get("attested") is False:
            kind_label = "cli-run"
        else:
            kind_label = "attested"
        verifications.append({
            "command": _clean_str(ver.get("command")),
            "result": _clean_str(ver.get("result")),
            "revision": _clean_str(ver.get("revision")),
            "environment": _clean_str(ver.get("environment")),
            "criteria": [c for c in _as_list(ver.get("criteria")) if isinstance(c, str)],
            "attested": kind_label == "attested",
            "kind": kind_label,
            "exit_code": ver.get("exit_code")
            if isinstance(ver.get("exit_code"), int)
            and not isinstance(ver.get("exit_code"), bool) else None,
            "started_at": _clean_str(ver.get("started_at")),
            "ended_at": _clean_str(ver.get("ended_at")),
            "output_sha256": _clean_str(ver.get("output_sha256")),
            "timed_out": ver.get("timed_out") if isinstance(ver.get("timed_out"), bool) else False,
        })
    repair = task.get("repair") if isinstance(task.get("repair"), dict) else None
    repair_proj = None
    if repair:
        attempts = []
        for att in _as_list(repair.get("attempts")):
            if isinstance(att, dict):
                attempts.append({
                    "n": att.get("n") if isinstance(att.get("n"), int) else None,
                    "result": _clean_str(att.get("result")),
                    "started_at": _clean_str(att.get("started_at")),
                    "ended_at": _clean_str(att.get("ended_at")),
                })
        repair_proj = {
            "max_attempts": repair.get("max_attempts")
            if isinstance(repair.get("max_attempts"), int) else None,
            "max_seconds": repair.get("max_seconds")
            if isinstance(repair.get("max_seconds"), (int, float)) else None,
            "attempts": attempts,
        }
    landed = task.get("landed") if isinstance(task.get("landed"), dict) else None
    landed_proj = None
    if landed:
        landed_proj = {
            "tip_sha": _clean_str(landed.get("tip_sha")),
            "landing_sha": _clean_str(landed.get("landing_sha")),
        }
    review_proj = None
    if review:
        review_proj = {
            "sha": _clean_str(review.get("sha")),
            "verdict": _clean_str(review.get("verdict")),
            "reviewer": _clean_str(review.get("reviewer")),
        }
    return {
        "id": _clean_str(task.get("id")),
        "title": _clean_str(task.get("title")),
        "status": _clean_str(task.get("status")),
        "blocked_by": [d for d in _as_list(task.get("blocked_by")) if isinstance(d, str)],
        "scope": [s for s in _as_list(task.get("scope")) if isinstance(s, str)],
        "traces_to": [s for s in _as_list(task.get("traces_to")) if isinstance(s, str)],
        "acceptance_criteria": [s for s in _as_list(task.get("acceptance_criteria"))
                                if isinstance(s, str)],
        "branch": _clean_str(task.get("branch")),
        "base_sha": _clean_str(task.get("base_sha")),
        "tip_sha": _clean_str(task.get("tip_sha")),
        "real_tip": (git_info or {}).get("real_tip"),
        "own_commits": (git_info or {}).get("own_commits"),
        "upstream": (git_info or {}).get("upstream"),
        "upstream_ahead": (git_info or {}).get("upstream_ahead"),
        "upstream_behind": (git_info or {}).get("upstream_behind"),
        "merged": (git_info or {}).get("merged"),
        "merged_reason": (git_info or {}).get("merged_reason"),
        "worktree": _clean_str(task.get("worktree")),
        "review": review_proj,
        "verifications": verifications,
        "landed": landed_proj,
        "repair": repair_proj,
        "gate": _gate_text(task, git_info),
    }


def _gate_text(task, git_info):
    real_tip = _clean_str((git_info or {}).get("real_tip"))
    review = task.get("review") if isinstance(task.get("review"), dict) else {}
    review_sha = _clean_str(review.get("sha"))
    if review_sha and real_tip and review_sha != real_tip:
        return "RED stale review (attested evidence on %s, tip %s)" \
            % (review_sha[:7], real_tip[:7])
    for ver in _as_list(task.get("verifications")):
        if isinstance(ver, dict) and ver.get("result") == "fail" \
                and (not real_tip or ver.get("revision") == real_tip):
            return "RED verification failed"
    if task.get("status") == "review" and not review.get("sha"):
        return "AMBER no review recorded"
    if review_sha and real_tip and review_sha == real_tip \
            and review.get("verdict") == "pass":
        covered = set()
        for ver in _as_list(task.get("verifications")):
            if isinstance(ver, dict) and ver.get("result") == "pass" \
                    and ver.get("revision") == real_tip:
                covered.update(ver.get("criteria") or [])
        if set(task.get("acceptance_criteria") or []) <= covered \
                and task.get("acceptance_criteria"):
            return "ok evidence covers the tip"
    return "unknown - not run by the cockpit"


def _lamp(lamp_id, level, label, detail):
    return {"id": lamp_id, "level": level, "label": label, "detail": detail}


def _plan_failed(snapshot):
    """True when the snapshot carries a plan-load failure."""
    if snapshot.get("plan_error"):
        return True
    sources = snapshot.get("sources") or {}
    plan_source = sources.get("plan") if isinstance(sources, dict) else None
    return bool(isinstance(plan_source, dict) and plan_source.get("error"))


def _git_available(snapshot):
    """Git availability for the lamps.

    Snapshots built by ``_build_snapshot`` carry an explicit
    ``git_available`` flag. The fallback keeps hand-built snapshots
    (older tests and proof scripts) behaving as before: a git source
    error means unavailable, anything else means available.
    """
    if "git_available" in snapshot:
        return bool(snapshot.get("git_available"))
    if snapshot.get("git_error"):
        return False
    sources = snapshot.get("sources") or {}
    git_source = sources.get("git") if isinstance(sources, dict) else None
    if isinstance(git_source, dict) and git_source.get("error"):
        return False
    return True


def warning_lights(snapshot):
    """The v1 lamps (quota lamps only for vendors in use).
    Levels: green, amber, red, unknown.

    Rules follow round 2 section 6 exactly, with R4's quota cache
    behind the collectors. Unknown is grey, never green and never a
    fabricated zero: a plan-load failure makes the graph lamp red
    and the plan-derived lamps unknown, and missing git makes the
    restart, review and worktrees lamps unknown instead of green.
    """
    snapshot = snapshot or {}
    tasks = snapshot.get("tasks") or []
    by_id = {t.get("id"): t for t in tasks if isinstance(t, dict)}
    lamps = []
    plan_failed = _plan_failed(snapshot)
    git_ok = _git_available(snapshot) and not plan_failed

    errors = snapshot.get("validation_errors") or []
    if snapshot.get("broken_entry"):
        # A malformed registry entry identifies no plan at all: its
        # graph lamp is unknown, matching its UNKNOWN overview card.
        lamps.append(_lamp("graph", "unknown", "Graph",
                           "broken project entry: %s"
                           % (snapshot.get("plan_error") or "malformed")))
    elif plan_failed:
        detail = snapshot.get("plan_error") or "plan could not be loaded"
        lamps.append(_lamp("graph", "red", "Graph",
                           "plan load failed: %s" % detail))
    else:
        lamps.append(_lamp(
            "graph", "red" if errors else "green", "Graph",
            "; ".join(str(e) for e in errors[:3]) if errors else "validate without errors"))

    restarts = (snapshot.get("warnings") or {}).get("restart") or []
    if restarts:
        lamps.append(_lamp("restart", "red", "Restart",
                           "; ".join(restarts[:2])))
    elif not git_ok:
        lamps.append(_lamp("restart", "unknown", "Restart",
                           "git state unknown - restart warnings cannot be checked"))
    else:
        lamps.append(_lamp("restart", "green", "Restart",
                           "no restart warnings"))

    stale, missing_review = [], []
    for task in tasks:
        review = task.get("review") or {}
        if review.get("sha") and task.get("real_tip") \
                and review["sha"] != task["real_tip"]:
            stale.append(task.get("id"))
        if task.get("status") == "review" and not review.get("sha"):
            missing_review.append(task.get("id"))
    unverifiable = [t.get("id") for t in tasks
                    if (t.get("review") or {}).get("sha") and not t.get("real_tip")]
    if stale:
        lamps.append(_lamp("review", "red", "Review freshness",
                           "stale review on %s" % ", ".join(str(s) for s in stale)))
    elif missing_review:
        lamps.append(_lamp("review", "amber", "Review freshness",
                           "no review recorded for %s" % ", ".join(str(s) for s in missing_review)))
    elif not git_ok or unverifiable:
        lamps.append(_lamp("review", "unknown", "Review freshness",
                           "branch tips unknown - review freshness cannot be checked"
                           if not git_ok else
                           "review SHA cannot be compared with a tip on %s"
                           % ", ".join(str(s) for s in unverifiable)))
    else:
        lamps.append(_lamp("review", "green", "Review freshness",
                           "review SHA matches branch tip where recorded"))

    runs = snapshot.get("runs") or []
    live_by_task = {}
    unknown_pid = []
    for run in runs:
        if run.get("liveness") == "live":
            live_by_task.setdefault(run.get("task"), []).append(run)
        elif run.get("liveness") == "unknown" and run.get("status") in ("starting", "running", "lost"):
            unknown_pid.append(run.get("run_id"))
    agent_red, agent_unknown = [], []
    for task in tasks:
        if task.get("status") == "in_progress":
            live = live_by_task.get(task.get("id")) or []
            if len(live) == 0:
                if any(r.get("task") == task.get("id") and r.get("liveness") == "unknown"
                       for r in runs):
                    agent_unknown.append(task.get("id"))
                else:
                    agent_red.append(task.get("id"))
            elif len(live) > 1:
                agent_red.append(task.get("id"))
    if plan_failed:
        lamps.append(_lamp("agents", "unknown", "Agents",
                           "agent state unknown - plan could not be loaded"))
    elif agent_red:
        lamps.append(_lamp("agents", "red", "Agents",
                           "in_progress without exactly one live run: %s"
                           % ", ".join(str(s) for s in agent_red)))
    elif agent_unknown or unknown_pid:
        lamps.append(_lamp("agents", "amber", "Agents",
                           "pid state unknown for %s (not assumed dead)"
                           % ", ".join(str(s) for s in (agent_unknown
                                                         or unknown_pid)[:3])))
    elif not runs:
        lamps.append(_lamp("agents", "unknown", "Agents",
                           "no registered runs - liveness unknown, not ok"))
    else:
        lamps.append(_lamp("agents", "green", "Agents",
                           "%d live run(s) for %d in-progress task(s)"
                           % (sum(len(v) for v in live_by_task.values()),
                              sum(1 for t in tasks if t.get("status") == "in_progress"))))

    quiet = [r.get("run_id") for r in runs
             if r.get("liveness") == "live"
             and isinstance(r.get("quiet_minutes"), (int, float))
             and r["quiet_minutes"] > QUIET_MINUTES]
    if quiet:
        lamps.append(_lamp("quiet", "amber", "Quiet agent",
                           "no new tip or change for over %d minutes (heuristic): %s"
                           % (QUIET_MINUTES, ", ".join(str(q) for q in quiet[:3]))))
    elif any(r.get("liveness") == "live" for r in runs):
        lamps.append(_lamp("quiet", "green", "Quiet agent",
                           "activity within %d minutes (heuristic)" % QUIET_MINUTES))
    else:
        lamps.append(_lamp("quiet", "unknown", "Quiet agent",
                           "no live runs - quiet state unknown"))

    dirty_other = []
    for wt in snapshot.get("worktrees") or []:
        if not wt.get("uncommitted"):
            continue
        owner = by_id.get(wt.get("task"))
        if owner is None:
            # A dirty worktree with no owning task still counts.
            dirty_other.append(wt.get("path"))
        elif owner.get("status") not in ("in_progress", "repairing"):
            dirty_other.append(wt.get("path"))
    if dirty_other:
        lamps.append(_lamp(
            "worktrees", "amber", "Worktrees",
            "uncommitted changes outside active work: %s" % ", ".join(str(d) for d in dirty_other[:2])))
    elif not git_ok:
        lamps.append(_lamp(
            "worktrees", "unknown", "Worktrees",
            "worktree state unknown - git unavailable"))
    else:
        lamps.append(_lamp("worktrees", "green", "Worktrees",
                           "clean outside active work"))

    hb = snapshot.get("heartbeat") or {}
    if not hb.get("installed"):
        lamps.append(_lamp("autopilot", "unknown", "Autopilot",
                           "no heartbeat installed - state unknown, not safely off"))
    elif hb.get("expired") or hb.get("scheduler_loaded") is False:
        bits = []
        if hb.get("expired"):
            bits.append("effective expiry passed (%s)" % hb.get("effective_until"))
        if hb.get("scheduler_loaded") is False:
            bits.append("not loaded in scheduler")
        lamps.append(_lamp("autopilot", "red", "Autopilot", "; ".join(bits)))
    elif hb.get("scheduler_loaded") is None:
        lamps.append(_lamp("autopilot", "unknown", "Autopilot",
                           "scheduler state unknown"))
    else:
        lamps.append(_lamp("autopilot", "green", "Autopilot",
                           "heartbeat loaded; effective expiry %s (heartbeat expiry, not mandate)"
                           % hb.get("effective_until")))

    open_q = [q.get("id") for q in snapshot.get("questions") or []
              if not q.get("answered")]
    if open_q:
        lamps.append(_lamp(
            "questions", "amber", "Questions",
            "%d unanswered question(s) block work: %s"
            % (len(open_q), ", ".join(str(q) for q in open_q[:3]))))
    elif plan_failed:
        lamps.append(_lamp("questions", "unknown", "Questions",
                           "questions unknown - plan could not be loaded"))
    else:
        lamps.append(_lamp("questions", "green", "Questions",
                           "no unanswered questions"))

    quota = snapshot.get("quota") or {}
    # Quota lamps exist only for vendors in use: a subscription lamp for
    # an account nobody is running is noise, and API-billed vendors have
    # no quota to lamp (cost is their meter, shown in the quota panel).
    # Strict: with no runs in use there is no quota lamp at all.
    used_vendors = {str(r.get("vendor") or "").lower()
                    for r in runs if isinstance(r, dict)}
    muse = quota.get("muse") or {}
    if "muse" not in used_vendors:
        pass
    elif muse.get("status") != "ok":
        lamps.append(_lamp("muse_quota", "unknown", "Muse quota",
                           "collection failed - unknown, not zero"))
    else:
        # Round-2 choice for Minor 5: the 80/95 percent thresholds
        # apply to the weekly window only, as round2 section 6 sets
        # them. The shorter window is still shown on its gauge, but
        # it does not move this lamp; a missing weekly value is
        # unknown, not a fallback to the window.
        weekly = muse.get("weekly_used_percent")
        if not isinstance(weekly, (int, float)) or isinstance(weekly, bool):
            lamps.append(_lamp("muse_quota", "unknown", "Muse quota",
                               "weekly percentage not reported - unknown"))
        elif weekly >= 95:
            lamps.append(_lamp("muse_quota", "red", "Muse quota",
                               "%.0f%% of the weekly window used (red at 95%%)" % weekly))
        elif weekly >= 80:
            lamps.append(_lamp("muse_quota", "amber", "Muse quota",
                               "%.0f%% of the weekly window used (amber at 80%%)" % weekly))
        else:
            lamps.append(_lamp("muse_quota", "green", "Muse quota",
                               "%.0f%% of the weekly window used" % weekly))

    agy = quota.get("agy") or {}
    if "agy" not in used_vendors:
        pass
    elif agy.get("status") != "ok" or agy.get("min_remaining_fraction") is None:
        lamps.append(_lamp("agy_quota", "unknown", "Agy quota",
                           "collection failed - unknown, not zero"))
    else:
        frac = agy["min_remaining_fraction"]
        if frac <= 0:
            lamps.append(_lamp("agy_quota", "red", "Agy quota",
                               "a group has zero remaining fraction"))
        elif frac < 0.10:
            lamps.append(_lamp("agy_quota", "amber", "Agy quota",
                               "under 10 percent remaining in a group"))
        else:
            lamps.append(_lamp("agy_quota", "green", "Agy quota",
                               "%.0f percent remaining in the tightest group" % (frac * 100)))

    mandate = snapshot.get("mandate") or {}
    # Real since T6, but only a snapshot that carries a *validated*
    # mandate (`valid` true, built by _mandate_snapshot from
    # jstack_cli.mandate_info) can move this lamp. A bare mandate
    # object or a lone `mandate_until` string stays grey unknown:
    # its value was never validated against the graph shape.
    hb_effective = (snapshot.get("heartbeat") or {}).get("effective_until")
    hb_text = ("heartbeat expiry %s is separate" % hb_effective if hb_effective
               else "heartbeat expiry, if any, is separate")
    if mandate.get("valid") is not True:
        if mandate.get("present") or mandate.get("graph_object_present"):
            detail = ("mandate object invalid or unvalidated - unknown; %s, "
                      "not as the mandate" % hb_text)
        else:
            detail = ("no machine-readable mandate in graph - unknown (grey); "
                      "%s, not as the mandate" % hb_text)
        lamps.append(_lamp("mandate", "unknown", "Mandate", detail))
    else:
        until_dt = _parse_iso(mandate.get("until") or mandate.get("mandate_until"))
        if until_dt is None:
            lamps.append(_lamp("mandate", "unknown", "Mandate",
                               "mandate until unparseable - unknown; %s" % hb_text))
        else:
            until_text = mandate.get("until") or mandate.get("mandate_until")
            remaining = (until_dt - _resolve_now(snapshot.get("generated_at"))).total_seconds()
            if remaining <= 0 or mandate.get("expired"):
                lamps.append(_lamp(
                    "mandate", "red", "Mandate",
                    "MANDATE EXPIRED at %s (mandate end); %s" % (until_text, hb_text)))
            elif remaining <= 24 * 3600 or mandate.get("near_expiry"):
                lamps.append(_lamp(
                    "mandate", "amber", "Mandate",
                    "warning: mandate near expiry, ends at %s (mandate end); %s"
                    % (until_text, hb_text)))
            else:
                lamps.append(_lamp(
                    "mandate", "green", "Mandate",
                    "mandate valid until %s; delivery_boundary %s; "
                    "advance_allowed %s (mandate end); %s"
                    % (until_text, mandate.get("delivery_boundary") or "not stated",
                       mandate.get("advance_allowed"), hb_text)))
    return lamps


def _blockers(snapshot_tasks, snapshot):
    by_id = {t.get("id"): t for t in snapshot_tasks}
    graph_questions = snapshot.get("questions") or []
    answered = {q.get("id"): bool(q.get("answered")) for q in graph_questions}
    out, n = [], 0
    for task in snapshot_tasks:
        unmet = []
        for dep in task.get("blocked_by") or []:
            if dep in answered:
                if not answered[dep]:
                    unmet.append(dep)
            elif dep in by_id:
                if by_id[dep].get("status") not in ("integrated", "verified", "done"):
                    unmet.append(dep)
        if unmet and task.get("status") in ("blocked", "ready", "pending"):
            n += 1
            out.append({
                "id": "B%d" % n, "level": "amber", "task": task.get("id"),
                "title": "%s waits on %s" % (task.get("id"), ", ".join(unmet)),
                "detail": "blockers not satisfied in the plan graph",
            })
        review = task.get("review") or {}
        if review.get("sha") and task.get("real_tip") \
                and review["sha"] != task["real_tip"]:
            n += 1
            out.append({
                "id": "B%d" % n, "level": "red", "task": task.get("id"),
                "title": "Stale review on %s" % task.get("id"),
                "detail": "reviewed %s, branch tip %s - attested evidence does not cover the tip"
                          % (_short(review.get("sha")) or "unknown",
                             _short(task.get("real_tip")) or "unknown"),
            })
    return out


def _timeline(runs, heartbeat):
    events = []
    for run in runs:
        if run.get("started_at"):
            events.append({"at": run["started_at"], "kind": "info",
                           "text": "run %s started (%s, %s)"
                                   % (run.get("run_id"), run.get("role"), run.get("vendor"))})
        if run.get("ended_at"):
            events.append({"at": run["ended_at"],
                           "kind": "ok" if run.get("exit_code") == 0 else "red",
                           "text": "run %s ended with status %s"
                                   % (run.get("run_id"), run.get("status"))})
    for tick in (heartbeat or {}).get("recent_ticks") or []:
        if tick.get("at"):
            bad = isinstance(tick.get("exit"), int) and tick["exit"] != 0
            events.append({"at": tick["at"], "kind": "red" if bad else "info",
                           "text": "heartbeat tick outcome=%s exit=%s sha=%s mode=%s"
                                   % (tick.get("outcome", "?"), tick.get("exit", "?"),
                                      tick.get("sha", "?"), tick.get("mode", "?"))})
    events.sort(key=lambda e: e["at"])
    return events[-30:]


# --------------------------------------------------------------------------
# Tiered cached collector (R4)
# --------------------------------------------------------------------------

class Collector:
    """Build snapshots with per-source caching under one lock.

    Plan, registry and heartbeat files are re-read only when their
    signature (mtime, size) changes. Git is collected at most every
    ``git_ttl`` seconds, or on manual refresh. Quota is collected at
    most every ``quota_ttl`` seconds. All external commands run
    sequentially (never a parallel git burst) and carry timeouts.
    The age of each source is exposed in every snapshot.
    """

    def __init__(self, plan, repo=None, runs_dir=None, home=None,
                 runner=None, now=None, git_ttl=GIT_TTL_SECONDS,
                 quota_ttl=QUOTA_TTL_SECONDS, pid_alive=None,
                 quota_cache=None, quota_lock=None, git_lock=None,
                 agy_dir=None, poll_seconds=POLL_SECONDS):
        self.poll_seconds = validate_poll_seconds(poll_seconds)
        self.plan_path = os.path.abspath(plan) if plan else None
        # Resolve the repo and the runs directory exactly once, here,
        # through the injectable runner (nice + timeout in the default
        # runner). Resolving per poll would spawn a real git
        # subprocess outside the runner on every snapshot.
        self.runner = runner or default_runner
        self.repo = repo if repo else self._resolve_repo()
        self.runs_dir = runs_dir if runs_dir else self._resolve_runs_dir()
        self.home = home or os.path.expanduser("~")
        self.runner = runner or default_runner
        self.now = now
        self.git_ttl = git_ttl
        self.quota_ttl = quota_ttl
        self.pid_alive = pid_alive
        self._lock = threading.Lock()
        self._plan_cache = {"sig": None, "graph": None, "error": None,
                            "fetched_at": None}
        self._runs_cache = {"sig": None, "records": [], "corrupt": 0,
                            "error": None, "fetched_at": None}
        self._hb_cache = {"sig": None, "data": None, "fetched_at": None}
        self._git_cache = {"data": None, "fetched_at": None, "error": None}
        # Multi-project servers share one quota cache (quota is per
        # account, fetched once for all projects) and one git lock (git
        # never runs in parallel bursts across projects).
        self._quota_cache = quota_cache if quota_cache is not None else \
            {"data": None, "fetched_at": None}
        self._quota_lock = quota_lock
        self._git_lock = git_lock
        # Agy observed context (T16): directory override (env/default
        # resolution lives in agy_adapter) plus a per-conversation
        # cache keyed by file signature, so polls never re-parse an
        # unchanged conversation database.
        self.agy_dir = agy_dir
        self._agy_cache = {}
        self._agy_fetched_at = None

    # -- one-time resolution (through the runner, never per poll) ---------

    def _resolve_repo(self):
        """`git rev-parse --show-toplevel` from the plan directory."""
        if not self.plan_path:
            return None
        base = os.path.dirname(self.plan_path) or "."
        rc, out = _run_cmd(self.runner,
                           ["git", "-C", base, "rev-parse", "--show-toplevel"],
                           timeout=GIT_TIMEOUT_SECONDS)
        return out.strip() if rc == 0 and out.strip() else None

    def _resolve_runs_dir(self):
        """`<git-common-dir>/jstack/runs`, mirroring runs.runs_dir_for
        but through the injectable runner instead of a raw subprocess."""
        if not self.repo:
            return None
        rc, out = _run_cmd(self.runner,
                           ["git", "-C", self.repo, "rev-parse",
                            "--git-common-dir"],
                           timeout=GIT_TIMEOUT_SECONDS)
        path = out.strip() if rc == 0 else ""
        if not path:
            return None
        common = path if os.path.isabs(path) else os.path.join(self.repo, path)
        return os.path.join(os.path.realpath(common), "jstack", "runs")

    # -- source loaders (called under lock) --------------------------------

    def _load_plan(self, moment):
        cache = self._plan_cache
        sig = _file_sig(self.plan_path) if self.plan_path else None
        if sig is not None and sig == cache["sig"] and cache["graph"] is not None:
            return cache["graph"], cache["error"]
        graph, error = None, None
        if not self.plan_path:
            error = "no plan path"
        elif sig is None:
            error = "plan not readable: %s" % self.plan_path
        else:
            cli = _cli()
            try:
                if cli is not None:
                    _text, graph = cli.load_plan(self.plan_path)
                else:
                    with open(self.plan_path, encoding="utf-8") as handle:
                        text = handle.read()
                    match = re.search(r"```jstack-graph[ \t]*\n(.*?)```", text, re.DOTALL)
                    graph = json.loads(match.group(1)) if match else None
                    if graph is None:
                        error = "no jstack-graph block in plan"
            except Exception as exc:
                error = "plan load failed: %s" % exc
                graph = None
        cache.update({"sig": sig, "graph": graph, "error": error,
                      "fetched_at": moment})
        return graph, error

    def _load_runs(self, moment):
        cache = self._runs_cache
        directory = self.runs_dir
        sig = _dir_sig(directory) if directory else None
        if sig == cache["sig"] and cache["fetched_at"] is not None \
                and cache.get("directory") == directory:
            return cache["records"], cache["corrupt"], cache["error"]
        records, corrupt, error = [], 0, None
        if directory:
            try:
                import runs as runs_mod
                records, corrupt = runs_mod.read_runs(directory)
            except Exception as exc:
                error = "registry read failed: %s" % exc
        cache.update({"sig": sig, "records": records, "corrupt": corrupt,
                      "error": error, "fetched_at": moment, "directory": directory})
        return records, corrupt, error

    def _load_heartbeat(self, graph, repo, moment):
        cache = self._hb_cache
        state = None
        if repo:
            state = os.path.join(self.home, ".local", "share", "jstack",
                                 "heartbeat", _slug_for(repo))
        sig = None
        if state:
            sig = (_file_sig(os.path.join(state, "heartbeat.json")),
                   _file_sig(os.path.join(state, "heartbeat.log")),
                   _file_sig(os.path.join(state, "last-run.out")),
                   _dir_sig(os.path.join(state, "session.lock")),
                   _dir_sig(os.path.join(state, "run.lock")))
        if sig == cache["sig"] and cache["data"] is not None:
            # Files unchanged, but expiry and session freshness are
            # time-derived: recompute them from the cached raw fields
            # so an expired heartbeat does not freeze as green.
            data = copy.deepcopy(cache["data"])
            data.update(_heartbeat_time_fields(
                cache.get("raw") or {}, moment, pid_alive=self.pid_alive))
            return data
        fresh = collect_heartbeat(graph or {}, repo, home=self.home,
                                  runner=self.runner, now=moment,
                                  pid_alive=self.pid_alive)
        raw = fresh.pop("_hb_raw", None) or {}
        cache.update({"sig": sig, "data": fresh, "raw": raw,
                      "fetched_at": moment})
        return fresh

    def _load_git(self, graph, repo, moment, refresh):
        cache = self._git_cache
        fresh = cache["data"] is not None and cache["fetched_at"] is not None \
            and (moment - cache["fetched_at"]).total_seconds() < self.git_ttl
        if fresh and not refresh:
            return cache["data"], None
        if self._git_lock is not None:
            with self._git_lock:
                return self._load_git_locked(graph, repo, moment, refresh)
        return self._load_git_locked(graph, repo, moment, refresh)

    def _load_git_locked(self, graph, repo, moment, refresh=False):
        cache = self._git_cache
        # Re-check under the shared lock: another thread may have
        # collected this project's git while we waited.
        fresh = cache["data"] is not None and cache["fetched_at"] is not None \
            and (moment - cache["fetched_at"]).total_seconds() < self.git_ttl
        if fresh and not refresh:
            return cache["data"], cache.get("error")
        data = collect_git(graph or {}, repo, runner=self.runner, now=moment)
        error = data.get("error") if isinstance(data, dict) else None
        cache.update({"data": data, "fetched_at": moment, "error": error})
        return data, error

    def _load_quota(self, moment):
        if self._quota_lock is not None:
            with self._quota_lock:
                return self._load_quota_locked(moment)
        return self._load_quota_locked(moment)

    def _load_quota_locked(self, moment):
        cache = self._quota_cache
        fresh = cache["data"] is not None and cache["fetched_at"] is not None \
            and (moment - cache["fetched_at"]).total_seconds() < self.quota_ttl
        if fresh:
            return cache["data"]
        data = collect_quota(runner=self.runner, now=moment)
        cache.update({"data": data, "fetched_at": moment})
        return data

    def _load_agy(self, records, moment, refresh=False):
        """Observations for agy runs, keyed by run_id. Never raises.

        Cached per (session id, file) by (mtime_ns, size) signature:
        an unchanged conversation file is not re-parsed on a poll;
        a manual refresh re-parses. A missing adapter, file or
        session id yields the all-unknown observation. Called under
        the collector lock.
        """
        out = {}
        mod = _agy_mod()
        for record in records or []:
            if not isinstance(record, dict) or record.get("vendor") != "agy":
                continue
            run_id = record.get("run_id")
            if not isinstance(run_id, str):
                continue
            if mod is None:
                out[run_id] = _unknown_agy("agy adapter unavailable")
                continue
            try:
                sid = record.get("vendor_session_id")
                if not isinstance(sid, str) or not sid:
                    out[run_id] = _unknown_agy(
                        "no usable vendor session id")
                    continue
                # Negative results are cached for one git TTL so a
                # missing conversation does not re-walk the agy
                # directory on every poll; a refresh retries.
                neg_key = (sid, self.agy_dir or "", "__missing__")
                neg = self._agy_cache.get(neg_key)
                if (neg is not None and not refresh
                        and neg.get("fetched_at") is not None):
                    try:
                        age = (moment - neg["fetched_at"]).total_seconds()
                    except Exception:
                        age = GIT_TTL_SECONDS
                    if 0 <= age < GIT_TTL_SECONDS:
                        out[run_id] = neg["obs"]
                        continue
                # Cache the resolved path per run so a poll never
                # re-walks or re-opens candidate DBs (inner-id scan).
                # Only a manual refresh or a vanished file re-finds.
                path_key = (sid, self.agy_dir or "", "__path__")
                path_entry = self._agy_cache.get(path_key)
                path = None
                if path_entry is not None and not refresh:
                    cached_path = path_entry.get("path")
                    if mod.conversation_sig(cached_path) is not None:
                        path = cached_path
                if path is None:
                    path = mod.find_conversation(
                        sid, agy_dir=self.agy_dir, home=self.home)
                if path is None:
                    obs = _unknown_agy("conversation file not found")
                    self._agy_cache[neg_key] = {"obs": obs,
                                                "fetched_at": moment}
                    self._agy_cache.pop(path_key, None)
                    out[run_id] = obs
                    continue
                self._agy_cache[path_key] = {"path": path,
                                             "fetched_at": moment}
                self._agy_cache.pop(neg_key, None)
                sig = mod.conversation_sig(path)
                key = (sid, path)
                cached = self._agy_cache.get(key)
                if (cached is not None and not refresh
                        and cached.get("sig") == sig and sig is not None):
                    out[run_id] = cached["obs"]
                    continue
                obs = mod.read_conversation(path, expect_id=sid)
                self._agy_cache[key] = {"sig": sig, "obs": obs,
                                        "fetched_at": moment}
                self._agy_fetched_at = moment
                out[run_id] = obs
            except Exception:
                out[run_id] = _unknown_agy("parse failed")
        return out

    # -- snapshot -----------------------------------------------------------

    def snapshot(self, refresh=False):
        """Build one JSON-safe snapshot dict. Writes nothing."""
        with self._lock:
            moment = _resolve_now(self.now)
            graph, plan_error = self._load_plan(moment)
            repo = self.repo
            records, corrupt, runs_error = self._load_runs(moment)
            git, git_error = self._load_git(graph, repo, moment, refresh)
            heartbeat = self._load_heartbeat(graph, repo, moment)
            quota = self._load_quota(moment)
            agy = self._load_agy(records, moment, refresh=bool(refresh))
            return _build_snapshot(
                plan_path=self.plan_path, repo=repo, graph=graph,
                plan_error=plan_error, records=records, corrupt=corrupt,
                runs_error=runs_error, git=git, git_error=git_error,
                heartbeat=heartbeat, quota=quota, moment=moment,
                collector=self, refresh=bool(refresh), agy=agy)

    def source_ages(self, moment):
        def entry(cache, error=None):
            fetched = cache.get("fetched_at")
            age = None
            if fetched is not None:
                age = max(0, int((moment - fetched).total_seconds()))
            return {"age_seconds": age, "updated_at": _iso(fetched),
                    "error": error}
        return {
            "plan": entry(self._plan_cache, self._plan_cache.get("error")),
            "registry": entry(self._runs_cache, self._runs_cache.get("error")),
            "heartbeat": entry(self._hb_cache),
            "git": entry(self._git_cache, self._git_cache.get("error")),
            "quota": entry(self._quota_cache),
            "agy": entry({"fetched_at": self._agy_fetched_at}),
        }


def _mandate_snapshot(graph, moment):
    """Snapshot mandate section from the validated graph mandate (T6).

    Absent stays grey unknown; a present but invalid object stays
    unknown with its validation errors named. The mandate end is
    never filled from the heartbeat record, and plan text such as
    `delivery_boundary` is carried as data for the page's escaper.
    """
    cli = _cli()
    raw = graph.get("mandate") if isinstance(graph, dict) else None
    present = isinstance(graph, dict) and "mandate" in graph
    if cli is not None and hasattr(cli, "mandate_info"):
        info = cli.mandate_info(graph, moment)
    else:
        info = {"valid": False, "state": "invalid" if present else "absent",
                "errors": ["jstack_cli mandate validation unavailable"],
                "until": None, "delivery_boundary": None,
                "advance_allowed": None, "seconds_remaining": None,
                "expired": False, "near_expiry": False}
    valid = bool(info.get("valid"))
    until = _clean_str(info.get("until"))
    boundary = _clean_str(info.get("delivery_boundary"))
    advance = info.get("advance_allowed") if isinstance(
        info.get("advance_allowed"), bool) else None
    if not present:
        note = ("no machine-readable mandate in graph (grey unknown); "
                "the heartbeat expiry shown separately is not the mandate")
    elif not valid:
        note = ("mandate object invalid: %s; heartbeat expiry, if any, is "
                "separate and is not the mandate"
                % "; ".join(str(e) for e in info.get("errors") or ["unvalidated"]))
    elif info.get("state") == "expired":
        note = ("MANDATE EXPIRED at %s (mandate end); heartbeat expiry, if "
                "any, is separate" % until)
    elif info.get("state") == "near_expiry":
        note = ("mandate near expiry: ends at %s within 24 hours (mandate "
                "end); heartbeat expiry is separate" % until)
    else:
        note = ("mandate until %s; heartbeat expiry, if any, is separate "
                "and is not the mandate end" % until)
    return {
        "present": present,
        "valid": valid,
        "machine_readable": valid,
        "graph_object_present": bool(isinstance(raw, dict) and raw),
        "state": "absent" if not present else info.get("state") or "invalid",
        "until": until,
        "mandate_until": until,
        "delivery_boundary": boundary,
        "advance_allowed": advance,
        "expired": bool(info.get("expired")),
        "near_expiry": bool(info.get("near_expiry")),
        "seconds_remaining": info.get("seconds_remaining"),
        "errors": [str(e) for e in info.get("errors") or []],
        "note": note,
    }


def _build_snapshot(plan_path, repo, graph, plan_error, records, corrupt,
                    runs_error, git, git_error, heartbeat, quota, moment,
                    collector, refresh, agy=None):
    graph = graph if isinstance(graph, dict) else {"tasks": []}
    cli = _cli()
    errors = []
    if plan_error:
        errors.append(plan_error)
    validation = []
    if cli is not None and graph.get("tasks") is not None:
        try:
            validation = list(cli.validate(graph))
        except Exception as exc:
            validation = ["validate failed: %s" % exc]
    size_warns, round_warns = [], []
    if cli is not None:
        try:
            size_warns = list(cli.size_warnings(graph))
            round_warns = list(cli.review_round_warnings(graph))
        except Exception:
            size_warns, round_warns = [], []
    restart_warns = _restart_warnings(graph, git, repo)
    head_times = {}
    for wt in (git or {}).get("worktrees") or []:
        parsed = _parse_iso(wt.get("head_time"))
        if parsed and wt.get("path"):
            head_times[wt["path"]] = parsed
    pid_alive = getattr(collector, "pid_alive", None) if collector else None
    runs_proj = [_project_run(r, moment, pid_alive=pid_alive,
                              head_times=head_times,
                              agy=(agy or {}).get(r.get("run_id"))
                              if isinstance(r, dict) else None)
                 for r in records or []]
    git_tasks = (git or {}).get("tasks") or {}
    tasks_proj = []
    for task in _as_list(graph.get("tasks")):
        if isinstance(task, dict) and task.get("id"):
            tasks_proj.append(_project_task(task, git_tasks.get(task["id"])))
    questions = []
    for q in _as_list(graph.get("questions")):
        if isinstance(q, dict) and q.get("id"):
            questions.append({
                "id": q["id"],
                "answered": bool(q.get("answered")),
                "text": _clean_str(q.get("text") or q.get("question")),
            })
    reserved = []
    for item in _as_list(graph.get("reserved")):
        if isinstance(item, dict):
            reserved.append({
                "id": _clean_str(item.get("id")),
                "task": _clean_str(item.get("task")),
                "title": _clean_str(item.get("title")),
                "sha": _clean_str(item.get("sha")),
                "proposed_command": _clean_str(item.get("proposed_command")),
                "note": _clean_str(item.get("note")),
            })
    snapshot = {
        "v": 1,
        "generated_at": _iso(moment),
        "read_only": True,
        "poll_seconds": (collector.poll_seconds if collector is not None
                         and getattr(collector, "poll_seconds", None) is not None
                         else POLL_SECONDS),
        "git_ttl_seconds": collector.git_ttl if collector else GIT_TTL_SECONDS,
        "quota_ttl_seconds": collector.quota_ttl if collector else QUOTA_TTL_SECONDS,
        "refreshed": bool(refresh),
        "project": {
            "name": os.path.basename(os.path.dirname(plan_path or "")) or "unknown",
            "plan_path": plan_path,
            "repo": repo,
            "repo_head": (git or {}).get("repo_head"),
            "repo_head_short": _short((git or {}).get("repo_head")),
            "integration_branch": _integration_branch(graph),
            "delivery_branch": _delivery_branch(graph),
            "candidate_sha": _clean_str(graph.get("candidate_sha")),
            "candidate_sha_short": _short(_clean_str(graph.get("candidate_sha"))),
        },
        "plan_error": plan_error,
        "git_available": bool((git or {}).get("available")),
        "git_error": git_error,
        "mandate": _mandate_snapshot(graph, moment),
        "validation_errors": validation,
        "warnings": {"size": size_warns, "review_rounds": round_warns,
                     "restart": restart_warns},
        "frontier": _frontier(graph, repo),
        "tasks": tasks_proj,
        "runs": runs_proj,
        "runs_corrupt": corrupt,
        "worktrees": (git or {}).get("worktrees") or [],
        "heartbeat": heartbeat,
        "quota_shared_note": "quota is per account, not per project; it is never a per-agent cost",
        "quota": quota,
        "questions": questions,
        "reserved": reserved,
        "blockers": [],
        "timeline": _timeline(runs_proj, heartbeat),
        "errors": errors + ([runs_error] if runs_error else [])
                  + ([git_error] if git_error and git_error != "no git repo" else []),
        "sources": collector.source_ages(moment) if collector else {},
    }
    if not validation and not plan_error:
        try:
            snapshot["schedule"] = collect_schedule(graph, repo)
        except Exception:
            snapshot["schedule"] = None
    quality_view = collect_quality(graph, repo)
    if quality_view is not None:
        snapshot["quality"] = quality_view
    snapshot["blockers"] = _blockers(tasks_proj, snapshot)
    snapshot["lamps"] = warning_lights(snapshot)
    return snapshot


def collect_snapshot(plan, repo=None, runs_dir=None, runner=None, now=None,
                     home=None, pid_alive=None, refresh=False, collector=None,
                     agy_dir=None, poll_seconds=POLL_SECONDS):
    """Build a full snapshot without writing anything.

    With no existing collector, a fresh one is used (so every source
    is read once). Pass ``collector`` (or use ``Collector`` directly)
    for the tiered cache across polls.
    """
    if collector is None:
        collector = Collector(plan, repo=repo, runs_dir=runs_dir, home=home,
                              runner=runner, now=now, pid_alive=pid_alive,
                              agy_dir=agy_dir, poll_seconds=poll_seconds)
    return collector.snapshot(refresh=refresh)


# --------------------------------------------------------------------------
# Machine-wide collector (T3): one server, every registered project
# --------------------------------------------------------------------------

_LEVEL_RANK = {"green": 0, "ok": 0, "unknown": 1, "amber": 2, "red": 3}
_LEVEL_WORD = {"green": "OK", "ok": "OK", "unknown": "UNKNOWN",
               "amber": "AMBER", "red": "RED"}


def worst_lamp(lamps):
    """(level, word) of the worst lamp: red over amber over unknown
    over green. An empty lamp list is unknown, never green."""
    worst = None
    for lamp in lamps or []:
        level = (lamp or {}).get("level")
        if level in _LEVEL_RANK and (worst is None
                                     or _LEVEL_RANK[level] > _LEVEL_RANK[worst]):
            worst = level
    if worst is None:
        return "unknown", "UNKNOWN"
    if worst == "ok":
        worst = "green"
    return worst, _LEVEL_WORD.get(worst, "UNKNOWN")


def _broken_project_snapshot(entry, quota, moment, poll_seconds=POLL_SECONDS):
    """Minimal project snapshot for a malformed registry entry, so
    clicking its UNKNOWN card shows an honest unknown page."""
    snapshot = {
        "v": 1,
        "generated_at": _iso(moment),
        "read_only": True,
        "poll_seconds": validate_poll_seconds(poll_seconds),
        "git_ttl_seconds": GIT_TTL_SECONDS,
        "quota_ttl_seconds": QUOTA_TTL_SECONDS,
        "refreshed": False,
        "mode": "multi",
        "project_id": entry.get("id"),
        "project": {"name": entry.get("name") or "unknown",
                    "id": entry.get("id"),
                    "plan_path": entry.get("plan_path"), "repo": None,
                    "repo_head": None, "repo_head_short": None,
                    "integration_branch": "main", "delivery_branch": "main",
                    "candidate_sha": None, "candidate_sha_short": None},
        "broken_entry": True,
        "plan_error": "broken project entry: %s" % (entry.get("error") or "malformed"),
        "git_available": False,
        "git_error": "broken project entry",
        "mandate": {"present": False, "valid": False, "machine_readable": False,
                    "graph_object_present": False, "state": "absent",
                    "until": None, "mandate_until": None,
                    "delivery_boundary": None, "advance_allowed": None,
                    "expired": False, "near_expiry": False,
                    "seconds_remaining": None, "errors": [],
                    "note": "no machine-readable mandate (grey unknown); "
                            "broken project entry"},
        "validation_errors": [], "warnings": {"size": [], "review_rounds": [],
                                               "restart": []},
        "frontier": [], "tasks": [], "runs": [], "runs_corrupt": 0,
        "worktrees": [], "heartbeat": {},
        "quota_shared_note": "quota is per account, not per project; it is never a per-agent cost",
        "quota": quota, "questions": [], "reserved": [], "blockers": [],
        "timeline": [], "errors": [], "sources": {},
    }
    snapshot["lamps"] = warning_lights(snapshot)
    return snapshot


def _overview_card(entry, snap):
    fields = {
        "id": entry.get("id"), "name": entry.get("name") or "unknown",
        "plan_path": entry.get("plan_path"),
        "repo_head_short": None, "integration_branch": None,
        "broken": bool(entry.get("broken")), "error": entry.get("error"),
        "worst_level": "unknown", "worst_word": "UNKNOWN", "lamps": [],
        "counts": {"live_runs": 0, "total_runs": 0, "blockers": 0,
                   "open_questions": 0, "reserved": 0, "done_tasks": 0,
                   "total_tasks": 0},
        "frontier": [], "next_tick_approx": None,
    }
    if snap is None:
        return fields
    project = snap.get("project") or {}
    fields["repo_head_short"] = project.get("repo_head_short")
    fields["integration_branch"] = project.get("integration_branch")
    level, word = worst_lamp(snap.get("lamps"))
    fields["worst_level"], fields["worst_word"] = level, word
    fields["lamps"] = snap.get("lamps") or []
    tasks = snap.get("tasks") or []
    runs = snap.get("runs") or []
    fields["counts"] = {
        "live_runs": sum(1 for r in runs if r.get("liveness") == "live"),
        "total_runs": len(runs),
        "blockers": len(snap.get("blockers") or []),
        "open_questions": sum(1 for q in snap.get("questions") or []
                              if not q.get("answered")),
        "reserved": len(snap.get("reserved") or []),
        "done_tasks": sum(1 for t in tasks if t.get("status") == "done"),
        "total_tasks": len(tasks),
    }
    if snap.get("quality"):
        fields["counts"]["quality_blocked"] = (snap["quality"].get("counts") or {}).get("blocked", 0)
    fields["frontier"] = list(snap.get("frontier") or [])
    fields["next_tick_approx"] = (snap.get("heartbeat") or {}).get("next_tick_approx")
    return fields


class MultiCollector:
    """One collector for every project in the machine registry.

    Children are plain ``Collector`` instances (each project's own
    plan, runs, git and heartbeat caches), created and dropped as the
    registry file changes. Quota is account-level: all children share
    one quota cache under one lock, so the vendor quota commands run
    once per cache window however many projects exist. Git collection
    is serialised across projects under one shared lock, on top of
    each project's own git TTL. A broken entry never raises: it
    becomes an UNKNOWN card here and an unknown page at its URL.
    """

    def __init__(self, registry=None, home=None, runner=None, now=None,
                 pid_alive=None, git_ttl=GIT_TTL_SECONDS,
                 quota_ttl=QUOTA_TTL_SECONDS, agy_dir=None,
                 poll_seconds=POLL_SECONDS):
        self.poll_seconds = validate_poll_seconds(poll_seconds)
        import projects as projects_mod
        self._projects_mod = projects_mod
        self.registry_file = projects_mod.registry_path(home=home, path=registry)
        self.home = home or os.path.expanduser("~")
        self.runner = runner or default_runner
        self.now = now
        self.pid_alive = pid_alive
        self.git_ttl = git_ttl
        self.quota_ttl = quota_ttl
        self.agy_dir = agy_dir
        self._lock = threading.RLock()
        self._collectors = {}
        self._entries = []
        self._reg_sig = object()
        self._reg_error = None
        self._reg_corrupt = 0
        self._quota_cache = {"data": None, "fetched_at": None}
        self._quota_lock = threading.RLock()
        self._git_lock = threading.RLock()

    # -- registry sync ------------------------------------------------------

    def _sync(self):
        sig = _file_sig(self.registry_file)
        with self._lock:
            if sig == self._reg_sig:
                return list(self._entries)
            registry = self._projects_mod.read_registry(path=self.registry_file)
            self._reg_error = registry.get("error")
            self._reg_corrupt = registry.get("corrupt") or 0
            entries = registry.get("projects") or []
            collectors = {}
            for entry in entries:
                if entry.get("broken"):
                    continue
                current = self._collectors.get(entry["id"])
                if current is not None and current.plan_path == \
                        os.path.abspath(entry["plan_path"]):
                    collectors[entry["id"]] = current
                    continue
                collectors[entry["id"]] = Collector(
                    entry["plan_path"], repo=entry.get("repo"), home=self.home,
                    runner=self.runner, now=self.now,
                    pid_alive=self.pid_alive, git_ttl=self.git_ttl,
                    quota_ttl=self.quota_ttl, quota_cache=self._quota_cache,
                    quota_lock=self._quota_lock, git_lock=self._git_lock,
                    agy_dir=self.agy_dir, poll_seconds=self.poll_seconds)
            self._collectors = collectors
            self._entries = entries
            self._reg_sig = sig
            return list(entries)

    def entries(self):
        return self._sync()

    def project_ids(self):
        return [e.get("id") for e in self._sync()]

    def _entry_for(self, project_id):
        fallback = None
        for entry in self._sync():
            if entry.get("id") == project_id:
                if not entry.get("broken"):
                    return entry
                if fallback is None:
                    fallback = entry
        return fallback

    def _shared_quota(self, moment):
        with self._quota_lock:
            return collect_quota(runner=self.runner, cache=self._quota_cache,
                                 now=moment)

    # -- snapshots ------------------------------------------------------------

    def snapshot_project(self, project_id, refresh=False):
        """One project's snapshot by registry id, or None when the id
        is not in the registry. The id is only ever a registry key:
        no browser input becomes a filesystem path."""
        entry = self._entry_for(project_id)
        if entry is None:
            return None
        moment = _resolve_now(self.now)
        if entry.get("broken"):
            snap = _broken_project_snapshot(entry, self._shared_quota(moment), moment,
                                            poll_seconds=self.poll_seconds)
            snap["project_switcher"] = [
                {"id": e.get("id"), "name": e.get("name")} for e in self._entries]
            return snap
        collector = self._collectors.get(project_id)
        if collector is None:
            return None
        snap = collector.snapshot(refresh=refresh)
        snap = dict(snap)
        project = dict(snap.get("project") or {})
        project["name"] = entry.get("name") or project.get("name")
        project["id"] = project_id
        snap["project"] = project
        snap["mode"] = "multi"
        snap["project_id"] = project_id
        snap["project_switcher"] = [
            {"id": e.get("id"), "name": e.get("name")} for e in self._entries]
        return snap

    def snapshot(self, refresh=False):
        """The overview snapshot (handler-compatible name)."""
        return self.overview(refresh=refresh)

    def overview(self, refresh=False):
        """Air-traffic-control overview: one card per registered
        project with its worst lamp. Broken or failing projects
        become UNKNOWN cards; the overview itself never fails."""
        moment = _resolve_now(self.now)
        entries = self._sync()
        cards, errors, quota = [], [], None
        for entry in entries:
            if entry.get("broken"):
                cards.append(_overview_card(entry, None))
                continue
            try:
                snap = self.snapshot_project(entry["id"], refresh=refresh)
            except Exception:
                snap = None
            if snap is None:
                broken = dict(entry, broken=True, error="project snapshot failed")
                cards.append(_overview_card(broken, None))
                errors.append("project %s snapshot failed" % entry.get("id"))
                continue
            if quota is None:
                quota = snap.get("quota")
            cards.append(_overview_card(entry, snap))
        if quota is None:
            quota = self._shared_quota(moment)
        if self._reg_error:
            errors.append(self._reg_error)
        return {
            "v": 1,
            "mode": "overview",
            "generated_at": _iso(moment),
            "read_only": True,
            "poll_seconds": self.poll_seconds,
            "git_ttl_seconds": self.git_ttl,
            "quota_ttl_seconds": self.quota_ttl,
            "refreshed": bool(refresh),
            "projects": cards,
            "quota": quota,
            "quota_shared_note": "quota is per account, not per project; "
                                 "it is never a per-agent cost",
            "registry": {"path": self.registry_file, "corrupt": self._reg_corrupt,
                         "error": self._reg_error},
            "errors": errors,
        }


# --------------------------------------------------------------------------
# HTML page (mockup design system, driven by the real snapshot)
# --------------------------------------------------------------------------

_PAGE_CSS = """
:root{
  --bg:#0b0f14; --panel:#131a22; --panel2:#18212c; --line:#263241; --line2:#334257;
  --ink:#e8eef4; --muted:#9db0c0; --faint:#6f8496;
  --amber-ui:#ffb454; --cyan:#5fd4e6; --green:#4ade80; --amber:#fbbf24; --red:#f87171; --unknown:#8a97a5;
  --green-bg:#12291c; --amber-bg:#2b2110; --red-bg:#2c1414; --unk-bg:#1c222a;
  --mono:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:15px;line-height:1.45}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.35;
  background:repeating-linear-gradient(0deg,transparent 0 31px,rgba(95,212,230,.03) 31px 32px)}
a{color:var(--cyan)} button{font:inherit;color:inherit}
.wrap{max-width:1280px;margin:0 auto;padding:0 16px 56px;position:relative}
.mono{font-family:var(--mono);font-size:.82em;word-break:break-all}
.muted{color:var(--muted)} .faint{color:var(--faint);font-size:.85em}
h1{font-size:22px;margin:0;letter-spacing:.01em} h2{font-size:15px;margin:0} h3{font-size:13px;margin:0 0 6px}
.topbar{position:sticky;top:0;z-index:30;background:rgba(11,15,20,.92);backdrop-filter:blur(6px);border-bottom:1px solid var(--line)}
.topbar-in{max-width:1280px;margin:0 auto;padding:10px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;letter-spacing:.06em}
.brand .mark{width:26px;height:26px;border:1px solid var(--line2);border-radius:6px;display:grid;place-items:center;color:var(--amber-ui);font-size:14px;background:var(--panel)}
.top-meta{margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.pill{border:1px solid var(--line2);border-radius:999px;padding:2px 9px;background:var(--panel);white-space:nowrap}
.pill.readonly{border-color:#4a3a18;color:var(--amber-ui);background:#1d180c}
.refreshbtn{background:var(--panel2);border:1px solid var(--line2);border-radius:999px;padding:3px 12px;cursor:pointer;color:var(--cyan)}
.refreshbtn:hover{border-color:var(--cyan)}
.lamps{display:flex;gap:8px;flex-wrap:wrap;padding:12px 0 2px}
.lamp{display:flex;gap:7px;align-items:center;border:1px solid var(--line);border-radius:8px;padding:5px 10px 5px 8px;background:var(--panel);font-size:12.5px;cursor:default}
.lamp .shape{font-size:13px;line-height:1;width:16px;text-align:center}
.lamp .lvl{font-family:var(--mono);font-size:10px;letter-spacing:.08em;border:1px solid currentColor;border-radius:4px;padding:0 4px}
.lamp.green{color:var(--green)} .lamp.green .nm{color:var(--ink)}
.lamp.ok{color:var(--green)} .lamp.ok .nm{color:var(--ink)}
.lamp.amber{color:var(--amber);background:var(--amber-bg);border-color:#57451a} .lamp.amber .nm{color:var(--ink)}
.lamp.red{color:var(--red);background:var(--red-bg);border-color:#5c2424} .lamp.red .nm{color:var(--ink)}
.lamp.unknown{color:var(--unknown);background:var(--unk-bg)} .lamp.unknown .nm{color:var(--muted)}
@keyframes blink{50%{opacity:.35}} .lamp.red .shape{animation:blink 1.6s infinite}
@media (prefers-reduced-motion:reduce){.lamp.red .shape{animation:none} *{transition:none!important}}
.grid{display:grid;grid-template-columns:repeat(12,1fr);gap:14px;margin-top:14px}
.panel{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}
.panel>header{display:flex;gap:8px;align-items:baseline;justify-content:space-between;margin-bottom:10px;flex-wrap:wrap}
.panel>header .src{font-size:11px;color:var(--faint);font-family:var(--mono)}
.span12{grid-column:span 12}.span8{grid-column:span 8}.span7{grid-column:span 7}.span6{grid-column:span 6}
.span5{grid-column:span 5}.span4{grid-column:span 4}.span3{grid-column:span 3}
@media(max-width:900px){.span8,.span7,.span6,.span5,.span4,.span3{grid-column:span 12}}
.kv{display:grid;grid-template-columns:auto 1fr;gap:3px 14px;font-size:13.5px}
.kv dt{color:var(--muted)} .kv dd{margin:0;text-align:right;font-variant-numeric:tabular-nums}
.gauges{display:flex;gap:10px;flex-wrap:wrap}
.gauge{flex:1 1 140px;max-width:210px;background:#0e141c;border:1px solid var(--line);border-radius:10px;padding:10px 10px 6px;text-align:center}
.gauge .g-label{font-size:12px;font-weight:600} .gauge .g-sub{font-size:11px;color:var(--muted)}
.gauge .g-val{font-family:var(--mono);font-size:17px;margin-top:-26px}
.gauge.unknown .g-val{color:var(--unknown)}
.tablewrap{overflow-x:auto;margin:0 -4px;padding:0 4px}
table{border-collapse:collapse;width:100%;font-size:13px;min-width:560px}
th{text-align:left;color:var(--faint);font-weight:600;font-size:11px;letter-spacing:.05em;text-transform:uppercase;padding:4px 8px;border-bottom:1px solid var(--line)}
td{padding:6px 8px;border-bottom:1px solid #1b2531;vertical-align:top}
tr.clickable{cursor:pointer} tr.clickable:hover td{background:#1a2534}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.chip{display:inline-flex;gap:5px;align-items:center;font-size:11.5px;border:1px solid var(--line2);border-radius:999px;padding:1px 8px 1px 6px;white-space:nowrap;background:#0e141c}
.chip.ok{color:var(--green);border-color:#245c3a}.chip.amber{color:var(--amber);border-color:#6b5218}
.chip.red{color:var(--red);border-color:#6e2b2b}.chip.unknown{color:var(--unknown)}
.chip.info{color:var(--cyan);border-color:#24505c}.chip .t{color:var(--ink)}
.tag{font-family:var(--mono);font-size:10.5px;border:1px solid var(--line2);border-radius:4px;padding:0 5px;color:var(--muted);white-space:nowrap}
.tag.decl{color:var(--cyan);border-color:#24505c}.tag.obs{color:var(--amber-ui);border-color:#5c4416}
.agents{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}
.agent{background:#0e141c;border:1px solid var(--line);border-radius:10px;padding:11px 12px;cursor:pointer;text-align:left;width:100%}
.agent:hover{border-color:var(--line2)} .agent:focus-visible,.card:focus-visible,button:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.agent .a-head{display:flex;gap:8px;align-items:center;justify-content:space-between}
.agent .role{font-weight:700} .agent dl{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:12.5px;margin:8px 0 0}
.agent dt{color:var(--faint)} .agent dd{margin:0;text-align:right;overflow-wrap:anywhere}
.skills{display:flex;gap:4px;flex-wrap:wrap;margin-top:8px}
.blocker{border:1px solid #5c2424;background:var(--red-bg);border-radius:10px;padding:10px 12px;margin-bottom:9px}
.blocker.amber{border-color:#57451a;background:var(--amber-bg)}
.blocker p{margin:3px 0 0;font-size:13px;color:var(--muted)}
.lever{display:flex;gap:16px;align-items:stretch;flex-wrap:wrap}
.lever-box{flex:0 0 118px;background:#0a0f16;border:1px solid var(--line2);border-radius:12px;padding:12px 10px;text-align:center}
.lever-track{margin:6px auto;width:14px;height:96px;background:#1c2632;border:1px solid var(--line2);border-radius:8px;position:relative}
.lever-knob{position:absolute;left:50%;top:8px;transform:translateX(-50%);width:34px;height:24px;border-radius:6px;background:repeating-linear-gradient(45deg,#3a2c10 0 6px,#57451a 6px 12px);border:1px solid var(--amber);color:var(--amber);font-size:11px;display:grid;place-items:center;cursor:not-allowed}
@keyframes shake{20%,60%{transform:translateX(calc(-50% - 3px))}40%,80%{transform:translateX(calc(-50% + 3px))}}
.lever-knob.shake{animation:shake .35s}
.btn-locked{background:#1d180c;border:1px dashed #6b5218;color:var(--amber-ui);border-radius:8px;padding:8px 12px;cursor:not-allowed;font-weight:600}
.cmd{display:block;background:#070b10;border:1px solid var(--line);border-radius:8px;padding:9px 11px;font-family:var(--mono);font-size:12px;overflow-x:auto;white-space:pre;margin:8px 0;color:#c8d6e2}
.tline{list-style:none;margin:0;padding:0 0 0 4px}
.tline li{display:grid;grid-template-columns:74px 18px 1fr;gap:6px;padding:4px 0;font-size:13px}
.tline time{font-family:var(--mono);font-size:11.5px;color:var(--faint);padding-top:2px}
.tline .dot{text-align:center}
.tline .ev-muted{color:var(--muted)}
.sched{display:flex;gap:4px;align-items:flex-end;height:52px;margin:6px 0 2px}
.sched .tick{flex:1;height:40px;border-radius:3px 3px 0 0;background:#22404c;border:1px solid #2c5464;min-height:10px;position:relative}
.sched .tick.bad{height:26px;background:#4c2222;border-color:#6e2b2b}.sched .tick.next{background:#14303c;border-style:dashed;border-color:var(--cyan)}
.sched .tick span{position:absolute;inset:auto 0 -18px 0;text-align:center;font-family:var(--mono);font-size:9.5px;color:var(--faint)}
.graphwrap{overflow-x:auto;background:#0a0f16;border:1px solid var(--line);border-radius:10px}
.graphwrap svg{display:block;min-width:640px;width:100%}
.gnode{cursor:pointer} .gnode:hover rect{stroke:var(--cyan)}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:8px}
.overlay{position:fixed;inset:0;background:rgba(3,6,9,.66);z-index:40;opacity:0;pointer-events:none;transition:opacity .18s}
.overlay.open{opacity:1;pointer-events:auto}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(520px,100vw);background:var(--panel);border-left:1px solid var(--line2);z-index:41;transform:translateX(102%);transition:transform .2s;overflow-y:auto;padding:18px}
.drawer.open{transform:none}
.drawer header{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
.drawer h2{font-size:18px}.drawer section{margin-top:16px}
.xbtn{background:var(--panel2);border:1px solid var(--line2);border-radius:8px;width:32px;height:32px;cursor:pointer;flex:none}
.filelist{list-style:none;margin:6px 0;padding:0;font-size:12.5px}
.filelist li{display:flex;gap:8px;justify-content:space-between;border-bottom:1px solid #1b2531;padding:5px 0;flex-wrap:wrap}
.notice{border:1px solid var(--line2);border-radius:10px;padding:9px 11px;font-size:13px;background:#0e141c;color:var(--muted)}
.notice.warn{border-color:#57451a;background:var(--amber-bg);color:var(--ink)}
.toast{position:fixed;left:50%;bottom:22px;transform:translate(-50%,80px);background:#231a08;border:1px solid var(--amber);color:var(--ink);border-radius:10px;padding:11px 16px;z-index:50;transition:transform .22s;max-width:min(560px,92vw);font-size:13.5px;text-align:center}
.toast.show{transform:translate(-50%,0)}
.stale{display:none;background:var(--red-bg);border:1px solid #5c2424;color:var(--ink);border-radius:10px;padding:9px 12px;margin-top:12px;font-size:13px}
.stale.show{display:block}
.srcages{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.crumbs{display:flex;gap:8px;align-items:center;font-size:13px;flex-wrap:wrap}
.crumbs a{color:var(--cyan);text-decoration:none} .crumbs a:hover{text-decoration:underline}
.pswitch{background:var(--panel2);border:1px solid var(--line2);border-radius:999px;padding:4px 10px;color:var(--cyan);max-width:220px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px;margin-top:16px}
.card{display:block;background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:12px;padding:16px;color:inherit;text-decoration:none}
.card:hover{border-color:var(--cyan)} .card:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.card h2{font-size:17px;margin:0}
.card-head{display:flex;justify-content:space-between;gap:8px;align-items:flex-start}
.card-plan{display:block;margin-top:4px}
.card-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.card-meta{display:block;margin-top:12px;font-size:13px;color:var(--muted)}
.card-lamps{display:flex;gap:5px;flex-wrap:wrap;margin-top:10px}
.card-open{display:block;margin-top:12px;color:var(--cyan);font-weight:600}
.segs{display:flex;gap:3px;margin-top:8px}
.seg{width:18px;height:8px;border-radius:2px;background:#22303f}
.seg.on{background:var(--cyan)}
.mt0{margin-top:0}.mt6{margin-top:6px}.mt8{margin-top:8px}.mt10{margin-top:10px}.mt12{margin-top:12px}.mt14{margin-top:14px}.mt16{margin-top:16px}
.m4{margin:4px 0}.m4t{margin:4px 0 0}.fs13{font-size:13px}.c-ink{color:var(--ink)}
.sep-title{display:block;margin:6px 0 2px}.blk-title{display:block;margin-top:5px}.runid{display:block;margin-top:2px}
.rowflex{display:flex;gap:14px;flex-wrap:wrap}.grow260{flex:1 1 260px}.grow280{flex:1 1 280px}.side210{flex:0 1 210px}
.minw280{min-width:280px}.minw420{min-width:420px}
.pagehead{display:flex;gap:12px;flex-wrap:wrap;align-items:baseline;margin-top:18px}
.tline .dot.dot-ok{color:var(--green)}.tline .dot.dot-red{color:var(--red)}.tline .dot.dot-amber{color:var(--amber)}.tline .dot.dot-cyan{color:var(--cyan)}
footer{margin-top:22px;color:var(--faint);font-size:12px}
@media(max-width:560px){h1{font-size:19px}.wrap{padding:0 10px 40px}.panel{padding:12px}.kv dd{text-align:left}.top-meta{margin-left:0}}
/* Project navigation and live execution */
:root{--bg:#0b0e14;--panel:#131821;--panel2:#181e29;--line:#252c39;--line2:#323d4d;
 --ink:#f1f5fb;--muted:#a8b4c6;--faint:#95a3b8;--green:#57e7bd;--cyan:#73dbff;--violet:#b69bff;--red:#ff898d;--amber:#f7c874}
body::before{display:none}
body{background:radial-gradient(ellipse at 68% 0%,#15203066,transparent 58%),var(--bg);min-height:100vh}
.wrap,.topbar-in{max-width:1220px;padding-inline:28px}
.topbar-in{min-height:65px}.brand{font-size:20px;letter-spacing:-.7px;gap:8px}.brand svg{color:var(--green)}
.brand span{font-weight:450;color:var(--muted)}
.top-meta{font-size:12px}.top-meta .pill{background:none;border:0;padding:0 6px}
.top-meta .readonly{color:var(--muted);font:11px var(--mono);letter-spacing:.08em}
.refreshbtn,.filters button{border-radius:8px;padding:7px 12px;color:var(--ink);font-weight:550}
button{cursor:pointer;transition:background .16s,border-color .16s,transform .16s}
button:active{transform:translateY(1px)}
button:focus-visible,summary:focus-visible,tr:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.pagehead{margin:28px 0 18px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.pagehead h1{font-size:clamp(23px,3vw,32px);font-weight:650;letter-spacing:-.045em;line-height:1.2;overflow-wrap:anywhere}
.branch{display:inline-flex;align-items:center;gap:6px;color:var(--muted);font:12px var(--mono);overflow-wrap:anywhere}
.health{margin-left:auto;max-width:100%}.health summary{cursor:pointer;list-style:none;padding:7px 10px;font-size:13px;border:1px solid var(--line2);border-radius:8px;color:var(--muted)}
.health summary strong{color:var(--amber);font-weight:550}.health[open]{width:100%}
.health .lamp{display:inline-flex;margin:5px 5px 0 0}.health p{overflow-wrap:anywhere}
nav{display:flex;gap:24px;overflow-x:auto;border-bottom:1px solid var(--line);margin-bottom:20px;scrollbar-width:thin}
nav button,.linkbtn,.filters button,.lane,.plan-row,.risk-row{display:flex;align-items:center;gap:8px;background:none;border:0}
nav button{padding:10px 1px 14px;white-space:nowrap;font-size:14px;color:var(--muted);border-bottom:2px solid transparent}
nav button[aria-current="page"]{color:var(--green);border-bottom-color:currentColor}
nav button:hover,.linkbtn:hover{color:white}
.panel,.summary,.worker,.empty{border:1px solid var(--line);border-radius:15px;background:var(--panel)}
.summary{display:grid;grid-template-columns:86px repeat(4,1fr);align-items:center;padding:18px 24px;
 background:radial-gradient(ellipse at top left,#1a3535,transparent 48%),linear-gradient(115deg,#121f26,#191c2b)}
.meter{position:relative;display:grid;place-items:center;color:var(--green)}
.meter strong{position:absolute;font:600 16px var(--mono)}
.stat{display:grid;padding-left:clamp(12px,3vw,45px);border-left:1px solid #ffffff17}
.stat:nth-child(2){border:0;padding-left:16px}
.stat strong{font-size:29px;font-weight:600;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.stat span,.secondary,.section-title small,.reason,.taskcode,.worker-foot,.empty,.risk-row span{color:var(--muted);font-size:13px}
.section-title,.worker-head,.worker-foot,.filters,.wave,.empty,.indicator{display:flex;align-items:center;gap:9px}
.section-title{justify-content:space-between;margin:25px 0 12px}
h2{font-size:18px;font-weight:600;letter-spacing:-.025em}
.counter{vertical-align:middle;font:12px var(--mono);padding:3px 7px;border-radius:6px;background:#223041;color:var(--muted)}
.linkbtn{color:var(--cyan);font-size:13px}
.empty{padding:24px}.workers{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,265px),1fr));gap:14px}
.mint{--accent:var(--green)}.violet{--accent:var(--violet)}.blue{--accent:var(--cyan)}.coral{--accent:var(--red)}.past{--accent:#7589a6}
.worker{display:grid;gap:5px;text-align:left;padding:17px 19px;min-width:0;position:relative;overflow:hidden;
 background:radial-gradient(ellipse at 0% 0%,color-mix(in srgb,var(--accent) 10%,transparent),transparent 80%),var(--panel)}
.worker:hover,.card:hover{border-color:var(--accent,var(--cyan));transform:translateY(-2px)}
.worker-head{font-size:13px;text-transform:capitalize;color:var(--accent);margin-bottom:8px}
.bot{display:grid;place-items:center;width:30px;height:30px;border-radius:9px;background:color-mix(in srgb,var(--accent) 12%,transparent)}
.indicator{margin-left:auto;font:11px var(--mono);text-transform:uppercase;letter-spacing:.06em}
.indicator i{width:7px;height:7px;background:currentColor;border-radius:100%}
.assignment,.secondary,.worker-foot,.lane span,.plan-row strong,.reason{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.assignment{font-size:16px;font-weight:600;letter-spacing:-.02em}
.worker-foot{font:12px var(--mono);padding-top:12px;margin-top:8px;border-top:1px solid #ffffff10}
.worker-foot svg{width:15px}.signal{margin-left:auto;display:flex;align-items:center;gap:3px;height:20px;color:var(--accent)}
.signal b{height:6px;width:2px;border-radius:2px;background:currentColor}
.signal b:nth-child(3n){height:15px;animation-delay:-.4s}.signal b:nth-child(2n){height:10px;animation-delay:-.8s}
.signal b:nth-child(5n){height:18px;animation-delay:-1.1s}
.trace{padding:14px 18px}.axis,.lane,.taskcode{font:12px var(--mono);color:var(--muted)}
.axis{display:flex;justify-content:space-between;margin:0 92px 7px 166px;color:var(--faint);font-size:11px}
.lane{display:grid;width:100%;text-align:left;grid-template-columns:150px 1fr 76px;gap:16px;padding:0;border-radius:6px;min-height:33px}
.lane span:last-child{text-align:right;color:var(--accent)}.lane span:first-child{padding-left:6px;text-transform:capitalize}
.lane svg{width:100%;height:21px;background:linear-gradient(to right,#ffffff0e 1px,transparent 1px) 0 0 / 25% 100%,#0d121b;border-radius:5px}
.bar{fill:var(--accent);fill-opacity:.68}.trail{stroke:var(--bg);stroke-width:.7;opacity:.55}
.queue{padding:0;overflow:hidden}.filters{padding:12px 16px;overflow:auto;gap:4px}
.filters button{font-size:13px;white-space:nowrap;color:var(--muted)}.filters span{font:11px var(--mono)}
.filters button[aria-pressed=true]{background:#263548;color:white}
.wave{padding:10px 20px;font-size:13px;color:#90b8d5;background:#162436;flex-wrap:wrap}.wave strong{color:#c3e3ff;font:12px var(--mono);overflow-wrap:anywhere}
.plan-row,.risk-row{display:grid;width:100%;grid-template-columns:92px minmax(0,1fr) 165px 19% 12px;text-align:left;padding:14px 20px;
 border-top:1px solid var(--line);font-size:14px;gap:14px}
.risk-row{grid-template-columns:1fr 5fr 1fr}.plan-row strong{font-weight:500}.plan-row>span:last-child{color:var(--faint)}
.lane:hover,.filters button:hover,.plan-row:hover,.risk-row:hover{background:#202939}
.taskcode{overflow-wrap:anywhere}.state{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--muted);text-transform:capitalize}
.state::before{content:"";height:7px;width:7px;background:currentColor;border-radius:50%;flex:none}
.Running{color:var(--green)}.Next{color:var(--cyan)}.Attention{color:var(--amber)}
.drawer:not(.open){visibility:hidden}.drawer{overflow-wrap:anywhere}.drawer.open{box-shadow:-20px 0 70px #0006}
.drawer header{position:sticky;top:-18px;background:var(--panel);padding:16px 0;z-index:1}
.lamp.red .shape{animation:none}
@keyframes pulse{0%{box-shadow:0 0 0 0 currentColor}75%,100%{box-shadow:0 0 0 7px transparent}}
@keyframes signal{0%,100%{transform:scaleY(.38);opacity:.55}50%{transform:scaleY(1);opacity:1}}
@keyframes flow{to{stroke-dashoffset:-6}}
@keyframes reveal{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
@media(prefers-reduced-motion:no-preference){
 .moving .indicator i{animation:pulse 2.2s ease-out infinite}
 .moving .signal b{animation-name:signal;animation-duration:1.6s;animation-iteration-count:infinite}
 .moving .trail{animation:flow 1.8s linear infinite}
 .enter{animation:reveal .24s ease-out}
}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
@media(max-width:760px){
 .topbar-in,.wrap{padding-inline:15px}.topbar-in{gap:6px}.top-meta{margin:0;font-size:11px}.top-meta .readonly{display:none}
 .pagehead{margin:18px 0 8px;gap:8px}.health{margin:0}.branch{font-size:11px}
 nav{gap:18px}.summary{grid-template-columns:68px 1fr 1fr;padding:12px;row-gap:12px}
 .stat{padding-left:13px}.stat:nth-child(2),.stat:nth-child(4){border:none;padding-left:14px}
 .stat strong{font-size:21px}.stat span{font-size:11px}.meter{grid-row:span 2}.meter svg{width:65px}
 .workers{gap:10px}.worker{padding:13px 15px}.trace{padding:10px}.lane{grid-template-columns:92px 1fr 48px;gap:6px;font-size:11px}
 .axis{margin:0 54px 7px 98px;font-size:10px}.axis span:nth-child(even){display:none}
 .filters{padding:8px}.plan-row{padding:12px;grid-template-columns:48px minmax(0,1fr);gap:5px 10px}
 .plan-row .state,.plan-row .reason{grid-column:2}.plan-row>span:last-child{display:none}
 .plan-row strong,.assignment,.reason{white-space:normal;overflow-wrap:anywhere}
 .section-title h2{font-size:16px}.section-title small{font-size:11px}.risk-row{padding:10px;gap:6px}
 .grid{grid-template-columns:repeat(12,minmax(0,1fr))}.pill{white-space:normal}.panel{overflow-wrap:anywhere}
}
"""

_PAGE_JS = r"""
"use strict";
const STATIC_EXPORT = __STATIC__;
const SNAPSHOT_URL = __SNAPSHOT_URL__;
let SNAPSHOT = __SNAPSHOT_JSON__;
const app = document.getElementById("app"), drawer = document.getElementById("drawer"),
      overlay = document.getElementById("overlay"), toastEl = document.getElementById("toast");
let lastOkAt = SNAPSHOT && SNAPSHOT.generated_at ? SNAPSHOT.generated_at : null;
const esc = s => String(s ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function fmtRuntime(sec){ if(sec==null) return "unknown"; const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=sec%60;
  return h? h+" h "+String(m).padStart(2,"0")+" min" : m+" min "+String(s).padStart(2,"0")+" s"; }
function fmtTime(iso){ if(!iso) return "unknown"; const d=new Date(iso); return isNaN(d)? esc(iso) :
  d.toLocaleString("en-GB",{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}); }
function fmtAge(sec){ if(sec==null) return "unknown"; if(sec<60) return sec+" s"; if(sec<3600) return Math.round(sec/60)+" min"; return (sec/3600).toFixed(1)+" h"; }
/* Shape + colour + word: never colour alone. ● ok, ▲ amber, ◆ red, □ unknown, ◐ info */
const SHAPE = {ok:"●", green:"●", amber:"▲", red:"◆", unknown:"□", info:"◐"};
const LWORD = {ok:"OK", green:"GREEN", amber:"AMBER", red:"RED", unknown:"UNKNOWN", info:"INFO"};
function chip(level, text){ const lvl=SHAPE[level]?level:"unknown"; return '<span class="chip '+lvl+'"><span aria-hidden="true">'+SHAPE[lvl]+'</span><span class="t">'+esc(text)+"</span></span>"; }
function lampHtml(l){ const o=l||{}, lvl=SHAPE[o.level]?o.level:"unknown"; return '<span class="lamp '+lvl+'" title="'+esc(o.detail)+'"><span class="shape" aria-hidden="true">'+SHAPE[lvl]+
  '</span><span class="nm">'+esc(o.label)+'</span><span class="lvl">'+LWORD[lvl]+"</span></span>"; }
function toast(msg){ toastEl.textContent=msg; toastEl.classList.add("show"); clearTimeout(toast._t); toast._t=setTimeout(()=>toastEl.classList.remove("show"),4200); }
/* Instrument gauge: semicircular SVG arc. pct=null renders an honest "unknown" dial. */
function gauge(pct, label, sub, valueText, level){
  const r=52, c=Math.PI*r, shown = pct==null ? 0 : Math.max(0,Math.min(100,pct));
  const lvlCol = {red:"#f87171", amber:"#fbbf24", green:"#4ade80", unknown:"#3a4654"};
  const col = lvlCol[level] || (pct==null ? "#3a4654" : (pct>=95 ? "#f87171" : pct>=80 ? "#fbbf24" : "#5fd4e6"));
  let ticks=""; for(let i=0;i<=10;i++){ const a=Math.PI*(1-i/10), x1=70+62*Math.cos(a), y1=66-62*Math.sin(a), x2=70+56*Math.cos(a), y2=66-56*Math.sin(a);
    ticks += '<line x1="'+x1.toFixed(1)+'" y1="'+y1.toFixed(1)+'" x2="'+x2.toFixed(1)+'" y2="'+y2.toFixed(1)+'" stroke="#46586b" stroke-width="1"/>'; }
  const na = Math.PI*(1-shown/100), nx=70+44*Math.cos(na), ny=66-44*Math.sin(na);
  const needle = pct==null ? "" : '<line x1="70" y1="66" x2="'+nx.toFixed(1)+'" y2="'+ny.toFixed(1)+'" stroke="#e8eef4" stroke-width="2"/><circle cx="70" cy="66" r="3.5" fill="#e8eef4"/>';
  return '<div class="gauge'+(pct==null?" unknown":"")+'"><div class="g-label">'+esc(label)+'</div>' +
    '<svg viewBox="0 0 140 74" width="100%" height="74" role="img" aria-label="'+esc(label+": "+(pct==null?"unknown":valueText))+'">' + ticks +
    '<path d="M 18 66 A 52 52 0 0 1 122 66" fill="none" stroke="#22303f" stroke-width="9"/>' +
    '<path d="M 18 66 A 52 52 0 0 1 122 66" fill="none" stroke="'+col+'" stroke-width="9" stroke-dasharray="'+(c*shown/100).toFixed(1)+" "+c.toFixed(1)+'"/>' + needle + "</svg>" +
    '<div class="g-val">'+esc(pct==null ? "unknown" : valueText)+'</div><div class="g-sub">'+esc(sub)+"</div></div>";
}
const STATUS = {done:{lvl:"ok",shape:"✓",sv:"done"}, in_progress:{lvl:"info",shape:"▶",sv:"in progress"},
  review:{lvl:"amber",shape:"▲",sv:"in review"}, repairing:{lvl:"red",shape:"◆",sv:"repairing"},
  blocked:{lvl:"red",shape:"◆",sv:"blocked"}, ready:{lvl:"info",shape:"▶",sv:"ready"},
  integrated:{lvl:"ok",shape:"✓",sv:"integrated"}, verified:{lvl:"ok",shape:"✓",sv:"verified"},
  stopped:{lvl:"unknown",shape:"○",sv:"stopped"}, pending:{lvl:"unknown",shape:"○",sv:"pending"}};
function statusChip(t, p){ const s=STATUS[t.status]||STATUS.pending; const fr = p.frontier.includes(t.id) && t.status!=="in_progress";
  return '<span class="chip '+s.lvl+'"><span aria-hidden="true">'+s.shape+'</span><span class="t">'+s.sv+(fr?" · frontier":"")+"</span></span>"; }
function gateLevel(g){ if(!g) return "unknown"; if(g.indexOf("RED")===0) return "red"; if(g.indexOf("AMBER")===0) return "amber"; if(g.indexOf("ok")===0) return "ok"; return "unknown"; }
function graphSvg(p){
  const byId={}; p.tasks.forEach(t=>byId[t.id]=t);
  const depth={}; const calc=t=>{ if(depth[t.id]!=null) return depth[t.id]; depth[t.id]=0;
    const deps=(t.blocked_by||[]).filter(id=>byId[id]);
    depth[t.id]= deps.length ? 1+Math.max.apply(null,deps.map(id=>calc(byId[id]))) : 0; return depth[t.id]; };
  p.tasks.forEach(calc);
  const layers={}; p.tasks.forEach(t=>{ (layers[depth[t.id]]=layers[depth[t.id]]||[]).push(t); });
  const W=170,H=58,GX=46,GY=18,PAD=14, maxRows=Math.max.apply(null,Object.values(layers).map(a=>a.length).concat([1]));
  const nCols=Object.keys(layers).length||1, svgW=PAD*2+nCols*W+(nCols-1)*GX, svgH=PAD*2+maxRows*H+(maxRows-1)*GY;
  const pos={}; Object.keys(layers).forEach(d=>layers[d].forEach((t,i)=>{ pos[t.id]={x:PAD+d*(W+GX), y:PAD+i*(H+GY)}; }));
  const col={done:"#4ade80",in_progress:"#5fd4e6",review:"#fbbf24",repairing:"#f87171",blocked:"#f87171",pending:"#8a97a5",ready:"#5fd4e6",integrated:"#4ade80",verified:"#4ade80",stopped:"#8a97a5"};
  let edges=""; p.tasks.forEach(t=>(t.blocked_by||[]).forEach(b=>{ const A=pos[b],B=pos[t.id]; if(!A||!B) return;
    edges+='<path d="M '+(A.x+W)+" "+(A.y+H/2)+" C "+(A.x+W+GX/2)+" "+(A.y+H/2)+", "+(B.x-GX/2)+" "+(B.y+H/2)+", "+B.x+" "+(B.y+H/2)+'" fill="none" stroke="#3d5069" stroke-width="1.6" marker-end="url(#arr)"/>'; }));
  let nodes=""; p.tasks.forEach(t=>{ const q=pos[t.id], s=STATUS[t.status]||STATUS.pending, fr=p.frontier.includes(t.id);
    const title = t.title && t.title.length>24 ? t.title.slice(0,23)+"…" : (t.title||"");
    nodes+='<g class="gnode" data-task="'+esc(t.id)+'" tabindex="0" role="button" aria-label="Task '+esc(t.id)+" "+esc(t.title||"")+'">' +
      (fr?'<rect x="'+(q.x-4)+'" y="'+(q.y-4)+'" width="'+(W+8)+'" height="'+(H+8)+'" rx="11" fill="none" stroke="#5fd4e6" stroke-dasharray="5 4"/>':"") +
      '<rect x="'+q.x+'" y="'+q.y+'" width="'+W+'" height="'+H+'" rx="9" fill="#131d29" stroke="'+(col[t.status]||"#8a97a5")+'" stroke-width="1.6"/>' +
      '<text x="'+(q.x+10)+'" y="'+(q.y+21)+'" fill="#e8eef4" font-size="13" font-weight="700">'+s.shape+" "+esc(t.id)+"</text>" +
      '<text x="'+(q.x+10)+'" y="'+(q.y+38)+'" fill="#9db0c0" font-size="10.5">'+esc(title)+"</text>" +
      '<text x="'+(q.x+10)+'" y="'+(q.y+51)+'" fill="'+(col[t.status]||"#8a97a5")+'" font-size="10">'+s.sv+(fr?" · FRONTIER":"")+"</text></g>"; });
  return '<svg viewBox="0 0 '+svgW+" "+svgH+'" height="'+svgH+'" role="group" aria-label="Task graph"><defs>' +
    '<marker id="arr" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto"><path d="M0,0 L7,3 L0,6 Z" fill="#3d5069"/></marker></defs>' + edges + nodes + "</svg>";
}
function usedVendors(p){
  const seen=[]; (p.runs||[]).forEach(r=>{ const v=String(r.vendor||"").toLowerCase(); if(v && !seen.includes(v)) seen.push(v); });
  return seen;
}
function subscriptionVendors(p){
  // A subscription gauge exists only when the vendor is in use AND its
  // usage command actually returned quota data: returned allowance/quota
  // is the subscription evidence. API-billed vendors return none.
  // Strict: no runs in use (overview snapshot, zero-run project) means
  // no gauge for any vendor.
  const q=p.quota||{}, used=usedVendors(p), out=[];
  const muse=q.muse||{}, agy=q.agy||{};
  if(used.includes("muse") && (muse.window_used_percent!=null || muse.weekly_used_percent!=null)) out.push("muse");
  if(used.includes("agy") && agy.min_remaining_fraction!=null) out.push("agy");
  return out;
}
function quotaUnknownVendors(p){
  // A used subscription vendor whose quota collection failed (status
  // != "ok", no percents returned) is subscription-with-unknown-quota,
  // never API-billed: it gets no cost row, only this unknown note.
  const q=p.quota||{}, used=usedVendors(p), out=[];
  const muse=q.muse||{}, agy=q.agy||{};
  if(used.includes("muse") && muse.status!=="ok" && muse.window_used_percent==null && muse.weekly_used_percent==null) out.push("muse");
  if(used.includes("agy") && agy.status!=="ok" && agy.min_remaining_fraction==null) out.push("agy");
  return out;
}
function quotaGauges(p){
  const q=p.quota||{}; const muse=q.muse||{}, agy=q.agy||{};
  const sub=subscriptionVendors(p); let out="";
  if(sub.includes("muse")){
    const wP = muse.window_used_percent, wkP = muse.weekly_used_percent;
    out += gauge(wP,"Muse account · window","resets "+fmtTime(muse.window_resets_at)+" · source: muse usage", wP==null?"unknown":wP.toFixed(0)+" % used") +
      gauge(wkP,"Muse account · week","resets "+fmtTime(muse.weekly_resets_at)+" · red at 95 %, amber at 80 %", wkP==null?"unknown":wkP.toFixed(0)+" % used");
  }
  if(sub.includes("agy")){
    const fr = agy.min_remaining_fraction;
    out += gauge(fr==null?null:Math.round((1-fr)*100),"Agy quota · tightest group","remaining share per group · source: agy usage", fr==null?"unknown":Math.round(fr*100)+" % left");
  }
  return out;
}
function costRows(p){
  const used=usedVendors(p), sub=subscriptionVendors(p), unknownQ=quotaUnknownVendors(p);
  const api=used.filter(v=>!sub.includes(v) && !unknownQ.includes(v));
  const rows=api.map(v=>"<dt>"+esc(v)+" cost</dt><dd>"+(v==="codex" ? "measured by openai-usage (source: Codex ledgers) — not shown here" : "unknown — no cost source connected")+"</dd>").join("");
  return rows;
}
function mandateGauge(p){
  const m=p.mandate||{};
  if(!m.valid || !m.until) return gauge(null,"Mandate — days left","no valid machine-readable mandate in the graph — unknown (grey); the heartbeat end is shown separately and is not the mandate end","unknown","unknown");
  const leftMs = new Date(m.until)-new Date(p.generated_at);
  const days = Math.ceil(leftMs/86400000);
  const pct = Math.max(0,Math.min(100,days));
  const lvl = m.expired ? "red" : (m.near_expiry ? "amber" : "green");
  const val = m.expired ? "MANDATE EXPIRED" : (days+" days");
  const sub = "until mandate end "+fmtTime(m.until)+" · delivery boundary: "+(m.delivery_boundary||"not stated")+" · advance_allowed: "+(m.advance_allowed==null?"unknown":(m.advance_allowed?"yes":"no"))+" · heartbeat end is separate";
  return gauge(pct,"Mandate — days left",sub,val,lvl);
}
function panelAutopilot(p){
  const hb=p.heartbeat||{};
  if(!hb.installed) return '<section class="panel span7"><header><h2>Schedule and autopilot</h2><span class="src">heartbeat.json</span></header>' +
    '<div class="notice">□ No heartbeat is installed for this project. The autopilot state is therefore <strong>unknown</strong>, not safely off.</div>' +
    '<div class="gauges mt8">'+mandateGauge(p)+'</div>' +
    '<p class="faint">'+esc(p.mandate.note)+"</p></section>";
  const ticks = (hb.recent_ticks||[]).map(t=>{ const bad = typeof t.exit==="number" && t.exit!==0;
    return '<div class="tick'+(bad?" bad":"")+'" title="'+esc((t.at||"")+" — "+(t.outcome||""))+'"><span>'+esc(String(t.at||"").slice(11,16))+"</span></div>"; }).join("");
  const next = hb.next_tick_approx ? '<div class="tick next" title="next tick (approx.) '+esc(hb.next_tick_approx)+'"><span>next</span></div>' : "";
  const leftPct = hb.effective_until ? Math.max(0,Math.min(100, Math.round((new Date(hb.effective_until)-new Date(p.generated_at))/86400000))) : null;
  return '<section class="panel span7"><header><h2>Schedule and autopilot</h2><span class="src">heartbeat.json · heartbeat.log · session.lock</span></header>' +
    '<div class="rowflex"><div class="grow260"><dl class="kv">' +
    "<dt>Heartbeat</dt><dd>"+esc(hb.id||"unknown")+"</dd><dt>Scheduler</dt><dd>"+esc(hb.scheduler||"unknown")+"</dd>" +
    "<dt>Interval</dt><dd>"+(hb.interval_seconds? (hb.interval_seconds/60)+" min" : "unknown")+"</dd>" +
    "<dt>Last tick</dt><dd>"+(hb.last_tick? fmtTime(hb.last_tick.at)+" · "+esc(hb.last_tick.outcome||"")+" · exit "+esc(String(hb.last_tick.exit??"unknown")) : "unknown")+"</dd>" +
    "<dt>Next tick (approx.)</dt><dd>"+fmtTime(hb.next_tick_approx)+"</dd>" +
    "<dt>Effective end (heartbeat)</dt><dd>"+fmtTime(hb.effective_until)+"</dd>" +
    "<dt>Mandate end</dt><dd>"+((p.mandate&&p.mandate.valid)? fmtTime(p.mandate.until) : "unknown")+"</dd>" +
    "<dt>Delivery boundary (mandate)</dt><dd>"+esc((p.mandate&&p.mandate.delivery_boundary)||"unknown")+"</dd>" +
    "<dt>advance_allowed (mandate)</dt><dd>"+((p.mandate&&p.mandate.advance_allowed!=null)? (p.mandate.advance_allowed?"yes":"no") : "unknown")+"</dd>" +
    "<dt>Scheduler loaded</dt><dd>"+(hb.scheduler_loaded==null?"unknown":hb.scheduler_loaded?"yes":"no")+"</dd>" +
    "<dt>Session lock</dt><dd>"+(hb.session_live==null?"unknown":hb.session_live?"live coordinator session":"none live")+"</dd>" +
    "<dt>Tick in progress</dt><dd>"+(hb.run_lock_pid? "pid "+hb.run_lock_pid : "no")+"</dd></dl>" +
    '<h3 class="mt14">Run schedule — last tick</h3><div class="sched">'+ticks+next+'</div><p class="faint mt16">The dashed bar is the next approximate tick. Only the tick fields are shown (time, outcome, exit, SHA, mode) — never log content otherwise. The heartbeat never starts the cockpit and never writes to the registry.</p></div>' +
    '<div class="side210">'+mandateGauge(p)+gauge(leftPct==null?null:Math.min(100,leftPct),"Autopilot — days left*","until heartbeat end "+fmtTime(hb.effective_until), leftPct==null?"unknown":leftPct+" days") +
    '<p class="faint">* This is the <strong>heartbeat</strong> validity, not the mandate validity. The mandate gauge above shows the mandate end; the two ends are kept apart in text and value. '+esc(p.mandate.note)+"</p>" +
    (hb.last_run_out? '<p class="faint">last-run.out is not shown as content, only its size ('+hb.last_run_out.bytes+' bytes) and modification time.</p>' : "") + "</div></div></section>";
}
function leverHtml(r){
  return '<div class="lever mt10"><div class="lever-box"><div class="faint">CAPTAIN LEVER</div><div class="lever-track"><div class="lever-knob" data-lever title="Locked">LOCK</div></div><div class="faint">LOCKED</div></div>' +
    '<div class="grow280">'+chip("amber", (r.id||"decision")+" · reserved decision · task "+(r.task||"—"))+'<strong class="sep-title">'+esc(r.title||"Reserved decision")+"</strong>" +
    '<span class="muted fs13">Exact SHA: <span class="mono">'+esc(r.sha||"unknown")+"</span>. Proposed command:</span>" +
    (r.proposed_command? '<code class="cmd">'+esc(r.proposed_command)+"</code>" : "") +
    '<button class="btn-locked" data-lever aria-disabled="true">Approve in the terminal — clicking here does nothing</button>' +
    '<p class="faint">'+esc(r.note||"Only approval in the terminal or chat counts.")+" Once the decision is taken, the cockpit shows only the decision and its evidence.</p></div></div>";
}
function panelBlockers(p){
  const blocks = (p.blockers||[]).length ? p.blockers.map(b=>'<div class="blocker'+(b.level==="amber"?" amber":"")+'">'+chip(b.level, b.id+" · task "+b.task)+
    '<strong class="blk-title">'+esc(b.title)+"</strong><p>"+esc(b.detail)+"</p></div>").join("")
    : '<div class="notice">● No blockers in the snapshot.</div>';
  const qs = (p.questions||[]).filter(q=>!q.answered).map(q=>'<div class="blocker amber">'+chip("amber", q.id+" · unanswered")+
    '<p><strong class="c-ink">'+esc(q.text||("Question "+q.id))+"</strong><br>Answered in the terminal or the coordinator chat, never with a button here.</p></div>").join("");
  const warn = ((p.warnings||{}).size||[]).concat((p.warnings||{}).review_rounds||[]).map(w=>'<div class="blocker amber">'+chip("amber","warning")+"<p>"+esc(w)+"</p></div>").join("");
  const res = (p.reserved||[]).map(leverHtml).join("") ||
    '<div class="lever mt10"><div class="lever-box"><div class="faint">CAPTAIN LEVER</div><div class="lever-track"><div class="lever-knob" data-lever title="Locked">LOCK</div></div><div class="faint">LOCKED</div></div>' +
    '<div class="grow280">'+chip("unknown","no reserved decision in the snapshot") +
    '<p class="faint mt8">The lever is locked on purpose. The cockpit never carries out a decision — approve it in your own words in the terminal or the coordinator chat.</p>' +
    '<button class="btn-locked" data-lever aria-disabled="true">Approve in the terminal</button></div></div>';
  return '<section class="panel span5"><header><h2>Blockers and captain items</h2><span class="src">blocked_by · questions · gates</span></header>' + blocks + qs + warn + res + "</section>";
}
function panelGraph(p){
  const rows = p.tasks.map(t=>{
    const stale = t.review && t.real_tip && t.review.sha!==t.real_tip;
    return '<tr class="clickable" data-task="'+esc(t.id)+'"><td><strong>'+esc(t.id)+"</strong></td><td>"+esc(t.title||"")+'<br><span class="faint">scope <span class="mono">'+esc((t.scope||[]).join(", "))+"</span></span></td>" +
    "<td>"+statusChip(t,p)+"</td><td>"+esc((t.blocked_by||[]).join(", ")||"—")+"</td>" +
    '<td class="mono">'+esc(t.branch||"—")+"</td><td class='mono'>"+esc(t.base_sha||"—")+"</td>" +
    '<td class="mono">'+esc(t.tip_sha||"—")+"</td><td class='mono'>"+esc(t.real_tip||"unknown")+"</td>" +
    "<td>"+(t.review ? (stale ? chip("red","stale "+t.review.sha)
            : (t.real_tip ? chip("ok","covers the tip") : chip("unknown","unknown — real tip unknown, tip coverage not verified")))
            : chip("unknown","no review"))+"</td>" +
    "<td>"+chip(gateLevel(t.gate), t.gate)+"</td></tr>";
  }).join("");
  return '<section class="panel span12"><header><h2>Graph and frontier</h2><span class="src">plan jstack-graph · ready_tasks()</span></header>' +
    '<div class="graphwrap">'+graphSvg(p)+'</div><div class="legend"><span>✓ done</span><span>▶ in progress</span><span>▲ in review</span><span>◆ blocked or repairing</span><span>○ pending</span><span>Dashed frame = frontier (ready). Click a node or row for details.</span></div>' +
    '<p class="faint">Frontier: '+esc((p.frontier||[]).join(", ")||"none")+' — ready means ready, not started.</p>' +
    '<div class="tablewrap"><table><thead><tr><th>Id</th><th>Task</th><th>Status</th><th>Blocked by</th><th>Branch</th><th>Base</th><th>Saved tip</th><th>Real tip</th><th>Review</th><th>Gate</th></tr></thead><tbody>'+rows+"</tbody></table></div></section>";
}
function panelGit(p){
  const rows = (p.worktrees||[]).map(w=>"<tr><td class='mono'>"+esc(w.path)+'<br><span class="faint">task '+esc(w.task||"—")+"</span></td><td class='mono'>"+esc(w.branch||"—")+"</td><td class='mono'>"+esc(w.head||"unknown")+"</td>" +
    '<td class="num">'+(w.uncommitted==null?"unknown":w.uncommitted)+"</td><td class='num'>"+((w.ahead_integration==null&&w.behind_integration==null)?"unknown":("+"+(w.ahead_integration??"?")+" / −"+(w.behind_integration??"?")))+"</td><td>"+esc(w.upstream||"unknown")+"</td><td>"+esc(w.merged_reason||"unknown")+"</td></tr>").join("");
  return '<section class="panel span7"><header><h2>Git and worktrees</h2><span class="src">git worktree list · rev-list · status --porcelain</span></header>' +
    '<p class="faint mt0">Push state is relative to the last known upstream. The cockpit never runs <span class="mono">fetch</span>. A worktree is not a sandbox.</p>' +
    '<div class="tablewrap"><table><thead><tr><th>Worktree</th><th>Branch</th><th>HEAD</th><th>Uncommitted</th><th>Ahead / behind integration</th><th>Upstream (pushed?)</th><th>Merged?</th></tr></thead><tbody>'+(rows||'<tr><td colspan="7">□ No worktrees reported — git state unknown.</td></tr>')+"</tbody></table></div></section>";
}
function livenessChip(r){ return r.liveness==="live"?chip("ok","live"): r.liveness==="dead"?chip("unknown","ended"):chip("unknown","pid state unknown"); }
function panelAgents(p){
  if(!(p.runs||[]).length) return '<section class="panel span12"><header><h2>Agents</h2><span class="src">run registry</span></header><div class="notice">□ No registered runs. Without a registry the cockpit cannot say which agents exist.</div></section>';
  const cards = p.runs.map((r,i)=>'<button class="agent" data-run="'+i+'" aria-label="Agent details for '+esc(r.run_id||"")+'">' +
    '<span class="a-head"><span class="role">'+esc(r.role||"unknown")+'</span>'+livenessChip(r)+"</span>" +
    '<span class="faint mono runid">'+esc(r.run_id||"")+"</span>" +
    "<dl><dt>Task</dt><dd>"+esc(r.task||"—")+"</dd><dt>Vendor</dt><dd>"+esc(r.vendor||"unknown")+"</dd>" +
    "<dt>Model (requested)</dt><dd>"+esc(r.model_requested||"unknown")+"</dd><dt>Model (observed)</dt><dd>"+esc(r.model_observed||"unknown")+"</dd>" +
    "<dt>Worktree</dt><dd class='mono'>"+esc(r.worktree||"—")+"</dd><dt>Status</dt><dd>"+esc(r.status||"unknown")+"</dd>" +
    '<dt>Runtime</dt><dd>'+agentTime(r)+'</dd>' +
    "<dt>Last seen</dt><dd>"+fmtTime(r.last_seen_at)+"</dd>" +
    (r.quiet_minutes!=null && r.liveness==="live" ? "<dt>Quiet</dt><dd>"+r.quiet_minutes+" min (heuristic)</dd>" : "") + "</dl>" +
    '<span class="skills">'+(r.skills_declared||[]).map(s=>'<span class="tag decl">declared skill: '+esc(s)+"</span>").join("") +
    '<span class="tag">'+((r.context_declared||[]).length)+' declared context files</span><span class="tag obs">observed context: '+(r.context_observed==null?"unknown":r.context_observed.length+" files")+"</span>"+(r.agy?'<span class="tag obs">agy loaded skills: '+(r.agy.skills_loaded==null?"unknown":r.agy.skills_loaded.length)+"</span>":"")+"</span></button>").join("");
  return '<section class="panel span12"><header><h2>Agents</h2><span class="src">&lt;git-common-dir&gt;/jstack/runs/*.json'+(p.runs_corrupt? " · "+p.runs_corrupt+" corrupt file(s) skipped":"")+'</span></header>' +
    '<p class="faint mt0">Click an agent for declared and observed context. No agent is claimed to be sandboxed or isolated without evidence — the sandbox mode is not reported.</p>' +
    '<div class="agents">'+cards+"</div></section>";
}
function panelQuota(p){
  const agy=(p.quota||{}).agy||{};
  const gauges=quotaGauges(p), costs=costRows(p), used=usedVendors(p);
  const unknownQ=quotaUnknownVendors(p);
  const unknownNote = unknownQ.length ? '<p class="faint">'+unknownQ.map(v=>(v==="muse"?"Muse":"Agy")+" quota unknown for "+esc(v)+" — subscription quota collection failed; not API billing, so no cost row is shown").join("; ")+".</p>" : "";
  const bucketRows = subscriptionVendors(p).includes("agy") ? (agy.buckets||[]).map(b=>"<tr><td>"+esc(b.name||"unknown")+"</td><td class='num'>"+(b.remaining_fraction==null?"unknown":Math.round(b.remaining_fraction*100)+" %")+"</td><td>"+esc(b.reset_time||"unknown")+"</td></tr>").join("") : "";
  return '<section class="panel span5"><header><h2>Quota and cost</h2><span class="src">muse usage · agy usage</span></header>' +
    (gauges? '<div class="gauges">'+gauges+"</div>" : "") +
    (bucketRows? '<h3 class="mt12">Agy groups</h3><div class="tablewrap"><table class="minw280"><thead><tr><th>Group</th><th>Left</th><th>Resets</th></tr></thead><tbody>'+bucketRows+"</tbody></table></div>" : "") +
    (costs? '<h3 class="mt12">Cost (API billing)</h3><dl class="kv mt10">'+costs+"</dl>" : "") +
    unknownNote +
    (used.length && !gauges && !unknownQ.length ? '<p class="faint">No subscription quota applies to the vendors in use. For API billing, cost is the meter that matters.</p>' : "") +
    '<p class="faint">'+esc(p.quota_shared_note||"")+" Quota gauges show subscription account state only, and can never price an individual agent.</p></section>";
}
function panelEvidence(p){
  const ev = p.tasks.filter(t=>t.review||(t.verifications||[]).length||t.landed||t.repair).map(t=>{
    const bits=[];
    if(t.review) bits.push("Review: "+t.review.verdict+" on "+t.review.sha+" by "+t.review.reviewer+(t.real_tip&&t.review.sha!==t.real_tip?" — STALE, the tip is "+t.real_tip:""));
    (t.verifications||[]).forEach(v=>bits.push((v.kind==="invalid"?"Verification (invalid): ":v.attested===false?"Verification (CLI-run): ":"Verification (attested): ")+v.command+" → "+v.result+" on "+v.revision+" · criteria "+(v.criteria||[]).join(", ")+" · "+(v.environment||"")+(v.exit_code!=null?" · exit code "+v.exit_code:"")+(v.output_sha256?" · sha256 "+String(v.output_sha256).slice(0,12)+"…":"")));
    if(t.landed) bits.push("Landed: "+t.landed.tip_sha+" → "+t.landed.landing_sha);
    if(t.repair) bits.push("Repair: attempts "+(t.repair.attempts||[]).map(a=>a.n+"="+a.result).join(", ")+" of max "+t.repair.max_attempts);
    return '<tr class="clickable" data-task="'+esc(t.id)+'"><td><strong>'+esc(t.id)+"</strong></td><td>"+bits.map(esc).join("<br>")+"</td></tr>";
  }).join("");
  const tl = (p.timeline||[]).map(e=>'<li><time>'+esc(String(e.at||"").slice(0,16))+'</time><span class="dot dot-'+(e.kind==="ok"?"ok":e.kind==="red"?"red":e.kind==="amber"?"amber":"cyan")+'">'+(SHAPE[e.kind]||"◐")+'</span><span class="ev-muted">'+esc(e.text)+"</span></li>").join("");
  return '<section class="panel span12"><header><h2>Evidence and flight recorder</h2><span class="src">graph evidence · heartbeat ticks · registry</span></header>' +
    '<p class="faint mt0">Attested verifications are shown as claims; CLI-run verifications are shown with exit code and output hash from the Makeitso run itself. Briefs, reports and LOG.md are not shown as content.</p>' +
    (ev?'<div class="tablewrap"><table class="minw420"><thead><tr><th>Task</th><th>Evidence</th></tr></thead><tbody>'+ev+"</tbody></table></div>":'<div class="notice">□ No evidence recorded yet.</div>') +
    '<h3 class="mt14">Flight recorder — timeline</h3><ol class="tline">'+(tl||'<li><span class="ev-muted">□ No events in the snapshot.</span></li>')+"</ol></section>";
}
function panelQuality(p){
  const q=p.quality;
  if(!q) return "";
  if(q.policy_state!=="ok") return '<section class="panel span12"><header><h2>Quality</h2><span class="src">quality policy</span></header><div class="notice">Quality policy state: '+esc(q.policy_state||"unknown")+" "+esc((q.policy_errors||[]).join("; "))+"</div></section>";
  const lvl=s=>s==="pass"?"ok":(s==="fail"||s==="blocked")?"red":(s==="stale"||s==="missing"||s==="untrusted")?"amber":"unknown";
  const rows=p.tasks.filter(t=>q.tasks[t.id]).map(t=>{
    const x=q.tasks[t.id];
    const cs=x.checks.map(c=>chip(lvl(c.state),c.check+" "+c.state+(c.mandatory?"":" (advisory)"))+(c.reason?' <span class="faint">'+esc(c.reason)+"</span>":"")+(c.review?' <span class="faint mono">reviewed '+esc(c.review.sha||"-")+" · runner "+esc(c.review.runner||"-")+" · run "+esc(c.review.run_id||"-")+"</span>":"")).join("<br>");
    return '<tr class="clickable" data-task="'+esc(t.id)+'"><td><strong>'+esc(t.id)+"</strong></td><td>"+(cs||"no applicable checks")+"</td>" +
      "<td>failed verifications "+x.failed_verifications+" · review rounds "+x.review_rounds+" · repair attempts "+x.repair_attempts+"</td>" +
      "<td>"+esc(x.summary)+"<br>next: "+esc(x.next)+"</td></tr>";
  }).join("");
  const cand=q.candidate?chip(q.candidate.pass?"ok":"amber","candidate "+(q.candidate_sha||"-")+": candidate-stage checks "+(q.candidate.pass?"pass":q.candidate.states.join("/"))):chip("unknown","candidate "+(q.candidate_sha||"-")+": no candidate-stage checks");
  const live=(p.runs||[]).filter(r=>r.liveness==="live").map(r=>"<li>"+esc(r.task||"-")+" "+esc(r.role||"-")+" · profile "+esc(r.profile||"-")+" · model "+esc(r.model_requested||"-")+" · effort "+esc(r.effort||"-")+"</li>").join("");
  return '<section class="panel span12"><header><h2>Quality</h2><span class="src">quality policy · same checks as the gate</span></header>'+cand+
    '<div class="tablewrap"><table><thead><tr><th>Task</th><th>Checks</th><th>Attempts</th><th>Blocked because / next</th></tr></thead><tbody>'+rows+"</tbody></table></div>"+
    '<h3 class="mt12">Active agent runs</h3>'+(live?"<ul>"+live+"</ul>":'<p class="faint">No live runs.</p>')+"</section>";
}
function sourceAges(p){
  const s=p.sources||{}; const names={plan:"plan",registry:"registry",heartbeat:"heartbeat",git:"git",quota:"quota",agy:"agy"};
  return '<div class="srcages">'+Object.keys(names).map(k=>{ const e=s[k]||{};
    return '<span class="tag" title="'+esc(e.error||"")+'">'+names[k]+': '+(e.age_seconds==null?"unknown":fmtAge(e.age_seconds))+'</span>'; }).join("")+"</div>";
}
function projectCards(p){
  const list = p.projects||[];
  if(!list.length) return '<section class="panel"><div class="notice">□ No projects are registered yet. Register a project with <span class="mono">makeitso project register PLAN.md</span> — the machine registry lives in <span class="mono">~/.local/share/jstack/projects.json</span>.</div></section>';
  return list.map(card=>'<a class="card" href="/p/'+esc(card.id)+'/" aria-label="Open cockpit for '+esc(card.name)+'">' +
    '<span class="card-head"><h2>'+esc(card.name)+"</h2>"+chip(card.worst_level, "worst lamp: "+(card.worst_word||"UNKNOWN"))+"</span>" +
    '<span class="faint mono card-plan">'+esc(card.plan_path||"unknown")+" · HEAD "+esc(card.repo_head_short||"unknown")+"</span>" +
    (card.broken? '<span class="card-row">'+chip("unknown","UNKNOWN — broken project entry")+"</span>" +
      '<span class="card-meta">'+esc(card.error||"project entry cannot be read")+". Other projects still respond.</span>"
      : '<span class="card-row">'+chip("info", (card.counts.live_runs||0)+" live agents of "+(card.counts.total_runs||0))+
      chip(card.counts.blockers?"red":"ok", (card.counts.blockers||0)+" blockers")+
      chip(card.counts.open_questions?"amber":"ok", (card.counts.open_questions||0)+" unanswered questions")+
      chip(card.counts.reserved?"amber":"unknown", (card.counts.reserved||0)+" reserved decisions")+
      (card.counts.quality_blocked!=null?chip(card.counts.quality_blocked?"red":"ok", card.counts.quality_blocked+" quality blockers"):"")+"</span>" +
      '<span class="card-meta">Tasks done: '+esc(String(card.counts.done_tasks||0))+" of "+esc(String(card.counts.total_tasks||0))+" · frontier: "+esc((card.frontier||[]).join(", ")||"—")+"</span>" +
      '<span class="segs" aria-hidden="true">'+Array.from({length:10},(_,i)=>'<span class="seg'+(card.counts.total_tasks && i < Math.round(10*card.counts.done_tasks/card.counts.total_tasks)?" on":"")+'"></span>').join("")+"</span>" +
      '<span class="card-row"><span class="tag">autopilot: '+(card.next_tick_approx? "next tick ≈ "+fmtTime(card.next_tick_approx) : "unknown")+'</span><span class="tag">integration: '+esc(card.integration_branch||"unknown")+"</span></span>" +
      '<span class="card-lamps">'+(card.lamps||[]).filter(l=>l.level==="red"||l.level==="amber").map(lampHtml).join("")+
      ((card.lamps||[]).every(l=>l.level==="green"||l.level==="ok"||l.level==="unknown")?'<span class="faint">No red or amber lamps.</span>':"")+"</span>") +
    '<span class="card-open">Open cockpit →</span></a>').join("");
}
let section="Overview", scopeFilter="All", paused=false, returnTo=null;
const navItems=["Overview","Tasks","Agents","Quality","Resources","Evidence"];
const symbol=(path)=>'<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="'+path+'"/></svg>';
const icons=["M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z","M4 5l2 2 3-4 M12 5h9 M4 12l2 2 3-4 M12 12h9 M4 19l2 2 3-4 M12 19h9","M5 6h14a2 2 0 0 1 2 2v10H3V8a2 2 0 0 1 2-2 M12 3v3 M8 11v2 M16 11v2 M7 18v2 M17 18v2","M12 2l8 3v7q0 6-8 10-8-4-8-10V5z M8 12l3 3 5-6","M2 12h5l3-9 4 18 3-9h5","M5 3h10l4 4v14H5z M9 11h6 M9 15h6 M9 7h2"];
const mark='<span class="brand" aria-label="MAKEITSO COCKPIT"><svg width="30" height="30" viewBox="0 0 64 64" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"><path d="M11 18H27"/><path d="M27 18L41 28"/><path d="M11 46H27"/><path d="M27 46L41 36"/><path d="M41 28L53 32"/><path d="M41 36L53 32"/></g><g fill="currentColor"><circle cx="11" cy="18" r="5"/><circle cx="27" cy="18" r="5"/><circle cx="41" cy="28" r="5"/><circle cx="11" cy="46" r="5"/><circle cx="27" cy="46" r="5"/><circle cx="41" cy="36" r="5"/><circle cx="53" cy="32" r="7"/></g></svg>Makeitso <span>Cockpit</span></span>';
function agentTime(r){
  if(r.runtime_seconds==null) return "Unknown";
  const seconds=Number(r.runtime_seconds);
  return '<span class="runtime" data-base="'+seconds+'" data-live="'+(!STATIC_EXPORT && r.liveness==="live")+'">'+fmtRuntime(r.runtime_seconds)+'</span>';
}
function activeAgents(p){
  const runs=p.runs||[], live=runs.filter(r=>r.liveness==="live");
  const cards=live.map((r,i)=>{
    const task=p.tasks.find(t=>t.id===r.task);
    const title=task?.title||r.task||"No task linked";
    const role=r.role||"Agent", model=r.model_observed||r.model_requested||r.vendor||"Unknown";
    const kind=role==="reviewer"?"violet":role==="builder"?"mint":"blue";
    return '<button class="worker '+kind+'" data-run="'+runs.indexOf(r)+'">'+
      '<span class="worker-head"><span class="bot">'+symbol(icons[2])+'</span><strong>'+esc(role)+'</strong><span class="indicator"><i></i>'+(STATIC_EXPORT?"At capture":"Live")+'</span></span>'+
      '<span class="assignment">'+esc(title)+'</span><span class="secondary">'+esc(r.task||"—")+' · '+esc(model)+(r.model_requested&&!r.model_observed?" (requested)":"")+'</span>'+
      '<span class="worker-foot">'+symbol("M12 3a9 9 0 1 0 .01 0 M12 7v5l3 2")+agentTime(r)+
      '<span class="signal" aria-hidden="true">'+Array.from({length:16},()=>"<b></b>").join("")+'</span></span></button>';
  }).join("");
  return '<div class="section-title"><h2>Active agents <span class="counter">'+live.length+'</span></h2><button class="linkbtn" data-view="Agents">All runs ↗</button></div>'+
    (live.length?'<div class="workers">'+cards+'</div>':'<div class="empty">'+symbol(icons[2])+(runs.length?"No registered agent is confirmed live.":"No registered runs. Agent activity is unknown.")+'</div>');
}
function clockLabel(ms){return new Date(ms).toLocaleTimeString("en-GB",{hour:"2-digit",minute:"2-digit"});}
function runTimeline(p){
  const end=Date.parse(p.generated_at);
  const runs=(p.runs||[]).map((r,i)=>({r,i,a:Date.parse(r.started_at),b:r.liveness==="live"?end:Date.parse(r.ended_at)}))
    .filter(x=>Number.isFinite(x.a)&&Number.isFinite(x.b)&&x.a<=x.b&&x.a<=end&&x.b<=end)
    .sort((a,b)=>b.b-a.b||a.a-b.a).slice(0,8);
  if(!runs.length) return "";
  const start=Math.min(end-60000,...runs.map(x=>x.a)), span=end-start;
  const labels=Array.from({length:5},(_,i)=>"<span>"+clockLabel(start+span*i/4)+"</span>").join("");
  const bars=runs.map(({r,i,a,b})=>{
    const left=100*(a-start)/span, width=100*(b-a)/span, live=r.liveness==="live";
    const kind=live?(r.role==="reviewer"?"violet":"mint"):(r.exit_code?"coral":"past");
    return '<button class="lane '+kind+'" data-run="'+i+'" title="'+esc(r.run_id)+' · '+clockLabel(a)+' – '+clockLabel(b)+'"><span>'+esc(r.task||"—")+' · '+esc(r.role||"Agent")+'</span>'+
      '<svg viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true"><rect class="bar" x="'+left+'" y="1" width="'+width+'" height="6" rx=".7" ry="3"/>'+
      (live?'<path class="trail" d="M'+left+' 4H100" stroke-dasharray="1 2"/>':"")+
      '</svg><span>'+(live?(STATIC_EXPORT?"Running":"Live"):esc(r.status||"Ended"))+'</span></button>';
  }).join("");
  return '<div class="section-title"><h2>Run timeline</h2><small>Latest '+runs.length+' · local time</small></div><div class="trace panel"><div class="axis">'+labels+'</div>'+bars+'</div>';
}
const actionNames={run_review:"Request review",run_check:"Run check",answer_question:"Decision needed",repair:"Repair",escalate:"Operator needed",candidate_verification:"Verify candidate",transition:"Transition",start:"Ready to start",wait:"Waiting"};
function runPlan(p){
  const s=p.schedule;
  if(!s) return '<div class="empty">Schedule unavailable. Check plan validation and the repository.</div>';
  const items=p.tasks.map(t=>{
    const actions=s.actions[t.id]||[], action=actions[0]||{};
    const active=(p.runs||[]).find(r=>r.task===t.id&&r.liveness==="live");
    const deferred=s.deferred.includes(t.id), operator=s.operator.includes(t.id);
    const group=operator?"Attention":active?"Running":deferred||action.kind==="wait"?"Waiting":
      s.start_wave.includes(t.id)||actions.length?"Next":"Other";
    const info=operator?(action.failure_class||action.question||action.check):active?active.role:
      deferred?"Shared work area":action.waiting_on?.join(", ")||action.check;
    const label=operator?actionNames[action.kind]:active?"In progress":deferred?"Deferred":
      actionNames[action.kind]||STATUS[t.status]?.sv||"Unknown";
    return {t,group,info,label};
  });
  const groups=["Attention","Running","Next","Waiting","Other"];
  const filters=["All",...groups].map(k=>'<button data-filter="'+k+'" aria-pressed="'+(k===scopeFilter)+'">'+k+' <span>'+items.filter(x=>k==="All"||x.group===k).length+'</span></button>').join("");
  const rows=items.filter(x=>scopeFilter==="All"||x.group===scopeFilter).sort((a,b)=>groups.indexOf(a.group)-groups.indexOf(b.group)).map(({t,group,label,info})=>
    '<button class="plan-row" data-task="'+esc(t.id)+'"><span class="taskcode">'+esc(t.id)+'</span><strong>'+esc(t.title||t.id)+'</strong><span class="state '+group+'">'+esc(label)+'</span><span class="reason">'+esc(info||"—")+'</span><span aria-hidden="true">›</span></button>').join("");
  return '<div class="section-title"><h2>Run schedule</h2><button class="linkbtn" data-view="Tasks">Dependency graph ↗</button></div>'+
    '<div class="panel queue"><div class="filters" role="group" aria-label="Filter schedule">'+filters+'</div>'+
    (s.start_wave.length?'<div class="wave">'+symbol("M4 5h16M4 12h16M4 19h16")+'Can start together <strong>'+esc(s.start_wave.join(" · "))+'</strong></div>':"")+
    (rows||'<div class="empty">No tasks in this view.</div>')+'</div>';
}
function reviewQueue(p){
  const q=p.quality;
  if(!q||!q.review_order) return "";
  const list=q.review_order.filter(id=>q.tasks[id].risk.score>0).map(id=>{
    const row=q.tasks[id], risk=row.risk, x=risk.signals;
    return '<button data-task="'+esc(id)+'" class="risk-row"><strong>'+esc(id)+'</strong><span>'+x.failed_checks+' failing checks · '+x.failed_verifications+' failed runs · '+x.repairs+' repairs · '+x.review_rounds+' review rounds</span><strong>'+esc(risk.priority)+' · '+risk.score+'</strong></button>';
  }).join("");
  return '<div class="section-title"><h2>Review priority</h2><small>Advisory only</small></div><div class="panel">'+(list||'No recorded risk signals.')+'</div>';
}
function overview(p){
  const done=p.tasks.filter(t=>t.status==="done").length, n=p.tasks.length;
  const progress=n?Math.round(done/n*100):0;
  const group=(value,label)=>'<div class="stat"><strong>'+value+'</strong><span>'+label+'</span></div>';
  const summary='<section class="summary"><div class="meter"><svg width="74" height="74" viewBox="0 0 80 80" aria-hidden="true"><circle cx="40" cy="40" r="34" fill="none" stroke="var(--line2)" stroke-width="6"/><circle class="arc" cx="40" cy="40" r="34" pathLength="100" stroke-dasharray="'+progress+' 100" transform="rotate(-90 40 40)" fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="6"/></svg><strong>'+(n?progress+"%":"—")+'</strong></div>'+
    group(done+" / "+n,"Tasks done")+group(p.schedule?p.schedule.start_wave.length:"—","Ready to start")+
    group(p.tasks.filter(t=>t.status==="review").length,"In review")+group(p.schedule?p.schedule.operator.length:"—","Need attention")+'</section>';
  return summary+activeAgents(p)+runTimeline(p)+runPlan(p);
}
function viewBody(p){
  if(section==="Overview") return overview(p);
  if(section==="Quality") return reviewQueue(p)+'<div class="grid">'+(panelQuality(p)||'<div class="panel span12">No quality policy is configured.</div>')+'</div>';
  if(section==="Agents") return '<div class="grid">'+panelAgents(p)+'</div>'+runTimeline(p);
  if(section==="Tasks") return runPlan(p)+'<div class="grid">'+panelGraph(p)+panelBlockers(p)+panelAutopilot(p)+'</div>';
  if(section==="Resources") return '<div class="grid">'+panelGit(p)+panelQuota(p)+'</div>'+sourceAges(p);
  return '<div class="grid">'+panelEvidence(p)+'</div>';
}
function selectView(name,filter){
  if(name) section=name;
  if(filter) scopeFilter=filter;
  render();
  const target=app.querySelector(name?'nav [aria-current="page"]':'.filters [aria-pressed="true"]');
  if(target){
    target.focus({preventScroll:true});
    target.scrollIntoView({block:"nearest",inline:"nearest"});
  }
  if(name) window.scrollTo(0,0);
}
function renderOverview(p){
  app.innerHTML =
    '<div class="topbar"><div class="topbar-in">' +
    mark +
    '<span class="crumbs">Control tower — all projects</span>' +
    '<span class="top-meta"><span class="pill readonly">READ-ONLY — the plan is the source of truth</span>' +
    '<span class="pill">Snapshot '+fmtTime(p.generated_at)+"</span>" +
    (STATIC_EXPORT? '<span class="pill">static export</span>' : '<button class="refreshbtn" id="refreshBtn" type="button">Refresh now</button><span class="pill">polling '+p.poll_seconds+' s · last success '+fmtTime(lastOkAt)+'</span>') +
    "</span></div></div>" +
    '<main class="wrap">' +
    '<div class="pagehead"><h1>Control tower — all Makeitso projects on this machine</h1></div>' +
    '<p class="muted">One server and one port for the whole machine. Each card is a project with its own plan, its own worktrees and its own run registry. Click a project to open its cockpit. Read-only overview — the plan and CLI gates of each project still decide its status.</p>' +
    '<div class="stale" id="stale">◆ STALE SNAPSHOT — last successful fetch '+fmtTime(lastOkAt)+'.</div>' +
    ((p.registry&&p.registry.error)? '<p class="muted">Registry error: '+esc(p.registry.error)+' Never overwrite a broken registry — fix or unregister the entry in the terminal.</p>' : "") +
    '<div class="cards">'+projectCards(p)+"</div>" +
    '<div class="grid"><section class="panel span12"><header><h2>Shared quota per account</h2><span class="src">quota is fetched once per account for all projects</span></header>' +
    (quotaGauges(p)? '<div class="gauges">'+quotaGauges(p)+"</div>" : '<p class="faint">No subscription quota data for any account.</p>') +
    '<p class="faint">'+esc(p.quota_shared_note||"")+" Quota gauges show subscription account state only, and can never price an individual agent.</p></section></div>" +
    (p.errors&&p.errors.length? '<p class="faint">Source errors: '+esc(p.errors.join("; "))+"</p>" : "") +
    '<footer>One cockpit server for the whole machine on one port. The cockpit is never a second source of truth: the plan and the CLI gates decide status, and nothing on the page can change the plan, the registry or the repo.</footer></main>';
  const rb=document.getElementById("refreshBtn");
  if(rb) rb.addEventListener("click", ()=>{ fetchSnapshot(true); });
  window.scrollTo(0,0);
}
function render(){
  const p=SNAPSHOT; if(!p){ app.innerHTML='<main class="wrap"><p class="muted">□ No snapshot yet.</p></main>'; return; }
  if(p.mode==="overview"){ renderOverview(p); return; }
  const proj=p.project||{};
  const crumbs = p.mode==="multi" ? '<span class="crumbs"><a href="/">Control tower — all projects</a><span aria-hidden="true">›</span><label class="faint">Project <select class="pswitch" id="pswitch" aria-label="Switch project">'+
    (p.project_switcher||[]).map(s=>'<option value="'+esc(s.id)+'"'+(s.id===p.project_id?" selected":"")+">"+esc(s.name)+"</option>").join("")+"</select></label></span>" : "";
  const warnings=(p.lamps||[]).filter(l=>l.level==="red"||l.level==="amber");
  const unknown=(p.lamps||[]).filter(l=>l.level==="unknown");
  const healthOpen=app.querySelector(".health[open]");
  const tabs=navItems.map((v,i)=>'<button data-view="'+v+'"'+(section===v?' aria-current="page"':'')+'>'+symbol(icons[i])+v+'</button>').join("");
  const refresh=STATIC_EXPORT?'<span class="pill">'+(p.demo?"Fictional demo":"Static export")+'</span>':
    '<span class="pill">Polling '+p.poll_seconds+' s</span><button class="refreshbtn" id="refreshBtn" type="button">Refresh now</button>';
  const before=document.activeElement, focusId=before?.id, focusView=before?.dataset?.view;
  const navLeft=app.querySelector("nav")?.scrollLeft||0;
  const filterLeft=app.querySelector(".filters")?.scrollLeft||0;
  app.innerHTML='<div class="topbar"><div class="topbar-in">'+mark+crumbs+
    '<span class="top-meta"><span class="pill readonly">READ-ONLY</span><span class="pill">Snapshot '+fmtTime(p.generated_at)+'</span>'+refresh+
    ((!STATIC_EXPORT||p.demo)?'<button class="refreshbtn" data-motion aria-pressed="'+paused+'">'+(paused?"Resume motion":"Pause motion")+'</button>':"")+
    '</span></div></div><main class="wrap"><div class="stale" role="alert" id="stale">STALE SNAPSHOT — Last success '+fmtTime(lastOkAt)+'. Live indicators paused.</div>'+
    '<div class="pagehead"><h1>'+esc(proj.name||"Project")+'</h1><span class="branch">'+symbol("M6 4v11 M18 8q0 7-12 7 M6 15a3 3 0 1 0 .1 0 M18 3a2.5 2.5 0 1 0 .1 0")+
    esc(proj.integration_branch||"main")+' · '+esc(proj.candidate_sha_short||proj.repo_head_short||"unknown")+'</span>'+
    '<details class="health"'+(healthOpen?" open":"")+'><summary>System status · <strong>'+warnings.length+(warnings.length===1?' alert':' alerts')+'</strong> · '+unknown.length+' unknown ▾</summary>'+
    (p.lamps||[]).map(l=>'<div>'+lampHtml(l)+' <span class="muted">'+esc(l.detail)+'</span></div>').join("")+
    '<p class="mono">'+esc(proj.plan_path||"")+' · HEAD '+esc(proj.repo_head_short||"unknown")+' · Candidate '+esc(proj.candidate_sha_short||"unknown")+'</p>'+sourceAges(p)+'</details></div>'+
    ((p.errors||[]).length?'<div class="notice warn">'+esc(p.errors.join("; "))+'</div>':"")+
    '<nav aria-label="Project views">'+tabs+'</nav><div id="view">'+viewBody(p)+'</div>'+
    '<footer>Read-only · The plan and CLI gates determine status. Select a task or agent for details.</footer></main>';
  app.classList.toggle("moving",!paused&&!snapshotStale&&(!STATIC_EXPORT||p.demo===true));
  const nav=app.querySelector("nav"), filters=app.querySelector(".filters");
  if(nav) nav.scrollLeft=navLeft;
  if(filters) filters.scrollLeft=filterLeft;
  if(snapshotStale) document.getElementById("stale")?.classList.add("show");
  app.querySelectorAll("tr[data-task]").forEach(row=>row.setAttribute("tabindex","0"));
  if(focusId&&focusId!=="app") document.getElementById(focusId)?.focus({preventScroll:true});
  else if(navItems.includes(focusView)) app.querySelector('nav [aria-current]')?.focus({preventScroll:true});
  const rb=document.getElementById("refreshBtn");
  if(rb) rb.addEventListener("click", ()=>{ fetchSnapshot(true); });
  const sw=document.getElementById("pswitch");
  if(sw) sw.addEventListener("change", ()=>{ if(sw.value) location.href="/p/"+sw.value+"/"; });
}
function openDrawer(html){
  if(!drawer.classList.contains("open")) returnTo=document.activeElement;
  drawer.innerHTML=html; drawer.classList.add("open"); overlay.classList.add("open");
  app.inert=true; drawer.scrollTop=0; drawer.querySelector(".xbtn")?.focus();
}
function closeDrawer(){
  if(!drawer.classList.contains("open")) return;
  drawer.classList.remove("open"); overlay.classList.remove("open"); app.inert=false;
  if(returnTo?.isConnected) returnTo.focus({preventScroll:true});
  else app.querySelector("nav [aria-current]")?.focus({preventScroll:true});
}
function drawerTask(id){
  const p=SNAPSHOT; const t=(p.tasks||[]).find(x=>x.id===id); if(!t) return;
  drawer.dataset.task=id; delete drawer.dataset.run;
  const stale=t.review&&t.real_tip&&t.review.sha!==t.real_tip;
  const runs=(p.runs||[]).filter(r=>r.task===t.id);
  const quality=p.quality?.tasks?.[id];
  const next=p.schedule?.actions?.[id]||[];
  openDrawer('<header><div><span class="faint">TASK</span><h2>'+esc(t.id)+" — "+esc(t.title||"")+"</h2>"+statusChip(t,p)+" "+chip(gateLevel(t.gate),"gate: "+t.gate)+'</div><button class="xbtn" data-close aria-label="Close">✕</button></header>' +
   ((p.questions||[]).filter(q=>t.blocked_by?.includes(q.id)).map(q=>'<section><h3>'+esc(q.id)+'</h3><p>'+esc(q.text)+'</p></section>').join(""))+
   (next.length?'<section><h3>Next actions</h3>'+next.map(a=>'<p>'+esc(actionNames[a.kind]||a.kind)+' · '+esc(a.check||a.question||a.waiting_on?.join(", ")||a.failure_class||"See plan")+'</p>').join("")+'</section>':"")+
   (quality?'<section><h3>Quality</h3><p>'+esc(quality.summary)+'</p><p>'+esc(quality.next)+'</p></section>':"")+
   '<section><h3>Graph and git</h3><dl class="kv"><dt>Blocked by</dt><dd>'+esc((t.blocked_by||[]).join(", ")||"none")+"</dd><dt>Scope</dt><dd class='mono'>"+esc((t.scope||[]).join(", "))+"</dd>" +
   "<dt>Traces to</dt><dd>"+esc((t.traces_to||[]).join(", "))+"</dd><dt>Branch</dt><dd class='mono'>"+esc(t.branch||"—")+"</dd><dt>Base</dt><dd class='mono'>"+esc(t.base_sha||"—")+"</dd>" +
   "<dt>Saved tip</dt><dd class='mono'>"+esc(t.tip_sha||"—")+"</dd><dt>Real tip</dt><dd class='mono'>"+esc(t.real_tip||"unknown")+"</dd>" +
   "<dt>Worktree</dt><dd class='mono'>"+esc(t.worktree||"—")+"</dd></dl></section>" +
   '<section><h3>Review</h3>'+(t.review? '<dl class="kv"><dt>Reviewed SHA</dt><dd class="mono">'+esc(t.review.sha)+"</dd><dt>Verdict</dt><dd>"+esc(t.review.verdict||"unknown")+"</dd><dt>Reviewer</dt><dd>"+esc(t.review.reviewer||"unknown")+"</dd></dl>"+
     (stale?'<div class="notice warn mt8">◆ The review is stale: it covers '+esc(t.review.sha)+" but the real branch tip is "+esc(t.real_tip)+". The evidence does not cover the code that would land.</div>":"")
     : '<div class="notice">□ No review recorded.</div>')+"</section>" +
   '<section><h3>Verifications <span class="faint">(attested or CLI-run; the cockpit never runs them itself)</span></h3>'+((t.verifications||[]).length?
     t.verifications.map(v=>'<code class="cmd">'+esc(v.command||"")+"</code><dl class='kv'><dt>Source</dt><dd>"+esc(v.kind==="invalid"?"invalid verification":v.attested===false?"CLI-run verification":"attested")+"</dd><dt>Result</dt><dd>"+esc(v.result||"unknown")+"</dd><dt>Revision</dt><dd class='mono'>"+esc(v.revision||"—")+"</dd><dt>Environment</dt><dd>"+esc(v.environment||"unknown")+"</dd><dt>Covered criteria</dt><dd>"+esc((v.criteria||[]).join(", "))+"</dd>"+(v.exit_code!=null?"<dt>Exit code</dt><dd>"+esc(String(v.exit_code))+"</dd>":"")+(v.output_sha256?"<dt>Output SHA256</dt><dd class='mono'>"+esc(v.output_sha256)+"</dd>":"")+"</dl>").join("")
     :'<div class="notice">□ No verifications recorded.</div>')+"</section>" +
   (t.repair?'<section><h3>Repair</h3><p class="muted">Max '+esc(String(t.repair.max_attempts??"unknown"))+" attempts: "+(t.repair.attempts||[]).map(a=>"attempt "+esc(String(a.n??"?"))+" = "+esc(a.result||"unknown")).join(", ")+".</p></section>":"") +
   (t.landed?'<section><h3>Landing</h3><dl class="kv"><dt>Task tip</dt><dd class="mono">'+esc(t.landed.tip_sha||"—")+"</dd><dt>Landing SHA</dt><dd class='mono'>"+esc(t.landed.landing_sha||"—")+"</dd></dl></section>":"") +
   '<section><h3>Runs for this task</h3>'+(runs.length? runs.map(r=>'<p class="m4"><span class="mono">'+esc(r.run_id||"")+"</span> — "+esc(r.role||"")+", "+esc(r.vendor||"")+", "+esc(r.status||"")+"</p>").join("") : '<p class="muted">No registered runs.</p>')+"</section>" +
   '<section><div class="notice">Diff files from git show what changed. They do not prove what was in the context of a model.</div></section>');
}
function fileList(files, kind){
  if(files==null) return '<div class="notice">□ Unknown — no reliable source yet. The cockpit does not guess.</div>';
  if(!files.length) return '<div class="notice">□ No files observed with the current collection.</div>';
  return '<ul class="filelist">'+files.map(f=>'<li><span class="mono">'+esc(f.path||"")+'</span><span class="faint">'+(f.bytes==null?"unknown":f.bytes+' bytes')+" · sha256 "+esc(f.sha256_12||"unknown")+"… · "+kind+"</span></li>").join("")+"</ul>";
}
function agySection(r){
  const a=r.agy; if(!a) return "";
  if(a.status!=="ok") return '<section><h3>Agy observed context</h3><div class="notice">□ Agy adapter: unknown'+(a.reason? " — "+esc(a.reason):"")+'</div></section>';
  const n=v=>v==null?"unknown":v;
  const tools=Object.keys(a.tool_calls||{}).map(k=>k+" × "+a.tool_calls[k]).join(", ");
  const tu=a.token_usage;
  const tok=tu? ("in "+n(tu.input_tokens)+" · out "+n(tu.output_tokens)+" · cache read "+n(tu.cache_read_tokens)+" · cache write "+n(tu.cache_write_tokens)+" · thinking "+n(tu.thinking_output_tokens)+" · response "+n(tu.response_output_tokens)+" · steps "+n(tu.steps_with_usage)):"unknown";
  const paths=list=>list==null?"unknown":(list.length?list.map(x=>esc(x)).join("<br>"):"none");
  return '<section><h3>Agy observed context</h3><dl class="kv">' +
   '<dt>Model (observed)</dt><dd>'+esc(a.model||"unknown")+'</dd>' +
   '<dt>Workspace</dt><dd class="mono">'+esc(a.workspace||"unknown")+'</dd>' +
   '<dt>Cwd</dt><dd class="mono">'+esc(a.cwd||"unknown")+'</dd>' +
   '<dt>Start</dt><dd>'+fmtTime(a.started_at)+'</dd><dt>End</dt><dd>'+fmtTime(a.ended_at)+'</dd>' +
   '<dt>Conversation status</dt><dd>'+esc(a.conversation_status||"unknown")+(a.termination_reason? " (end: "+esc(a.termination_reason)+")" : "")+'</dd>' +
   '<dt>Last step status</dt><dd>'+esc(a.last_step_status||"unknown")+'</dd>' +
   '<dt>Tool calls</dt><dd>'+esc(tools||"unknown")+'</dd>' +
   '<dt>Token usage</dt><dd>'+esc(tok)+'</dd></dl>' +
   '<p class="faint">Files read by file tools (lower bound — run_command side effects are not visible):</p><p class="mono">'+paths(a.files_read)+'</p>' +
   '<p class="faint">Files edited by file tools (lower bound):</p><p class="mono">'+paths(a.files_edited)+'</p>' +
   '<p><span class="tag obs">LOADED SKILLS (shown separately, never as invoked)</span></p><p class="muted">'+esc(a.skills_loaded==null?"unknown":(a.skills_loaded.join(", ")||"none loaded in the source"))+'</p>' +
   '<p><span class="tag obs">INVOKED SKILLS</span></p><p class="muted">'+esc(a.skills_invoked_note||"unknown")+'</p></section>';
}
function drawerRun(idx){
  const r=(SNAPSHOT.runs||[])[idx]; if(!r) return;
  drawer.dataset.run=r.run_id; delete drawer.dataset.task;
  openDrawer('<header><div><span class="faint">AGENT / RUN</span><h2>'+esc(r.role||"unknown")+" — "+esc(r.vendor||"unknown")+'</h2><span class="mono faint">'+esc(r.run_id||"")+'</span><div class="mt6">'+livenessChip(r)+" "+chip("info","status: "+(r.status||"unknown"))+'</div></div><button class="xbtn" data-close aria-label="Close">✕</button></header>' +
   '<section><h3>Run</h3><dl class="kv"><dt>Task</dt><dd>'+esc(r.task||"—")+"</dd><dt>Model requested</dt><dd>"+esc(r.model_requested||"unknown")+"</dd><dt>Model observed</dt><dd>"+esc(r.model_observed||"unknown")+"</dd><dt>Effort</dt><dd>"+esc(r.effort||"unknown")+"</dd>" +
   "<dt>Worktree</dt><dd class='mono'>"+esc(r.worktree||"—")+"</dd><dt>Branch</dt><dd class='mono'>"+esc(r.branch||"—")+"</dd>" +
   '<dt>Started</dt><dd>'+fmtTime(r.started_at)+'</dd><dt>Runtime</dt><dd>'+fmtRuntime(r.runtime_seconds)+"</dd>" +
   "<dt>Liveness detail</dt><dd>"+esc(r.liveness_detail||"unknown")+"</dd>"+(r.parent_run?"<dt>Parent run</dt><dd class='mono'>"+esc(r.parent_run)+"</dd>":"")+"</dl></section>" +
   '<section><h3>Sandbox and profile</h3><div class="notice warn">□ Sandbox mode: <strong>unknown — not proven</strong>. ' +
     "A worktree of its own is not a sandbox, so the cockpit never says that an agent is isolated or sandboxed. " + (r.profile? "Profile (claim in the registry): "+esc(r.profile) : "No agent profile is registered for this run.") + "</div></section>" +
   '<section><h3>Skills</h3><p><span class="tag decl">DECLARED AT START</span></p><p class="muted">'+esc((r.skills_declared||[]).join(", ")||"none declared")+"</p>" +
   '<p><span class="tag obs">OBSERVED AFTERWARDS</span></p><p class="muted">'+(r.skills_observed? esc(r.skills_observed.join(", ")) : "unknown — no uniform vendor source proves invoked skills per session")+"</p></section>" +
   '<section><h3>Context files — declared at start</h3><p class="faint">This is the only vendor-independent record: the brief declaration, stored with a hash in the registry. Path, size and the first 12 hash characters are shown — never file contents.</p>'+fileList(r.context_declared,"declared")+"</section>" +
   '<section><h3>Context files — observed afterwards</h3><p class="faint">'+esc(r.context_observed_note||"unknown")+"</p>"+fileList(r.context_observed,"observed")+"</section>" + agySection(r));
}
/* Interaction: detail drawers + the locked lever. The lever never acts. */
document.addEventListener("click", e=>{
  const view=e.target.closest("[data-view]"), filter=e.target.closest("[data-filter]");
  if(view||filter){
    selectView(view?.dataset.view,filter?.dataset.filter);
    document.getElementById("view")?.classList.add("enter");
    return;
  }
  if(e.target.closest("[data-motion]")){
    paused=!paused;
    app.classList.toggle("moving",!paused&&!snapshotStale);
    const btn=e.target.closest("[data-motion]");
    btn.textContent=paused?"Resume motion":"Pause motion";
    btn.setAttribute("aria-pressed",String(paused));
    return;
  }
  const lever=e.target.closest("[data-lever]");
  if(lever){ lever.classList.remove("shake"); void lever.offsetWidth; lever.classList.add("shake");
    toast("The lever is locked. The cockpit never carries out a reserved decision — approve it in your own words in the terminal or the coordinator chat."); return; }
  if(e.target.closest("[data-close]") || e.target===overlay){ closeDrawer(); return; }
  const run=e.target.closest("[data-run]"); if(run){ drawerRun(Number(run.dataset.run)); return; }
  const task=e.target.closest("[data-task]"); if(task){ drawerTask(task.dataset.task); return; }
});
document.addEventListener("keydown", e=>{
  if(e.key==="Escape") closeDrawer();
  if(e.key==="Tab"&&drawer.classList.contains("open")){
    e.preventDefault(); drawer.querySelector(".xbtn")?.focus(); return;
  }
  if((e.key==="Enter"||e.key===" ") ){ const n=e.target.closest && e.target.closest("[data-task]");
    if(n && (n.tagName==="g"||n.tagName==="TR")){ e.preventDefault(); drawerTask(n.dataset.task); } }
});
/* Live runtimes tick once per second for live runs only, and only
   while the snapshot is fresh: a stale snapshot must not keep
   counting as if it were live. */
let snapshotStale = false;
setInterval(()=>{ if(snapshotStale) return; document.querySelectorAll(".runtime[data-live='true']").forEach(el=>{
  el.textContent=fmtRuntime(Number(el.dataset.base)+Math.floor((Date.now()-lastOkClientMs)/1000)); }); }, 1000);
/* Tiered polling (R4): the snapshot's poll_seconds is the single
   source of truth for the timer and the displayed interval.
   Paused while hidden; on return, fetch once if stale or due,
   otherwise wait the remaining time. One request in flight at
   most; the next auto-poll is scheduled only after the previous
   one settles, so slow or failing responses never overlap or
   storm. A successful (manual or auto) refresh restarts the
   countdown. Static exports never poll. */
let pollTimer = null;
let fetchInFlight = null;
let lastOkClientMs = Date.now();
function pollMs(){ return Number(SNAPSHOT.poll_seconds) * 1000; }
let manualQueued = false;
function schedulePoll(delay){
  if(STATIC_EXPORT) return;
  if(pollTimer !== null) clearTimeout(pollTimer);
  const d = Math.max(0, delay == null ? pollMs() : delay);
  pollTimer = setTimeout(()=>{ pollTimer = null; if(STATIC_EXPORT || document.hidden) return; fetchSnapshot(false); }, d);
}
async function fetchSnapshot(manual){
  if(STATIC_EXPORT) return;
  if(fetchInFlight){ if(manual) manualQueued = true; return fetchInFlight; }
  fetchInFlight = (async ()=>{
    try{
      const res = await fetch(SNAPSHOT_URL + (manual? "?refresh=1" : ""), {headers:{"Accept":"application/json"}});
      if(!res.ok) throw new Error("HTTP "+res.status);
      SNAPSHOT = await res.json(); lastOkAt = SNAPSHOT.generated_at; lastOkClientMs = Date.now(); snapshotStale = false;
      render();
      if(drawer.classList.contains("open")){
        const y=drawer.scrollTop;
        const index=(SNAPSHOT.runs||[]).findIndex(r=>r.run_id===drawer.dataset.run);
        if(drawer.dataset.run && index>=0) drawerRun(index);
        else if((SNAPSHOT.tasks||[]).some(t=>t.id===drawer.dataset.task)) drawerTask(drawer.dataset.task);
        else closeDrawer();
        drawer.scrollTop=y;
      }
      const st=document.getElementById("stale"); if(st) st.classList.remove("show");
    }catch(err){
      snapshotStale = true;
      app.classList.remove("moving");
      const st=document.getElementById("stale"); if(st){ st.classList.add("show"); }
    } finally { fetchInFlight = null; }
    if(manualQueued){ manualQueued = false; return fetchSnapshot(true); }
    schedulePoll(pollMs());
  })();
  return fetchInFlight;
}
document.addEventListener("visibilitychange", ()=>{
  if(STATIC_EXPORT) return;
  if(document.hidden){ if(pollTimer !== null){ clearTimeout(pollTimer); pollTimer = null; } return; }
  if(fetchInFlight) return;
  const elapsed = Date.now() - lastOkClientMs;
  if(snapshotStale || elapsed >= pollMs()) fetchSnapshot(false); else schedulePoll(pollMs() - elapsed);
});
render();
if(!STATIC_EXPORT) schedulePoll(pollMs());
"""


def _snapshot_json_text(snapshot):
    """JSON safe to embed in a script element: no literal `<` can
    close the element, and every string still decodes identically."""
    text = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_html(snapshot, static=False, nonce=None,
                snapshot_url="/api/snapshot.json"):
    """Return a self-contained HTML page for `snapshot`.

    All plan and log text reaches the page either through this JSON
    embedding (``<`` escaped, so no value can close the script
    element) or through the client-side ``esc`` when rendered. With
    ``static=True`` the page never polls (the ``--html`` export);
    otherwise it polls ``/api/snapshot.json`` every
    ``snapshot["poll_seconds"]`` seconds (the single source of truth)
    and pauses while hidden.

    The inline style and script carry a CSP ``nonce``: the HTTP
    handler generates a fresh nonce per response and sends the
    matching ``script-src``/``style-src`` header, so the page's own
    code is permitted while ``default-src 'self'`` still blocks
    everything else. A static export generates its own nonce; a
    file has no CSP header to match it against.
    """
    name = "Makeitso cockpit"
    project = (snapshot or {}).get("project") or {}
    if project.get("name"):
        name = "Makeitso cockpit - %s" % project["name"]
    if not nonce:
        nonce = secrets.token_urlsafe(24)
    nonce_attr = ' nonce="%s"' % html.escape(nonce, quote=True)
    # Static tokens first, snapshot JSON last: a token appearing in
    # snapshot text (a task title, a project name) must survive
    # verbatim instead of being replaced inside the JSON string.
    js = (_PAGE_JS
          .replace("__STATIC__", "true" if static else "false")
          .replace("__SNAPSHOT_URL__", json.dumps(snapshot_url))
          .replace("__SNAPSHOT_JSON__", _snapshot_json_text(snapshot or {})))
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>%s</title>\n<style%s>%s</style>\n</head>\n<body>\n"
        '<div id="app"></div>\n'
        '<div class="overlay" id="overlay"></div>\n'
        '<aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-label="Detail panel"></aside>\n'
        '<div class="toast" id="toast" role="status"></div>\n'
        "<script%s>%s</script>\n</body>\n</html>\n"
        % (html.escape(name), nonce_attr, _PAGE_CSS, nonce_attr, js))


def _csp_header(nonce=None):
    """Content-Security-Policy value, with the per-response nonce
    for the page's own inline style and script when given."""
    if nonce:
        return ("default-src 'self'; script-src 'self' 'nonce-%s'; "
                "style-src 'self' 'nonce-%s'" % (nonce, nonce))
    return "default-src 'self'"


# --------------------------------------------------------------------------
# HTTP server (loopback only, GET/HEAD only, three paths)
# --------------------------------------------------------------------------

_ALLOWED_PATHS = ("/", "/api/snapshot.json", "/healthz")
_CSP = "default-src 'self'"

# Machine-wide mode (T3): a project page is /p/<registry-id>/ and its
# snapshot is /p/<registry-id>/api/snapshot.json. The id charset is
# restricted here and the id is then used only as a registry key —
# never as a filesystem path.
_PROJECT_PAGE_RE = re.compile(r"^/p/([a-z0-9][a-z0-9_-]*)/$")
_PROJECT_API_RE = re.compile(r"^/p/([a-z0-9][a-z0-9_-]*)/api/snapshot\.json$")


def _host_ok(host):
    """Host must be 127.0.0.1 or localhost, with an optional port."""
    if not host or not isinstance(host, str):
        return False
    name = host.strip().lower()
    if name.startswith("["):  # IPv6 literal: never an allowed cockpit host
        return False
    if ":" in name:
        name, _sep, port = name.rpartition(":")
        if not port.isdigit():
            return False
    return name in ("127.0.0.1", "localhost")


def _refresh_allowed(headers):
    """Whether a cross-origin request may force a refresh.

    ``?refresh=1`` bypasses the git TTL, so a foreign page must not
    be able to trigger it (an ``<img>`` request carries our Host and
    passes the Host check). Cross-site fetches and foreign Origin
    headers lose refresh rights; absent headers (the cockpit's own
    poll, curl) keep them.
    """
    fetch_site = headers.get("Sec-Fetch-Site")
    if fetch_site and fetch_site.strip().lower() == "cross-site":
        return False
    origin = headers.get("Origin")
    if origin:
        host = urlparse(origin).hostname
        if host is None or host.lower() not in ("127.0.0.1", "localhost"):
            return False
    return True


def make_handler(snapshot_fn, overview_fn=None, project_fn=None,
                 identity_fn=None):
    """Return a handler class answering GET/HEAD on the allowed paths.

    ``snapshot_fn(refresh=False)`` returns a snapshot dict. With
    ``overview_fn``/``project_fn`` (machine-wide mode), ``/`` serves
    the air-traffic-control overview, ``/api/overview.json`` its
    snapshot, and ``/p/<registry-id>/`` plus
    ``/p/<registry-id>/api/snapshot.json`` serve one project selected
    by registry id only. Every other method is 405, an unknown path
    or project id is 404, and a foreign Host is 400. No CORS header
    is ever set, and no request path becomes a filesystem path.
    """
    class CockpitHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "jstack-cockpit/1"

        def log_message(self, fmt, *args):
            pass

        def __getattr__(self, name):
            # BaseHTTPRequestHandler looks up do_<METHOD> and answers
            # 501 when it is missing. Any method other than GET/HEAD
            # must be 405 instead, including unmapped ones such as
            # PROPFIND: refuse every other do_* lookup here.
            if name.startswith("do_"):
                return self._refuse_method
            raise AttributeError(name)

        def _send(self, code, body, content_type, nonce=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Security-Policy", _csp_header(nonce))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _refuse_method(self):
            body = b"method not allowed\n"
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Security-Policy", _csp_header())
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _handle(self):
            if not _host_ok(self.headers.get("Host")):
                self._send(400, "bad host\n", "text/plain; charset=utf-8")
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/healthz":
                if identity_fn is not None:
                    try:
                        identity = identity_fn()
                    except Exception:
                        identity = None
                    if identity is not None:
                        self._send(200, json.dumps(identity, ensure_ascii=False),
                                   "application/json; charset=utf-8")
                        return
                self._send(200, "ok\n", "text/plain; charset=utf-8")
                return
            # Route table: kind is "page" (HTML) or "json"; fn is the
            # snapshot callable; project_id is set only for /p/<id>/...
            kind = fn = url = project_id = None
            page_match = _PROJECT_PAGE_RE.match(path)
            api_match = _PROJECT_API_RE.match(path)
            if project_fn is not None and (page_match or api_match):
                project_id = (page_match or api_match).group(1)
                fn = project_fn
                kind = "page" if page_match else "json"
                url = "/p/%s/api/snapshot.json" % project_id
            elif path == "/" and overview_fn is not None:
                kind, fn, url = "page", overview_fn, "/api/overview.json"
            elif path in ("/api/snapshot.json", "/api/overview.json") \
                    and overview_fn is not None:
                kind, fn, url = "json", overview_fn, "/api/overview.json"
            elif path == "/":
                kind, fn, url = "page", snapshot_fn, "/api/snapshot.json"
            elif path == "/api/snapshot.json":
                kind, fn, url = "json", snapshot_fn, "/api/snapshot.json"
            if fn is None:
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            refresh = False
            if kind == "json":
                qs = parse_qs(parsed.query)
                refresh = qs.get("refresh", [""])[0] in ("1", "true", "yes") \
                    and _refresh_allowed(self.headers)
            try:
                if project_id is not None:
                    snapshot = fn(project_id, refresh=refresh)
                else:
                    snapshot = fn(refresh=refresh)
            except Exception:
                # Generic body: exception text can carry paths and
                # other local detail the client does not need.
                self._send(500, json.dumps({"error": "snapshot failed"}),
                           "application/json; charset=utf-8")
                return
            if snapshot is None:
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            if kind == "json":
                self._send(200, json.dumps(snapshot, ensure_ascii=False),
                           "application/json; charset=utf-8")
            else:
                nonce = secrets.token_urlsafe(24)
                self._send(200, render_html(snapshot, nonce=nonce,
                                            snapshot_url=url),
                           "text/html; charset=utf-8", nonce=nonce)

        def do_GET(self):
            self._handle()

        def do_HEAD(self):
            self._handle()

        do_POST = _refuse_method
        do_PUT = _refuse_method
        do_DELETE = _refuse_method
        do_PATCH = _refuse_method
        do_OPTIONS = _refuse_method
        do_TRACE = _refuse_method
        do_CONNECT = _refuse_method

    return CockpitHandler


def _realpath_or_none(path):
    return os.path.realpath(path) if path else None


def _single_identity(collector):
    return {
        "ok": True, "service": "jstack-cockpit", "v": 1, "mode": "single",
        "poll_seconds": getattr(collector, "poll_seconds", POLL_SECONDS),
        "pid": os.getpid(),
        "plan_path": _realpath_or_none(getattr(collector, "plan_path", None)),
        "registry": None, "projects": [],
    }


def _multi_identity(multi):
    projects = []
    for entry in multi.entries():
        if entry.get("broken") or not entry.get("plan_path"):
            continue
        projects.append({"id": entry.get("id"),
                         "plan_path": _realpath_or_none(entry.get("plan_path"))})
    return {
        "ok": True, "service": "jstack-cockpit", "v": 1, "mode": "multi",
        "poll_seconds": getattr(multi, "poll_seconds", POLL_SECONDS),
        "pid": os.getpid(),
        "plan_path": None,
        "registry": _realpath_or_none(getattr(multi, "registry_file", None)),
        "projects": projects,
    }


def _process_start(pid):
    """Best-effort pid start time (machinelock probe format), or None."""
    try:
        import machinelock
        return machinelock._process_start_time(pid)
    except Exception:
        return None


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cockpit_state_dir(home=None):
    """Directory of the cockpit server state file (`cockpit.json`)."""
    override = os.environ.get("JSTACK_COCKPIT_STATE_DIR")
    if override:
        return os.path.abspath(override)
    lock_dir = os.environ.get("JSTACK_LOCK_DIR")
    if lock_dir:
        return os.path.abspath(lock_dir)
    base = home or os.path.expanduser("~")
    return os.path.join(base, ".local", "share", "jstack")


def cockpit_state_path(home=None):
    return os.path.join(cockpit_state_dir(home=home), "cockpit.json")


def _load_state(home=None):
    path = cockpit_state_path(home=home)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {"v": 1, "servers": []}
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        return {"v": 1, "servers": []}
    return {"v": 1, "servers": [e for e in data["servers"] if isinstance(e, dict)]}


def _save_state(servers, home=None):
    directory = cockpit_state_dir(home=home)
    os.makedirs(directory, exist_ok=True)
    _atomic_write(cockpit_state_path(home=home),
                  json.dumps({"v": 1, "servers": servers}, indent=2) + "\n")


def _register_server(entry, home=None):
    """Record a running server so a later `--open` can find it.
    Best-effort: writes are atomic (no torn reads) and never locked,
    so a serving child cannot deadlock against the `--open` parent
    that holds the state flock while waiting for this record."""
    try:
        servers = [e for e in _load_state(home=home)["servers"]
                   if not (e.get("pid") == entry.get("pid")
                           and e.get("port") == entry.get("port"))]
        servers.append(entry)
        _save_state(servers, home=home)
    except Exception:
        pass


def _unregister_server(pid, port, home=None):
    try:
        servers = [e for e in _load_state(home=home)["servers"]
                   if not (e.get("pid") == pid and e.get("port") == port)]
        _save_state(servers, home=home)
    except Exception:
        pass


@contextmanager
def _state_lock(home=None):
    """Exclusive advisory lock serializing `--open` find-or-start."""
    handle = None
    if fcntl is not None:
        try:
            directory = cockpit_state_dir(home=home)
            os.makedirs(directory, exist_ok=True)
            handle = open(os.path.join(directory, "cockpit.lock"), "a+")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except OSError:
            if handle is not None:
                handle.close()
            handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()


def _state_entry(pid, port, mode, poll_seconds, plan_path=None, registry=None):
    return {
        "pid": pid, "pid_start": _process_start(pid), "port": port,
        "mode": mode, "poll_seconds": poll_seconds,
        "plan_path": _realpath_or_none(plan_path),
        "registry": _realpath_or_none(registry),
        "started_at": _iso(_resolve_now(None)),
    }


def _bind_server(port, handler, fallback_ephemeral=False):
    """Bind ThreadingHTTPServer to literal 127.0.0.1. With
    `fallback_ephemeral`, a port already in use (by any service)
    falls back to an OS-allocated free port instead of failing;
    the other service is left alone."""
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError as exc:
        if fallback_ephemeral and port and exc.errno == errno.EADDRINUSE:
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        else:
            raise
    server.daemon_threads = True
    return server


def make_server(plan, repo=None, runs_dir=None, port=0, runner=None,
                home=None, now=None, pid_alive=None, agy_dir=None,
                poll_seconds=POLL_SECONDS):
    """Build (server, collector) bound to 127.0.0.1 without serving.

    ``port=0`` asks the OS for an ephemeral port (tests). The real
    serving path still binds the literal host ``127.0.0.1``.
    """
    collector = Collector(plan, repo=repo, runs_dir=runs_dir, home=home,
                          runner=runner, now=now, pid_alive=pid_alive,
                          agy_dir=agy_dir, poll_seconds=poll_seconds)
    server = _bind_server(port, make_handler(
        collector.snapshot,
        identity_fn=lambda: _single_identity(collector)))
    return server, collector


def serve(plan, repo=None, runs_dir=None, port=DEFAULT_PORT, runner=None,
          home=None, now=None, pid_alive=None, collector=None, agy_dir=None,
          poll_seconds=POLL_SECONDS, fallback_ephemeral=False,
          state_home=None):
    """Serve the cockpit in the foreground until interrupted.

    Binds ``ThreadingHTTPServer`` to the literal ``127.0.0.1`` and
    prints the exact address before serving.
    """
    if collector is None:
        collector = Collector(plan, repo=repo, runs_dir=runs_dir, home=home,
                              runner=runner, now=now, pid_alive=pid_alive,
                              agy_dir=agy_dir, poll_seconds=poll_seconds)
    server = _bind_server(port, make_handler(
        collector.snapshot,
        identity_fn=lambda: _single_identity(collector)),
        fallback_ephemeral=fallback_ephemeral)
    actual_port = server.server_address[1]
    entry = _state_entry(os.getpid(), actual_port, "single",
                         collector.poll_seconds,
                         plan_path=collector.plan_path)
    _register_server(entry, home=state_home)
    print("http://127.0.0.1:%d/" % actual_port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _unregister_server(entry["pid"], entry["port"], home=state_home)
        server.server_close()
    return 0


def make_server_multi(registry=None, home=None, port=0, runner=None,
                      now=None, pid_alive=None, agy_dir=None,
                      poll_seconds=POLL_SECONDS):
    """Build (server, multi_collector) for the machine-wide cockpit,
    bound to 127.0.0.1 without serving (``port=0`` is ephemeral)."""
    multi = MultiCollector(registry=registry, home=home, runner=runner,
                           now=now, pid_alive=pid_alive, agy_dir=agy_dir,
                           poll_seconds=poll_seconds)
    server = _bind_server(port, make_handler(
        multi.snapshot, overview_fn=multi.overview,
        project_fn=multi.snapshot_project,
        identity_fn=lambda: _multi_identity(multi)))
    return server, multi


def serve_multi(registry=None, home=None, port=DEFAULT_PORT, runner=None,
                now=None, pid_alive=None, multi=None, agy_dir=None,
                poll_seconds=POLL_SECONDS, fallback_ephemeral=False,
                state_home=None):
    """Serve the machine-wide cockpit until interrupted: overview at
    ``/``, one cockpit per registered project at ``/p/<id>/``, all on
    the one loopback port."""
    if multi is None:
        multi = MultiCollector(registry=registry, home=home, runner=runner,
                               now=now, pid_alive=pid_alive, agy_dir=agy_dir,
                               poll_seconds=poll_seconds)
    server = _bind_server(port, make_handler(
        multi.snapshot, overview_fn=multi.overview,
        project_fn=multi.snapshot_project,
        identity_fn=lambda: _multi_identity(multi)),
        fallback_ephemeral=fallback_ephemeral)
    actual_port = server.server_address[1]
    entry = _state_entry(os.getpid(), actual_port, "multi",
                         multi.poll_seconds, registry=multi.registry_file)
    _register_server(entry, home=state_home)
    print("http://127.0.0.1:%d/" % actual_port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _unregister_server(entry["pid"], entry["port"], home=state_home)
        server.server_close()
    return 0


# --------------------------------------------------------------------------
# Open-or-reuse (single action): identity probe, spawn, wait, stop
# --------------------------------------------------------------------------

def fetch_identity(port, timeout=0.5):
    """GET /healthz on 127.0.0.1:`port` and parse the identity JSON.

    Returns None for a non-cockpit service, a legacy cockpit that
    answers plain "ok", or any connection/parse failure: a listening
    port alone is never proof of a reusable cockpit."""
    import http.client
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()
    except (OSError, ValueError):
        return None
    if resp.status != 200:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("service") != "jstack-cockpit":
        return None
    return data


def reuse_suffix(identity, all_mode=False, plan_path=None, registry_path=None):
    """URL path suffix on the server described by `identity` that
    serves the request, or None when it does not. Identity is
    verified by the caller (see fetch_identity); this is pure."""
    if not identity or identity.get("service") != "jstack-cockpit":
        return None
    if all_mode:
        if identity.get("mode") == "multi" and registry_path and \
                _realpath_or_none(identity.get("registry")) == \
                _realpath_or_none(registry_path):
            return "/"
        return None
    if identity.get("mode") == "single" and plan_path and \
            _realpath_or_none(identity.get("plan_path")) == \
            _realpath_or_none(plan_path):
        return "/"
    if identity.get("mode") == "multi" and plan_path:
        for project in identity.get("projects") or []:
            if _realpath_or_none(project.get("plan_path")) == \
                    _realpath_or_none(plan_path) and project.get("id"):
                return "/p/%s/" % project["id"]
    return None


def find_existing_cockpit(all_mode=False, plan_path=None, registry_path=None,
                          home=None, fetch_fn=None,
                          preferred_port=DEFAULT_PORT):
    """(port, suffix, identity) of a reusable running cockpit, or
    None. Probes state-file ports first, then the preferred port."""
    fetch = fetch_fn or fetch_identity
    ports = []
    for entry in _load_state(home=home)["servers"]:
        port = entry.get("port")
        if isinstance(port, int) and port not in ports:
            ports.append(port)
    if preferred_port and preferred_port not in ports:
        ports.append(preferred_port)
    for port in ports:
        identity = fetch(port)
        suffix = reuse_suffix(identity, all_mode=all_mode,
                              plan_path=plan_path,
                              registry_path=registry_path)
        if suffix is not None:
            return port, suffix, identity
    return None


def jstack_wrapper_path():
    """The real makeitso executable next to this module (never bare
    `makeitso`, which may resolve to an unrelated tool on PATH)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "makeitso")


def _spawn_cockpit_child(all_mode=False, plan_path=None, registry_path=None,
                         runs_dir=None, repo=None, port=DEFAULT_PORT,
                         poll_seconds=POLL_SECONDS, home=None):
    """Start a detached loopback cockpit child and return its Popen.

    The child is its own session leader (the coding agent stays
    available for further conversation), binds 127.0.0.1 preferring
    `port` with ephemeral fallback, registers itself in the state
    file, and appends its output to cockpit-server.log there."""
    directory = cockpit_state_dir(home=home)
    os.makedirs(directory, exist_ok=True)
    argv = [sys.executable, jstack_wrapper_path()]
    if not all_mode and plan_path:
        argv += ["--plan", os.path.abspath(plan_path)]
    if repo:
        argv += ["--repo", os.path.abspath(repo)]
    argv += ["cockpit"]
    if all_mode:
        argv += ["--all"]
        if registry_path:
            argv += ["--registry", os.path.abspath(registry_path)]
    elif runs_dir:
        argv += ["--runs-dir", runs_dir]
    argv += ["--port", str(int(port)), "--poll-seconds", str(int(poll_seconds)),
             "--ephemeral-fallback"]
    env = dict(os.environ)
    env["JSTACK_COCKPIT_STATE_DIR"] = directory
    log_handle = open(os.path.join(directory, "cockpit-server.log"), "ab")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                stdout=log_handle, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env)
    finally:
        log_handle.close()
    return proc


def _wait_for_child(pid, home=None, timeout=5.0, fetch_fn=None,
                    sleep_fn=None, monotonic_fn=None):
    """Wait until the spawned child answers its identity probe.

    Learns the actual port from the child's state-file record (or
    its printed URL in the log). Returns (port, identity); raises
    TimeoutError when the child never responds."""
    fetch = fetch_fn or fetch_identity
    sleep_fn = sleep_fn or time.sleep
    monotonic_fn = monotonic_fn or time.monotonic
    deadline = monotonic_fn() + timeout
    rejected_ports = set()
    while True:
        candidate_ports = []
        for entry in _load_state(home=home)["servers"]:
            if entry.get("pid") == pid and isinstance(entry.get("port"), int):
                candidate_ports.append(entry["port"])
        log_path = os.path.join(cockpit_state_dir(home=home),
                                "cockpit-server.log")
        try:
            with open(log_path, encoding="utf-8", errors="replace") as handle:
                tail = handle.read()[-65536:]
            for match in re.finditer(r"http://127\.0\.0\.1:(\d+)/", tail):
                candidate_ports.append(int(match.group(1)))
        except OSError:
            pass
        for port in candidate_ports:
            if port in rejected_ports:
                continue
            identity = fetch(port)
            if identity is None:
                continue
            if identity.get("pid") not in (None, pid):
                rejected_ports.add(port)
                continue
            return port, identity
        if monotonic_fn() >= deadline:
            raise TimeoutError(
                "cockpit server (pid %s) did not respond within %.1f seconds"
                % (pid, timeout))
        sleep_fn(0.05)


def _abandon_child(proc, home=None):
    """Terminate a spawned child that never became ready (terminate,
    wait 2 s, kill) and drop its state entry."""
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
    except Exception:
        pass
    try:
        servers = [e for e in _load_state(home=home)["servers"]
                   if e.get("pid") != proc.pid]
        _save_state(servers, home=home)
    except Exception:
        pass


def ensure_cockpit_open(all_mode=False, plan_path=None, registry_path=None,
                        runs_dir=None, repo=None, port=DEFAULT_PORT,
                        poll_seconds=None, home=None,
                        fetch_fn=None, spawn_fn=None, wait_fn=None):
    """Reuse a verified running cockpit or start one detached.

    ``poll_seconds`` is the raw requested interval: None when the
    operator did not pass --poll-seconds. Only an explicit request is
    compared with a reused server's interval (the note); a new server
    then gets the cockpit default.

    Returns {"url", "port", "suffix", "reused", "pid",
    "poll_seconds"} where poll_seconds is the effective interval
    of the server that answered (a reused server keeps its own).
    Raises TimeoutError when a newly spawned server never responds.
    The find-or-start sequence runs under the state flock so two
    simultaneous opens cannot both spawn."""
    requested = (None if poll_seconds is None
                 else validate_poll_seconds(poll_seconds))
    effective = requested if requested is not None else POLL_SECONDS
    fetch = fetch_fn or fetch_identity
    with _state_lock(home=home):
        existing = find_existing_cockpit(
            all_mode=all_mode, plan_path=plan_path,
            registry_path=registry_path, home=home, fetch_fn=fetch,
            preferred_port=port)
        if existing is not None:
            found_port, suffix, identity = existing
            have = identity.get("poll_seconds")
            if requested is not None and have and have != requested:
                print("note: existing cockpit polls every %s s; stop it "
                      "with --stop and reopen to change" % have)
            return {
                "url": "http://127.0.0.1:%d%s" % (found_port, suffix),
                "port": found_port, "suffix": suffix, "reused": True,
                "pid": identity.get("pid"),
                "poll_seconds": identity.get("poll_seconds") or effective,
            }
        spawn = spawn_fn or _spawn_cockpit_child
        proc = spawn(all_mode=all_mode, plan_path=plan_path,
                     registry_path=registry_path, runs_dir=runs_dir,
                     repo=repo, port=port, poll_seconds=effective,
                     home=home)
        wait = wait_fn or _wait_for_child
        try:
            actual_port, identity = wait(proc.pid, home=home, fetch_fn=fetch)
        except BaseException:
            _abandon_child(proc, home=home)
            raise
        suffix = reuse_suffix(identity, all_mode=all_mode,
                              plan_path=plan_path,
                              registry_path=registry_path)
        if suffix is None:
            # A freshly spawned child serves this request at "/"
            # in its own mode (single: its plan; --all: overview).
            suffix = "/"
        return {
            "url": "http://127.0.0.1:%d%s" % (actual_port, suffix),
            "port": actual_port, "suffix": suffix, "reused": False,
            "pid": proc.pid,
            "poll_seconds": identity.get("poll_seconds") or effective,
        }


def stop_cockpits(home=None, fetch_fn=None, kill_fn=None,
                  process_start_fn=None, pid_alive_fn=None):
    """Stop recorded cockpit servers, proving identity first.

    A pid is signalled only when its recorded pid_start still
    matches, or the identity probe at its recorded port reports
    that same pid. Dead records are pruned; unproven live pids are
    left alone and reported as refused. Returns {"stopped",
    "refused", "pruned"} lists of state entries."""
    import signal as _signal
    fetch = fetch_fn or fetch_identity
    kill = kill_fn or os.kill
    start_of = process_start_fn or _process_start
    alive = pid_alive_fn or _pid_alive
    kept, stopped, refused, pruned = [], [], [], []
    for entry in _load_state(home=home)["servers"]:
        pid, port = entry.get("pid"), entry.get("port")
        if not alive(pid):
            pruned.append(entry)
            continue
        proved = False
        recorded_start = entry.get("pid_start")
        if recorded_start and start_of(pid) == recorded_start:
            proved = True
        if not proved and isinstance(port, int):
            identity = fetch(port)
            if identity is not None and identity.get("pid") == pid:
                proved = True
        if not proved:
            refused.append(entry)
            kept.append(entry)
            continue
        try:
            kill(pid, _signal.SIGTERM)
        except OSError:
            refused.append(entry)
            kept.append(entry)
            continue
        stopped.append(entry)
    try:
        _save_state(kept, home=home)
    except Exception:
        pass
    return {"stopped": stopped, "refused": refused, "pruned": pruned}


# --------------------------------------------------------------------------
# CLI dispatch (called lazily from jstack_cli.main)
# --------------------------------------------------------------------------

def _atomic_write(path, text):
    import tempfile
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cockpit-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _open_in_browser(url, opener=None):
    """Best-effort browser launch; returns (launched, error_text).
    A failed launch never hides the URL, which is printed first."""
    open_fn = opener or webbrowser.open
    try:
        launched = open_fn(url)
    except Exception as exc:
        return False, str(exc)
    if launched is False:
        return False, "browser open returned false"
    return True, ""


def dispatch_cockpit(args, plan_path, repo):
    """Run `cockpit [--port N] [--html FILE] [--runs-dir DIR]`, or the
    machine-wide `cockpit --all [--registry FILE]` overview server.

    ``--open`` makes it a single action: reuse a verified running
    cockpit serving this project (or the overview) when one exists,
    otherwise start a detached loopback server (port 7654 preferred,
    OS-allocated when occupied), open the browser only after it
    responds, print the URL, and exit so the caller stays available.
    ``--stop`` stops recorded cockpit servers (identity-proven).
    Without `--open` the historical foreground behavior is kept.

    Read-only: takes no plan lock and writes nothing except the
    explicit ``--html`` file, the cockpit state file
    (``cockpit.json`` pid/port records) and, with ``--open``, the
    detached server itself. Machine-wide mode serves every project
    in the registry on the one port; ``--html`` then exports the
    overview page as a static snapshot.
    """
    try:
        poll_seconds = validate_poll_seconds(
            getattr(args, "poll_seconds", None) or POLL_SECONDS)
    except ValueError as exc:
        print("error: %s" % exc)
        return 1
    html_path = getattr(args, "html", None)
    if getattr(args, "stop", False):
        if getattr(args, "open", False) or html_path:
            print("error: --stop cannot be combined with --open or --html")
            return 1
        result = stop_cockpits()
        for entry in result["stopped"]:
            print("stopped cockpit pid %s (port %s)"
                  % (entry.get("pid"), entry.get("port")))
        for entry in result["refused"]:
            print("warning: not stopping unproven pid %s (port %s)"
                  % (entry.get("pid"), entry.get("port")))
        if not result["stopped"] and not result["refused"]:
            print("no cockpit servers recorded")
        return 1 if result["refused"] else 0
    all_mode = bool(getattr(args, "all", False)
                    or getattr(args, "registry", None))
    registry_path = None
    if all_mode:
        import projects as _projects
        registry_path = _projects.registry_path(path=getattr(args, "registry", None))
    if getattr(args, "open", False):
        if html_path:
            print("error: --open and --html are exclusive "
                  "(a static export never opens a server)")
            return 1
        plan_abs = os.path.abspath(plan_path) if plan_path else None
        if not all_mode and (not plan_abs or not os.path.isfile(plan_abs)):
            print("error: no readable plan at %s; pass --plan FILE "
                  "or run from the project directory" % (plan_path or "?"))
            return 1
        port = getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT
        try:
            result = ensure_cockpit_open(
                all_mode=all_mode, plan_path=plan_abs,
                registry_path=registry_path,
                runs_dir=getattr(args, "runs_dir", None), repo=repo,
                port=port,
                poll_seconds=getattr(args, "poll_seconds", None))
        except (TimeoutError, OSError, ValueError) as exc:
            print("error: %s" % exc)
            return 1
        # Print the clickable URL before any browser launch attempt.
        print(result["url"], flush=True)
        print("%s (pid %s, poll %ss)"
              % ("reused cockpit" if result["reused"] else "started cockpit",
                 result["pid"], result["poll_seconds"]))
        print("stop with: %s cockpit --stop" % jstack_wrapper_path())
        launched, error = _open_in_browser(result["url"])
        if not launched:
            print("warning: could not open a browser (%s); "
                  "open the URL above" % error)
        return 0
    fallback = bool(getattr(args, "ephemeral_fallback", False))
    if all_mode:
        multi = MultiCollector(registry=getattr(args, "registry", None),
                               poll_seconds=poll_seconds)
        if html_path:
            _atomic_write(html_path, render_html(
                multi.overview(), static=True,
                snapshot_url="/api/overview.json"))
            print(html_path)
            return 0
        port = getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT
        return serve_multi(port=port, multi=multi,
                           fallback_ephemeral=fallback)
    runs_dir = getattr(args, "runs_dir", None)
    collector = Collector(plan_path, repo=repo, runs_dir=runs_dir,
                          poll_seconds=poll_seconds)
    if html_path:
        snapshot = collector.snapshot()
        _atomic_write(html_path, render_html(snapshot, static=True))
        print(html_path)
        return 0
    port = getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT
    return serve(plan_path, repo=repo, runs_dir=runs_dir, port=port,
                 collector=collector, fallback_ephemeral=fallback)








