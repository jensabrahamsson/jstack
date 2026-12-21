"""Machine-wide projects registry for Makeitso (T3).

One registry file, ``~/.local/share/jstack/projects.json``, lists every
Makeitso project on this machine so a single machine-wide cockpit server
can serve all of them on one port (R5). The registry is a discovery
aid only: each project's own plan and CLI gates still decide its
status, and the per-repo run registry stays where ``runs.py`` puts it.

Schema (version 1)::

    {"v": 1, "projects": [
        {"id": "repo-1a2b3c4d", "name": "repo",
         "plan_path": "/abs/path/PLAN.md", "repo": "/abs/repo" or null,
         "registered_at": "2026-12-11T10:00:00+00:00"}]}

Writes are strict: registering refuses an invalid plan path (missing,
not a regular file, unreadable) before anything is written, and the
only file ever written is the registry itself (atomically, in its own
directory). Reads are tolerant: a missing registry reads as empty, and
a malformed entry is carried as a broken entry (counted, flagged) so
one bad record can never take down the overview or the other projects.

Python standard library only. Imported lazily by ``jstack_cli.py`` so
the pinned heartbeat copy (only ``jstack_cli.py`` and ``heartbeat.py``)
keeps working without this module.
"""

import contextlib
import datetime
import hashlib
import json
import os
import re
import tempfile

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

SCHEMA_VERSION = 1

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ProjectError(ValueError):
    """A registry refusal (invalid path, unknown id, corrupt file)."""


def registry_path(home=None, path=None):
    """The registry file path: `path` if given, else under `home`."""
    if path:
        return os.path.abspath(path)
    base = home or os.path.expanduser("~")
    return os.path.join(base, ".local", "share", "jstack", "projects.json")


def _slug(text):
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return slug or "project"


def project_id_for(plan_path):
    """Stable URL-safe id for a plan: directory slug plus a short
    hash of the plan's real path (the heartbeat slug_for shape)."""
    real = os.path.realpath(plan_path)
    directory = os.path.basename(os.path.dirname(real)) or "project"
    return "%s-%s" % (_slug(directory), hashlib.sha1(real.encode()).hexdigest()[:8])


def _now_iso(now=None):
    value = now() if callable(now) else now
    if value is None:
        moment = datetime.datetime.now(datetime.timezone.utc)
    elif isinstance(value, datetime.datetime):
        moment = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        moment = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    else:
        moment = datetime.datetime.now(datetime.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).isoformat()


def _default_name(plan_path):
    directory = os.path.basename(os.path.dirname(os.path.abspath(plan_path)))
    return directory or "unknown"


# --------------------------------------------------------------------------
# Reading (tolerant: broken entries are carried, never raised)
# --------------------------------------------------------------------------

def _validate_entry(raw, index):
    """Normalize one raw registry entry. Returns (entry, broken_reason).

    A valid entry has a URL-safe string id and a non-empty string
    plan_path. Anything else is broken: the cockpit shows it as an
    UNKNOWN card and keeps answering for the other projects.
    """
    entry = {
        "id": "broken-%d" % (index + 1),
        "name": "unknown",
        "plan_path": None,
        "repo": None,
        "registered_at": None,
        "broken": True,
        "error": "malformed project entry",
    }
    if not isinstance(raw, dict):
        entry["error"] = "project entry is not an object"
        return entry, entry["error"]
    raw_id = raw.get("id")
    if isinstance(raw_id, str) and _ID_RE.match(raw_id):
        entry["id"] = raw_id
    else:
        entry["error"] = "project entry has no valid id"
        return entry, entry["error"]
    plan_path = raw.get("plan_path")
    if not isinstance(plan_path, str) or not plan_path.strip():
        entry["error"] = "project entry %s has no plan path" % raw_id
        return entry, entry["error"]
    if not os.path.isabs(plan_path):
        entry["error"] = ("project entry %s has no absolute plan path" % raw_id)
        return entry, entry["error"]
    entry["plan_path"] = plan_path
    if isinstance(raw.get("name"), str) and raw["name"].strip():
        entry["name"] = raw["name"]
    else:
        entry["name"] = _default_name(plan_path)
    if isinstance(raw.get("repo"), str) and raw["repo"]:
        entry["repo"] = raw["repo"]
    if isinstance(raw.get("registered_at"), str):
        entry["registered_at"] = raw["registered_at"]
    entry["broken"] = False
    entry["error"] = None
    return entry, None


def read_registry(path=None, home=None):
    """Read the registry tolerantly. Never raises for bad content.

    Returns {"path", "projects", "corrupt", "error"} where projects
    holds normalized entries (broken ones flagged) and corrupt counts
    the broken entries. A missing file is an empty registry, not an
    error; an unreadable or non-JSON file reads as empty with one
    corrupt count and an error note.
    """
    target = registry_path(home=home, path=path)
    result = {"path": target, "projects": [], "corrupt": 0, "error": None}
    try:
        with open(target, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return result
    except OSError as exc:
        result["corrupt"] = 1
        result["error"] = "registry not readable: %s" % exc
        return result
    try:
        data = json.loads(text)
    except ValueError:
        result["corrupt"] = 1
        result["error"] = "registry is not valid JSON"
        return result
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        result["corrupt"] = 1
        result["error"] = "registry has no projects list"
        return result
    entries = []
    for index, raw in enumerate(data["projects"]):
        entry, reason = _validate_entry(raw, index)
        entries.append(entry)
    # The first healthy entry wins its id. Any other entry carrying
    # that id (a broken entry placed before the healthy one, or a
    # later duplicate) is broken under a synthetic id, so it can
    # never poison the healthy project's id at lookup time.
    winners = {}
    for entry in entries:
        if not entry["broken"] and entry["id"] not in winners:
            winners[entry["id"]] = entry
    taken = {e["id"] for e in entries}
    kept_ids = set()
    for index, entry in enumerate(entries):
        winner = winners.get(entry["id"])
        if winner is not None:
            is_winner = entry is winner
        else:
            # No healthy entry claims this id: the first broken one
            # keeps it, later ones are synthetic.
            is_winner = entry["id"] not in kept_ids
        if is_winner:
            kept_ids.add(entry["id"])
            continue
        if not entry["broken"]:
            entry["error"] = "duplicate project id %s" % entry["id"]
        entry["broken"] = True
        synthetic = "broken-%d" % (index + 1)
        suffix = 2
        while synthetic in taken or synthetic in kept_ids:
            synthetic = "broken-%d-%d" % (index + 1, suffix)
            suffix += 1
        entry["id"] = synthetic
        taken.add(synthetic)
        kept_ids.add(synthetic)
    result["projects"] = entries
    result["corrupt"] = sum(1 for e in entries if e["broken"])
    return result


def list_projects(path=None, home=None):
    """All registry entries, broken ones flagged (see read_registry)."""
    return read_registry(path=path, home=home)["projects"]


# --------------------------------------------------------------------------
# Writing (strict: the registry file is the only file ever written)
# --------------------------------------------------------------------------

def _atomic_write_registry(target, data):
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".projects-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _registry_lock(target):
    """One advisory lock across a whole read-modify-write step.

    The lock is the registry directory itself, so locking creates
    no extra file and serialises writers across processes. Callers
    must not nest this context (register/unregister each take it
    once; the helpers below never take it).

    Fails closed where `fcntl` is missing (like machinelock's guard):
    without the flock the read-modify-write cannot be serialised, so
    registration refuses instead of silently writing unlocked.
    """
    if fcntl is None:  # pragma: no cover - non-POSIX platforms
        raise ProjectError(
            "cannot register or unregister a project: this platform "
            "has no fcntl.flock, so the registry lock cannot be held "
            "safely; refusing instead of writing without the lock")
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _load_for_write(target):
    """Raw registry for a write. A corrupt file is refused rather
    than overwritten: a broken registry the operator can inspect is
    worth more than a fresh one silently invented here."""
    if not os.path.exists(target):
        return {"v": SCHEMA_VERSION, "projects": []}
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        raise ProjectError("registry %s is corrupt (%s); refusing to overwrite it"
                           % (target, exc))
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ProjectError("registry %s has no projects list; refusing to overwrite it"
                           % target)
    return data


def validate_plan_path(plan_path, registry_file=None):
    """Return the absolute plan path, or raise ProjectError.

    Refuses non-strings, empty values, missing files, directories and
    unreadable files. Nothing is written for a refused path.
    """
    if not isinstance(plan_path, str) or not plan_path.strip():
        raise ProjectError("plan path must be a non-empty path")
    absolute = os.path.abspath(plan_path)
    if registry_file and os.path.realpath(absolute) == os.path.realpath(registry_file):
        raise ProjectError("the registry file itself is not a plan: %s" % absolute)
    if not os.path.exists(absolute):
        raise ProjectError("plan path does not exist: %s" % absolute)
    if not os.path.isfile(absolute):
        raise ProjectError("plan path is not a file: %s" % absolute)
    if not os.access(absolute, os.R_OK):
        raise ProjectError("plan path is not readable: %s" % absolute)
    return absolute


def register_project(plan_path, home=None, path=None, name=None, repo=None, now=None):
    """Register a project plan. Idempotent per plan path.

    Writes the registry file only. Returns the normalized entry.
    Raises ProjectError (writing nothing) for an invalid plan path,
    a corrupt registry, or a non-string name/repo.
    """
    if name is not None and not isinstance(name, str):
        raise ProjectError("project name must be a string")
    if repo is not None and not isinstance(repo, str):
        raise ProjectError("project repo must be a string")
    target = registry_path(home=home, path=path)
    absolute = validate_plan_path(plan_path, registry_file=target)
    with _registry_lock(target):
        data = _load_for_write(target)
        # Idempotent: the same plan (by real path) keeps its first entry.
        for raw in data["projects"]:
            if isinstance(raw, dict) and isinstance(raw.get("plan_path"), str) \
                    and os.path.realpath(raw["plan_path"]) == os.path.realpath(absolute):
                entry, _reason = _validate_entry(raw, 0)
                return entry
        project_id = project_id_for(absolute)
        existing_ids = {raw.get("id") for raw in data["projects"] if isinstance(raw, dict)}
        base_id, suffix = project_id, 2
        while project_id in existing_ids:
            project_id = "%s-%d" % (base_id, suffix)
            suffix += 1
        raw = {
            "id": project_id,
            "name": name.strip() if name and name.strip() else _default_name(absolute),
            "plan_path": absolute,
            "repo": os.path.abspath(repo) if repo else None,
            "registered_at": _now_iso(now),
        }
        data["projects"] = list(data["projects"]) + [raw]
        data["v"] = SCHEMA_VERSION
        _atomic_write_registry(target, data)
        entry, _reason = _validate_entry(raw, 0)
        return entry


def unregister_project(project_id, home=None, path=None):
    """Remove one project by registry id. Writes the registry only.

    Raises ProjectError (writing nothing) for an unknown or malformed
    id. Returns the removed normalized entry.
    """
    if not isinstance(project_id, str) or not _ID_RE.match(project_id or ""):
        raise ProjectError("project id must be a registry id (letters, digits, '-' or '_')")
    target = registry_path(home=home, path=path)
    with _registry_lock(target):
        if not os.path.exists(target):
            raise ProjectError("no such project id: %s" % project_id)
        data = _load_for_write(target)
        kept, removed = [], None
        for raw in data["projects"]:
            if removed is None and isinstance(raw, dict) and raw.get("id") == project_id:
                removed, _reason = _validate_entry(raw, 0)
                continue
            kept.append(raw)
        if removed is None:
            raise ProjectError("no such project id: %s" % project_id)
        data["projects"] = kept
        data["v"] = SCHEMA_VERSION
        _atomic_write_registry(target, data)
        return removed


# --------------------------------------------------------------------------
# CLI dispatch (called lazily from jstack_cli.main)
# --------------------------------------------------------------------------

def dispatch_project(args, default_plan=None):
    """Run `project register|list|unregister`. Writes only the
    registry file (register/unregister); list writes nothing."""
    home = getattr(args, "home", None)
    path = getattr(args, "registry", None)
    action = getattr(args, "project_action", None)
    try:
        if action == "register":
            plan = getattr(args, "plan_path", None) or default_plan
            entry = register_project(
                plan, home=home, path=path,
                name=getattr(args, "name", None),
                repo=getattr(args, "repo", None))
            print("registered %s: %s" % (entry["id"], entry["plan_path"]))
            return 0
        if action == "unregister":
            entry = unregister_project(args.project_id, home=home, path=path)
            print("unregistered %s: %s" % (entry["id"], entry.get("plan_path") or "(broken entry)"))
            return 0
        if action == "list":
            registry = read_registry(path=path, home=home)
            if getattr(args, "as_json", False):
                print(json.dumps(registry, ensure_ascii=False, indent=2))
                return 0
            for entry in registry["projects"]:
                if entry["broken"]:
                    print("%s (broken: %s)" % (entry["id"], entry["error"]))
                else:
                    print("%s\t%s\t%s" % (entry["id"], entry["name"], entry["plan_path"]))
            if registry["error"]:
                print("warning: %s" % registry["error"])
            return 0
    except ProjectError as exc:
        print("error: %s" % exc)
        return 1
    print("error: unknown project action %r" % (action,))
    return 1
