"""Machine-wide heavy-work lock for jstack (T4).

One heavy job at a time on the whole machine, not per repository
(R5): heavy tests, GPU work and similar machine-wide work acquire
this lock before they start and release it when they are done, so
two jstack projects on one machine never run them at the same time.

The lock lives in the machine's shared jstack surface,
``~/.local/share/jstack/`` (the same directory as the projects
registry), next to a small guard file used only to serialise lock
operations themselves:

- holder record: ``heavy-lock.json`` (project, run_id, pid, the
  pid's process start time where it can be captured, label and the
  acquisition time);
- guard: ``.heavy.guard`` — an ``fcntl.flock`` held across each
  whole check-and-take, check-and-release and stale-cleanup step,
  so two processes cannot both pass the check and take the lock,
  and a stale holder is replaced only inside that same critical
  section. The guard is never held while waiting, and no helper
  nests a second guard flock (that would deadlock).

The holder record is a claim, not proof: no lock command reads or
writes any plan file, and holding the lock moves no task. The CLI
never defaults the pid to its own short-lived process: ``jstack
lock acquire`` without ``--pid`` records no pid, because the CLI
exits at once while the heavy job it announces keeps running under
another pid. A holder without a pid reads as liveness ``unknown``
and is never treated as stale. Library callers that hold the lock
in their own process (see `heavy_lock`) do record their own pid.

Stale rule (T4-AC2): a holder is replaced only when it is provably
dead — the pid probe says the pid is gone *and* the recorded
acquisition time is a timezone-aware timestamp that is not in the
future — or when the pid is alive but its recorded process start
time provably differs from the current owner's start time (pid
reuse: the original holder is gone). A live pid is never replaced,
an unknown holder (no pid, unprovable time, unprovable start time)
is never replaced, and a corrupt holder file is never silently
overwritten: the operator removes it by hand. Where no process
start time is recorded or observable, pid reuse is *not* excluded
and the holder line says so in words.

`read_holder` plus `format_holder_line` are the read line a cockpit
can show: held or free, who holds it, and an honest liveness word
(``live``, ``dead``, ``unknown`` or ``corrupt``). Unknown is its
own state, never shown as free or live.

Python standard library only. Imported lazily by ``jstack_cli.py``
so the pinned heartbeat copy (only ``jstack_cli.py`` and
``heartbeat.py``) keeps working without this module.
"""

import contextlib
import datetime
import json
import os
import subprocess
import tempfile
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

SCHEMA_VERSION = 1
HOLDER_NAME = "heavy-lock.json"
GUARD_NAME = ".heavy.guard"

FIELDS = ("v", "project", "run_id", "pid", "pid_start", "label", "acquired_at")

_FUTURE_SKEW = datetime.timedelta(seconds=60)


class LockError(ValueError):
    """A lock refusal (held by someone else, not the holder, corrupt)."""


class LockHeldError(LockError):
    """The lock is held (or unprovable) and the wait timed out."""

    def __init__(self, message, holder=None, state=None):
        super().__init__(message)
        self.holder = holder
        self.state = state


# --------------------------------------------------------------------------
# Location
# --------------------------------------------------------------------------

def holder_path(home=None, path=None):
    """The holder-record path: `path` if given, else under `home`."""
    if path:
        return os.path.abspath(path)
    base = home or os.path.expanduser("~")
    return os.path.join(base, ".local", "share", "jstack", HOLDER_NAME)


def guard_path_for(target):
    return os.path.join(os.path.dirname(target) or ".", GUARD_NAME)


def lock_dir_for(target):
    return os.path.dirname(target) or "."


def dir_path(home=None, path=None):
    """The shared lock directory: `path` if given, else under `home`."""
    if path:
        return os.path.abspath(path)
    return os.path.dirname(holder_path(home=home)) or "."


# --------------------------------------------------------------------------
# Validation and times
# --------------------------------------------------------------------------

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _now_iso(now=None):
    if now is None:
        parsed = datetime.datetime.now(datetime.timezone.utc)
    elif isinstance(now, datetime.datetime):
        parsed = now
    elif isinstance(now, str):
        parsed = _parse_iso(now)
        if parsed is None:
            raise LockError("timestamp %r is not ISO format" % now)
    else:
        raise LockError("timestamp must be a datetime or ISO string, not %r" % (now,))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc).isoformat()


def _now_moment(now):
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    parsed = _parse_iso(_now_iso(now))
    return parsed


def _check_name(label, value, required):
    if value is None:
        if required:
            raise LockError("%s must be a non-empty string" % label)
        return None
    if not isinstance(value, str) or not value.strip():
        raise LockError("%s must be a non-empty string, not %r" % (label, value))
    if any(ord(ch) < 32 for ch in value) or len(value) > 256:
        raise LockError("%s %r contains control characters or is too long" % (label, value))
    return value


def validate_holder(record):
    """Return a list of errors for a holder record; empty means valid."""
    if not isinstance(record, dict):
        return ["holder record must be a JSON object"]
    errors = []
    for key in record:
        if key not in FIELDS:
            errors.append("unknown field %r" % key)
    for field in FIELDS:
        if field not in record:
            errors.append("missing field %s" % field)
    if record.get("v") != SCHEMA_VERSION:
        errors.append("v must be %d, not %r" % (SCHEMA_VERSION, record.get("v")))
    for label in ("project",):
        value = record.get(label)
        if not isinstance(value, str) or not value.strip() \
                or any(ord(ch) < 32 for ch in value):
            errors.append("%s must be a non-empty string without control characters" % label)
    for label in ("run_id", "label", "pid_start"):
        value = record.get(label)
        if value is not None and (not isinstance(value, str) or not value
                                  or any(ord(ch) < 32 for ch in value)):
            errors.append("%s must be null or a non-empty string" % label)
    pid = record.get("pid")
    if pid is not None and (not _is_int(pid) or pid < 1):
        errors.append("pid must be null or a positive integer, not %r" % (pid,))
    stamp = _parse_iso(record.get("acquired_at"))
    if stamp is None or stamp.tzinfo is None:
        errors.append("acquired_at %r is not an ISO timestamp with timezone"
                      % (record.get("acquired_at"),))
    return errors


# --------------------------------------------------------------------------
# Process probes (dead pid plus start-time check where possible)
# --------------------------------------------------------------------------

def _pid_alive(pid):
    """os.kill probe, as in runs._pid_alive. Pid alone proves little."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OverflowError):
        return True if not isinstance(pid, str) or pid.isdigit() else False
    except OSError:
        return False
    return True


def _process_start_time(pid):
    """Best-effort start time of the process owning `pid`, as a string.

    Only equality matters (recorded value versus a later probe of the
    same pid on the same machine), so the raw source value is kept:
    field 22 of /proc/<pid>/stat on Linux, else `ps -o lstart=`.
    Returns None when it cannot be observed; callers must then say
    that pid reuse is not excluded, never pretend otherwise.
    """
    try:
        with open("/proc/%d/stat" % int(pid), encoding="utf-8") as handle:
            text = handle.read()
        fields = text[text.rindex(")") + 2:].split()
        return fields[19]  # field 22 overall; field 3 is fields[0] here
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    value = out.stdout.strip()
    return value or None


def holder_liveness(record, now=None, pid_alive=None, process_start=None):
    """Return (state, reason) for a valid holder record.

    States: ``live``, ``dead`` (provably stale: dead pid with a
    provable acquisition time, or a reused pid whose current start
    time differs from the recorded one), or ``unknown`` (nothing is
    provable, so the holder must not be replaced). `pid_alive` and
    `process_start` are injectable probes for tests; None uses the
    real ones. Never modifies the record.
    """
    pid = record.get("pid") if isinstance(record, dict) else None
    if not _is_int(pid) or pid < 1:
        return "unknown", "no pid recorded, so the holder cannot be proven dead"
    probe = pid_alive if pid_alive is not None else _pid_alive
    try:
        alive = bool(probe(pid))
    except Exception:
        return "unknown", "pid probe failed for pid %d" % pid
    acquired = _parse_iso(record.get("acquired_at"))
    time_ok = acquired is not None and acquired.tzinfo is not None \
        and acquired <= _now_moment(now) + _FUTURE_SKEW
    if not alive:
        if not time_ok:
            return "unknown", ("pid %d is gone but acquired_at %r is not a "
                               "provable past timestamp, so the holder is "
                               "not cleaned up" % (pid, record.get("acquired_at")))
        return "dead", "pid %d is not alive and acquired_at is a provable past time" % pid
    # Pid is alive. A recorded start time that provably differs from
    # the current owner's start time means the pid was reused and the
    # original holder is gone; without both values reuse is open.
    recorded_start = record.get("pid_start")
    if recorded_start:
        start_of = process_start if process_start is not None else _process_start_time
        try:
            current_start = start_of(pid)
        except Exception:
            current_start = None
        if current_start:
            if str(current_start) != str(recorded_start):
                return "dead", ("pid %d is alive but its process start time "
                                "differs from the recorded one (pid reuse); "
                                "the original holder is gone" % pid)
            return "live", ("pid %d is alive and its process start time "
                            "matches the recorded one" % pid)
    return "live", ("pid %d is alive; recorded start time %s, so pid reuse "
                   "is not excluded"
                   % (pid, "is recorded but the current start time is not "
                           "observable" if recorded_start else
                           "was not recorded"))


# --------------------------------------------------------------------------
# Reading (read-only: creates nothing, writes nothing)
# --------------------------------------------------------------------------

def _read_holder_locked(target):
    """(record, state, reason) for the holder file. Caller holds the guard
    for a consistent answer during a check-and-take step; a plain read
    without the guard is also safe because writes replace atomically."""
    try:
        with open(target, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None, "free", "no holder recorded"
    except (OSError, ValueError) as exc:
        return None, "corrupt", "holder record %s is unreadable (%s)" % (target, exc)
    errors = validate_holder(record)
    if errors:
        return None, "corrupt", "holder record %s is corrupt (%s)" % (target, "; ".join(errors))
    return record, "held", "holder recorded"


def read_holder(home=None, path=None, now=None, pid_alive=None, process_start=None):
    """The cockpit read line as data. Never raises for bad content and
    never creates or writes any file.

    Returns {"held", "state", "reason", "holder", "line"} where state
    is one of free, live, dead, unknown, corrupt. ``dead`` means the
    holder is provably stale and the next acquire may replace it;
    ``unknown`` and ``corrupt`` holders block acquisition and are
    never silently removed.
    """
    target = holder_path(home=home, path=path)
    record, raw_state, reason = _read_holder_locked(target)
    if raw_state != "held":
        result = {"held": raw_state == "corrupt", "state": raw_state,
                  "reason": reason, "holder": record}
        result["line"] = format_holder_line(result)
        return result
    state, why = holder_liveness(record, now=now, pid_alive=pid_alive,
                                  process_start=process_start)
    result = {"held": True, "state": state, "reason": why, "holder": record}
    result["line"] = format_holder_line(result)
    return result


def format_holder_line(view):
    """One honest human line for `show` output and a cockpit lamp label."""
    state = view.get("state")
    holder = view.get("holder") or {}
    if state == "free":
        return "heavy-work lock: free"
    if state == "corrupt":
        return "heavy-work lock: corrupt holder record (%s)" % (view.get("reason") or "unreadable")
    who = "project %s" % (holder.get("project") or "unknown")
    if holder.get("run_id"):
        who += " run %s" % holder["run_id"]
    if holder.get("label"):
        who += " (%s)" % holder["label"]
    if _is_int(holder.get("pid")):
        who += " pid %d" % holder["pid"]
    else:
        who += " pid unknown"
    who += " since %s" % (holder.get("acquired_at") or "unknown time")
    return "heavy-work lock: held by %s [%s: %s]" % (who, state, view.get("reason") or "")


def _held_message(view):
    return "%s; refusing to take the heavy-work lock" % view["line"]


# --------------------------------------------------------------------------
# Guard lock and locked writers (helpers assume the guard is held)
# --------------------------------------------------------------------------

@contextlib.contextmanager
def _guard(target):
    """Exclusive flock on the guard file beside the holder record.

    Held across each full check-and-take / check-and-release step and
    released again before any waiting, so a waiter never blocks the
    holder's release. Callers must not nest this context.
    """
    directory = lock_dir_for(target)
    os.makedirs(directory, exist_ok=True)
    if fcntl is None:  # pragma: no cover - non-POSIX platforms
        yield
        return
    handle = open(guard_path_for(target), "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _write_holder_locked(target, record):
    """Write the holder record atomically. Caller must hold the guard."""
    directory = lock_dir_for(target)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".heavy-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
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
    return target


def _remove_holder_locked(target):
    """Remove the holder record. Caller must hold the guard."""
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass


def _view_locked(target, now, pid_alive, process_start):
    record, raw_state, reason = _read_holder_locked(target)
    if raw_state != "held":
        view = {"held": raw_state == "corrupt", "state": raw_state,
                "reason": reason, "holder": record}
    else:
        state, why = holder_liveness(record, now=now, pid_alive=pid_alive,
                                     process_start=process_start)
        view = {"held": True, "state": state, "reason": why, "holder": record}
    view["line"] = format_holder_line(view)
    return view


# --------------------------------------------------------------------------
# Acquire and release
# --------------------------------------------------------------------------

def _new_record(project, run_id, pid, pid_start, label, now, process_start):
    if pid is not None and pid_start is None:
        start_of = process_start if process_start is not None else _process_start_time
        try:
            pid_start = start_of(pid)
        except Exception:
            pid_start = None
    record = {
        "v": SCHEMA_VERSION,
        "project": project,
        "run_id": run_id,
        "pid": pid,
        "pid_start": str(pid_start) if pid_start else None,
        "label": label,
        "acquired_at": _now_iso(now),
    }
    errors = validate_holder(record)
    if errors:
        raise LockError("; ".join(errors))
    return record


def acquire(project, run_id=None, pid=None, pid_start=None, label=None,
            timeout=0.0, home=None, path=None, now=None,
            pid_alive=None, process_start=None, poll_interval=0.1):
    """Take the heavy-work lock, waiting up to `timeout` seconds.

    The check-and-take (including replacing a provably dead holder)
    happens under the guard lock in one critical section; waiting
    happens outside it. A held lock whose holder is live or unknown,
    and a corrupt holder record, are never taken over: after the
    timeout `LockHeldError` names the current holder. `pid` is the
    heavy job's pid when the caller knows it (never defaulted to the
    acquiring CLI's own pid). Returns the holder record written.
    """
    project = _check_name("project", project, required=True)
    run_id = _check_name("run_id", run_id, required=False)
    label = _check_name("label", label, required=False)
    if pid is not None and (not _is_int(pid) or pid < 1):
        raise LockError("pid must be null or a positive integer, not %r" % (pid,))
    if pid_start is not None and (not isinstance(pid_start, str) or not pid_start):
        raise LockError("pid_start must be null or a non-empty string")
    if timeout is None:
        timeout = 0.0
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout < 0:
        raise LockError("timeout must be a non-negative number of seconds")
    target = holder_path(home=home, path=path)
    record = _new_record(project, run_id, pid, pid_start, label, now, process_start)
    deadline = time.monotonic() + float(timeout)
    while True:
        with _guard(target):
            view = _view_locked(target, now, pid_alive, process_start)
            if view["state"] in ("free", "dead"):
                _write_holder_locked(target, record)
                return record
            if view["state"] == "corrupt":
                raise LockHeldError(
                    "%s; refusing to overwrite it (remove it by hand to recover)"
                    % view["line"], holder=None, state="corrupt")
        if time.monotonic() >= deadline:
            raise LockHeldError(_held_message(view), holder=view["holder"],
                                state=view["state"])
        time.sleep(min(float(poll_interval or 0.1), max(0.0, deadline - time.monotonic())))


def _holder_matches(holder, project, run_id, pid, pid_start):
    """True only when the caller proves it is the recorded holder.

    A recorded run_id is the credential when present; a recorded pid
    must also match when the caller presents one, and a recorded
    pid_start must match a presented pid_start (a reused pid does
    not inherit the holder's rights). With no recorded run_id the
    caller must present the recorded pid (and pid_start when both
    are known).
    """
    if project is not None and project != holder.get("project"):
        return False
    if pid is not None and pid != holder.get("pid"):
        return False
    if pid_start is not None and holder.get("pid_start") is not None \
            and str(pid_start) != str(holder.get("pid_start")):
        return False
    if holder.get("run_id"):
        return run_id == holder.get("run_id")
    if holder.get("pid") is None:
        return False
    return pid == holder.get("pid") and (
        pid_start is None or holder.get("pid_start") is None
        or str(pid_start) == str(holder.get("pid_start")))


def release(project=None, run_id=None, pid=None, pid_start=None,
            home=None, path=None, now=None, pid_alive=None, process_start=None):
    """Release the lock, only as the recorded holder.

    Check-and-release happens under the guard lock in one step.
    Raises LockError (removing nothing) when the lock is free, the
    record is corrupt, or the caller does not prove it is the
    holder (see `_holder_matches`). Returns the removed record.
    """
    if run_id is None and pid is None:
        raise LockError("release needs the holder identity: --run-id or --pid")
    target = holder_path(home=home, path=path)
    with _guard(target):
        record, raw_state, reason = _read_holder_locked(target)
        if raw_state == "free":
            raise LockError("heavy-work lock is not held; nothing to release")
        if raw_state == "corrupt":
            raise LockError("%s; refusing to remove a corrupt holder record" % reason)
        if not _holder_matches(record, project, run_id, pid, pid_start):
            view = _view_locked(target, now, pid_alive, process_start)
            raise LockError("not the holder (%s); refusing to release the "
                            "heavy-work lock" % view["line"])
        _remove_holder_locked(target)
        return record


@contextlib.contextmanager
def heavy_lock(project, run_id=None, label=None, timeout=0.0,
               home=None, path=None, now=None, pid_alive=None,
               process_start=None, poll_interval=0.1):
    """Hold the lock in this process: acquire on entry, release on exit.

    The recorded pid is this process's pid (it stays alive for the
    whole hold, unlike a one-shot CLI acquire), so a crash leaves a
    provably dead holder the next acquire may replace.
    """
    pid = os.getpid()
    record = acquire(project, run_id=run_id, pid=pid, label=label,
                     timeout=timeout, home=home, path=path, now=now,
                     pid_alive=pid_alive, process_start=process_start,
                     poll_interval=poll_interval)
    try:
        yield record
    finally:
        release(run_id=record["run_id"], pid=pid,
                pid_start=record.get("pid_start"),
                home=home, path=path, now=now,
                pid_alive=pid_alive, process_start=process_start)


# --------------------------------------------------------------------------
# CLI dispatch (called lazily from jstack_cli.main)
# --------------------------------------------------------------------------

def dispatch_lock(args, default_plan=None):
    """Run `lock acquire|show|release`. No lock command reads or writes
    a plan file; the default project is derived from the --plan path
    string only (its directory name), never from the plan's contents."""
    home = getattr(args, "home", None)
    path = getattr(args, "lock_dir", None)
    # --lock-dir names the shared directory; a file path passed there
    # by a test is also honoured via holder_path semantics below.
    action = getattr(args, "lock_action", None)
    try:
        if action == "acquire":
            project = getattr(args, "project", None) or _default_project(default_plan)
            record = acquire(
                project,
                run_id=getattr(args, "run_id", None),
                pid=getattr(args, "pid", None),
                pid_start=getattr(args, "pid_start", None),
                label=getattr(args, "label", None),
                timeout=getattr(args, "timeout", 0.0) or 0.0,
                home=home, path=_holder_target(path))
            view = read_holder(home=home, path=_holder_target(path))
            print("acquired heavy-work lock: %s" % view["line"])
            return 0
        if action == "show":
            view = read_holder(home=home, path=_holder_target(path))
            if getattr(args, "as_json", False):
                print(json.dumps(view, ensure_ascii=False, indent=2))
            else:
                print(view["line"])
            return 1 if view["state"] == "corrupt" else 0
        if action == "release":
            removed = release(
                project=getattr(args, "project", None),
                run_id=getattr(args, "run_id", None),
                pid=getattr(args, "pid", None),
                pid_start=getattr(args, "pid_start", None),
                home=home, path=_holder_target(path))
            print("released heavy-work lock held by project %s%s"
                  % (removed["project"],
                     " run %s" % removed["run_id"] if removed.get("run_id") else ""))
            return 0
    except LockError as exc:
        print("error: %s" % exc)
        return 1
    print("error: unknown lock action %r" % (action,))
    return 1


def _holder_target(path):
    """Map a --lock-dir value to a holder-file path (or None for default)."""
    if not path:
        return None
    absolute = os.path.abspath(path)
    if absolute.endswith(".json"):
        return absolute
    return os.path.join(absolute, HOLDER_NAME)


def _default_project(default_plan):
    if default_plan:
        directory = os.path.basename(os.path.dirname(os.path.abspath(default_plan)))
        if directory:
            return directory
    return os.path.basename(os.getcwd()) or "unknown"
