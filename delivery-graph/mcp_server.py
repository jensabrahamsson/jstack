#!/usr/bin/env python3
"""Read-only MCP server over stdio for the jstack delivery graph (T19).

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
write tool is ever registered, the role cannot elevate anything.

Results are MCP text content. Nothing here reads environment values,
so no secret can reach a result. The server holds no lock between
calls; each tool call re-runs the CLI function, which takes the plan
lock only inside a call and only for the (never exposed) writes.
"""

import argparse
import contextlib
import io
import json
import sys

try:
    import jstack_cli
except ImportError:  # pragma: no cover - run as a script by path
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import jstack_cli

SERVER_NAME = "jstack"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2024-11-05"
MAX_LINE_BYTES = 1024 * 1024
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
    "runs_dir": ("string", False),
    "msg_dir": ("string", False),
    "registry": ("string", False),
}

TOOLS = [
    {
        "name": "jstack_validate",
        "description": "Validate the plan graph (same output as `jstack validate`).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_ready",
        "description": "List ready tasks (same output as `jstack ready`).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_status",
        "description": "Render status and restart checks (same output as `jstack status`, never --write).",
        "inputSchema": _schema({}),
        "args": (),
    },
    {
        "name": "jstack_check",
        "description": "Check one task against git and evidence (same output as `jstack check TASK`).",
        "inputSchema": _schema({"task": _string("task id to check")}, ("task",)),
        "args": ("task",),
    },
    {
        "name": "jstack_run_list",
        "description": "List registered runs (same output as `jstack run list`).",
        "inputSchema": _schema({
            "task": _string("only runs for this task"),
            "live": _boolean("only live runs"),
            "json": _boolean("emit JSON like the CLI --json flag"),
            "runs_dir": _string("registry directory (default: <git-common-dir>/jstack/runs)"),
        }),
        "args": ("task", "live", "json", "runs_dir"),
    },
    {
        "name": "jstack_run_show",
        "description": "Show one registered run (same output as `jstack run show RUN_ID`).",
        "inputSchema": _schema({
            "run_id": _string("run id to show"),
            "json": _boolean("emit JSON like the CLI --json flag"),
            "runs_dir": _string("registry directory (default: <git-common-dir>/jstack/runs)"),
        }, ("run_id",)),
        "args": ("run_id", "json", "runs_dir"),
    },
    {
        "name": "jstack_project_list",
        "description": "List registered projects (same output as `jstack project list`).",
        "inputSchema": _schema({
            "json": _boolean("emit JSON like the CLI --json flag"),
            "registry": _string("registry file (default: ~/.local/share/jstack/projects.json)"),
        }),
        "args": ("json", "registry"),
    },
    {
        "name": "jstack_msg_list",
        "description": "List queued messages (same output as `jstack msg list`).",
        "inputSchema": _schema({
            "to": _string("only messages to this recipient"),
            "task": _string("only messages for this task"),
            "unacked": _boolean("only unacknowledged messages"),
            "json": _boolean("emit JSON like the CLI --json flag"),
            "msg_dir": _string("queue directory (default: <git-common-dir>/jstack/messages)"),
        }),
        "args": ("to", "task", "unacked", "json", "msg_dir"),
    },
    {
        "name": "jstack_msg_show",
        "description": "Show one queued message (same output as `jstack msg show MSG_ID`).",
        "inputSchema": _schema({
            "msg_id": _string("message id to show"),
            "json": _boolean("emit JSON like the CLI --json flag"),
            "msg_dir": _string("queue directory (default: <git-common-dir>/jstack/messages)"),
        }, ("msg_id",)),
        "args": ("msg_id", "json", "msg_dir"),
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


def build_cli_argv(tool_name, arguments, plan_path, repo):
    """The exact CLI argv for one validated read tool call."""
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
        if args.get("runs_dir"):
            argv += ["--runs-dir", args["runs_dir"]]
    elif tool_name == "jstack_run_show":
        argv += ["run", "show", args["run_id"]]
        if args.get("json"):
            argv += ["--json"]
        if args.get("runs_dir"):
            argv += ["--runs-dir", args["runs_dir"]]
    elif tool_name == "jstack_project_list":
        argv += ["project", "list"]
        if args.get("json"):
            argv += ["--json"]
        if args.get("registry"):
            argv += ["--registry", args["registry"]]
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
        if args.get("msg_dir"):
            argv += ["--msg-dir", args["msg_dir"]]
    elif tool_name == "jstack_msg_show":
        argv += ["msg", "show", args["msg_id"]]
        if args.get("json"):
            argv += ["--json"]
        if args.get("msg_dir"):
            argv += ["--msg-dir", args["msg_dir"]]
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


def handle_request(request, plan_path, repo, role):
    """Handle one parsed JSON-RPC message; None means no response."""
    if not isinstance(request, dict):
        return _error(None, -32600, "invalid request: message must be an object")
    if request.get("jsonrpc") != "2.0":
        return _error(request.get("id"), -32600,
                      "invalid request: jsonrpc must be \"2.0\"")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        return _error(request.get("id"), -32600,
                      "invalid request: method must be a non-empty string")
    if "id" not in request:
        return None  # notification: never answered, whatever the method
    request_id = request.get("id")
    params = request.get("params")
    if method == "initialize":
        protocol = DEFAULT_PROTOCOL
        if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str) \
                and params["protocolVersion"]:
            protocol = params["protocolVersion"]
        return _result(request_id, {
            "protocolVersion": protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "Read-only jstack server (role %s). "
                            "No write tools exist at any role." % role,
        })
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        tools = [{"name": t["name"], "description": t["description"],
                  "inputSchema": t["inputSchema"]} for t in TOOLS]
        return _result(request_id, {"tools": tools})
    if method == "tools/call":
        return _call_tool(request_id, params, plan_path, repo)
    return _error(request_id, -32601, "method not found: %s" % method)


def _call_tool(request_id, params, plan_path, repo):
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
        code, text = run_cli(build_cli_argv(name, arguments or {}, plan_path, repo))
    except Exception:
        return _error(request_id, -32603, "internal error running tool %s" % name)
    result = {
        "content": [{"type": "text", "text": text}],
        "isError": code != 0,
    }
    return _result(request_id, result)


def _write_response(outstream, response):
    line = json.dumps(response, ensure_ascii=False) + "\n"
    try:
        outstream.write(line.encode("utf-8"))
    except TypeError:
        outstream.write(line)
    outstream.flush()


def serve(plan_path="PLAN.md", repo=None, role=None, instream=None, outstream=None):
    """Serve newline-delimited JSON-RPC on stdin/stdout until EOF.

    The input line size is bounded by MAX_LINE_BYTES. An oversized
    line is drained to its newline and answered with one structured
    error, so the next line is read cleanly. Returns 0 at EOF.
    """
    role = normalize_role(role)
    if instream is None:
        instream = getattr(sys.stdin, "buffer", sys.stdin)
    if outstream is None:
        outstream = getattr(sys.stdout, "buffer", sys.stdout)
    while True:
        chunk = instream.readline(MAX_LINE_BYTES + 1)
        if not chunk:
            return 0
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        oversized = len(chunk) > MAX_LINE_BYTES
        line = chunk.rstrip(b"\r\n")
        if oversized or not chunk.endswith(b"\n"):
            # A chunk without a newline is either a final line at EOF
            # (short enough to process) or one piece of an oversized
            # line (drain the rest before answering).
            while not chunk.endswith(b"\n"):
                more = instream.readline(MAX_LINE_BYTES + 1)
                if not more:
                    break
                if isinstance(more, str):
                    more = more.encode("utf-8")
                chunk = more
                if len(more) > MAX_LINE_BYTES:
                    oversized = True
            if oversized:
                _write_response(outstream, _error(
                    None, -32600, "invalid request: line too large"))
                continue
            line = chunk.rstrip(b"\r\n")
        if not line.strip():
            continue
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            _write_response(outstream, _error(None, -32700, "parse error"))
            continue
        try:
            request = json.loads(text)
        except ValueError:
            _write_response(outstream, _error(None, -32700, "parse error"))
            continue
        response = handle_request(request, plan_path, repo, role)
        if response is not None:
            _write_response(outstream, response)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="jstack-mcp",
        description="read-only jstack MCP server over stdio (no write tools)")
    parser.add_argument("--plan", default="PLAN.md",
                        help="plan file holding the jstack-graph block")
    parser.add_argument("--repo", default=None,
                        help="git repo (default: repo containing the plan)")
    parser.add_argument("--role", default=None,
                        help="server-start role (never set by tool calls; "
                             "unknown gives the read role)")
    args = parser.parse_args(argv)
    return serve(plan_path=args.plan, repo=args.repo, role=args.role)


if __name__ == "__main__":
    sys.exit(main())

