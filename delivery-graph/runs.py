"""Run registry: one JSON file per agent run in the shared git directory.

The registry lives at ``<git-common-dir>/jstack/runs/`` so every linked
worktree of a repository sees the same runs without anything landing in
code history. A record carries claims (who ran what, where, from which
base, with which brief and declared context hashed), never proof: no
run command touches the plan file, and a run claiming to be finished
has no evidential force for any delivery-graph transition. Only hashes
and sizes are stored, never file contents, prompts, secrets or
environment variables.

Used through ``makeitso run register|bind|touch|finish|list|show|
attribution`` (registered in ``jstack_cli.py``; this module is imported
lazily there so a pinned copy holding only ``jstack_cli.py`` and
``heartbeat.py`` keeps working). Python standard library only.
"""

import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid

try:
    import fcntl
except ImportError:  # Windows: atomic replaces still apply, no lock.
    fcntl = None

ROLES = ("coordinator", "planner", "builder", "reviewer", "expert", "heartbeat")
VENDORS = ("muse", "codex", "claude", "agy", "local")
STATUSES = ("starting", "running", "exited", "failed", "lost")
RECORD_VERSION = 1

# Exact version-1 record shape (order as documented; readers accept any order).
FIELDS = (
    "v", "run_id", "task", "attempt", "role", "vendor", "model_requested",
    "model_observed", "effort", "profile", "vendor_session_id", "pid",
    "worktree", "branch", "base_sha", "started_at", "ended_at", "exit_code",
    "status", "last_seen_at", "brief", "report", "skills_declared",
    "context_files_declared", "argv0", "parent_run",
)
# Optional fields: absent in older records, validated when present.
# `head_sha` is the commit a reviewer run reviewed (`run register
# --head`); quality record-review requires it to equal the result's SHA.
OPTIONAL_FIELDS = ("head_sha",)

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SAFE_SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$")  # name or name@version

# Names and places whose contents are never hashed into the registry.
_SECRET_DIR_NAMES = {
    ".git", ".ssh", ".aws", ".gnupg", ".kube", ".docker",
    ".password-store", ".mozilla",
}
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".kdbx")
_SECRET_BASENAME_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".env")


class RunError(ValueError):
    """A registry refusal. The CLI reports it and exits 1, writing nothing."""


def _now_iso(now=None):
    if now is None:
        parsed = datetime.datetime.now(datetime.timezone.utc)
    elif isinstance(now, datetime.datetime):
        parsed = now
    elif isinstance(now, str):
        parsed = _parse_iso(now)
        if parsed is None:
            raise RunError("timestamp %r is not ISO format" % now)
    else:
        raise RunError("timestamp must be a datetime or ISO string, not %r" % (now,))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc).isoformat()


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed  # may be naive; callers decide what that means


def _has_tz(value):
    parsed = _parse_iso(value)
    return parsed is not None and parsed.tzinfo is not None


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# Location and identity
# --------------------------------------------------------------------------

def _git_common_dir(repo):
    """Absolute shared .git dir, or None. Mirrors heartbeat.git_common_dir."""
    try:
        out = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"],
                             capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    path = out.stdout.strip()
    if out.returncode != 0 or not path:
        return None
    return os.path.realpath(path if os.path.isabs(path) else os.path.join(repo, path))


def runs_dir_for(repo, runs_dir=None):
    """Return `--runs-dir` if given, else `<git-common-dir>/jstack/runs`.

    Refuses when no explicit directory is given and no git repository
    can be found for `repo`, so a run never lands in a guessed place.
    """
    if runs_dir:
        return os.path.abspath(os.path.expanduser(runs_dir))
    if not repo:
        raise RunError("no git repo to derive the run registry from; "
                       "pass --runs-dir or --repo")
    common = _git_common_dir(repo)
    if not common:
        raise RunError("cannot find the shared git directory for %s" % repo)
    return os.path.join(common, "jstack", "runs")


def new_run_id(task, role, attempt):
    """Return `<task>-<role>-a<attempt>-<8 hex from uuid>`; refuse unsafe parts."""
    for label, part in (("task", task), ("role", role)):
        if not isinstance(part, str) or not _SAFE_PART_RE.match(part):
            raise RunError("%s %r contains unsafe characters" % (label, part))
    if not _is_int(attempt) or attempt < 1:
        raise RunError("attempt must be a positive integer, not %r" % (attempt,))
    return "%s-%s-a%d-%s" % (task, role, attempt, uuid.uuid4().hex[:8])


def _check_run_id(value):
    """A run_id is also a file name: no separators, no traversal, ever."""
    return (isinstance(value, str) and bool(value)
            and "/" not in value and "\\" not in value
            and value not in (".", "..") and len(value) <= 128)


# --------------------------------------------------------------------------
# Declared files: hashed, never read into the record
# --------------------------------------------------------------------------

def _secret_path_reason(path):
    """A short reason string when `path` looks like secret material, else None."""
    parts = [p for p in re.split(r"[\\/]", os.path.normpath(path)) if p not in ("", ".", "..")]
    for part in parts[:-1]:
        lowered = part.lower()
        # "secret"/"secrets" must be a delimited part (_ - . space or
        # exact, optional trailing digits such as secret2), so
        # secretary-notes is not refused.
        if (lowered in _SECRET_DIR_NAMES or lowered.startswith(".env")
                or any(re.fullmatch(r"secrets?[0-9]*", p)
                       for p in re.split(r"[_\-. ]", lowered))):
            return "under secret directory %s" % part
    base = parts[-1].lower() if parts else ""
    if "env" in base.split("."):
        return "env file"
    for prefix in _SECRET_BASENAME_PREFIXES:
        if base.startswith(prefix) and not base.endswith(".pub"):
            return "key file name"
    if base.endswith(_SECRET_SUFFIXES):
        return "key file suffix"
    # "token"/"tokens" must be a delimited name part (_ - . space or
    # exact, with an optional trailing digit suffix such as token2),
    # so ordinary words containing it (tokenizer.md, tokenomics.md)
    # are not refused.
    if ("credential" in base or "secret" in base
            or "password" in base
            or any(re.fullmatch(r"tokens?[0-9]*", p)
                   for p in re.split(r"[_\-. ]", base))):
        return "secret-like file name"
    return None


def hash_file_declared(path, repo):
    """Return {path, sha256, bytes} for a declared file; refuse secret-like paths.

    Relative paths resolve against `repo` and must stay inside it.
    Absolute paths are allowed outside the repo (a brief often lives
    elsewhere) but secret-like names and directories are refused
    anywhere. Only the hash and size are kept, never the contents.
    """
    if not isinstance(path, str) or not path.strip():
        raise RunError("declared file path must be a non-empty string")
    reason = _secret_path_reason(path)
    if reason:
        raise RunError("refusing to hash %s (%s)" % (path, reason))
    # Test the unresolved path for a symlink first: after realpath the
    # final component is resolved, so an islink check there never fires.
    # Only the final component is tested, so a symlinked parent earlier
    # in the path (for example /tmp on some systems) stays allowed.
    if os.path.isabs(path):
        unresolved = path
    else:
        if not repo:
            raise RunError("relative declared file %s needs a repo to resolve against" % path)
        unresolved = os.path.join(repo, path)
    if os.path.islink(unresolved):
        raise RunError("refusing to hash symlink %s" % path)
    if os.path.isabs(path):
        resolved = os.path.realpath(path)
    else:
        resolved = os.path.realpath(unresolved)
        root = os.path.realpath(repo)
        if resolved != root and not resolved.startswith(root + os.sep):
            raise RunError("declared file %s escapes the repo" % path)
    reason = _secret_path_reason(resolved)
    if reason:
        raise RunError("refusing to hash %s (%s)" % (path, reason))
    if not os.path.isfile(resolved):
        raise RunError("declared file %s does not exist or is not a regular file" % path)
    digest = hashlib.sha256()
    total = 0
    with open(resolved, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            total += len(chunk)
            digest.update(chunk)
    return {"path": path, "sha256": digest.hexdigest(), "bytes": total}


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def _hash_entry_errors(label, entry):
    errors = []
    if not isinstance(entry, dict):
        return ["%s must be an object with path, sha256 and bytes" % label]
    for key in entry:
        if key not in ("path", "sha256", "bytes"):
            errors.append("%s has unknown field %r" % (label, key))
    if not isinstance(entry.get("path"), str) or not entry["path"]:
        errors.append("%s.path must be a non-empty string" % label)
    elif _secret_path_reason(entry["path"]):
        errors.append("%s.path %s is secret-like (%s)"
                      % (label, entry["path"], _secret_path_reason(entry["path"])))
    if not (isinstance(entry.get("sha256"), str) and _SHA256_RE.match(entry["sha256"])):
        errors.append("%s.sha256 must be 64 hex characters" % label)
    if not _is_int(entry.get("bytes")) or entry["bytes"] < 0:
        errors.append("%s.bytes must be a non-negative integer" % label)
    return errors


def validate_run(record, graph):
    """Return a list of errors for a version-1 record; empty means valid.

    `graph` may be None (existence of the task is then not checked);
    when given, the record's task must be a task in the graph.
    """
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    errors = []
    for key in record:
        if key not in FIELDS and key not in OPTIONAL_FIELDS:
            errors.append("unknown field %r (the registry stores claims only)" % key)
    for field in FIELDS:
        if field not in record:
            errors.append("missing field %s" % field)
    if record.get("v") != RECORD_VERSION:
        errors.append("v must be %d, not %r" % (RECORD_VERSION, record.get("v")))
    task = record.get("task")
    if not isinstance(task, str) or not _SAFE_PART_RE.match(task or ""):
        errors.append("task %r is not a safe task id" % (task,))
    elif graph is not None:
        known = {t.get("id") for t in graph.get("tasks") or [] if isinstance(t, dict)}
        if task not in known:
            errors.append("unknown task %s" % task)
    if record.get("role") not in ROLES:
        errors.append("unknown role %r (want one of %s)"
                      % (record.get("role"), ", ".join(ROLES)))
    if record.get("vendor") not in VENDORS:
        errors.append("unknown vendor %r (want one of %s)"
                      % (record.get("vendor"), ", ".join(VENDORS)))
    if record.get("status") not in STATUSES:
        errors.append("unknown status %r (want one of %s)"
                      % (record.get("status"), ", ".join(STATUSES)))
    if record.get("status") == "lost":
        errors.append("status 'lost' is derived at reading time and is never stored")
    if not _is_int(record.get("attempt")) or record.get("attempt", 0) < 1:
        errors.append("attempt must be a positive integer, not %r" % (record.get("attempt"),))
    run_id = record.get("run_id")
    if not _check_run_id(run_id):
        errors.append("run_id %r is not a safe file name" % (run_id,))
    elif (isinstance(task, str) and record.get("role") in ROLES
            and _is_int(record.get("attempt"))):
        prefix = "%s-%s-a%d-" % (task, record["role"], record["attempt"])
        if not run_id.startswith(prefix) or not re.match(r"^[0-9a-f]{8}$", run_id[len(prefix):]):
            errors.append("run_id %r must have the form %s<8 hex>" % (run_id, prefix))
    base = record.get("base_sha")
    if not (isinstance(base, str) and _SHA_RE.match(base)):
        errors.append("base_sha %r is not a full 40-hex SHA" % (base,))
    if "head_sha" in record and not (isinstance(record["head_sha"], str)
                                     and _SHA_RE.match(record["head_sha"])):
        errors.append("head_sha %r is not a full 40-hex SHA" % (record["head_sha"],))
    for label in ("started_at", "last_seen_at"):
        if not _has_tz(record.get(label)):
            errors.append("%s %r is not an ISO timestamp with timezone"
                          % (label, record.get(label)))
    ended = record.get("ended_at")
    if ended is not None and not _has_tz(ended):
        errors.append("ended_at %r is not an ISO timestamp with timezone" % (ended,))
    status = record.get("status")
    if status in ("exited", "failed"):
        if ended is None:
            errors.append("%s run must have ended_at" % status)
        if not _is_int(record.get("exit_code")):
            errors.append("%s run must have an integer exit_code" % status)
    elif ended is not None or record.get("exit_code") is not None:
        errors.append("%s run must not carry ended_at or exit_code" % status)
    pid = record.get("pid")
    if pid is not None and (not _is_int(pid) or pid < 1):
        errors.append("pid must be null or a positive integer, not %r" % (pid,))
    for label in ("worktree", "branch"):
        value = record.get(label)
        if not isinstance(value, str) or not value.strip():
            errors.append("%s must be a non-empty string" % label)
    for label in ("model_requested", "model_observed", "effort", "profile",
                  "vendor_session_id", "argv0", "parent_run"):
        value = record.get(label)
        if value is not None and (not isinstance(value, str) or not value):
            errors.append("%s must be null or a non-empty string" % label)
    brief = record.get("brief")
    if brief is not None:
        errors.extend(_hash_entry_errors("brief", brief))
    report = record.get("report")
    if report is not None:
        if not isinstance(report, dict) or set(report) != {"path"} \
                or not isinstance(report.get("path"), str) or not report["path"]:
            errors.append("report must be null or an object with only a path")
    skills = record.get("skills_declared")
    if not isinstance(skills, list) or any(
            not isinstance(s, str) or not _SAFE_SKILL_RE.match(s) for s in skills or []):
        errors.append("skills_declared must be a list of safe skill names")
    files = record.get("context_files_declared")
    if not isinstance(files, list):
        errors.append("context_files_declared must be a list")
    else:
        for i, entry in enumerate(files):
            errors.extend(_hash_entry_errors("context_files_declared[%d]" % i, entry))
    return errors


# --------------------------------------------------------------------------
# Storage: atomic writes, one file per run
# --------------------------------------------------------------------------

@contextlib.contextmanager
def _runs_lock(directory):
    """Exclusive flock on `<runs>/.runs.lock` where fcntl exists."""
    if fcntl is None:
        yield
        return
    handle = open(os.path.join(directory, ".runs.lock"), "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _run_path(directory, run_id):
    if not _check_run_id(run_id):
        raise RunError("unsafe run_id %r" % (run_id,))
    return os.path.join(directory, "%s.json" % run_id)


def _atomic_write_record(directory, record):
    """Write one record atomically (temp file, fsync, 0600, os.replace)."""
    path = _run_path(directory, record["run_id"])
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".run-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    return path


def _write_run_locked(directory, record):
    """Validate and write one record; the caller must hold the runs lock.

    Refuses to overwrite a file whose stored run_id differs from the
    file's run_id, so an update can never land in another run's file.
    Returns the file path written. Splitting this out lets the update
    helpers hold the lock across read, modify and write without nesting
    a second flock on the same file (which would deadlock).
    """
    errors = validate_run(record, None)
    if errors:
        raise RunError("; ".join(errors))
    if record["status"] == "lost":
        raise RunError("lost is derived at reading time and is never written")
    path = _run_path(directory, record["run_id"])
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
        except (OSError, ValueError):
            raise RunError("refusing to overwrite unreadable run file %s" % path)
        if not isinstance(stored, dict) or stored.get("run_id") != record["run_id"]:
            raise RunError("file %s holds run_id %r, not %s; refusing to overwrite"
                           % (path, stored.get("run_id") if isinstance(stored, dict) else None,
                              record["run_id"]))
    return _atomic_write_record(directory, record)


def write_run(directory, record):
    """Validate and write one record atomically under the runs lock.

    Returns the file path written. Update helpers that read a record,
    change it and write it back must hold the lock across all three
    steps (see `_update_run` and `finish_run`), not call this after an
    unlocked read, or a concurrent writer's change is lost.
    """
    os.makedirs(directory, exist_ok=True)
    with _runs_lock(directory):
        return _write_run_locked(directory, record)


def _sort_key(record):
    parsed = _parse_iso(record.get("started_at"))
    stamp = parsed.timestamp() if parsed is not None and parsed.tzinfo else 0.0
    return (stamp, record.get("started_at") or "", record.get("run_id") or "")


def read_runs(directory):
    """Return (records, corrupt_count) for a runs directory.

    Records are valid version-1 records whose file name matches their
    run_id, sorted on started_at then run_id. A missing directory is
    an empty registry; unreadable, unparseable or invalid files are
    skipped and counted, never fatal.
    """
    records, corrupt = [], 0
    if not directory or not os.path.isdir(directory):
        return records, corrupt
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            corrupt += 1
            continue
        if (not isinstance(record, dict) or record.get("run_id") != name[:-5]
                or validate_run(record, None)):
            corrupt += 1
            continue
        records.append(record)
    records.sort(key=_sort_key)
    return records, corrupt


def get_run(directory, run_id):
    """Return one stored record; raise RunError when missing or corrupt."""
    path = _run_path(directory, run_id)
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        raise RunError("unknown run %s" % run_id)
    except (OSError, ValueError):
        raise RunError("run file for %s is corrupt" % run_id)
    if not isinstance(record, dict) or record.get("run_id") != run_id \
            or validate_run(record, None):
        raise RunError("run file for %s is corrupt" % run_id)
    return record


def _update_run(directory, run_id, changes, refuse_finished):
    """Read, change and write one record under a single lock hold.

    `changes` is a dict, or a callable taking the stored record and
    returning a dict to merge in (for changes that depend on the stored
    values, such as touch promoting `starting` to `running`). Holding
    the lock across all three steps means a concurrent writer cannot
    slip in between the read and the write and lose its update.
    """
    os.makedirs(directory, exist_ok=True)
    with _runs_lock(directory):
        record = get_run(directory, run_id)
        if refuse_finished and record["status"] in ("exited", "failed"):
            raise RunError("run %s is already finished (%s); refusing to change it"
                           % (run_id, record["status"]))
        if callable(changes):
            changes = changes(record)
        record.update(changes)
        _write_run_locked(directory, record)
        return record


def bind_run(directory, run_id, vendor_session_id, now=None):
    """Record the vendor's own session id once the launcher learns it."""
    if not isinstance(vendor_session_id, str) or not vendor_session_id.strip():
        raise RunError("--vendor-session-id must be a non-empty string")
    return _update_run(directory, run_id,
                       {"vendor_session_id": vendor_session_id,
                        "last_seen_at": _now_iso(now)}, refuse_finished=True)


def touch_run(directory, run_id, now=None):
    """Refresh last_seen_at; a `starting` run becomes `running`."""
    stamp = _now_iso(now)

    def changes(record):
        merged = {"last_seen_at": stamp}
        if record["status"] == "starting":
            merged["status"] = "running"
        return merged

    return _update_run(directory, run_id, changes, refuse_finished=True)


def finish_run(directory, run_id, exit_code, report=None, now=None):
    """Set ended_at/exit_code/final status once.

    Repeating a finish with the same values succeeds idempotently and
    returns the stored record; conflicting values are refused.
    """
    if not _is_int(exit_code):
        raise RunError("exit_code must be an integer, not %r" % (exit_code,))
    if report is not None and (not isinstance(report, str) or not report.strip()):
        raise RunError("--report must be a non-empty path when given")
    # The whole check-and-set runs under one lock hold, so two concurrent
    # finishes cannot both pass the not-yet-finished check.
    os.makedirs(directory, exist_ok=True)
    with _runs_lock(directory):
        record = get_run(directory, run_id)
        if record["status"] in ("exited", "failed"):
            same_report = report is None or (record.get("report") or {}).get("path") == report
            if record["exit_code"] == exit_code and same_report:
                return record
            raise RunError("run %s already finished with exit_code %r; refusing a second finish"
                           % (run_id, record["exit_code"]))
        record["ended_at"] = _now_iso(now)
        record["exit_code"] = exit_code
        record["status"] = "exited" if exit_code == 0 else "failed"
        if report is not None:
            record["report"] = {"path": report}
        _write_run_locked(directory, record)
        return record


# --------------------------------------------------------------------------
# Liveness (derived at reading time; never written back)
# --------------------------------------------------------------------------

def _pid_alive(pid):
    """os.kill probe, as in heartbeat._pid_alive. Pid alone proves little."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OverflowError):
        return True if not isinstance(pid, str) or pid.isdigit() else False
    except OSError:
        return False
    return True


def run_liveness(record, now=None, pid_alive=None):
    """Return (state, reason): state is `live`, `dead` or `unknown`.

    A pid counts as live only when the pid probe says alive and the
    recorded start time is reasonable (parseable, not in the future).
    That is only a sanity check on the recorded start time: the start
    time of the process that now owns the pid is never compared, so a
    reused pid can still read as live. `pid_alive` is an injectable
    callable pid -> bool for tests; None uses the os.kill probe. This
    function never modifies the record or its file.
    """
    status = record.get("status") if isinstance(record, dict) else None
    if status in ("exited", "failed"):
        return "dead", "run finished with status %s" % status
    if status == "lost":
        return "dead", "run is recorded as lost"
    pid = record.get("pid") if isinstance(record, dict) else None
    if not _is_int(pid) or pid < 1:
        return "unknown", "no pid recorded"
    probe = pid_alive if pid_alive is not None else _pid_alive
    try:
        alive = bool(probe(pid))
    except Exception:
        return "unknown", "pid probe failed for pid %d" % pid
    if not alive:
        return "dead", "pid %d is not alive" % pid
    started = _parse_iso(record.get("started_at"))
    if started is None or started.tzinfo is None:
        return "unknown", "pid %d alive but started_at is not a timestamp with timezone" % pid
    moment = _parse_iso(_now_iso(now)) if now is not None else \
        datetime.datetime.now(datetime.timezone.utc)
    if started > moment + datetime.timedelta(seconds=60):
        return "unknown", "pid %d alive but started_at is in the future" % pid
    return "live", ("pid %d alive with a reasonable start time; pid reuse "
                     "is not excluded" % pid)


def _derived(record, now=None, pid_alive=None):
    """A copy for display: dead starting/running runs read as `lost`."""
    shown = dict(record)
    state, reason = run_liveness(record, now=now, pid_alive=pid_alive)
    shown["liveness"] = state
    shown["liveness_reason"] = reason
    if state == "dead" and record.get("status") in ("starting", "running"):
        shown["status"] = "lost"
    return shown


# --------------------------------------------------------------------------
# Attribution in openai-usage form
# --------------------------------------------------------------------------

def attribution_from_runs(records, goal):
    """Return {"goal": goal, "runs": [...]} for the openai-usage tool.

    A Codex run with a known vendor session (thread) id is measurable,
    so it keeps source `codex` and that id. Every other run is marked
    `source: none` with a note, so it shows as not measured instead of
    silently missing. Records are emitted sorted by started_at, run_id.
    """
    runs = []
    for record in sorted(records or [], key=_sort_key):
        entry = {"id": record.get("run_id"), "source": "none",
                 "role": record.get("role"), "task": record.get("task"),
                 "attempt": record.get("attempt")}
        if record.get("status") == "failed":
            entry["outcome"] = "failed"
        elif record.get("status") == "exited":
            entry["outcome"] = "completed"
        if record.get("vendor") == "codex" and record.get("vendor_session_id"):
            entry["id"] = record["vendor_session_id"]
            entry["source"] = "codex"
        elif record.get("vendor") == "codex":
            entry["note"] = "not measured: codex run without a known thread id"
        else:
            entry["note"] = "not measured: %s run has no OpenAI usage source" % record.get("vendor")
        runs.append(entry)
    return {"goal": goal, "runs": runs}


# --------------------------------------------------------------------------
# Command dispatch (called lazily from jstack_cli.main)
# --------------------------------------------------------------------------

def _tasks_by_id(graph):
    return {t.get("id"): t for t in (graph or {}).get("tasks") or []
            if isinstance(t, dict)}


def _dedupe(values):
    seen, out = set(), []
    for value in values or []:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _register(args, graph, repo, directory):
    errors = []
    task = _tasks_by_id(graph).get(args.task)
    brief = None
    if args.brief:
        try:
            brief = hash_file_declared(args.brief, repo)
        except RunError as exc:
            errors.append(str(exc))
    context_files = []
    for declared in args.context_file or []:
        try:
            context_files.append(hash_file_declared(declared, repo))
        except RunError as exc:
            errors.append(str(exc))
    try:
        run_id = new_run_id(args.task, args.role, args.attempt)
    except RunError as exc:
        errors.append(str(exc))
        run_id = "invalid"
    now = _now_iso()
    record = {
        "v": RECORD_VERSION,
        "run_id": run_id,
        "task": args.task,
        "attempt": args.attempt,
        "role": args.role,
        "vendor": args.vendor,
        "model_requested": args.model,
        "model_observed": args.model_observed,
        "effort": args.effort,
        "profile": args.profile,
        "vendor_session_id": args.vendor_session_id,
        # No default pid: register runs before the agent starts, so the
        # only pid known here is this short-lived CLI process. Recording
        # it would make every run read as lost on the first list. Agents
        # that know their pid pass --pid explicitly; otherwise pid stays
        # null and liveness reads as unknown.
        "pid": args.pid,
        "worktree": args.worktree or (task or {}).get("worktree") or repo or "",
        "branch": args.branch or (task or {}).get("branch") or "",
        "base_sha": args.base or (task or {}).get("base_sha") or "",
        "started_at": now,
        "ended_at": None,
        "exit_code": None,
        "status": "starting",
        "last_seen_at": now,
        "brief": brief,
        "report": None,
        "skills_declared": _dedupe(args.skill),
        "context_files_declared": context_files,
        "argv0": args.argv0,
        "parent_run": args.parent_run,
    }
    if getattr(args, "head", None):
        record["head_sha"] = args.head
    errors.extend(validate_run(record, graph))
    if errors:
        for error in errors:
            print("error: %s" % error)
        return 1
    os.makedirs(directory, exist_ok=True)
    with _runs_lock(directory):
        if os.path.exists(_run_path(directory, run_id)):
            print("error: run file for %s already exists; refusing to overwrite" % run_id)
            return 1
        _write_run_locked(directory, record)
    print("%s: registered (task %s, role %s, vendor %s, status starting)"
          % (run_id, record["task"], record["role"], record["vendor"]))
    return 0


def _show_line(record):
    return ("%s task=%s role=%s vendor=%s status=%s pid=%s started=%s"
            % (record["run_id"], record["task"], record["role"], record["vendor"],
               record["status"], record["pid"] if record["pid"] is not None else "-",
               record["started_at"]))


def _list(args, directory):
    records, corrupt = read_runs(directory)
    if args.task:
        records = [r for r in records if r["task"] == args.task]
    shown = [_derived(r) for r in records]
    if getattr(args, "live", False):
        shown = [r for r in shown if r["liveness"] == "live"]
    if getattr(args, "json", False):
        print(json.dumps({"runs": shown, "corrupt_files": corrupt}, indent=2))
        return 0
    for record in shown:
        print(_show_line(record))
    if corrupt:
        print("warning: skipped %d corrupt run file(s)" % corrupt)
    return 0


def _show(args, directory):
    record = _derived(get_run(directory, args.run_id))
    if getattr(args, "json", False):
        print(json.dumps(record, indent=2))
        return 0
    for field in FIELDS + tuple(f for f in OPTIONAL_FIELDS if f in record):
        print("%s: %s" % (field, json.dumps(record.get(field))))
    print("liveness: %s (%s)" % (record["liveness"], record["liveness_reason"]))
    return 0


def _attribution(args, directory, plan_path):
    records, corrupt = read_runs(directory)
    result = attribution_from_runs(records, args.goal)
    text = json.dumps(result, indent=2) + "\n"
    if args.out:
        # realpath on both sides, so an --out that reaches the plan
        # through a symlinked parent directory is refused too.
        target = os.path.realpath(args.out)
        if plan_path and target == os.path.realpath(plan_path):
            raise RunError("refusing to write attribution over the plan file")
        parent = os.path.dirname(target) or "."
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".attribution-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        print("wrote attribution to %s" % target)
    else:
        sys.stdout.write(text)
    if corrupt:
        print("warning: skipped %d corrupt run file(s)" % corrupt, file=sys.stderr)
    return 0


def dispatch_run(args, graph, repo, plan_path=None):
    """Run one `makeitso run ...` command. Returns the exit code.

    Never reads or writes the plan file beyond the graph the caller
    already loaded; every write lands in the runs directory only.
    """
    try:
        directory = runs_dir_for(repo, getattr(args, "runs_dir", None))
        command = args.run_command
        if command == "register":
            return _register(args, graph, repo, directory)
        if command == "bind":
            record = bind_run(directory, args.run_id, args.vendor_session_id)
            print("%s: bound vendor session %s" % (record["run_id"], args.vendor_session_id))
            return 0
        if command == "touch":
            record = touch_run(directory, args.run_id)
            print("%s: touched (status %s)" % (record["run_id"], record["status"]))
            return 0
        if command == "finish":
            record = finish_run(directory, args.run_id, args.exit_code,
                                report=args.report)
            print("%s: finished (exit_code %d, status %s)"
                  % (record["run_id"], record["exit_code"], record["status"]))
            return 0
        if command == "list":
            return _list(args, directory)
        if command == "show":
            return _show(args, directory)
        if command == "attribution":
            return _attribution(args, directory, plan_path)
        print("error: unknown run command %r" % (command,))
        return 1
    except RunError as exc:
        print("error: %s" % exc)
        return 1
    except OSError as exc:
        print("error: %s" % exc)
        return 1
