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
