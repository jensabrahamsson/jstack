"""Observed-context adapter for agy conversation storage (T16).

Vendor adapter, not core (T20): reads only agy storage (default
``~/.gemini``, overridable via ``JSTACK_AGY_DIR``). The cockpit works
without it; every agy instrument then stays unknown.

Stdlib only, read-only, no network. Reads one agy SQLite conversation
database (SqliteStore `.db`, one file per conversation) and extracts
only the whitelisted instruments the reverse-engineering report marks
verified: model, workspace/cwd, start/end times, derived conversation
status, tool call counts, files read/edited by file tools, loaded
skills, and token usage.

Privacy boundary: conversation text (user prompts, model responses,
thinking, tool outputs, tool arguments other than Path/Cwd keys, file
contents, titles, system prompts) is never read into the result. The
protobuf blobs that carry metadata also carry that text, so field
selection is by explicit number whitelist below, never by copying a
blob or a whole message.

Fail closed: a version/schema mismatch, a malformed blob, an
unbounded input, or any unexpected error yields ``None`` ("unknown")
for the affected instruments. Nothing in here raises into a caller.
Skills *invoked* were not found in the examined storage, so they are
always ``None``; loaded skills are reported separately and are never
merged with invoked skills.
"""

import json
import os
import re
import sqlite3
import stat
import struct
import urllib.parse
from collections import Counter
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Bounds (a malformed or hostile file must cost bounded work)
# --------------------------------------------------------------------------
MAX_DB_BYTES = 64 * 1024 * 1024
MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_FIELDS_PER_MESSAGE = 4096
MAX_DEPTH = 6
MAX_STEPS = 5000
MAX_GEN_ROWS = 1000
MAX_EXECUTOR_ROWS = 8
MAX_DISTINCT = 512
MAX_STRING_CHARS = 4096
MAX_WALK_DIRS = 500
MAX_WALK_FILES = 5000
MAX_SCAN_FILES = 100
MAX_TOKEN_VALUE = 10 ** 12
SUPPORTED_USER_VERSION = 1
EXPECTED_TABLES = frozenset({
    "trajectory_meta", "steps", "gen_metadata", "executor_metadata",
    "parent_references", "trajectory_metadata_blob", "battle_mode_infos",
})
# Exact column sets from the report's schema table; any extra or
# missing column is a schema mismatch (unknown), never a best effort.
EXPECTED_COLUMNS = {
    "trajectory_meta": {"trajectory_id", "cascade_id",
                        "trajectory_type", "source"},
    "steps": {"idx", "step_type", "status", "has_subtrajectory",
              "metadata", "error_details", "permissions", "task_details",
              "render_info", "step_payload", "step_format"},
    "gen_metadata": {"idx", "data", "size"},
    "executor_metadata": {"idx", "data"},
    "parent_references": {"idx", "data"},
    "trajectory_metadata_blob": {"id", "data"},
    "battle_mode_infos": {"idx", "data"},
}
SUPPORTED_STEP_FORMAT = 0
ENV_DIR = "JSTACK_AGY_DIR"
SOURCE = "agy-adapter"
SKILLS_INVOKED_NOTE = (
    "unknown - invoked skills not found in agy storage; "
    "loaded skills are reported separately")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")
_UNSAFE_ID_RE = re.compile(r"[\s/\\\x00-\x1f\x7f]")

STEP_STATUS = {0: "UNSPECIFIED", 1: "PENDING", 2: "RUNNING", 3: "DONE",
               4: "INVALID", 5: "CLEARED", 6: "CANCELED", 7: "ERROR",
               8: "GENERATING", 9: "WAITING", 11: "QUEUED",
               12: "INTERRUPTED"}
TERMINATION = {0: "UNSPECIFIED", 1: "ERROR", 2: "USER_CANCELED",
               3: "MAX_INVOCATIONS", 4: "NO_TOOL_CALL",
               6: "MAX_FORCED_INVOCATIONS", 7: "EARLY_CONTINUE",
               8: "TERMINAL_STEP_TYPE", 9: "TERMINAL_CUSTOM_HOOK",
               10: "INJECTED_RESPONSE", 11: "MAX_TOKEN_BUDGET_EXCEEDED",
               12: "CHAINED"}
# Only the tool names sampled in the report; unverified names
# (view_file, create_file) are shown as unknown, never classified.
READ_TOOLS = frozenset({"read_file"})
WRITE_TOOLS = frozenset({"write_file", "edit_file"})
# GENERIC step type; its args map (Step field 140, args field 1) carries
# string Path/Cwd keys duplicating arguments_json in the samples.
GENERIC_STEP_TYPE = 132


class _ProtoError(ValueError):
    pass


# --------------------------------------------------------------------------
# Bounded protobuf wire parser: one message -> {number: [(wire, value)]}
# Length-delimited values stay as bytes; callers whitelist field numbers.
# --------------------------------------------------------------------------

def _read_varint(buf, i):
    result = 0
    shift = 0
    while True:
        if i >= len(buf):
            raise _ProtoError("truncated varint")
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise _ProtoError("varint too long")


def _parse(buf, depth=0):
    if depth > MAX_DEPTH:
        raise _ProtoError("nesting too deep")
    if not isinstance(buf, (bytes, bytearray)):
        raise _ProtoError("not bytes")
    fields = {}
    i = 0
    count = 0
    while i < len(buf):
        count += 1
        if count > MAX_FIELDS_PER_MESSAGE:
            raise _ProtoError("too many fields")
        tag, i = _read_varint(buf, i)
        number, wire = tag >> 3, tag & 7
        if number == 0:
            raise _ProtoError("field number 0")
        if wire == 0:
            value, i = _read_varint(buf, i)
        elif wire == 2:
            length, i = _read_varint(buf, i)
            if length > MAX_BLOB_BYTES or i + length > len(buf):
                raise _ProtoError("truncated or oversized LEN field")
            value = bytes(buf[i:i + length])
            i += length
        elif wire == 5:
            if i + 4 > len(buf):
                raise _ProtoError("truncated fixed32")
            value = struct.unpack("<f", bytes(buf[i:i + 4]))[0]
            i += 4
        elif wire == 1:
            if i + 8 > len(buf):
                raise _ProtoError("truncated fixed64")
            value = bytes(buf[i:i + 8])
            i += 8
        else:
            raise _ProtoError("unsupported wire type")
        fields.setdefault(number, []).append((wire, value))
    return fields


def _sub(fields, number, depth):
    """Parsed sub-messages of a length-delimited field, bounded depth."""
    out = []
    for wire, value in fields.get(number, []):
        if wire == 2:
            out.append(_parse(value, depth + 1))
    return out


def _strs(fields, number):
    out = []
    for wire, value in fields.get(number, []):
        if wire != 2:
            continue
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(text) <= MAX_STRING_CHARS:
            out.append(text)
    return out


def _first_str(fields, number):
    values = _strs(fields, number)
    return values[0] if values else None


def _varints(fields, number):
    out = []
    for wire, value in fields.get(number, []):
        if wire == 0:
            out.append(value)
        elif wire == 2:  # packed repeated varint
            j = 0
            while j < len(value):
                item, j = _read_varint(value, j)
                out.append(item)
                if len(out) > MAX_FIELDS_PER_MESSAGE:
                    raise _ProtoError("packed field too large")
    return out


def _first_varint(fields, number):
    values = _varints(fields, number)
    return values[0] if values else None


def _name(value):
    """A whitelisted identifier string (model, tool, skill), or None."""
    if isinstance(value, str) and _NAME_RE.match(value):
        return value
    return None


def _path(value):
    """A whitelisted path string, or None. No control characters."""
    if not isinstance(value, str) or not value or len(value) > MAX_STRING_CHARS:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return None
    return value


def _uri_path(value):
    """file:// URI -> local path string, or None for anything else."""
    text = _path(value)
    if text is None:
        return None
    if text.startswith("file://"):
        try:
            parsed = urllib.parse.urlparse(text)
        except ValueError:
            return None
        text = urllib.parse.unquote(parsed.path or "")
        return _path(text)
    return text


def _timestamp(fields, number, depth):
    """google.protobuf.Timestamp {1: seconds, 2: nanos} -> ISO str|None."""
    out = []
    for sub in _sub(fields, number, depth):
        seconds = _first_varint(sub, 1)
        nanos = _first_varint(sub, 2)
        if seconds is None or seconds <= 0 or seconds > 4102444800:
            continue
        if nanos is not None and nanos >= 1000000000:
            continue
        try:
            out.append(datetime.fromtimestamp(
                seconds, timezone.utc).isoformat())
        except (OverflowError, OSError, ValueError):
            continue
    return out[0] if out else None


# --------------------------------------------------------------------------
# Unknown observation: every instrument None, never an exception
# --------------------------------------------------------------------------

def unknown_observation(reason="unknown"):
    return {
        "source": SOURCE,
        "status": "unknown",
        "reason": reason if isinstance(reason, str) else "unknown",
        "model": None,
        "workspace": None,
        "cwd": None,
        "started_at": None,
        "ended_at": None,
        "conversation_status": None,
        "termination_reason": None,
        "last_step_status": None,
        "tool_calls": None,
        "files_read": None,
        "files_edited": None,
        "skills_loaded": None,
        "skills_invoked": None,
        "skills_invoked_note": SKILLS_INVOKED_NOTE,
        "token_usage": None,
        "command_cwds": None,
    }


def _regular_file_stat(path):
    """lstat result only for a plain regular file, else None.

    Checked BEFORE any open: FIFOs, devices, sockets and symlinks are
    rejected, because opening a FIFO blocks until a writer appears and
    a symlink could lead out of the agy directory.
    """
    try:
        result = os.lstat(path)
    except (OSError, TypeError, ValueError):
        return None
    if not stat.S_ISREG(result.st_mode):
        return None
    return result


def _open_ro(path):
    """Open a conversation DB read-only and immutable (never locks it)."""
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) \
        + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def _schema_ok(conn):
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != EXPECTED_TABLES:
            return False
        row = conn.execute("PRAGMA user_version").fetchone()
        if row is None or row[0] != SUPPORTED_USER_VERSION:
            return False
        for table, columns in EXPECTED_COLUMNS.items():
            present = {r[1] for r in conn.execute(
                "PRAGMA table_info(%s)" % table)}
            if present != columns:
                return False
        row = conn.execute(
            "SELECT COUNT(*) FROM steps "
            "WHERE COALESCE(step_format, 0) != ?",
            (SUPPORTED_STEP_FORMAT,)).fetchone()
        if row is None or row[0] != 0:
            return False
        return True
    except sqlite3.Error:
        return False


def _bounded(data, limit=MAX_BLOB_BYTES):
    return isinstance(data, (bytes, bytearray)) and len(data) <= limit


def _meta_ids(conn):
    row = conn.execute(
        "SELECT trajectory_id, cascade_id FROM trajectory_meta LIMIT 1"
    ).fetchone()
    if not row:
        return (None, None)
    return (row[0] if isinstance(row[0], str) else None,
            row[1] if isinstance(row[1], str) else None)


# Terminations that abort a run for budget or invocation limits.
_ABORTED_TERMINATIONS = frozenset({
    "MAX_TOKEN_BUDGET_EXCEEDED", "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS"})
_RUNNING_STEP_STATUSES = frozenset({
    "RUNNING", "GENERATING", "PENDING", "QUEUED", "WAITING"})


def _derived_status(termination, last_step_status):
    """Conversation status from proven combinations only.

    The report proves two finished conversations: NO_TOOL_CALL with a
    final DONE step (clean completion) and USER_CANCELED with CANCELED
    steps. Error and budget terminations are never "done"; a running
    last step is "running"; every other combination is None (unknown).
    """
    if termination == "USER_CANCELED":
        return "canceled"
    if termination == "ERROR":
        return "error"
    if termination in _ABORTED_TERMINATIONS:
        return "aborted"
    if termination == "NO_TOOL_CALL" and last_step_status == "DONE":
        return "done"
    if last_step_status in _RUNNING_STEP_STATUSES:
        return "running"
    if termination in (None, "UNSPECIFIED"):
        if last_step_status == "ERROR":
            return "error"
        if last_step_status == "CANCELED":
            return "canceled"
    return None


def _count_usage(metadata_fields, totals):
    """Add one step's ModelUsageStats into `totals`; return 1 if present."""
    present = 0
    for usage in _sub(metadata_fields, 9, 1):
        present += 1
        for number, key in ((2, "input_tokens"), (3, "output_tokens"),
                            (4, "cache_write_tokens"),
                            (5, "cache_read_tokens"),
                            (9, "thinking_output_tokens"),
                            (10, "response_output_tokens")):
            value = _first_varint(usage, number)
            if value is not None and value <= MAX_TOKEN_VALUE:
                totals[key] += value
    return present


def _tool_paths(arguments_json, generic_args):
    """Only Path/Cwd values leave tool arguments; all other keys drop."""
    path = cwd = None
    if arguments_json:
        try:
            obj = json.loads(arguments_json)
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            # Exact, case-sensitive whitelist: only the verified keys.
            if isinstance(obj.get("Path"), str):
                path = obj["Path"]
            if isinstance(obj.get("Cwd"), str):
                cwd = obj["Cwd"]
    if path is None:
        path = generic_args.get("Path")
    if cwd is None:
        cwd = generic_args.get("Cwd")
    return _path(path), _path(cwd)


# --------------------------------------------------------------------------
# Per-section extraction. Each section fails to None independently.
# --------------------------------------------------------------------------

def _section_workspace_times(conn, obs):
    row = conn.execute(
        "SELECT data FROM trajectory_metadata_blob WHERE id='main' LIMIT 1"
    ).fetchone()
    if not row or not _bounded(row[0]):
        return
    blob = _parse(bytes(row[0]))
    workspace = None
    for sub in _sub(blob, 1, 0):  # CortexWorkspaceMetadata
        workspace = _uri_path(_first_str(sub, 1)) or workspace
    if workspace is None:
        for uri in _strs(blob, 7):
            workspace = _uri_path(uri)
            if workspace:
                break
    obs["workspace"] = workspace
    obs["started_at"] = _timestamp(blob, 2, 0)


def _section_executor(conn, obs):
    loaded = []
    seen_row = False
    rows = conn.execute(
        "SELECT data FROM executor_metadata LIMIT %d" % (MAX_EXECUTOR_ROWS + 1)
    ).fetchall()
    if len(rows) > MAX_EXECUTOR_ROWS:
        return
    for (data,) in rows:
        if not _bounded(data):
            continue
        seen_row = True
        fields = _parse(bytes(data))
        term = _first_varint(fields, 1)
        if term in TERMINATION:
            obs["termination_reason"] = TERMINATION[term]
        for group in _sub(fields, 18, 0):  # loaded_customizations
            for entry in _sub(group, 1, 1):
                if _first_varint(entry, 1) == 3:  # type SKILL
                    name = _name(_first_str(entry, 2))
                    if name and name not in loaded:
                        loaded.append(name)
        if len(loaded) > MAX_DISTINCT:
            loaded = loaded[:MAX_DISTINCT]
    if seen_row:
        obs["skills_loaded"] = sorted(loaded)


def _section_model(conn, obs):
    rows = conn.execute(
        "SELECT data FROM gen_metadata LIMIT %d" % (MAX_GEN_ROWS + 1)
    ).fetchall()
    if len(rows) > MAX_GEN_ROWS:
        return
    models = Counter()
    ok = False
    for (data,) in rows:
        if not _bounded(data):
            continue
        ok = True
        fields = _parse(bytes(data))
        for chat in _sub(fields, 1, 0):  # ChatModelMetadata
            # Field 19 response_model string only; field 21 was never
            # exercised in the samples. Enum-only rows stay unknown.
            name = _name(_first_str(chat, 19))
            if name:
                models[name] += 1
    if ok and models:
        obs["model"] = models.most_common(1)[0][0]


def _generic_args(payload, step_type):
    """Path/Cwd from a GENERIC step payload's args map (bounded)."""
    args = {}
    if step_type != GENERIC_STEP_TYPE or not _bounded(payload, MAX_PAYLOAD_BYTES):
        return args
    step = _parse(bytes(payload))
    for generic in _sub(step, 140, 0):  # CortexStepGeneric
        for entry in _sub(generic, 1, 1):  # args map entries {1: k, 2: v}
            key = _first_str(entry, 1)
            if key in ("Path", "Cwd"):
                value = _path(_first_str(entry, 2))
                if value:
                    args[key] = value
    return args


def _section_steps(conn, obs):
    count = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
    if not isinstance(count, int) or count > MAX_STEPS:
        return
    rows = conn.execute(
        "SELECT idx, step_type, status, metadata, step_payload "
        "FROM steps ORDER BY idx LIMIT %d" % MAX_STEPS).fetchall()
    tool_counts = Counter()
    files_read, files_edited, cwds = set(), set(), set()
    usage_totals = Counter()
    usage_steps = 0
    first_at = last_at = None
    last_status = None
    steps_ok = True
    for _idx, step_type, status, metadata, payload in rows:
        if isinstance(status, int) and status in STEP_STATUS:
            last_status = STEP_STATUS[status]
        else:
            last_status = None
        try:
            if not _bounded(metadata):
                raise _ProtoError("unbounded step metadata")
            fields = _parse(bytes(metadata))
            created = _timestamp(fields, 1, 0)
            if created and (first_at is None or created < first_at):
                first_at = created
            completed = _timestamp(fields, 8, 0)
            if completed and (last_at is None or completed > last_at):
                last_at = completed
            usage_steps += _count_usage(fields, usage_totals)
            for call in _sub(fields, 4, 0):  # ChatToolCall
                name = _name(_first_str(call, 2))
                if not name:
                    continue
                tool_counts[name] += 1
                generic_args = _generic_args(payload, step_type)
                touched, cwd = _tool_paths(_first_str(call, 3),
                                           generic_args)
                if cwd:
                    cwds.add(cwd)
                if touched and name in READ_TOOLS:
                    files_read.add(touched)
                elif touched and name in WRITE_TOOLS:
                    files_edited.add(touched)
                if len(tool_counts) > MAX_DISTINCT:
                    steps_ok = False
        except _ProtoError:
            # One undecodable step makes every step-derived total
            # partial; partial totals are published as unknown.
            steps_ok = False
    obs["last_step_status"] = last_status
    if not steps_ok:
        return
    if obs["started_at"] is None:
        obs["started_at"] = first_at
    obs["ended_at"] = last_at
    obs["last_step_status"] = last_status
    if tool_counts:
        obs["tool_calls"] = {k: tool_counts[k]
                             for k in sorted(tool_counts)[:MAX_DISTINCT]}
    obs["files_read"] = sorted(files_read)[:MAX_DISTINCT]
    obs["files_edited"] = sorted(files_edited)[:MAX_DISTINCT]
    obs["command_cwds"] = sorted(cwds)[:MAX_DISTINCT]
    if usage_steps:
        obs["token_usage"] = {
            "steps_with_usage": usage_steps,
            "input_tokens": usage_totals.get("input_tokens", 0),
            "output_tokens": usage_totals.get("output_tokens", 0),
            "cache_write_tokens": usage_totals.get("cache_write_tokens", 0),
            "cache_read_tokens": usage_totals.get("cache_read_tokens", 0),
            "thinking_output_tokens":
                usage_totals.get("thinking_output_tokens", 0),
            "response_output_tokens":
                usage_totals.get("response_output_tokens", 0),
        }


def read_conversation(path, expect_id=None):
    """Read one agy `.db` file into an observation dict. Never raises."""
    obs = unknown_observation()
    try:
        if not isinstance(path, str) or not path.endswith(".db"):
            obs["reason"] = "not an agy sqlite conversation file"
            return obs
        existing = _regular_file_stat(path)
        if existing is None:
            obs["reason"] = "conversation file not a regular file"
            return obs
        if existing.st_size > MAX_DB_BYTES:
            obs["reason"] = "conversation file too large"
            return obs
        conn = _open_ro(path)
        try:
            if not _schema_ok(conn):
                obs["reason"] = "unsupported schema or user_version"
                return obs
            if expect_id is not None:
                trajectory_id, cascade_id = _meta_ids(conn)
                stem = os.path.splitext(os.path.basename(path))[0]
                if expect_id not in (trajectory_id, cascade_id, stem):
                    obs["reason"] = "conversation id mismatch"
                    return obs
            for section in (_section_workspace_times, _section_executor,
                            _section_model, _section_steps):
                try:
                    section(conn, obs)
                except Exception:
                    pass  # that instrument stays unknown
        finally:
            conn.close()
        # Never invent a cwd: only a single distinct observed Cwd
        # value is a cwd. With none (or several) it stays unknown;
        # the workspace remains a separate instrument.
        cwds = obs.get("command_cwds") or []
        obs["cwd"] = cwds[0] if len(cwds) == 1 else None
        obs["conversation_status"] = _derived_status(
            obs["termination_reason"], obs["last_step_status"])
        obs["status"] = "ok"
        obs.pop("reason", None)
        return obs
    except Exception:
        return unknown_observation("parse failed")


def default_agy_dir(home=None):
    """Overridable agy storage dir: JSTACK_AGY_DIR, else ~/.gemini."""
    override = os.environ.get(ENV_DIR)
    if override:
        return override
    return os.path.join(home or os.path.expanduser("~"), ".gemini")


def _safe_session_id(value):
    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    if _UNSAFE_ID_RE.search(value) or value in (".", ".."):
        return None
    return value


def find_conversation(session_id, agy_dir=None, home=None):
    """Locate `<session_id>.db` under the agy dir, bounded. None if absent.

    A direct file or a stem match is preferred; otherwise a bounded
    scan checks trajectory/cascade ids inside candidate files. The
    caller still verifies the id inside the chosen file.
    """
    sid = _safe_session_id(session_id)
    if sid is None:
        return None
    base = agy_dir or default_agy_dir(home=home)
    if not isinstance(base, str) or not base:
        return None
    try:
        if _regular_file_stat(base) is not None:
            return base if base.endswith(".db") else None
        direct = os.path.join(base, sid + ".db")
        if _regular_file_stat(direct) is not None:
            return direct
        candidates = []
        dirs_seen = files_seen = 0
        for root, dirnames, filenames in os.walk(base):
            dirs_seen += 1
            if dirs_seen > MAX_WALK_DIRS:
                break
            rel = os.path.relpath(root, base)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth > 4:
                dirnames[:] = []
                continue
            dirnames[:] = sorted(dirnames)[:64]
            for filename in sorted(filenames):
                files_seen += 1
                if files_seen > MAX_WALK_FILES:
                    break
                if not filename.endswith(".db"):
                    continue
                candidate = os.path.join(root, filename)
                if _regular_file_stat(candidate) is None:
                    continue
                if os.path.splitext(filename)[0] == sid:
                    return candidate
                if len(candidates) < MAX_SCAN_FILES:
                    candidates.append(candidate)
        for candidate in candidates:
            try:
                conn = _open_ro(candidate)
                try:
                    if not _schema_ok(conn):
                        continue
                    if sid in _meta_ids(conn):
                        return candidate
                finally:
                    conn.close()
            except Exception:
                continue
        return None
    except Exception:
        return None


def conversation_sig(path):
    """(mtime_ns, size) cache signature for a conversation file, or None."""
    existing = _regular_file_stat(path)
    if existing is None:
        return None
    return (existing.st_mtime_ns, existing.st_size)


def observe_run(record, agy_dir=None, home=None):
    """Observation for one registry record. Never raises.

    Only runs registered with vendor ``agy`` and carrying a vendor
    session id can be attributed to a conversation file; anything
    else is unknown rather than guessed.
    """
    try:
        if not isinstance(record, dict) or record.get("vendor") != "agy":
            return unknown_observation("not an agy run")
        sid = _safe_session_id(record.get("vendor_session_id"))
        if sid is None:
            return unknown_observation("no usable vendor session id")
        path = find_conversation(sid, agy_dir=agy_dir, home=home)
        if path is None:
            return unknown_observation("conversation file not found")
        # A directory override must not silently re-target scripts to a
        # different conversation: ids are verified inside the file.
        return read_conversation(path, expect_id=sid)
    except Exception:
        return unknown_observation("parse failed")


