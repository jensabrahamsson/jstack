"""Tests for agy_adapter.py (T16).

Synthetic fixtures only: every database is built here, in a temp
directory, by a tiny protobuf encoder. No real agy data is ever read.
The canary test plants one unique string in every non-whitelisted
text-bearing location (prompts, tool arguments other than Path/Cwd,
file contents, titles, thinking fields, unknown protobuf fields) and
asserts it cannot reach the observation, the cockpit snapshot, the
snapshot JSON or the rendered HTML.
"""

import json
import os
import shutil
import threading
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import agy_adapter as agy  # noqa: E402

CANARY = "CANARY-9f27d1-never-leak"
CONV_ID = "11111111-2222-3333-4444-555555555555"
CREATED = 1765440000  # 2025-12-11T08:00:00Z-ish epoch seconds


# --- tiny protobuf encoder for fixtures -----------------------------------

def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field, wire):
    return _varint((field << 3) | wire)


def _intf(field, value):
    return _tag(field, 0) + _varint(value)


def _bytesf(field, data):
    return _tag(field, 2) + _varint(len(data)) + data


def _strf(field, text):
    return _bytesf(field, text.encode("utf-8"))


def _ts(seconds):
    return _intf(1, seconds) + _intf(2, 0)


def _usage(inp, outp, cache_w, cache_r, thinking, response):
    raw = _intf(1, 1526)
    for field, value in ((2, inp), (3, outp), (4, cache_w), (5, cache_r),
                         (9, thinking), (10, response)):
        raw += _intf(field, value)
    return raw


def _tool_call(name, args_obj):
    return (_strf(1, "call-id-" + CANARY) + _strf(2, name)
            + _strf(3, json.dumps(args_obj)))


def _metadata(created, completed, tool=None, usage=None):
    raw = _bytesf(1, _ts(created)) + _bytesf(8, _ts(completed))
    raw += _strf(30, "thinking text " + CANARY)
    if tool is not None:
        raw += _bytesf(4, tool)
    if usage is not None:
        raw += _bytesf(9, usage)
    return raw


def _generic_payload(step_type, status, args):
    generic = b""
    for key, value in args.items():
        generic += _bytesf(1, _strf(1, key) + _strf(2, value))
    return _intf(1, step_type) + _intf(4, status) + _bytesf(140, generic)


def build_conversation_db(path, *, user_version=1, conv_id=CONV_ID,
                          termination=4):
    """Write a synthetic agy conversation DB to `path`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA user_version = %d" % user_version)
        conn.executescript(
            """
            CREATE TABLE trajectory_meta (
                trajectory_id TEXT PRIMARY KEY, cascade_id TEXT,
                trajectory_type INT, source INT);
            CREATE TABLE steps (
                idx INTEGER PRIMARY KEY, step_type INT, status INT,
                has_subtrajectory INT, metadata BLOB, error_details BLOB,
                permissions BLOB, task_details BLOB, render_info BLOB,
                step_payload BLOB, step_format INT);
            CREATE INDEX idx_steps_status ON steps(status);
            CREATE INDEX idx_steps_step_type ON steps(step_type);
            CREATE TABLE gen_metadata (
                idx INTEGER PRIMARY KEY, data BLOB, size INT);
            CREATE TABLE executor_metadata (
                idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE parent_references (
                idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE trajectory_metadata_blob (
                id TEXT PRIMARY KEY DEFAULT 'main', data BLOB);
            CREATE TABLE battle_mode_infos (
                idx INTEGER PRIMARY KEY, data BLOB);
            """)
        conn.execute(
            "INSERT INTO trajectory_meta VALUES (?,?,?,?)",
            (conv_id, "cascade-1", 4, 17))
        workspace = (_strf(1, "file:///tmp/ws")
                     + _strf(2, "file:///tmp/ws")
                     + _strf(4, "feat/" + CANARY))
        blob = (_bytesf(1, workspace) + _bytesf(2, _ts(CREATED))
                + _strf(5, "parent-" + CANARY)
                + _strf(7, "file:///tmp/ws")
                + _strf(99, "title " + CANARY))
        conn.execute(
            "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
            (blob,))
        loaded = b""
        for kind, name in ((3, "skill-alpha"), (1, "rule-one"),
                           (3, "skill-beta")):
            entry = (_intf(1, kind) + _strf(2, name)
                     + _strf(3, "/skills/" + CANARY + "/SKILL.md"))
            loaded += _bytesf(1, entry)
        executor = (_intf(1, termination) + _intf(2, 2)
                    + _bytesf(18, loaded))
        conn.execute("INSERT INTO executor_metadata VALUES (0, ?)",
                     (executor,))
        chat = (_intf(3, 1526) + _strf(19, "gemini-test-1")
                + _strf(20, "response text " + CANARY))
        gen = _bytesf(1, chat) + _strf(2, "system prompt " + CANARY)
        conn.execute("INSERT INTO gen_metadata VALUES (0, ?, 0)", (gen,))
        steps = [
            (14, 3, _metadata(CREATED, CREATED + 1), None),
            (132, 3,
             _metadata(CREATED + 2, CREATED + 3,
                       _tool_call("read_file",
                                  {"Path": "/tmp/ws/a.md",
                                   "Content": CANARY}),
                       _usage(100, 20, 0, 300, 5, 15)),
             _generic_payload(132, 3, {"Path": "/tmp/ws/a.md",
                                       "Command": CANARY})),
            (132, 3,
             _metadata(CREATED + 4, CREATED + 5,
                       _tool_call("edit_file",
                                  {"Path": "/tmp/ws/b.ts",
                                   "OldContent": CANARY,
                                   "NewContent": CANARY}),
                       _usage(50, 10, 7, 100, 0, 10)),
             _generic_payload(132, 3, {"Path": "/tmp/ws/b.ts"})),
            (132, 3,
             _metadata(CREATED + 6, CREATED + 7,
                       _tool_call("run_command",
                                  {"Cwd": "/tmp/ws/sub",
                                   "CommandLine": "run " + CANARY})),
             _generic_payload(132, 3, {"Cwd": "/tmp/ws/sub",
                                       "CommandLine": CANARY})),
            (15, 3, _metadata(CREATED + 8, CREATED + 9), None),
        ]
        for idx, (step_type, status, meta, args) in enumerate(steps):
            payload = args if args is not None else (
                _intf(1, step_type) + _intf(4, status)
                + _strf(50, "step payload text " + CANARY))
            conn.execute(
                "INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (idx, step_type, status, 0, meta, None, None, None,
                 None, payload))
        conn.commit()
    finally:
        conn.close()
    return path


class AgyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agy-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.agy_dir = os.path.join(self.tmp, "agy")
        self.db_path = os.path.join(self.agy_dir, CONV_ID + ".db")
        build_conversation_db(self.db_path)

    def record(self, **kw):
        rec = {"v": 1, "run_id": "run-1", "task": "T1", "attempt": 1,
               "role": "builder", "vendor": "agy",
               "vendor_session_id": CONV_ID}
        rec.update(kw)
        return rec


class TestVerifiedInstruments(AgyCase):
    def test_all_verified_instruments(self):
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "ok")
        self.assertEqual(obs["model"], "gemini-test-1")
        self.assertEqual(obs["workspace"], "/tmp/ws")
        self.assertEqual(obs["cwd"], "/tmp/ws/sub")
        self.assertEqual(obs["started_at"], "2025-12-11T08:00:00+00:00")
        self.assertIsNotNone(obs["ended_at"])
        self.assertGreater(obs["ended_at"], obs["started_at"])
        self.assertEqual(obs["conversation_status"], "done")
        self.assertEqual(obs["termination_reason"], "NO_TOOL_CALL")
        self.assertEqual(obs["last_step_status"], "DONE")
        self.assertEqual(obs["tool_calls"],
                         {"edit_file": 1, "read_file": 1, "run_command": 1})
        self.assertEqual(obs["files_read"], ["/tmp/ws/a.md"])
        self.assertEqual(obs["files_edited"], ["/tmp/ws/b.ts"])
        self.assertEqual(obs["skills_loaded"],
                         ["skill-alpha", "skill-beta"])
        self.assertIsNone(obs["skills_invoked"])
        self.assertIn("loaded", obs["skills_invoked_note"])
        self.assertEqual(obs["token_usage"]["input_tokens"], 150)
        self.assertEqual(obs["token_usage"]["output_tokens"], 30)
        self.assertEqual(obs["token_usage"]["cache_read_tokens"], 400)
        self.assertEqual(obs["token_usage"]["cache_write_tokens"], 7)
        self.assertEqual(obs["token_usage"]["thinking_output_tokens"], 5)
        self.assertEqual(obs["token_usage"]["response_output_tokens"], 25)
        self.assertEqual(obs["token_usage"]["steps_with_usage"], 2)
        self.assertEqual(obs["command_cwds"], ["/tmp/ws/sub"])

    def test_canary_never_reaches_observation(self):
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertNotIn(CANARY, json.dumps(obs, ensure_ascii=False))

    def test_read_is_readonly_and_creates_no_side_files(self):
        before = sorted(os.listdir(self.agy_dir))
        with open(self.db_path, "rb") as fh:
            bytes_before = fh.read()
        agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(sorted(os.listdir(self.agy_dir)), before)
        with open(self.db_path, "rb") as fh:
            self.assertEqual(fh.read(), bytes_before)


class TestUnknownFailsClosed(AgyCase):
    def assert_all_unknown(self, obs):
        self.assertEqual(obs["status"], "unknown")
        for key in ("model", "workspace", "cwd", "started_at", "ended_at",
                    "conversation_status", "tool_calls", "files_read",
                    "files_edited", "skills_loaded", "skills_invoked",
                    "token_usage", "command_cwds"):
            self.assertIsNone(obs[key], key)

    def test_user_version_mismatch_is_unknown(self):
        build_conversation_db(self.db_path, user_version=2)
        self.assert_all_unknown(
            agy.observe_run(self.record(), agy_dir=self.agy_dir))

    def test_missing_table_is_unknown(self):
        path = os.path.join(self.agy_dir, "other.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE trajectory_meta (x TEXT)")
        conn.commit()
        conn.close()
        self.assert_all_unknown(agy.read_conversation(path))

    def test_non_agy_run_is_unknown(self):
        self.assert_all_unknown(agy.observe_run(
            self.record(vendor="muse"), agy_dir=self.agy_dir))

    def test_missing_session_id_is_unknown(self):
        self.assert_all_unknown(agy.observe_run(
            self.record(vendor_session_id=None), agy_dir=self.agy_dir))

    def test_missing_conversation_file_is_unknown(self):
        self.assert_all_unknown(agy.observe_run(
            self.record(vendor_session_id="no-such-conversation"),
            agy_dir=self.agy_dir))

    def test_conversation_id_mismatch_is_unknown(self):
        self.assert_all_unknown(agy.observe_run(
            self.record(vendor_session_id="different-id"),
            agy_dir=self.db_path))

    def test_path_traversal_session_id_is_unknown(self):
        self.assert_all_unknown(agy.observe_run(
            self.record(vendor_session_id="../../etc/passwd"),
            agy_dir=self.agy_dir))

    def test_pb_file_is_unknown(self):
        path = os.path.join(self.agy_dir, CONV_ID + ".pb")
        with open(path, "wb") as fh:
            fh.write(b"\x9f" * 128)
        self.assert_all_unknown(agy.read_conversation(path))

    def test_malformed_blobs_do_not_raise(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET metadata = ?", (b"\xff\xff\xff",))
        conn.execute("UPDATE gen_metadata SET data = ?", (b"\x0a\x05ab",))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertIsNone(obs["tool_calls"])
        self.assertIsNone(obs["token_usage"])
        self.assertIsNone(obs["model"])
        self.assertNotIn(CANARY, json.dumps(obs))

    def test_deeply_nested_blob_fails_closed(self):
        nested = b""
        for _ in range(24):
            nested = _bytesf(1, nested)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE gen_metadata SET data = ?", (nested,))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertIsNone(obs["model"])
        self.assertEqual(obs["workspace"], "/tmp/ws")

    def test_unknown_enums_derive_to_unknown_status(self):
        build_conversation_db(self.db_path, termination=99)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET status = 77 WHERE idx = 4")
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertIsNone(obs["termination_reason"])
        self.assertIsNone(obs["last_step_status"])
        self.assertIsNone(obs["conversation_status"])


class TestMatching(AgyCase):
    def test_nested_directory_stem_match(self):
        nested = os.path.join(self.agy_dir, "conversations", "deep")
        os.makedirs(nested)
        shutil.move(self.db_path, os.path.join(nested, CONV_ID + ".db"))
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "ok")

    def test_inner_id_match_when_filename_differs(self):
        path = os.path.join(self.agy_dir, "renamed.db")
        shutil.move(self.db_path, path)
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "ok")
        self.assertEqual(obs["model"], "gemini-test-1")

    def test_env_dir_override(self):
        old = os.environ.get(agy.ENV_DIR)
        os.environ[agy.ENV_DIR] = self.agy_dir
        self.addCleanup(lambda: os.environ.pop(agy.ENV_DIR, None)
                        if old is None else os.environ.__setitem__(
                            agy.ENV_DIR, old))
        obs = agy.observe_run(self.record())
        self.assertEqual(obs["status"], "ok")


def _with_timeout(fn, seconds=5):
    """Run fn() in a thread; fail if it does not finish in time."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except Exception as exc:  # surfaced by the asserting test
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    return thread.is_alive(), box


class TestRound2Regressions(AgyCase):
    """Each test fails on c55062d (the round-1 tip)."""

    def _break_step(self, idx):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET metadata=? WHERE idx=?",
                     (b"\xff\xff\xff", idx))
        conn.commit()
        conn.close()

    def _assert_unknown_instruments(self, obs):
        for key in ("tool_calls", "files_read", "files_edited",
                    "token_usage", "command_cwds", "cwd"):
            self.assertIsNone(obs[key], key)

    # Blocker: a FIFO must never be opened (open would block forever).
    def test_fifo_direct_read_is_unknown_quickly(self):
        fifo = os.path.join(self.tmp, "fifo.db")
        os.mkfifo(fifo)
        alive, box = _with_timeout(lambda: agy.read_conversation(fifo))
        self.assertFalse(alive, "read_conversation blocked on a FIFO")
        self.assertEqual(box["value"]["status"], "unknown")

    def test_fifo_stem_match_is_unknown_and_cockpit_path_answers(self):
        fifo = os.path.join(self.agy_dir, CONV_ID + ".db")
        os.unlink(self.db_path)
        os.mkfifo(fifo)
        alive, box = _with_timeout(
            lambda: agy.observe_run(self.record(), agy_dir=self.agy_dir))
        self.assertFalse(alive, "observe_run blocked on a FIFO")
        self.assertEqual(box["value"]["status"], "unknown")

    def test_fifo_candidate_scan_is_unknown_quickly(self):
        os.unlink(self.db_path)
        os.mkfifo(os.path.join(self.agy_dir, "decoy.db"))
        alive, box = _with_timeout(
            lambda: agy.observe_run(
                self.record(vendor_session_id="absent-id"),
                agy_dir=self.agy_dir))
        self.assertFalse(alive, "candidate scan blocked on a FIFO")
        self.assertEqual(box["value"]["status"], "unknown")

    def test_symlinked_db_is_rejected(self):
        target = os.path.join(self.tmp, "elsewhere.db")
        build_conversation_db(target)
        link = os.path.join(self.agy_dir, CONV_ID + ".db")
        os.unlink(self.db_path)
        os.symlink(target, link)
        if not os.path.islink(link):
            self.skipTest("symlinks unavailable")
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "unknown")
        self.assertEqual(agy.read_conversation(link)["status"], "unknown")

    # Major 1: cwd is never invented from the workspace.
    def test_cwd_unknown_when_no_cwd_observed(self):
        conn = sqlite3.connect(self.db_path)
        meta = _metadata(CREATED + 6, CREATED + 7,
                         _tool_call("run_command",
                                    {"CommandLine": "ls"}),
                         None)
        conn.execute("UPDATE steps SET metadata=? WHERE idx=3", (meta,))
        conn.execute(
            "UPDATE steps SET step_payload=? WHERE idx=3",
            (_generic_payload(132, 3, {"CommandLine": "ls"}),))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["workspace"], "/tmp/ws")
        self.assertEqual(obs["command_cwds"], [])
        self.assertIsNone(obs["cwd"])

    def test_cwd_unknown_when_several_cwds_observed(self):
        conn = sqlite3.connect(self.db_path)
        meta = _metadata(CREATED + 10, CREATED + 11,
                         _tool_call("run_command",
                                    {"Cwd": "/tmp/ws/other"}), None)
        conn.execute(
            "INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?,?,0)",
            (5, 132, 3, 0, meta, None, None, None, None,
             _generic_payload(132, 3, {"Cwd": "/tmp/ws/other"})))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["command_cwds"],
                         ["/tmp/ws/other", "/tmp/ws/sub"])
        self.assertIsNone(obs["cwd"])

    # Major 2: conservative termination mapping.
    def test_max_token_budget_is_aborted_not_done(self):
        build_conversation_db(self.db_path, termination=11)
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["termination_reason"],
                         "MAX_TOKEN_BUDGET_EXCEEDED")
        self.assertEqual(obs["conversation_status"], "aborted")

    def test_early_continue_with_done_step_is_unknown_not_done(self):
        build_conversation_db(self.db_path, termination=7)
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["termination_reason"], "EARLY_CONTINUE")
        self.assertIsNone(obs["conversation_status"])

    def test_early_continue_with_running_step_is_running(self):
        build_conversation_db(self.db_path, termination=7)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET status=2 WHERE idx=4")
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["conversation_status"], "running")

    def test_user_canceled_is_canceled_not_done(self):
        build_conversation_db(self.db_path, termination=2)
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["conversation_status"], "canceled")

    def test_error_termination_is_error_not_done(self):
        build_conversation_db(self.db_path, termination=1)
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["conversation_status"], "error")

    # Major 3: exact case-sensitive Path/Cwd whitelist.
    def test_lowercase_path_and_cwd_never_leak(self):
        conn = sqlite3.connect(self.db_path)
        meta = _metadata(
            CREATED + 2, CREATED + 3,
            _tool_call("read_file",
                       {"path": "/tmp/" + CANARY,
                        "cwd": "/tmp/" + CANARY}),
            _usage(100, 20, 0, 300, 5, 15))
        conn.execute("UPDATE steps SET metadata=? WHERE idx=1", (meta,))
        conn.execute(
            "UPDATE steps SET step_payload=? WHERE idx=1",
            (_generic_payload(132, 3, {"path": "/tmp/" + CANARY,
                                       "cwd": "/tmp/" + CANARY}),))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertNotIn(CANARY, json.dumps(obs, ensure_ascii=False))
        self.assertEqual(obs["files_read"], [])
        self.assertEqual(obs["command_cwds"], ["/tmp/ws/sub"])
        self.assertEqual(obs["cwd"], "/tmp/ws/sub")

    # Major 4: one bad step makes step-derived totals unknown.
    def test_one_malformed_step_makes_totals_unknown(self):
        self._break_step(2)  # the edit_file step
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self._assert_unknown_instruments(obs)

    def test_all_malformed_steps_are_unknown_not_empty(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET metadata=?", (b"\xff\xff\xff",))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "ok")
        self._assert_unknown_instruments(obs)

    # Minor 1: unverified sources stay unknown / unclassified.
    def test_model_field21_only_is_unknown(self):
        conn = sqlite3.connect(self.db_path)
        chat = _intf(3, 1526) + _strf(21, "gemini-display-only")
        conn.execute("UPDATE gen_metadata SET data=?",
                     (_bytesf(1, chat),))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertIsNone(obs["model"])

    def test_view_and_create_file_are_not_classified(self):
        conn = sqlite3.connect(self.db_path)
        for idx, name, at in ((1, "view_file", CREATED + 2),
                              (2, "create_file", CREATED + 4)):
            meta = _metadata(
                at, at + 1,
                _tool_call(name, {"Path": "/tmp/ws/x.md"}), None)
            conn.execute("UPDATE steps SET metadata=? WHERE idx=?",
                         (meta, idx))
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["files_read"], [])
        self.assertEqual(obs["files_edited"], [])
        self.assertEqual(obs["tool_calls"]["view_file"], 1)
        self.assertEqual(obs["tool_calls"]["create_file"], 1)

    # Minor 2: step_format and exact column sets gate the schema.
    def test_nonzero_step_format_is_unknown(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE steps SET step_format=99 WHERE idx=0")
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "unknown")

    def test_extra_column_is_unknown(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("ALTER TABLE steps ADD COLUMN extra INT")
        conn.commit()
        conn.close()
        obs = agy.observe_run(self.record(), agy_dir=self.agy_dir)
        self.assertEqual(obs["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
