#!/usr/bin/env python3
"""Read-only MCP server over stdio for the makeitso delivery graph (T19).

A thin, hand-written JSON-RPC 2.0 adapter (newline-delimited, standard
library only, no network transport). It owns no state logic of its
own: every tool builds the equivalent CLI argv and calls
``jstack_cli.main`` with stdout captured, so an MCP call and the same
CLI command produce byte-identical text and the same exit-code
meaning. The heartbeat never uses this server.

Read tools only. No write tool exists at any role: ``validate``,
``ready``, ``status``, ``check``, the run and project registry
listings/shows, and the message queue listings/shows. The role is
fixed at server start (``--role`` on the command line, never a tool
argument); an unknown role falls back to the read role. Because no
write tool is ever registered, the role cannot elevate anything. The
same holds for path overrides: the runs directory, message queue
directory and projects registry file are chosen by the operator at
server start (``--runs-dir`` / ``--msg-dir`` / ``--registry``) and
are never accepted as tool arguments, so a caller cannot steer a
read outside the operator-chosen scope.

Results are MCP text content. Nothing here reads environment values,
so no secret can reach a result. The server holds no lock between
calls; each tool call re-runs the CLI function, which takes the plan
lock only inside a call and only for the (never exposed) writes.
"""

import argparse
import contextlib
import io
import json
import math
import sys

try:
    import jstack_cli
except ImportError:  # pragma: no cover - run as a script by path
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import jstack_cli

SERVER_NAME = "makeitso"
# Single source for the release version (T20): the core version in
# jstack_cli, so the CLI, `makeitso version` and this serverInfo can
# never drift apart.
SERVER_VERSION = jstack_cli.CORE_VERSION
DEFAULT_PROTOCOL = "2024-11-05"
# The only protocol version this server speaks. ``initialize`` returns
# it unless the client asked for a version in this set (negotiation
# never echoes an unsupported client version back).
SUPPORTED_PROTOCOLS = frozenset((DEFAULT_PROTOCOL,))
MAX_LINE_BYTES = 1024 * 1024
# JSON nesting bound enforced before parsing, so deeply nested input
# is a parse error instead of a RecursionError in the parser.
MAX_JSON_DEPTH = 100
READ_ROLE = "read"

# Roles follow the profiles (agents.PROFILES) and the registries
# (runs.ROLES, messages.ROLES). Unknown roles get the read role.
try:
    import agents as _agents
    import messages as _messages
    import runs as _runs
    KNOWN_ROLES = frozenset(
        set(_agents.PROFILES) | set(_runs.ROLES) | set(_messages.ROLES))
except Exception:  # pragma: no cover - partial pinned copies
    KNOWN_ROLES = frozenset((
        "observe", "read", "review", "build",
        "coordinator", "planner", "builder", "reviewer", "expert",
        "heartbeat", "operator"))


def normalize_role(role):
    """The server-start role, or the read role when unknown."""
    if isinstance(role, str):
        candidate = role.strip().lower()
        if candidate in KNOWN_ROLES:
            return candidate
    return READ_ROLE


def _schema(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _string(description):
    return {"type": "string", "description": description}


def _boolean(description):
    return {"type": "boolean", "description": description}


# Tool name -> (description, input schema, argument spec). The spec
# drives strict argument validation before any argv is built; every
# string value is also refused when it starts with "-" so a tool
# argument can never smuggle a CLI flag (such as --write) into argv.
ARG_SPECS = {
    "task": ("string", False),
    "run_id": ("string", True),
    "msg_id": ("string", True),
    "to": ("string", False),
    "json": ("boolean", False),
    "live": ("boolean", False),
    "unacked": ("boolean", False),
}

# Path overrides (runs directory, message queue directory, projects
# registry file) are operator choices made at server start via argv
# flags (--runs-dir / --msg-dir / --registry), never tool arguments:
# a caller-supplied path would let a tool call read records from any
# directory the caller names, outside the operator-chosen scope.

TOOLS = [
    {
        "name": "jstack_validate",
        "description": "Validate the plan graph (same output as `makeitso validate`).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_ready",
        "description": "List ready tasks (same output as `makeitso ready`).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_status",
        "description": "Render status and restart checks (same output as `makeitso status`, never --write).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_check",
        "description": "Check one task against git and evidence (same output as `makeitso check TASK`).",
        "inputSchema": _schema({"task": _string("task id to check")}, ("task",)),
        "args": ("task",),
    },
    {
        "name": "jstack_run_list",
        "description": "List registered runs (same output as `makeitso run list`).",
        "inputSchema": _schema({
            "task": _string("only runs for this task"),
            "live": _boolean("only live runs"),
            "json": _boolean("emit JSON like the CLI --json flag"),
        }),
        "args": ("task", "live", "json"),
    },
    {
        "name": "jstack_run_show",
        "description": "Show one registered run (same output as `makeitso run show RUN_ID`).",
        "inputSchema": _schema({
            "run_id": _string("run id to show"),
            "json": _boolean("emit JSON like the CLI --json flag"),
        }, ("run_id",)),
        "args": ("run_id", "json"),
    },
    {
        "name": "jstack_project_list",
        "description": "List registered projects (same output as `makeitso project list`).",
        "inputSchema": _schema({
            "json": _boolean("emit JSON like the CLI --json flag"),
        }),
        "args": ("json",),
    },
    {
        "name": "jstack_msg_list",
        "description": "List queued messages (same output as `makeitso msg list`).",
        "inputSchema": _schema({
            "to": _string("only messages to this recipient"),
            "task": _string("only messages for this task"),
            "unacked": _boolean("only unacknowledged messages"),
            "json": _boolean("emit JSON like the CLI --json flag"),
        }),
        "args": ("to", "task", "unacked", "json"),
    },
    {
        "name": "jstack_msg_show",
        "description": "Show one queued message (same output as `makeitso msg show MSG_ID`).",
        "inputSchema": _schema({
            "msg_id": _string("message id to show"),
            "json": _boolean("emit JSON like the CLI --json flag"),
        }, ("msg_id",)),
        "args": ("msg_id", "json"),
    },
]

TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def validate_arguments(tool, arguments):
    """Return an error string, or None when arguments fit the tool."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    allowed = set(tool["args"])
    for key in arguments:
        if key not in allowed:
            return "unknown argument %r for tool %s" % (key, tool["name"])
    required_args = set(tool["inputSchema"].get("required") or ())
    for key in tool["args"]:
        kind = ARG_SPECS[key][0]
        required = key in required_args
        if key not in arguments or arguments[key] is None:
            if required:
                return "missing required argument %r for tool %s" % (key, tool["name"])
            continue
        value = arguments[key]
        if kind == "boolean":
            if not isinstance(value, bool):
                return "argument %r for tool %s must be a boolean" % (key, tool["name"])
        else:
            if not isinstance(value, str) or not value:
                return "argument %r for tool %s must be a non-empty string" % (
                    key, tool["name"])
            if value.startswith("-"):
                return "argument %r for tool %s must not start with '-'" % (
                    key, tool["name"])
            if len(value) > 4096:
                return "argument %r for tool %s is too long" % (key, tool["name"])
    return None


def build_cli_argv(tool_name, arguments, plan_path, repo, runs_dir=None,
                   msg_dir=None, registry=None):
    """The exact CLI argv for one validated read tool call.

    ``runs_dir`` / ``msg_dir`` / ``registry`` come only from the
    server-start flags (operator choice), never from tool arguments.
    """
    argv = ["--plan", plan_path]
    if repo:
        argv += ["--repo", repo]
    args = arguments or {}
    if tool_name == "jstack_validate":
        argv += ["validate"]
    elif tool_name == "jstack_ready":
        argv += ["ready"]
    elif tool_name == "jstack_status":
        argv += ["status"]
    elif tool_name == "jstack_check":
        argv += ["check", args["task"]]
    elif tool_name == "jstack_run_list":
        argv += ["run", "list"]
        if args.get("task"):
            argv += ["--task", args["task"]]
        if args.get("live"):
            argv += ["--live"]
        if args.get("json"):
            argv += ["--json"]
        if runs_dir:
            argv += ["--runs-dir", runs_dir]
    elif tool_name == "jstack_run_show":
        argv += ["run", "show", args["run_id"]]
        if args.get("json"):
            argv += ["--json"]
        if runs_dir:
            argv += ["--runs-dir", runs_dir]
    elif tool_name == "jstack_project_list":
        argv += ["project", "list"]
        if args.get("json"):
            argv += ["--json"]
        if registry:
            argv += ["--registry", registry]
    elif tool_name == "jstack_msg_list":
        argv += ["msg", "list"]
        if args.get("to"):
            argv += ["--to", args["to"]]
        if args.get("task"):
            argv += ["--task", args["task"]]
        if args.get("unacked"):
            argv += ["--unacked"]
        if args.get("json"):
            argv += ["--json"]
        if msg_dir:
            argv += ["--msg-dir", msg_dir]
    elif tool_name == "jstack_msg_show":
        argv += ["msg", "show", args["msg_id"]]
        if args.get("json"):
            argv += ["--json"]
        if msg_dir:
            argv += ["--msg-dir", msg_dir]
    return argv


def run_cli(argv):
    """Run the CLI in-process; return (exit code, combined text).

    Capturing ``jstack_cli.main`` is the sharing mechanism: the MCP
    text is the CLI text, byte for byte, including its error lines.
    """
    out = io.StringIO()
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jstack_cli.main(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    text = out.getvalue()
    extra = err.getvalue()
    if extra:
        text = text + extra if text else extra
    return (code if isinstance(code, int) else 0), text


def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": code, "message": message}}


def _valid_id(value):
    """A JSON-RPC id: a string, a finite number or null (never bool)."""
    if value is None or isinstance(value, str):
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _safe_id(request):
    if isinstance(request, dict) and "id" in request \
            and _valid_id(request["id"]):
        return request["id"]
    return None


def handle_request(request, plan_path, repo, role, runs_dir=None,
                   msg_dir=None, registry=None):
    """Handle one parsed JSON-RPC message; None means no response."""
    if not isinstance(request, dict):
        return _error(None, -32600, "invalid request: message must be an object")
    if "id" not in request:
        # Notification: decided first, so a message with no id never
        # gets a reply, even when it is malformed in some other way.
        return None
    if not _valid_id(request.get("id")):
        return _error(None, -32600,
                      "invalid request: id must be a string, a finite "
                      "number or null")
    request_id = request.get("id")
    if request.get("jsonrpc") != "2.0":
        return _error(request_id, -32600,
                      "invalid request: jsonrpc must be \"2.0\"")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        return _error(request_id, -32600,
                      "invalid request: method must be a non-empty string")
    params = request.get("params")
    if method == "initialize":
        # Negotiate from the supported set; an unsupported client
        # version gets our default, never an echo of its own value.
        protocol = DEFAULT_PROTOCOL
        if isinstance(params, dict) \
                and isinstance(params.get("protocolVersion"), str) \
                and params.get("protocolVersion") in SUPPORTED_PROTOCOLS:
            protocol = params["protocolVersion"]
        return _result(request_id, {
            "protocolVersion": protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "Read-only makeitso server (role %s). "
                            "No write tools exist at any role." % role,
        })
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        tools = [{"name": t["name"], "description": t["description"],
                  "inputSchema": t["inputSchema"]} for t in TOOLS]
        return _result(request_id, {"tools": tools})
    if method == "tools/call":
        return _call_tool(request_id, params, plan_path, repo,
                          runs_dir=runs_dir, msg_dir=msg_dir,
                          registry=registry)
    return _error(request_id, -32601, "method not found: %s" % method)


def _call_tool(request_id, params, plan_path, repo, runs_dir=None,
               msg_dir=None, registry=None):
    if not isinstance(params, dict):
        return _error(request_id, -32602, "invalid params: tools/call needs an object")
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return _error(request_id, -32602, "invalid params: tool name must be a string")
    # The server-start role is never read from a tool call: a "role"
    # argument is simply an unknown argument and is refused below for
    # every tool, and unknown tools (every write tool among them) are
    # refused here without touching the plan.
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        return _error(request_id, -32602, "unknown tool: %s" % name)
    arguments = params.get("arguments")
    problem = validate_arguments(tool, arguments)
    if problem:
        return _error(request_id, -32602, "invalid params: %s" % problem)
    try:
        code, text = run_cli(build_cli_argv(
            name, arguments or {}, plan_path, repo, runs_dir=runs_dir,
            msg_dir=msg_dir, registry=registry))
    except Exception:
        return _error(request_id, -32603, "internal error running tool %s" % name)
    result = {
        "content": [{"type": "text", "text": text}],
        "isError": code != 0,
    }
    return _result(request_id, result)


def _write_response(outstream, response):
    """Write one response line, whatever the response contains.

    ``ensure_ascii=True`` escapes lone surrogates (and all non-ASCII),
    so encoding can never raise UnicodeEncodeError, and
    ``allow_nan=False`` makes NaN/Infinity unrepresentable. A response
    that still cannot be encoded falls back to a sanitized internal
    error with a null id.
    """
    try:
        line = json.dumps(response, ensure_ascii=True,
                          allow_nan=False) + "\n"
    except (ValueError, TypeError, RecursionError):
        line = json.dumps(_error(None, -32603, "internal error"),
                          ensure_ascii=True) + "\n"
    data = line.encode("utf-8")
    try:
        outstream.write(data)
    except TypeError:
        outstream.write(line)
    outstream.flush()


def _reject_constant(value):
    raise ValueError("non-standard JSON constant: %s" % value)


def _parse_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number: %s" % text)
    return value


def _check_depth(text, limit=MAX_JSON_DEPTH):
    """Raise ValueError when brackets nest deeper than ``limit``.

    Brackets inside strings do not count. Runs before the parser, so
    deeply nested input never reaches the recursive JSON parser.
    """
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                raise ValueError("JSON nesting too deep")
        elif char in "]}":
            depth -= 1
    return text


def _parse_request(text):
    _check_depth(text)
    return json.loads(text, parse_constant=_reject_constant,
                      parse_float=_parse_float)


def _readline_bytes(instream, limit):
    chunk = instream.readline(limit)
    if isinstance(chunk, str):
        chunk = chunk.encode("utf-8", "surrogatepass")
    return chunk


def _send(outstream, response):
    """Write a response; False only when the output pipe is gone."""
    try:
        _write_response(outstream, response)
    except (BrokenPipeError, OSError):
        return False
    except Exception:
        try:
            _write_response(outstream,
                            _error(None, -32603, "internal error"))
        except Exception:
            return False
    return True


def serve(plan_path="PLAN.md", repo=None, role=None, runs_dir=None,
          msg_dir=None, registry=None, instream=None, outstream=None):
    """Serve newline-delimited JSON-RPC on stdin/stdout until EOF.

    The input line size is bounded by MAX_LINE_BYTES content bytes,
    excluding the newline. An oversized line is drained to its
    newline and answered with one structured error, so the next line
    is read cleanly. Each request is wrapped in a catch-all: any
    unexpected failure becomes a sanitized -32603 and the server
    stays alive. Returns 0 at EOF.
    """
    role = normalize_role(role)
    if instream is None:
        instream = getattr(sys.stdin, "buffer", sys.stdin)
    if outstream is None:
        outstream = getattr(sys.stdout, "buffer", sys.stdout)
    read_cap = MAX_LINE_BYTES + 2  # content + CRLF, one readline
    while True:
        chunk = _readline_bytes(instream, read_cap)
        if not chunk:
            return 0
        pieces = [chunk]
        total = len(chunk)
        # A chunk that fills the cap without a newline is one piece
        # of a longer line: drain to its newline, keeping only the
        # total length (content past the bound is never stored).
        while not chunk.endswith(b"\n") and total >= read_cap:
            chunk = _readline_bytes(instream, read_cap)
            if not chunk:
                break
            total += len(chunk)
            if total <= read_cap:
                pieces.append(chunk)
        raw = b"".join(pieces) if total <= read_cap else b""
        content_len = total
        if raw.endswith(b"\n"):
            content_len -= 1
            if raw.endswith(b"\r\n"):
                content_len -= 1
        elif raw.endswith(b"\r"):
            content_len -= 1
        if content_len > MAX_LINE_BYTES:
            if not _send(outstream, _error(
                    None, -32600, "invalid request: line too large")):
                return 0
            continue
        line = raw.rstrip(b"\r\n")
        if not line.strip():
            continue
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            if not _send(outstream, _error(None, -32700, "parse error")):
                return 0
            continue
        try:
            request = _parse_request(text)
        except (ValueError, RecursionError):
            if not _send(outstream, _error(None, -32700, "parse error")):
                return 0
            continue
        try:
            response = handle_request(
                request, plan_path, repo, role, runs_dir=runs_dir,
                msg_dir=msg_dir, registry=registry)
            if response is not None \
                    and not _send(outstream, response):
                return 0
        except Exception:
            if not _send(outstream, _error(
                    _safe_id(request), -32603, "internal error")):
                return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="jstack-mcp",
        description="read-only makeitso MCP server over stdio (no write tools)")
    parser.add_argument("--plan", default="PLAN.md",
                        help="plan file holding the jstack-graph block")
    parser.add_argument("--repo", default=None,
                        help="git repo (default: repo containing the plan)")
    parser.add_argument("--role", default=None,
                        help="server-start role (never set by tool calls; "
                             "unknown gives the read role)")
    parser.add_argument("--runs-dir", default=None,
                        help="run registry directory chosen by the "
                             "operator (never a tool argument; default: "
                             "<git-common-dir>/jstack/runs)")
    parser.add_argument("--msg-dir", default=None,
                        help="message queue directory chosen by the "
                             "operator (never a tool argument; default: "
                             "<git-common-dir>/jstack/messages)")
    parser.add_argument("--registry", default=None,
                        help="projects registry file chosen by the "
                             "operator (never a tool argument; default: "
                             "~/.local/share/jstack/projects.json)")
    args = parser.parse_args(argv)
    return serve(plan_path=args.plan, repo=args.repo, role=args.role,
                 runs_dir=args.runs_dir, msg_dir=args.msg_dir,
                 registry=args.registry)


if __name__ == "__main__":
    sys.exit(main())

