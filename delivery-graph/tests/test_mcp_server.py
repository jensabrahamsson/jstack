"""Tests for mcp_server.py (T19). Run: python3 -m unittest discover -s delivery-graph/tests

All data is synthetic. Tests build a temporary git repo and a
temporary HOME, and drive the server through a real subprocess
stdio client (T19-AC1).
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import jstack_cli as jc  # noqa: E402
import mcp_server  # noqa: E402
import messages  # noqa: E402

SERVER = os.path.join(SKILL, "mcp_server.py")
CLI = os.path.join(SKILL, "jstack_cli.py")

EXPECTED_TOOLS = {
    "jstack_validate", "jstack_ready", "jstack_status", "jstack_check",
    "jstack_run_list", "jstack_run_show", "jstack_project_list",
    "jstack_msg_list", "jstack_msg_show",
}

WRITE_TOOL_NAMES = (
    "jstack_transition", "transition", "jstack_start", "start",
    "jstack_record_review", "record-review", "jstack_record_verification",
    "record-verification", "jstack_run_verification", "run-verification",
    "jstack_record_attempt", "record-attempt", "jstack_set_tip", "set-tip",
    "jstack_render", "render", "jstack_msg_send", "msg_send",
    "jstack_msg_ack", "msg_ack", "jstack_run_register", "run_register",
    "jstack_run_finish", "jstack_project_register", "jstack_project_unregister",
    "jstack_lock_acquire", "jstack_heartbeat",
)


def task(tid, **kw):
    base = {
        "id": tid, "title": tid, "traces_to": ["R1"],
        "acceptance_criteria": ["AC1"], "blocked_by": [],
        "scope": ["src/%s/" % tid.lower()], "status": "ready",
        "branch": None, "base_sha": None, "tip_sha": None,
        "worktree": None, "review": None, "verifications": [],
        "repair": {"max_attempts": 3, "attempts": []}, "landed": None,
    }
    base.update(kw)
    return base


def graph(*tasks):
    return {"version": 1, "questions": [], "tasks": list(tasks)}


def run_cli(*argv):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = jc.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue() + err.getvalue()


def git(repo, *args):
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        + list(args), capture_output=True, text=True)
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


class McpClient:
    """A real subprocess stdio client for the MCP server."""

    def __init__(self, plan, role="read", home=None, via_cli=False,
                 extra_env=None):
        env = dict(os.environ)
        if home:
            env["HOME"] = home
        if extra_env:
            env.update(extra_env)
        if via_cli:
            argv = [sys.executable, CLI, "--plan", plan, "mcp"]
        else:
            argv = [sys.executable, SERVER, "--plan", plan]
        if role is not None:
            argv += ["--role", role]
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env)
        self.next_id = 0

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=10)
            for stream in (self.proc.stdout, self.proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass

    def send_raw(self, line):
        if isinstance(line, str):
            line = line.encode("utf-8")
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def send(self, obj):
        self.send_raw(json.dumps(obj) + "\n")

    def read_response(self):
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(
                "server closed stdout (stderr: %s)"
                % self.proc.stderr.read().decode("utf-8", "replace"))
        return json.loads(line.decode("utf-8"))

    def request(self, method, params=None):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id,
                   "method": method, "params": params or {}})
        response = self.read_response()
        assert response["id"] == self.next_id, response
        return response

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method,
                   "params": params or {}})

    def call(self, name, arguments=None):
        return self.request("tools/call", {
            "name": name, "arguments": arguments or {}})

    def tool_text(self, response):
        result = response["result"]
        return "".join(part["text"] for part in result["content"]
                       if part.get("type") == "text")

    def tools(self):
        response = self.request("tools/list")
        return response["result"]["tools"]


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "f.txt"), "w") as handle:
            handle.write("base\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.head = git(self.repo, "rev-parse", "HEAD")
        g = graph(task("T1"),
                  task("T2", blocked_by=["T1"], status="blocked"))
        self.plan = os.path.join(self.repo, "PLAN.md")
        with open(self.plan, "w") as handle:
            handle.write("# Plan\n\n%s\nplaceholder\n%s\n\n"
                         "```jstack-graph\n%s\n```\n"
                         % (jc.VIEW_START, jc.VIEW_END, json.dumps(g, indent=2)))
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, **kw):
        kw.setdefault("home", self.home)
        client = McpClient(self.plan, **kw)
        self.clients.append(client)
        return client

    def plan_bytes(self):
        with open(self.plan, "rb") as handle:
            return handle.read()

    def seed_run(self):
        code, text = run_cli(
            "--plan", self.plan, "run", "register",
            "--task", "T1", "--role", "builder",
            "--vendor", "claude", "--model", "test-model",
            "--branch", "feat/t1", "--base", self.head)
        self.assertEqual(code, 0, text)
        return text.split()[0].split(":")[0]

    def seed_project_registry(self):
        registry = os.path.join(self.home, "projects.json")
        code, text = run_cli(
            "--plan", self.plan, "project", "register", self.plan,
            "--registry", registry)
        self.assertEqual(code, 0, text)
        return registry

    def seed_message(self, run_id):
        directory = messages.msg_dir_for(self.repo)
        msg = messages.new_message(
            "T1", "builder", run_id, "coordinator", "question",
            "what is the base?")
        messages.write_message(directory, msg)
        return msg["id"]

    # T19-AC1: a simple stdio client gets an answer on each read tool,
    # with text identical to the CLI for the same input.
    def test_ac1_initialize_and_tools_list(self):
        client = self.client()
        result = client.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
        })["result"]
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertEqual(result["serverInfo"]["name"], "jstack")
        self.assertIn("tools", result["capabilities"])
        client.notify("notifications/initialized")
        tools = client.tools()
        self.assertEqual({t["name"] for t in tools}, EXPECTED_TOOLS)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

    def test_ac1_each_read_tool_matches_cli(self):
        run_id = self.seed_run()
        registry = self.seed_project_registry()
        msg_id = self.seed_message(run_id)
        client = self.client()
        client.request("initialize", {})

        cases = [
            ("jstack_validate", {}, ["validate"]),
            ("jstack_ready", {}, ["ready"]),
            ("jstack_status", {}, ["status"]),
            ("jstack_check", {"task": "T1"}, ["check", "T1"]),
            ("jstack_run_list", {}, ["run", "list"]),
            ("jstack_run_list", {"json": True}, ["run", "list", "--json"]),
            ("jstack_run_show", {"run_id": run_id},
             ["run", "show", run_id]),
            ("jstack_project_list", {"registry": registry},
             ["project", "list", "--registry", registry]),
            ("jstack_project_list", {"registry": registry, "json": True},
             ["project", "list", "--json", "--registry", registry]),
            ("jstack_msg_list", {}, ["msg", "list"]),
            ("jstack_msg_list", {"to": "coordinator"},
             ["msg", "list", "--to", "coordinator"]),
            ("jstack_msg_show", {"msg_id": msg_id},
             ["msg", "show", msg_id]),
        ]
        for tool_name, arguments, cli_argv in cases:
            with self.subTest(tool=tool_name, args=arguments):
                before = self.plan_bytes()
                response = client.call(tool_name, arguments)
                code, cli_text = run_cli("--plan", self.plan, *cli_argv)
                self.assertEqual(client.tool_text(response), cli_text)
                self.assertEqual(response["result"]["isError"], code != 0)
                self.assertEqual(self.plan_bytes(), before)

    def test_ac1_failed_read_is_tool_error_with_cli_text(self):
        client = self.client()
        response = client.call("jstack_check", {"task": "T9"})
        code, cli_text = run_cli("--plan", self.plan, "check", "T9")
        self.assertNotEqual(code, 0)
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(client.tool_text(response), cli_text)

    def test_ac1_cli_mcp_subcommand_starts_server(self):
        client = self.client(via_cli=True, role="bogus")
        result = client.request("initialize", {})["result"]
        self.assertIn("role read", result["instructions"])
        response = client.call("jstack_validate")
        self.assertFalse(response["result"]["isError"])

    # T19-AC2: write tools are entirely absent, at every role.
    def test_ac2_write_tools_absent_at_every_role(self):
        for role in ("read", "builder", "reviewer", "observe", "bogus"):
            with self.subTest(role=role):
                client = self.client(role=role)
                names = {t["name"] for t in client.tools()}
                self.assertEqual(names, EXPECTED_TOOLS)
                self.assertTrue(names.isdisjoint(WRITE_TOOL_NAMES))

    def test_ac2_write_tool_calls_are_unknown_tool_errors(self):
        client = self.client(role="builder")
        client.request("initialize", {})
        before = self.plan_bytes()
        for name in WRITE_TOOL_NAMES:
            with self.subTest(tool=name):
                response = client.call(name, {"task": "T1",
                                              "new_status": "done"})
                self.assertEqual(response["error"]["code"], -32602)
                self.assertEqual(response["error"]["message"],
                                 "unknown tool: %s" % name)
        for name in WRITE_TOOL_NAMES:
            self.assertNotIn(name, {t["name"] for t in client.tools()})
        self.assertEqual(self.plan_bytes(), before)

    def test_unknown_role_gives_read_role(self):
        for role, expected in (("bogus", "read"), (None, "read"),
                               ("READ", "read"), ("reviewer", "reviewer")):
            with self.subTest(role=role):
                client = self.client(role=role)
                result = client.request("initialize", {})["result"]
                self.assertIn("role %s" % expected, result["instructions"])
                self.assertEqual({t["name"] for t in client.tools()},
                                 EXPECTED_TOOLS)

    def test_role_is_never_set_by_a_tool_call(self):
        client = self.client(role="read")
        before_names = {t["name"] for t in client.tools()}
        response = client.call("jstack_validate", {"role": "builder"})
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("unknown argument", response["error"]["message"])
        response = client.call("jstack_transition",
                               {"role": "coordinator", "task": "T1",
                                "new_status": "done"})
        self.assertEqual(response["error"]["message"],
                         "unknown tool: jstack_transition")
        self.assertEqual({t["name"] for t in client.tools()}, before_names)

    # T19-AC3: an invalid call gives a structured error and no plan write.
    def test_ac3_invalid_calls_structured_errors_and_no_plan_write(self):
        client = self.client()
        client.request("initialize", {})
        before = self.plan_bytes()

        client.send_raw("{not json\n")
        response = client.read_response()
        self.assertEqual(response["error"]["code"], -32700)
        self.assertIsNone(response["id"])

        response = client.request("no/such-method", {})
        self.assertEqual(response["error"]["code"], -32601)

        client.next_id += 1
        client.send({"jsonrpc": "1.0", "id": client.next_id,
                     "method": "tools/list"})
        response = client.read_response()
        self.assertEqual(response["error"]["code"], -32600)  # wrong version

        client.next_id += 1
        client.send({"jsonrpc": "2.0", "id": client.next_id})
        response = client.read_response()
        self.assertEqual(response["error"]["code"], -32600)  # no method

        client.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        response = client.read_response()
        self.assertEqual(response["error"]["code"], -32600)  # batch refused

        bad_calls = [
            ("jstack_check", {}),                              # missing task
            ("jstack_check", {"task": 3}),                     # wrong type
            ("jstack_check", {"task": "--write"}),             # flag smuggle
            ("jstack_status", {"write": True}),                # --write smuggle
            ("jstack_validate", {"bogus": 1}),                 # unknown arg
            ("jstack_run_list", {"live": "yes"}),              # bool as string
            ("jstack_run_show", {}),                           # missing run_id
        ]
        for name, arguments in bad_calls:
            with self.subTest(tool=name, args=arguments):
                response = client.call(name, arguments)
                self.assertEqual(response["error"]["code"], -32602,
                                 response)

        response = client.request("tools/call", {"arguments": {}})
        self.assertEqual(response["error"]["code"], -32602)  # no tool name

        self.assertEqual(self.plan_bytes(), before)
        # The server survived every invalid call above.
        response = client.request("ping")
        self.assertEqual(response["result"], {})

    def test_ac3_oversized_line_is_structured_error_and_server_survives(self):
        client = self.client()
        client.send_raw(" " * (mcp_server.MAX_LINE_BYTES + 16) + "\n")
        response = client.read_response()
        self.assertEqual(response["error"]["code"], -32600)
        self.assertIn("too large", response["error"]["message"])
        client.send_raw(json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n")
        response = client.read_response()
        self.assertEqual(response["id"], 7)
        self.assertEqual(response["result"], {})

    def test_notifications_are_ignored(self):
        client = self.client()
        client.notify("notifications/initialized")
        client.notify("notifications/cancelled",
                      {"requestId": 1, "reason": "test"})
        # A notification-shaped tools/call (no id) must not run or answer.
        before = self.plan_bytes()
        client.send({"jsonrpc": "2.0", "method": "tools/call",
                     "params": {"name": "jstack_status",
                                "arguments": {"write": True}}})
        # If any notification above produced a response, the next
        # request would read that instead of its own answer.
        response = client.request("ping")
        self.assertEqual(response["result"], {})
        response = client.request("tools/list")
        self.assertEqual({t["name"] for t in response["result"]["tools"]},
                         EXPECTED_TOOLS)
        self.assertEqual(self.plan_bytes(), before)

    def test_blank_lines_are_ignored(self):
        client = self.client()
        client.send_raw("\n   \n")
        response = client.request("ping")
        self.assertEqual(response["result"], {})

    # T19-AC4: the same illegal transition is refused. Literally, the
    # CLI error text for a transition can only be produced by running
    # the transition, and there is deliberately no write tool to run
    # it with (T19-AC2). Per the brief, AC4 is shown here through the
    # structured unknown-tool error plus proof that no plan write
    # happens; see REPORT.md open questions.
    def test_ac4_illegal_transition_refused_no_plan_write(self):
        before = self.plan_bytes()
        cli_code, cli_text = run_cli(
            "--plan", self.plan, "transition", "T1", "done")
        self.assertEqual(cli_code, 1)
        self.assertIn("error:", cli_text)
        self.assertEqual(self.plan_bytes(), before)

        client = self.client(role="coordinator")
        response = client.call("jstack_transition",
                               {"task": "T1", "new_status": "done"})
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(response["error"]["message"],
                         "unknown tool: jstack_transition")
        self.assertEqual(self.plan_bytes(), before)

    def test_no_env_secret_reaches_results(self):
        secret = "s3cr3t-value-that-must-not-leak"
        client = self.client(extra_env={"JSTACK_TEST_SECRET": secret})
        for name, arguments in (("jstack_validate", {}),
                                ("jstack_status", {}),
                                ("jstack_ready", {})):
            response = client.call(name, arguments)
            self.assertNotIn(secret, json.dumps(response))

    def test_normalize_role_unit(self):
        self.assertEqual(mcp_server.normalize_role("bogus"), "read")
        self.assertEqual(mcp_server.normalize_role(None), "read")
        self.assertEqual(mcp_server.normalize_role(""), "read")
        self.assertEqual(mcp_server.normalize_role(7), "read")
        self.assertEqual(mcp_server.normalize_role(" reviewer "), "reviewer")
        self.assertEqual(mcp_server.normalize_role("read"), "read")


if __name__ == "__main__":
    unittest.main()

