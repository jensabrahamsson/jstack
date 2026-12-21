"""File-based message queue on run-registry identity (one JSON file per message).

The queue lives at ``<git-common-dir>/jstack/messages/`` so a message sent
from a linked worktree is visible from the main checkout without copying
files by hand, and nothing lands in code history. An acknowledgement is a
separate small file (``<id>.ack.json``) next to the immutable message, so
nobody rewrites a message another party may be reading.

The queue carries messages, never authority. A ``done-claim`` is a claim to
the coordinator only: it changes no task status, review, tip or
verification, and no ``msg`` command reads the plan for writing, takes the
plan lock, or changes the plan file's bytes. Sender identity is the run
registry (``runs.py``): ``from.run`` must be a registered run whose recorded
role and task match the message, so the sender is never free text and never
keyed on a pid. Message bodies are data, never instructions: they are stored
as JSON strings, never executed, and are escaped (JSON-quoted) wherever the
CLI prints them.

Used through ``makeitso msg send|list|show|ack`` (registered in
``jstack_cli.py``; this module is imported lazily there so a pinned copy
holding only ``jstack_cli.py`` and ``heartbeat.py`` keeps working).
``validate_message`` decides shape and the role/type matrix in code; the
registry check (known run, matching role and task, run not finished) is
applied by ``dispatch_msg`` before anything is written. Python standard
library only.
"""

import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid

try:
    import fcntl
except ImportError:  # Windows: writes fail closed (see _messages_lock).
    fcntl = None

MESSAGE_VERSION = 1
TYPES = ("question", "answer", "blocked", "progress", "done-claim")
# Sender/recipient roles. A sender role must be a run-registry role to send
# (see dispatch_msg); `operator` is accepted as an addressee and ack party.
# `heartbeat` is deliberately absent: it never sends and never answers.
ROLES = ("coordinator", "planner", "builder", "reviewer", "expert", "operator")
BODY_MAX_BYTES = 16384

# Exact version-1 message shape (order as documented; readers accept any order).
FIELDS = ("v", "id", "ts", "task", "from", "to", "type", "reply_to", "refs", "body")
REF_FIELDS = ("base_sha", "tip_sha", "paths")
FROM_FIELDS = ("role", "run")

# Which types each sender role may send. `expert` answers only, and only as a
# reply; `builder` is further restricted by task status in validate_message.
SENDER_TYPES = {
    "builder": ("question", "blocked", "progress", "done-claim"),
    "reviewer": ("progress", "blocked"),
    "expert": ("answer",),
    "coordinator": TYPES,
    "planner": TYPES,
    "operator": TYPES,
}
BUILDER_STATUSES = ("in_progress", "review", "repairing")

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_MSG_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16,32}$")
_EXPERT_TO_RE = re.compile(r"^expert:[a-z0-9][a-z0-9-]*$")


class MessageError(ValueError):
    """A queue refusal. The CLI reports it and exits 1, writing no message."""


def _now_iso(now=None):
    if now is None:
        parsed = datetime.datetime.now(datetime.timezone.utc)
    elif isinstance(now, datetime.datetime):
        parsed = now
    elif isinstance(now, str):
        parsed = _parse_iso(now)
        if parsed is None:
            raise MessageError("timestamp %r is not ISO format" % now)
    else:
        raise MessageError("timestamp must be a datetime or ISO string, not %r" % (now,))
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


def _check_run_id(value):
    """A run_id is registry identity, never a path: no separators, ever."""
    return (isinstance(value, str) and bool(value)
            and "/" not in value and "\\" not in value
            and value not in (".", "..") and len(value) <= 128)


def _check_msg_id(value):
    return isinstance(value, str) and _MSG_ID_RE.match(value) is not None


def _valid_to(value):
    return isinstance(value, str) and (value in ROLES or _EXPERT_TO_RE.match(value))


# --------------------------------------------------------------------------
# Location and identity
# --------------------------------------------------------------------------

def _git_common_dir(repo):
    """Absolute shared .git dir, or None. Mirrors runs._git_common_dir."""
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


def msg_dir_for(repo, msg_dir=None):
    """Return `--msg-dir` if given, else `<git-common-dir>/jstack/messages`.

    Refuses when no explicit directory is given and no git repository can
    be found for `repo`, so a message never lands in a guessed place.
    """
    if msg_dir:
        return os.path.abspath(os.path.expanduser(msg_dir))
    if not repo:
        raise MessageError("no git repo to derive the message queue from; "
                           "pass --msg-dir or --repo")
    common = _git_common_dir(repo)
    if not common:
        raise MessageError("cannot find the shared git directory for %s" % repo)
    return os.path.join(common, "jstack", "messages")


def new_message_id(now=None):
    """Return `<yyyymmdd>T<hhmmss>Z-<16 hex from uuid>` in UTC."""
    stamp = _now_iso(now) if now is not None else _now_iso()
    parsed = _parse_iso(stamp)
    return "%s-%s" % (parsed.strftime("%Y%m%dT%H%M%SZ"), uuid.uuid4().hex[:16])


def new_message(task, from_role, from_run, to, type_, body, base_sha=None,
                tip_sha=None, paths=None, reply_to=None, now=None):
    """Build one version-1 message dict. Validation happens separately."""
    stamp = _now_iso(now)
    return {
        "v": MESSAGE_VERSION,
        "id": new_message_id(stamp),
        "ts": stamp,
        "task": task,
        "from": {"role": from_role, "run": from_run},
        "to": to,
        "type": type_,
        "reply_to": reply_to,
        "refs": {"base_sha": base_sha, "tip_sha": tip_sha,
                 "paths": list(paths or [])},
        "body": body,
    }


# --------------------------------------------------------------------------
# Validation (shape and the role/type matrix; pure, writes nothing)
# --------------------------------------------------------------------------

def validate_message(msg, graph=None):
    """Return a list of errors for a version-1 message; empty means valid.

    `graph` may be None (task existence and the builder task-status rule
    are then not checked); when given, the message's task must be a task
    in the graph. Readers pass None so a message stays listable after the
    task moves on. The run-registry check is not done here: it needs the
    runs directory, so `dispatch_msg` applies it before writing.
    """
    if not isinstance(msg, dict):
        return ["message must be a JSON object"]
    errors = []
    for key in msg:
        if key not in FIELDS:
            errors.append("unknown field %r (the queue stores messages only)" % key)
    for field in FIELDS:
        if field not in msg:
            errors.append("missing field %s" % field)
    if msg.get("v") != MESSAGE_VERSION:
        errors.append("v must be %d, not %r" % (MESSAGE_VERSION, msg.get("v")))
    if not _check_msg_id(msg.get("id")):
        errors.append("id %r is not a safe message id" % (msg.get("id"),))
    if not _has_tz(msg.get("ts")):
        errors.append("ts %r is not an ISO timestamp with timezone" % (msg.get("ts"),))
    task = msg.get("task")
    task_obj = None
    if not isinstance(task, str) or not _SAFE_PART_RE.match(task or ""):
        errors.append("task %r is not a safe task id" % (task,))
    elif graph is not None:
        known = {t.get("id"): t for t in graph.get("tasks") or [] if isinstance(t, dict)}
        task_obj = known.get(task)
        if task_obj is None:
            errors.append("unknown task %s" % task)
    frm = msg.get("from")
    role = frm.get("role") if isinstance(frm, dict) else None
    if not isinstance(frm, dict):
        errors.append("from must be an object with role and run")
    else:
        for key in frm:
            if key not in FROM_FIELDS:
                errors.append("from has unknown field %r" % key)
        for field in FROM_FIELDS:
            if field not in frm:
                errors.append("from missing field %s" % field)
        if role not in ROLES:
            errors.append("unknown role %r (want one of %s)"
                          % (role, ", ".join(ROLES)))
        if not _check_run_id(frm.get("run")):
            errors.append("from.run %r is not a safe run id" % (frm.get("run"),))
    if not _valid_to(msg.get("to")):
        errors.append("to %r is not a known role or expert:<name>" % (msg.get("to"),))
    type_ = msg.get("type")
    if type_ not in TYPES:
        errors.append("unknown type %r (want one of %s)"
                      % (type_, ", ".join(TYPES)))
    elif role in SENDER_TYPES and type_ not in SENDER_TYPES[role]:
        errors.append("role %s may not send type %s (want one of %s)"
                      % (role, type_, ", ".join(SENDER_TYPES[role]) or "none"))
    reply_to = msg.get("reply_to")
    if reply_to is not None and not _check_msg_id(reply_to):
        errors.append("reply_to %r is not a safe message id" % (reply_to,))
    if role == "expert" and type_ == "answer" and reply_to is None:
        errors.append("expert answer must carry reply_to")
    if role == "builder" and task_obj is not None \
            and task_obj.get("status") not in BUILDER_STATUSES:
        errors.append("builder may send only for a task in %s, not %s (%s)"
                      % (", ".join(BUILDER_STATUSES), task,
                         task_obj.get("status")))
    refs = msg.get("refs")
    if not isinstance(refs, dict):
        errors.append("refs must be an object with base_sha, tip_sha and paths")
    else:
        for key in refs:
            if key not in REF_FIELDS:
                errors.append("refs has unknown field %r" % key)
        for label in ("base_sha", "tip_sha"):
            value = refs.get(label)
            if value is not None and not (isinstance(value, str) and _SHA_RE.match(value)):
                errors.append("refs.%s %r is not a full 40-hex SHA" % (label, value))
        paths = refs.get("paths", [])
        if not isinstance(paths, list) or any(
                not isinstance(p, str) or not p for p in paths):
            errors.append("refs.paths must be a list of non-empty strings")
    body = msg.get("body")
    if not isinstance(body, str):
        errors.append("body must be a string")
    else:
        try:
            encoded = len(body.encode("utf-8"))
        except UnicodeEncodeError:
            errors.append("body is not valid UTF-8 text")
            encoded = 0
        if encoded > BODY_MAX_BYTES:
            errors.append("body is %d UTF-8 bytes, over the %d-byte cap"
                          % (encoded, BODY_MAX_BYTES))
        if type_ in ("question", "blocked") and not body.strip():
            errors.append("%s body must not be empty" % type_)
    return errors


# --------------------------------------------------------------------------
# Storage: atomic writes, one file per message, acks beside them
# --------------------------------------------------------------------------

@contextlib.contextmanager
def _messages_lock(directory):
    """Exclusive flock on `<messages>/.messages.lock`.

    Fails closed where `fcntl` is missing (like machinelock's guard):
    without the flock the existence checks and the write cannot be
    serialised, so the write refuses instead of proceeding unlocked."""
    if fcntl is None:  # pragma: no cover - non-POSIX platforms
        raise MessageError(
            "cannot write to the message queue: this platform has no "
            "fcntl.flock, so the queue lock cannot be held safely; "
            "refusing instead of writing without the lock")
    handle = open(os.path.join(directory, ".messages.lock"), "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _message_path(directory, msg_id):
    if not _check_msg_id(msg_id):
        raise MessageError("unsafe message id %r" % (msg_id,))
    return os.path.join(directory, "%s.json" % msg_id)


def _ack_path(directory, msg_id):
    if not _check_msg_id(msg_id):
        raise MessageError("unsafe message id %r" % (msg_id,))
    return os.path.join(directory, "%s.ack.json" % msg_id)


def _atomic_write_json(directory, path, obj):
    """Write one JSON file atomically (temp file, fsync, 0600, os.replace)."""
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".msg-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(obj, indent=2) + "\n")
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


def write_message(directory, msg):
    """Validate (shape and matrix) and write one message atomically.

    The existence checks decide under the queue lock, held from the checks
    through the write: a reply target must exist and the message file must
    not. An existing message file is never overwritten. Returns the path
    written. Raises MessageError on any refusal, writing no message file.
    """
    errors = validate_message(msg, None)
    if errors:
        raise MessageError("; ".join(errors))
    os.makedirs(directory, exist_ok=True)
    with _messages_lock(directory):
        reply_to = msg.get("reply_to")
        if reply_to is not None and not os.path.isfile(_message_path(directory, reply_to)):
            raise MessageError("reply_to %s does not name a queued message" % reply_to)
        path = _message_path(directory, msg["id"])
        if os.path.exists(path):
            raise MessageError("message file for %s already exists; refusing to overwrite"
                               % msg["id"])
        return _atomic_write_json(directory, path, msg)


def _sort_key(msg):
    parsed = _parse_iso(msg.get("ts"))
    stamp = parsed.timestamp() if parsed is not None and parsed.tzinfo else 0.0
    return (stamp, msg.get("ts") or "", msg.get("id") or "")


def read_messages(directory):
    """Return (messages, corrupt_count) for a queue directory.

    Messages are valid version-1 records whose file name matches their id,
    sorted on (ts, id). Ack files (`<id>.ack.json`) are not messages and are
    never counted. A missing directory is an empty queue; unreadable,
    unparseable or invalid files are skipped and counted, never fatal.
    """
    messages, corrupt = [], 0
    if not directory or not os.path.isdir(directory):
        return messages, corrupt
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json") or name.endswith(".ack.json"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, encoding="utf-8") as handle:
                msg = json.load(handle)
        except (OSError, ValueError):
            corrupt += 1
            continue
        if (not isinstance(msg, dict) or msg.get("id") != name[:-5]
                or validate_message(msg, None)):
            corrupt += 1
            continue
        messages.append(msg)
    messages.sort(key=_sort_key)
    return messages, corrupt


def is_acked(directory, msg_id):
    """True when an ack file exists for `msg_id` (presence is the claim)."""
    try:
        return os.path.isfile(_ack_path(directory, msg_id))
    except MessageError:
        return False


def read_ack(directory, msg_id):
    """Return the stored ack dict for `msg_id`, or None when there is none.

    A corrupt ack file reads as None here and does not unqueue the message:
    presence (see `is_acked`) is what the unacked filter uses.
    """
    try:
        with open(_ack_path(directory, msg_id), encoding="utf-8") as handle:
            ack = json.load(handle)
    except (OSError, ValueError, MessageError):
        return None
    if not isinstance(ack, dict) or not isinstance(ack.get("by"), str) \
            or not _has_tz(ack.get("ts")):
        return None
    return ack


def list_messages(directory, to=None, task=None, unacked=False):
    """Valid messages, optionally filtered by recipient, task, ack state."""
    messages, _corrupt = read_messages(directory)
    return filter_messages(directory, messages, to=to, task=task, unacked=unacked)


def filter_messages(directory, messages, to=None, task=None, unacked=False):
    """Filter already-read messages by recipient, task and ack state."""
    out = []
    for msg in messages:
        if to is not None and msg.get("to") != to:
            continue
        if task is not None and msg.get("task") != task:
            continue
        if unacked and is_acked(directory, msg.get("id")):
            continue
        out.append(msg)
    return out


def get_message(directory, msg_id):
    """Return one stored message; raise MessageError when missing or corrupt."""
    path = _message_path(directory, msg_id)
    try:
        with open(path, encoding="utf-8") as handle:
            msg = json.load(handle)
    except FileNotFoundError:
        raise MessageError("unknown message %s" % msg_id)
    except (OSError, ValueError):
        raise MessageError("message file for %s is corrupt" % msg_id)
    if not isinstance(msg, dict) or msg.get("id") != msg_id \
            or validate_message(msg, None):
        raise MessageError("message file for %s is corrupt" % msg_id)
    return msg


def ack_message(directory, msg_id, by, now=None):
    """Write (or rewrite) `<id>.ack.json` atomically, under the queue lock.

    The message must exist and be valid; the check and the ack write run
    in one lock hold. Repeating an ack by the same party succeeds
    idempotently; acking an unknown or corrupt id is refused. Returns the
    ack record written.
    """
    if not _check_msg_id(msg_id):
        raise MessageError("unsafe message id %r" % (msg_id,))
    if not isinstance(by, str) or not by.strip() or len(by) > 128 \
            or "/" in by or "\\" in by:
        raise MessageError("--by must be a non-empty role or run id, not %r" % (by,))
    if not directory or not os.path.isdir(directory):
        raise MessageError("unknown message %s" % msg_id)
    with _messages_lock(directory):
        get_message(directory, msg_id)  # must exist and be valid; error propagates
        ack = {"by": by, "ts": _now_iso(now)}
        _atomic_write_json(directory, _ack_path(directory, msg_id), ack)
        return ack


# --------------------------------------------------------------------------
# Command dispatch (called lazily from jstack_cli.main)
# --------------------------------------------------------------------------

def _runs_module():
    """Import the sibling registry module lazily, like jstack_cli does."""
    import runs
    return runs


def _sender_run(repo, runs_dir, run_id, task, from_role):
    """Return the registry record for a sender, or raise MessageError.

    The sender is identified by its registered run: the run must exist,
    not be finished, belong to the message's task, and carry the claimed
    role. Identity never rests on a pid.
    """
    runs = _runs_module()
    try:
        directory = runs.runs_dir_for(repo, runs_dir)
        record = runs.get_run(directory, run_id)
    except runs.RunError as exc:
        raise MessageError("sender: %s" % exc)
    if record["status"] in ("exited", "failed"):
        raise MessageError("sender run %s is finished (%s); refusing to send as it"
                           % (run_id, record["status"]))
    if record["task"] != task:
        raise MessageError("sender run %s is for task %s, not %s"
                           % (run_id, record["task"], task))
    if from_role is not None and from_role != record["role"]:
        raise MessageError("--from-role %s does not match run %s role %s"
                           % (from_role, run_id, record["role"]))
    return record


def _read_body(args):
    if args.body_file:
        try:
            with open(args.body_file, "rb") as handle:
                raw = handle.read(BODY_MAX_BYTES + 1)
        except OSError as exc:
            raise MessageError("cannot read --body-file %s: %s" % (args.body_file, exc))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise MessageError("--body-file %s is not UTF-8 text" % args.body_file)
    return args.body


def _shown(directory, msg):
    """A display copy: the stored message plus its ack state. Never stored."""
    shown = dict(msg)
    shown["acked"] = is_acked(directory, msg.get("id"))
    shown["ack"] = read_ack(directory, msg.get("id"))
    return shown


def _send(args, graph, repo, directory):
    if graph is None:
        print("error: msg send needs the plan graph to check the task")
        return 1
    body = _read_body(args)
    known = {t.get("id") for t in graph.get("tasks") or [] if isinstance(t, dict)}
    if args.task not in known:
        print("error: unknown task %s" % args.task)
        return 1
    record = _sender_run(repo, getattr(args, "runs_dir", None), args.from_run,
                         args.task, getattr(args, "from_role", None))
    msg = new_message(args.task, record["role"], args.from_run, args.to,
                      args.type, body, base_sha=args.base, tip_sha=args.tip,
                      reply_to=args.reply_to)
    errors = validate_message(msg, graph)
    if errors:
        for error in errors:
            print("error: %s" % error)
        return 1
    # Early refusal before the directory is created; write_message rechecks
    # under the lock, and queued messages are never deleted by makeitso.
    if msg["reply_to"] is not None \
            and not os.path.isfile(_message_path(directory, msg["reply_to"])):
        print("error: reply_to %s does not name a queued message" % msg["reply_to"])
        return 1
    write_message(directory, msg)
    print("%s: queued (task %s, type %s, to %s, from %s/%s)"
          % (msg["id"], msg["task"], msg["type"], msg["to"],
             msg["from"]["role"], msg["from"]["run"]))
    return 0


def _list_line(directory, msg):
    acked = "acked" if is_acked(directory, msg["id"]) else "unacked"
    reply = msg.get("reply_to") or "-"
    return ("%s ts=%s task=%s from=%s/%s to=%s type=%s reply_to=%s %s"
            % (msg["id"], msg["ts"], msg["task"], msg["from"]["role"],
               msg["from"]["run"], msg["to"], msg["type"], reply, acked))


def _list(args, directory):
    messages, corrupt = read_messages(directory)
    shown = filter_messages(directory, messages, to=args.to, task=args.task,
                            unacked=args.unacked)
    if getattr(args, "json", False):
        print(json.dumps({"messages": [_shown(directory, m) for m in shown],
                          "corrupt_files": corrupt}, indent=2))
        return 0
    for msg in shown:
        print(_list_line(directory, msg))
    if corrupt:
        print("warning: skipped %d corrupt message file(s)" % corrupt)
    return 0


def _show(args, directory):
    msg = get_message(directory, args.msg_id)
    if getattr(args, "json", False):
        print(json.dumps(_shown(directory, msg), indent=2))
        return 0
    for field in FIELDS:
        # json.dumps quotes and escapes every value, body included: message
        # text is data and is never printed raw where escapes could act.
        print("%s: %s" % (field, json.dumps(msg.get(field))))
    shown = _shown(directory, msg)
    print("acked: %s" % ("yes" if shown["acked"] else "no"))
    if shown["ack"] is not None:
        print("ack: %s" % json.dumps(shown["ack"]))
    return 0


def _ack(args, repo, directory):
    by = args.by
    if by not in ROLES:
        # A run id is also accepted as the ack party; anything else refuses.
        runs = _runs_module()
        try:
            runs_dir = runs.runs_dir_for(repo, getattr(args, "runs_dir", None))
            runs.get_run(runs_dir, by)
        except runs.RunError as exc:
            raise MessageError("--by %r is not a known role or registered run (%s)"
                               % (by, exc))
    ack = ack_message(directory, args.msg_id, by)
    print("%s: acked by %s" % (args.msg_id, ack["by"]))
    return 0


def dispatch_msg(args, graph, repo, plan_path=None):
    """Run one `makeitso msg ...` command. Returns the exit code.

    Never writes the plan, never takes the plan lock, and never calls
    save_plan: `graph` (loaded by the caller for `send` only) is read to
    check the task, and every write lands in the messages directory only.
    """
    try:
        directory = msg_dir_for(repo, getattr(args, "msg_dir", None))
        command = args.msg_command
        if command == "send":
            return _send(args, graph, repo, directory)
        if command == "list":
            return _list(args, directory)
        if command == "show":
            return _show(args, directory)
        if command == "ack":
            return _ack(args, repo, directory)
        print("error: unknown msg command %r" % (command,))
        return 1
    except MessageError as exc:
        print("error: %s" % exc)
        return 1
    except OSError as exc:
        print("error: %s" % exc)
        return 1
