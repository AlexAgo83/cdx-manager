import base64
import hashlib
import io
import json
import os
import pathlib
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

import pytest

from src import claude_channel, remote_antigravity, remote_claude, remote_codex, remote_control, send_uploads, ws_client
from src.cli import main
from src.errors import CdxError

FAKE_TUI = textwrap.dedent("""
    import sys, time
    # Stands in for the Claude TUI: runs until stopped, or exits when told to.
    if len(sys.argv) > 1 and sys.argv[1] == "exit":
        sys.exit(0)
    while True:
        time.sleep(0.1)
""")

FAKE_STREAM = textwrap.dedent("""
    import json, sys
    # Stands in for `claude -p --input-format stream-json`: one reply per user line.
    print(json.dumps({"type": "system", "subtype": "init", "argv": sys.argv[1:]}), flush=True)
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("type") == "control_request":
            print(json.dumps({"type": "result", "subtype": "error_during_execution", "stop_reason": "interrupted"}), flush=True)
            continue
        text = message["message"]["content"]
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "echo:" + text}]}}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success", "result": "echo:" + text}), flush=True)
""")

FAKE_MERGING_STREAM = textwrap.dedent("""
    import json, queue, sys, threading, time
    # Drain stdin in a reader thread because Windows select only supports sockets.
    messages = queue.Queue()
    def read():
        for line in sys.stdin:
            messages.put(json.loads(line)["message"]["content"])
        messages.put(None)
    threading.Thread(target=read, daemon=True).start()
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    while True:
        text = messages.get()
        if text is None:
            break
        texts = [text]
        time.sleep(0.5)
        while True:
            try:
                extra = messages.get_nowait()
            except queue.Empty:
                break
            if extra is not None:
                texts.append(extra)
        reply = "echo:" + "+".join(texts)
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success", "result": reply}), flush=True)
""")


FAKE_AGY_STREAM = textwrap.dedent("""
    import json, signal, sys
    # Stands in for `agy --input-format stream-json --output-format stream-json -p=`.
    # A runner may start the suite with SIGINT ignored; agy (Go) handles it regardless.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    args = sys.argv[1:]
    conversation = args[args.index("--conversation") + 1] if "--conversation" in args else "agy-new"
    def emit(kind, **body):
        print(json.dumps({"event": kind, "conversation_id": conversation, kind: {"conversation_id": conversation, **body}}), flush=True)
    emit("init", argv=args)
    step = 0
    try:
        for line in sys.stdin:
            message = json.loads(line)
            assert message["event"] == "user"
            text = message["message"]["content"]
            if text == "slow":
                import time
                time.sleep(60)
            emit("step_update", step_index=step + 1, state="ACTIVE", step_type="agent_response", text_delta="echo:")
            emit("step_update", step_index=step + 1, state="DONE", step_type="agent_response", text_delta=text + "\\n")
            emit("result", status="SUCCESS", response="echo:" + text + "\\n")
            step += 2
    except KeyboardInterrupt:
        emit("result", status="ERROR", error="interrupted", finished_reason="interrupted")
        sys.exit(1)
""")

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _script(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


@pytest.fixture(autouse=True)
def clear_session_name(monkeypatch):
    monkeypatch.delenv("CDX_SESSION_NAME", raising=False)


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.base_dir = tempfile.mkdtemp()

    def test_send_status_and_interrupt_reach_the_launcher(self):
        with remote_control.Endpoint(self.base_dir, "work", status_fn=lambda: {"mode": "local"}) as endpoint:
            self.assertEqual(remote_control.request(self.base_dir, "work", "status")["mode"], "local")
            self.assertTrue(remote_control.request(self.base_dir, "work", "send", "hello")["queued"])
            remote_control.request(self.base_dir, "work", "interrupt")
            self.assertEqual(endpoint.requests.get(timeout=2), {"op": "send", "text": "hello"})
            self.assertEqual(endpoint.requests.get(timeout=2), {"op": "interrupt"})
        self.assertFalse(os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))

    def test_a_request_without_the_secret_is_refused(self):
        with remote_control.Endpoint(self.base_dir, "work") as endpoint:
            with socket.create_connection(("127.0.0.1", endpoint.port), timeout=5) as conn:
                conn.sendall(b'{"op": "send", "text": "x", "secret": "guess"}\n')
                answer = json.loads(remote_control._read_line(conn))
            self.assertEqual(answer, {"ok": False, "error": "unauthorized"})
            self.assertTrue(endpoint.requests.empty())

    def test_secret_file_is_private_and_absent_from_events(self):
        with remote_control.Endpoint(self.base_dir, "work") as endpoint:
            path = remote_control.endpoint_file(self.base_dir, "work")
            if os.name != "nt":
                self.assertEqual(os.stat(path).st_mode & 0o077, 0)
                self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o077, 0)
            remote_control.EventLog(self.base_dir, "work").append("ready")
            with open(remote_control.events_file(self.base_dir, "work"), encoding="utf-8") as handle:
                self.assertNotIn(endpoint.secret, handle.read())

    def test_send_reads_the_message_from_stdin(self):
        out = []
        with remote_control.Endpoint(self.base_dir, "work") as endpoint:
            for flag in ("-", "--stdin"):
                ctx = {"service": {"base_dir": self.base_dir}, "out": out.append,
                       "prompt_stdin": io.StringIO("line one\n--not a flag\n")}
                self.assertEqual(remote_control.handle_send(["work", flag], ctx), 0)
                self.assertEqual(endpoint.requests.get(timeout=2),
                                 {"op": "send", "text": "line one\n--not a flag\n"})
            with self.assertRaises(CdxError):
                remote_control.handle_send(["work", "-"], {"service": {"base_dir": self.base_dir},
                                                           "out": out.append, "prompt_stdin": io.StringIO(" \n")})
            remote_control.handle_send(["work", "hello", "there"], {"service": {"base_dir": self.base_dir}, "out": out.append})
            self.assertEqual(endpoint.requests.get(timeout=2), {"op": "send", "text": "hello there"})
        self.assertEqual(out, ["Message queued for work.\n"] * 3)

    def test_send_carries_the_sender_with_text_and_json(self):
        out = []
        ctx = {"service": {"base_dir": self.base_dir}, "out": out.append}
        with remote_control.Endpoint(self.base_dir, "work") as endpoint:
            args = ["work", "--pid", str(os.getpid()), "--from", "web chat", "hello", "there", "--json"]
            self.assertEqual(remote_control.handle_send(args, ctx), 0)
            self.assertEqual(endpoint.requests.get(timeout=2),
                             {"op": "send", "text": "hello there", "from": "web chat"})
        result = json.loads("".join(out))
        self.assertTrue(result["queued"])
        self.assertNotIn("files", result)

    def test_send_carries_the_sender_with_stdin(self):
        with remote_control.Endpoint(self.base_dir, "work") as endpoint:
            for flag in ("-", "--stdin"):
                with self.subTest(flag=flag):
                    ctx = {"service": {"base_dir": self.base_dir}, "out": lambda _: None,
                           "prompt_stdin": io.StringIO("line one\n--not a flag\n")}
                    self.assertEqual(remote_control.handle_send(["work", "--from", "scheduler", flag], ctx), 0)
                    self.assertEqual(endpoint.requests.get(timeout=2),
                                     {"op": "send", "text": "line one\n--not a flag\n", "from": "scheduler"})

    def test_endpoint_file_carries_the_launch_pids(self):
        with remote_control.Endpoint(self.base_dir, "work", extra={"tui_pid": 5, "server_pid": 6}):
            with open(remote_control.endpoint_file(self.base_dir, "work"), encoding="utf-8") as handle:
                info = json.load(handle)
        self.assertEqual((info["tui_pid"], info["server_pid"], info["pid"]), (5, 6, os.getpid()))

    def test_concurrent_launches_keep_their_own_endpoints(self):
        from unittest import mock

        alive = {101, 202}
        first = remote_control.Endpoint(self.base_dir, "work", status_fn=lambda: {"who": "first"})
        second = remote_control.Endpoint(self.base_dir, "work", status_fn=lambda: {"who": "second"}, extra={"tui_pid": 7})
        first.pid, second.pid = 101, 202
        out = []
        ctx = {"service": {"base_dir": self.base_dir}, "out": out.append}
        with mock.patch.object(remote_control, "_process_is_running", side_effect=lambda pid: pid in alive):
            with first:
                with second:
                    self.assertEqual(remote_control.request(self.base_dir, "work", "status")["who"], "second")
                    self.assertEqual(remote_control.request(self.base_dir, "work", "status", pid=101)["who"], "first")
                    self.assertEqual(remote_control.request(self.base_dir, "work", "status", pid=7)["who"], "second")
                    remote_control.handle_send(["work", "--pid", "101", "hi"], ctx)
                    self.assertEqual(first.requests.get(timeout=2), {"op": "send", "text": "hi"})
                    self.assertTrue(second.requests.empty())
                # The pointer goes back to the launch that is still running.
                self.assertEqual(remote_control.request(self.base_dir, "work", "status")["who"], "first")
                with open(remote_control.endpoint_file(self.base_dir, "work"), encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle)["pid"], 101)
                self.assertFalse(os.path.exists(remote_control.endpoint_file(self.base_dir, "work", 202)))
                # A crashed newest launch leaves a stale pointer: the live one is still reached.
                remote_control._write_private(remote_control.endpoint_file(self.base_dir, "work"),
                                              json.dumps({"pid": 303, "port": 1, "secret": "x"}))
                self.assertEqual(remote_control.request(self.base_dir, "work", "status")["who"], "first")
            self.assertEqual(os.listdir(remote_control.state_dir(self.base_dir)), ["work.endpoint.json"])
        with self.assertRaises(CdxError):
            remote_control.request(self.base_dir, "work", "status", pid=101)
        with self.assertRaises(CdxError):
            remote_control.handle_send(["work", "--pid", "x", "hi"], ctx)

    def test_concurrent_launches_tag_their_events_and_keep_their_own_logs(self):
        from unittest import mock

        logs = {}
        for pid in (101, 202):
            with mock.patch("os.getpid", return_value=pid):
                logs[pid] = remote_control.EventLog(self.base_dir, "work")
        logs[101].append("ready")
        logs[202].append("ready")
        logs[101].append("ended", returncode=0)

        def read(path):
            with open(path, encoding="utf-8") as handle:
                return [(entry["event"], entry["pid"]) for entry in map(json.loads, handle)]

        self.assertEqual(read(remote_control.events_file(self.base_dir, "work")),
                         [("ready", 101), ("ready", 202), ("ended", 101)])
        self.assertEqual(read(remote_control.events_file(self.base_dir, "work", 101)), [("ready", 101), ("ended", 101)])
        self.assertEqual(read(remote_control.events_file(self.base_dir, "work", 202)), [("ready", 202)])
        # A later launch that reuses a pid starts its own log afresh.
        with mock.patch("os.getpid", return_value=101):
            remote_control.EventLog(self.base_dir, "work").append("ready")
        self.assertEqual(read(remote_control.events_file(self.base_dir, "work", 101)), [("ready", 101)])
        if os.name != "nt":
            self.assertEqual(os.stat(remote_control.events_file(self.base_dir, "work", 202)).st_mode & 0o077, 0)

    def test_send_to_a_session_without_endpoint_names_the_setting(self):
        with self.assertRaises(CdxError) as caught:
            remote_control.request(self.base_dir, "work", "send", "x")
        self.assertIn("--remote-control on", str(caught.exception))


@pytest.mark.parametrize(("session_name", "sender_args", "expected_sender"), [
    pytest.param("  review-\nagent  ", [], "review-agent", id="session"),
    pytest.param("review-agent", ["--from", "web chat"], "web chat", id="explicit"),
    pytest.param("review-agent", ["--from", ""], None, id="explicit-empty"),
    pytest.param(None, [], None, id="absent"),
    pytest.param(" \t\n", [], None, id="blank"),
])
def test_send_uses_session_name_as_default_sender(tmp_path, monkeypatch, session_name, sender_args, expected_sender):
    if session_name is not None:
        monkeypatch.setenv("CDX_SESSION_NAME", session_name)
    base_dir = str(tmp_path)
    ctx = {"service": {"base_dir": base_dir}, "out": lambda _: None}
    expected = {"op": "send", "text": "hello"}
    if expected_sender is not None:
        expected["from"] = expected_sender
    with remote_control.Endpoint(base_dir, "work") as endpoint:
        assert remote_control.handle_send(["work", *sender_args, "hello"], ctx) == 0
        assert endpoint.requests.get(timeout=2) == expected


@pytest.mark.parametrize("flag", ["-", "--stdin"])
def test_send_uses_session_name_with_stdin(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("CDX_SESSION_NAME", "review-agent")
    base_dir = str(tmp_path)
    ctx = {"service": {"base_dir": base_dir}, "out": lambda _: None, "prompt_stdin": io.StringIO("hello\n")}
    with remote_control.Endpoint(base_dir, "work") as endpoint:
        assert remote_control.handle_send(["work", flag], ctx) == 0
        assert endpoint.requests.get(timeout=2) == {"op": "send", "text": "hello\n", "from": "review-agent"}


@pytest.fixture
def attachment_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    scratch = tmp_path / "scratch"
    workspace.mkdir()
    scratch.mkdir()
    monkeypatch.setattr(send_uploads, "SYSTEM_TEMP_DIRS", ())
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(scratch))
    return workspace, scratch


@pytest.mark.parametrize("message_args", [("line one\nline two",), ("-",), ("--stdin",)])
def test_send_files_appends_stored_paths_and_preserves_sender(attachment_workspace, message_args):
    workspace, scratch = attachment_workspace
    cdx_home = scratch / "cdx"
    uploads = scratch / "uploads"
    (workspace / ".git").mkdir()
    cwd = workspace / "nested"
    cwd.mkdir()
    first = workspace / "an image (1).png"
    second = scratch / "second.txt"
    first.write_bytes(b"image bytes")
    second.write_bytes(b"second file")
    out = io.StringIO()
    options = {"env": {"CDX_HOME": str(cdx_home)}, "cwd": str(cwd), "stdout": out}
    assert main(["config", "send-uploads", "../../scratch/uploads", "--json"], options) == 0
    assert json.loads(out.getvalue())["send_upload_dir"] == str(uploads)

    text = "line one\nline two"
    if message_args[0] in ("-", "--stdin"):
        options["prompt_stdin"] = io.StringIO(text + "\n")
    send_out = io.StringIO()
    with remote_control.Endpoint(str(cdx_home), "work") as endpoint:
        args = ["send", "work", "--pid", str(os.getpid()), "--from", "web chat", "--file", "../" + first.name,
                "--file", str(second), *message_args, "--json"]
        assert main(args, {**options, "stdout": send_out}) == 0
        result = json.loads(send_out.getvalue())
        assert result["queued"] is True
        stored = [pathlib.Path(path) for path in result["files"]]
        assert len(stored) == 2
        for path, name, contents in zip(stored, ("an_image_1_.png", second.name), (b"image bytes", b"second file")):
            assert path.parent.parent == uploads
            assert time.strptime(path.parent.name, "%Y-%m-%d")
            assert path.name[32:] == "_" + name
            assert len(path.name[:32]) == 32 and all(ch in "0123456789abcdef" for ch in path.name[:32])
            assert path.read_bytes() == contents
        expected = "\n".join([text, *result["files"]])
        request = endpoint.requests.get(timeout=2)
        assert request == {"op": "send", "text": expected, "from": "web chat"}
        assert claude_channel.event(request["text"], request["from"])["params"] == {
            "content": "[web chat] " + expected, "meta": {"from": "web chat"},
        }


def test_send_files_uses_environment_overrides(attachment_workspace):
    workspace, scratch = attachment_workspace
    (workspace / "capture.png").write_bytes(b"image")
    cdx_home = scratch / "cdx"
    out = io.StringIO()
    options = {"env": {"CDX_HOME": str(cdx_home)}, "cwd": str(workspace), "stdout": out}
    assert main(["config", "send-uploads", "saved"], options) == 0
    options["env"]["CDX_SEND_UPLOAD_DIR"] = str(scratch / "override")
    options["env"]["CDX_SESSION_NAME"] = "review-agent"
    with remote_control.Endpoint(str(cdx_home), "work") as endpoint:
        assert main(["send", "work", "--file", "capture.png", "look"], options) == 0
        request = endpoint.requests.get(timeout=2)
        assert request["from"] == "review-agent"
        assert pathlib.Path(request["text"].splitlines()[1]).parent.parent == scratch / "override"
    assert not list((workspace / "saved").iterdir())


@pytest.mark.parametrize("kind, error", [
    ("unconfigured", "No send upload directory configured"),
    ("directory", "regular file"),
    ("oversized", "exceeds 20 MB"),
    ("outside", "outside the working tree and temporary directories"),
    ("missing", "cannot read attachment"),
    ("symlink", "without symlinks|symlinks are not allowed"),
    ("parent symlink", "without symlinks|symlinks are not allowed"),
    ("normalized symlink", "without symlinks|symlinks are not allowed"),
])
def test_send_files_refuses_unsafe_inputs_without_delivering(attachment_workspace, kind, error):
    workspace, scratch = attachment_workspace
    valid = workspace / "valid.txt"
    valid.write_text("valid", encoding="utf-8")
    source = workspace / "attachment"
    if kind == "directory":
        source.mkdir()
    elif kind == "oversized":
        with source.open("wb") as file:
            file.truncate(20_000_001)
    elif kind == "outside":
        (workspace.parent / "outside.txt").write_text("outside", encoding="utf-8")
        source = "../outside.txt"
    elif kind in ("symlink", "parent symlink", "normalized symlink"):
        try:
            if kind == "symlink":
                source.symlink_to(valid)
            elif kind == "parent symlink":
                source.symlink_to(scratch, target_is_directory=True)
                (scratch / "file.txt").write_text("in temp", encoding="utf-8")
                source /= "file.txt"
            else:
                sibling = workspace / "sibling"
                sibling.mkdir()
                source.symlink_to(sibling, target_is_directory=True)
                source = source / ".." / valid.name
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                pytest.skip("Creating symlinks requires Windows Developer Mode or elevated privileges")
            raise
    uploads = scratch / "uploads"
    cdx_home = scratch / "cdx"
    env = {"CDX_HOME": str(cdx_home)}
    if kind != "unconfigured":
        env["CDX_SEND_UPLOAD_DIR"] = str(uploads)
    with remote_control.Endpoint(str(cdx_home), "work") as endpoint:
        with pytest.raises(CdxError, match=error):
            main(["send", "work", "--file", "valid.txt", "--file", str(source), "look"],
                 {"env": env, "cwd": str(workspace)})
        assert endpoint.requests.empty()
    assert not list(uploads.glob("*/*"))


@pytest.mark.parametrize("tail", [(), ("--stdin",), ("capture.png",), ("capture.png", " ")])
def test_send_files_requires_a_file_and_message(tail):
    with pytest.raises(CdxError, match="Usage: cdx send|a message is required"):
        remote_control.handle_send(["work", "--file", *tail], {"service": {"base_dir": "."}})


class ClaudeSignalTests(unittest.TestCase):
    def test_idle_follows_the_hook_record_and_the_interrupt_marker(self):
        directory = tempfile.mkdtemp()
        transcript = _script(directory, "t.jsonl", '{"type":"user"}\n')
        self.assertTrue(remote_claude.tui_idle(None, transcript))
        self.assertTrue(remote_claude.tui_idle({"state": "done"}, transcript))
        self.assertFalse(remote_claude.tui_idle({"state": "working"}, transcript))
        with open(transcript, "a", encoding="utf-8") as handle:
            handle.write('{"type":"user","message":{"content":[{"text":"[Request interrupted by user]"}]}}\n')
        self.assertTrue(remote_claude.tui_idle({"state": "working"}, transcript))

    def test_stream_events_map_to_turn_states(self):
        self.assertEqual(remote_claude.map_stream_event(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}), ("assistant", {"text": "hi"}))
        self.assertEqual(remote_claude.map_stream_event({"type": "result", "subtype": "success", "result": "hi"}),
                         ("done", {"text": "hi"}))
        self.assertEqual(remote_claude.map_stream_event(
            {"type": "result", "subtype": "error_during_execution", "stop_reason": "interrupted"})[0], "interrupted")
        self.assertEqual(remote_claude.map_stream_event({"type": "result", "subtype": "error_max_turns"})[0], "failed")
        self.assertIsNone(remote_claude.map_stream_event({"type": "system", "subtype": "init"}))


class FakeKeys:
    """Press a key once `when()` turns true."""

    def __init__(self, when):
        self.when, self.done = when, False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def pressed(self):
        if not self.done and self.when():
            self.done = True
            return True
        return False


class ClaudeLoopTests(unittest.TestCase):
    def setUp(self):
        self.base_dir = tempfile.mkdtemp()
        self.dir = tempfile.mkdtemp()
        self.tui = _script(self.dir, "tui.py", FAKE_TUI)
        self.stream = _script(self.dir, "stream.py", FAKE_STREAM)
        self.tui_starts = []
        self.record = {"state": "working"}
        self.output = []

    def _events(self):
        try:
            with open(remote_control.events_file(self.base_dir, "work"), encoding="utf-8") as handle:
                return [json.loads(line) for line in handle]
        except OSError:
            return []

    def _run(self, exit_after=2, keys_when=None):
        def start_tui(resume):
            self.tui_starts.append(resume)
            # The second TUI (back from remote mode) exits on its own: the operator quit.
            mode = "exit" if len(self.tui_starts) >= exit_after else "run"
            return subprocess.Popen([sys.executable, self.tui, mode])

        result = {}

        def target():
            adapter = remote_claude.ClaudeAdapter(
                "conv-1", self.dir, lambda resumed: [sys.executable, self.stream, str(resumed)], lambda: self.record)
            result["code"] = remote_claude.run_loop(
                base_dir=self.base_dir, name="work", adapter=adapter,
                start_tui=start_tui, remote_options={}, out=self.output.append,
                keys=FakeKeys(keys_when or (lambda: any(e["event"] == "done" for e in self._events()))),
            )

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, result

    def _wait(self, predicate, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if predicate():
                return True
            time.sleep(0.1)
        self.fail(f"timed out; events={self._events()}")

    def test_a_message_waits_for_an_idle_turn_runs_remotely_then_returns_to_the_tui(self):
        thread, result = self._run()
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "ping")
        self._wait(lambda: any(e["event"] == "queued" for e in self._events()))
        time.sleep(0.6)
        self.assertNotIn("working", [e["event"] for e in self._events()], "a busy TUI turn is never cut")
        self.record = {"state": "done"}
        thread.join(30)
        self.assertEqual(result.get("code"), 0)
        events = [e["event"] for e in self._events()]
        self.assertEqual(events[:3], ["ready", "queued", "working"])
        self.assertIn("done", events)
        self.assertEqual(self.tui_starts, [False, True], "the TUI comes back with --resume")
        replies = [e.get("text") for e in self._events() if e["event"] == "assistant"]
        self.assertEqual(replies, ["echo:ping"])
        self.assertTrue(any("› ping" in line for line in self.output))

    def test_the_tui_comes_back_after_a_remote_turn_without_a_key_press(self):
        # 2026-11-13: the terminal stayed on the stream view after an HQ message
        # until the operator pressed a key in it.
        self.record = {"state": "done"}
        thread, result = self._run(keys_when=lambda: False)
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "ping")
        thread.join(30)
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(len(self.tui_starts), 2)
        self.assertTrue(self.tui_starts[1], "the TUI comes back on the conversation")

    def test_messages_sent_during_a_turn_still_return_to_the_tui(self):
        # 2026-11-13: two messages sent mid-turn were folded into one result, the
        # turn counter never reached zero and the session never left remote mode.
        self.stream = _script(self.dir, "merging.py", FAKE_MERGING_STREAM)
        thread, result = self._run()
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        for text in ("one", "two", "three"):
            remote_control.request(self.base_dir, "work", "send", text)
        self._wait(lambda: sum(e["event"] == "queued" for e in self._events()) == 3)
        self.record = {"state": "done"}
        thread.join(30)
        self.assertEqual(result.get("code"), 0, "the key press returns to the TUI")
        replies = [e.get("text") for e in self._events() if e["event"] == "assistant"]
        self.assertEqual(replies, ["echo:one", "echo:two", "echo:three"], "one message per turn, as in Happy")

    def test_the_tui_exiting_without_messages_ends_the_launch(self):
        thread, result = self._run(exit_after=1)
        thread.join(15)
        self.assertEqual(result.get("code"), 0)
        self.assertEqual([e["event"] for e in self._events()], ["ready", "ended"])


class ClaudeInterruptTests(unittest.TestCase):
    setUp = ClaudeLoopTests.setUp
    _events = ClaudeLoopTests._events
    _run = ClaudeLoopTests._run
    _wait = ClaudeLoopTests._wait

    def test_interrupt_stops_the_stream_and_resumes_the_same_conversation(self):
        self.record = {"state": "done"}
        self.stream = _script(self.dir, "slow.py", FAKE_STREAM.replace(
            'text = message["message"]["content"]',
            'text = message["message"]["content"]\n    if text == "slow":\n        import time; time.sleep(60)'))
        thread, result = self._run(keys_when=lambda: False)
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "slow")
        self._wait(lambda: any(e["event"] == "working" for e in self._events()))
        remote_control.request(self.base_dir, "work", "interrupt")
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        events = [e["event"] for e in self._events()]
        self.assertIn("interrupt_requested", events)
        self.assertIn("interrupted", events)
        self.assertNotIn("failed", events)
        self.assertEqual(self.tui_starts, [False, True])


def _agy_index(auth_home, rows):
    """A conversation_summaries.db with agy 1.5.8's columns that the adapter reads."""
    import sqlite3

    path = remote_antigravity.summaries_path(auth_home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text PRIMARY KEY, "
                           "last_modified_time datetime NOT NULL, workspace_uris text NOT NULL, "
                           "status text NOT NULL DEFAULT '', not_fully_idle numeric NOT NULL DEFAULT false)")
        connection.executemany("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?)", rows)


class AntigravitySignalTests(unittest.TestCase):
    def test_recorded_stream_maps_to_turn_states(self):
        adapter = remote_antigravity.AntigravityAdapter("/nowhere", "/work/project", "agy", [])
        with open(os.path.join(FIXTURES, "antigravity_stream_json.jsonl"), encoding="utf-8") as handle:
            mapped = [m for m in (adapter.map_event(json.loads(line)) for line in handle) if m]
        self.assertEqual(mapped, [
            ("assistant", {"text": "OK"}), ("done", {"text": "OK"}),
            ("assistant", {"text": "KIWI7"}), ("done", {"text": "KIWI7"}),
            ("interrupted", {}),
        ])
        self.assertEqual(adapter.conversation_id, "181c9c61-e8d6-40e1-b37a-71da1ca669f9", "the first id sticks")
        self.assertEqual(adapter.map_event({"event": "result", "result": {"status": "ERROR", "error": "quota",
                                                                           "finished_reason": "error"}}),
                         ("failed", {"reason": "error", "text": "quota"}))

    def test_the_tui_conversation_is_the_newest_in_its_directory_since_launch(self):
        from datetime import datetime, timezone

        home, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        adapter = remote_antigravity.AntigravityAdapter(home, work, "agy", ["--sandbox"],
                                                        since=datetime(2026, 11, 13, 10, 0, tzinfo=timezone.utc))
        self.assertIsNone(adapter.discover(), "no index yet: agy has not written a conversation")
        self.assertTrue(adapter.tui_idle())
        self.assertEqual(adapter.argv(), ["agy", "--sandbox", "--input-format", "stream-json",
                                          "--output-format", "stream-json", "-p="])
        uri = json.dumps([pathlib.Path(work).as_uri()])
        _agy_index(home, [
            ("older", "2026-11-13 09:59:59.9+00:00", uri, remote_antigravity.IDLE_STATUS, 0),
            ("elsewhere", "2026-11-13 10:05:00.1+00:00", json.dumps(["file:///other"]), "", 0),
            ("mine", "2026-11-13 10:01:00.5+00:00", uri, "CASCADE_RUN_STATUS_RUNNING", 0),
        ])
        self.assertEqual(adapter.discover(), "mine")
        self.assertFalse(adapter.tui_idle(), "a running turn is never cut")
        _agy_index(home, [("mine", "2026-11-13 10:02:00+00:00", uri, remote_antigravity.IDLE_STATUS, 1)])
        self.assertFalse(adapter.tui_idle(), "not fully idle yet")
        _agy_index(home, [("mine", "2026-11-13 10:02:00+00:00", uri, remote_antigravity.IDLE_STATUS, 0)])
        self.assertTrue(adapter.tui_idle())
        self.assertEqual(adapter.argv()[:4], ["agy", "--sandbox", "--conversation", "mine"])


class AntigravityLoopTests(ClaudeLoopTests):
    def test_messages_sent_during_a_turn_still_return_to_the_tui(self):
        self.skipTest("Claude stream-json behaviour")

    """The same switch loop with the Antigravity adapter and a fake agy."""

    def setUp(self):
        super().setUp()
        self.stream = _script(self.dir, "agy.py", FAKE_AGY_STREAM)
        self.adapter = remote_antigravity.AntigravityAdapter(self.dir, self.dir, sys.executable, [self.stream])

    def _run(self, exit_after=2, keys_when=None):
        def start_tui(resume):
            self.tui_starts.append(self.adapter.conversation_id if resume else None)
            mode = "exit" if len(self.tui_starts) >= exit_after else "run"
            return subprocess.Popen([sys.executable, self.tui, mode])

        result = {}

        def target():
            result["code"] = remote_claude.run_loop(
                base_dir=self.base_dir, name="work", adapter=self.adapter, start_tui=start_tui,
                remote_options={}, out=self.output.append,
                keys=FakeKeys(keys_when or (lambda: any(e["event"] == "done" for e in self._events()))),
            )

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, result

    def test_a_message_waits_for_an_idle_turn_runs_remotely_then_returns_to_the_tui(self):
        uri = json.dumps([pathlib.Path(self.dir).as_uri()])
        stamp = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(time.time() + 5))
        _agy_index(self.dir, [("agy-tui", stamp, uri, "CASCADE_RUN_STATUS_RUNNING", 0)])
        thread, result = self._run()
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "ping")
        self._wait(lambda: any(e["event"] == "queued" for e in self._events()))
        time.sleep(0.6)
        self.assertNotIn("working", [e["event"] for e in self._events()], "a busy TUI turn is never cut")
        _agy_index(self.dir, [("agy-tui", stamp, uri, remote_antigravity.IDLE_STATUS, 0)])
        thread.join(30)
        self.assertEqual(result.get("code"), 0)
        events = self._events()
        self.assertEqual([e["event"] for e in events][:3], ["ready", "queued", "working"])
        self.assertEqual([e.get("text") for e in events if e["event"] == "assistant"], ["echo:ping"])
        self.assertEqual(self.tui_starts, [None, "agy-tui"], "the TUI comes back on the same conversation")

    def test_a_message_to_a_fresh_tui_names_the_conversation_from_the_run(self):
        thread, result = self._run()
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "ping")
        thread.join(30)
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(self.tui_starts, [None, "agy-new"])

    @unittest.skipIf(os.name == "nt", "SIGINT delivery to a child differs on Windows")
    def test_an_interrupt_ends_the_turn_and_the_next_message_reaches_a_new_run(self):
        thread, result = self._run(keys_when=lambda: [e["event"] for e in self._events()].count("done") == 1)
        self._wait(lambda: os.path.exists(remote_control.endpoint_file(self.base_dir, "work")))
        remote_control.request(self.base_dir, "work", "send", "slow")
        self._wait(lambda: any(e["event"] == "working" for e in self._events()))
        time.sleep(1)
        remote_control.request(self.base_dir, "work", "interrupt")
        self._wait(lambda: any(e["event"] == "interrupted" for e in self._events()))
        remote_control.request(self.base_dir, "work", "send", "again")
        thread.join(30)
        self.assertEqual(result.get("code"), 0)
        events = [e["event"] for e in self._events()]
        self.assertNotIn("failed", events)
        self.assertEqual([e.get("text") for e in self._events() if e["event"] == "assistant"], ["echo:again"])
        with open(remote_control.remote_err_file(self.base_dir, "work", os.getpid()), encoding="utf-8") as handle:
            self.assertIn("--conversation agy-new", handle.readline(), "the new run continues the conversation")


SIGNAL_LAUNCHER = textwrap.dedent("""
    import os, subprocess, sys
    sys.path.insert(0, sys.argv[1])
    from src import remote_claude, remote_codex
    provider, base_dir, tui, child_pids, fake = sys.argv[2:]

    class Keys:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def pressed(self):
            return False

    def spawn(*_):
        child = subprocess.Popen([sys.executable, tui, "run"])
        with open(child_pids, "a", encoding="utf-8") as handle:
            handle.write(f"{child.pid}\\n")
        return child

    if provider == "claude":
        adapter = remote_claude.ClaudeAdapter("conv-1", base_dir, lambda resumed: [sys.executable, fake],
                                              lambda: {"state": "working"})
        code = remote_claude.run_loop(base_dir=base_dir, name="work", adapter=adapter, start_tui=spawn,
                                      remote_options={}, out=lambda text: None, keys=Keys())
    else:
        code = remote_codex.run(base_dir=base_dir, name="work", cwd=base_dir, codex_command=fake,
                                server_env=None, start_tui=spawn)
    sys.exit(code)
""")

FAKE_APP_SERVER = textwrap.dedent("""\
    #!/usr/bin/env python3
    import socket, sys, time
    # Stands in for `codex app-server --listen ws://127.0.0.1:PORT`: accepts and idles.
    port = int(sys.argv[sys.argv.index("--listen") + 1].rsplit(":", 1)[1])
    server = socket.create_server(("127.0.0.1", port))
    while True:
        time.sleep(0.1)
""")


@unittest.skipIf(os.name == "nt", "closing the hosting terminal is a POSIX signal (SIGHUP/SIGTERM)")
class LauncherSignalTests(unittest.TestCase):
    def _launch_and_signal(self, provider, sig):
        import signal

        base_dir, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        tui = _script(work, "tui.py", FAKE_TUI)
        child_pids = os.path.join(work, "children")
        fake = _script(work, "app-server", FAKE_APP_SERVER)
        os.chmod(fake, 0o755)
        launcher = _script(work, "launcher.py", SIGNAL_LAUNCHER)
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # This test process is the other live launch the pointer must return to.
        with remote_control.Endpoint(base_dir, "work"):
            proc = subprocess.Popen([sys.executable, launcher, repo, provider, base_dir, tui, child_pids, fake])
            try:
                own = remote_control.endpoint_file(base_dir, "work", proc.pid)
                end = time.time() + 20
                while not (os.path.exists(own) and os.path.exists(child_pids)) and time.time() < end:
                    time.sleep(0.1)
                with open(remote_control.endpoint_file(base_dir, "work"), encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle)["pid"], proc.pid, "the new launch owns the pointer")
                proc.send_signal(sig)
                self.assertEqual(proc.wait(30), 128 + sig)
            finally:
                if proc.poll() is None:
                    proc.kill()
            self.assertFalse(os.path.exists(own))
            self.assertFalse(any(path.endswith((".codex-token", ".tmp")) for path in os.listdir(remote_control.state_dir(base_dir))))
            with open(remote_control.endpoint_file(base_dir, "work"), encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["pid"], os.getpid(), "the pointer goes back to the live launch")
        with open(remote_control.events_file(base_dir, "work", proc.pid), encoding="utf-8") as handle:
            last = json.loads(handle.readlines()[-1])
        self.assertEqual((last["event"], last["pid"], last["signal"], last["returncode"]),
                         ("ended", proc.pid, signal.Signals(sig).name, 128 + sig))
        with open(child_pids, encoding="utf-8") as handle:
            for pid in map(int, handle.read().split()):
                with self.assertRaises(ProcessLookupError, msg="the launch's TUI is stopped"):
                    os.kill(pid, 0)

    def test_claude_launch_cleans_up_on_hangup_and_terminate(self):
        import signal

        for sig in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(sig=sig):
                self._launch_and_signal("claude", sig)

    def test_codex_launch_cleans_up_on_hangup(self):
        import signal

        self._launch_and_signal("codex", signal.SIGHUP)


class CodexMappingTests(unittest.TestCase):
    def test_notifications_map_to_turn_states_and_text(self):
        buffers = {}
        self.assertEqual(remote_codex.map_notification(
            {"method": "turn/started", "params": {"turn": {"id": "t1"}}}, buffers), ("working", {"turn_id": "t1"}))
        self.assertIsNone(remote_codex.map_notification(
            {"method": "item/agentMessage/delta", "params": {"itemId": "i1", "delta": "PAP"}}, buffers))
        remote_codex.map_notification({"method": "item/agentMessage/delta", "params": {"itemId": "i1", "delta": "AYE"}}, buffers)
        self.assertEqual(remote_codex.map_notification(
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "i1"}}}, buffers),
            ("assistant", {"text": "PAPAYE"}))
        self.assertEqual(remote_codex.map_notification(
            {"method": "turn/completed", "params": {"turn": {"id": "t1", "status": "interrupted"}}}, buffers)[0], "interrupted")
        self.assertEqual(remote_codex.map_notification(
            {"method": "turn/completed", "params": {"turn": {"id": "t1", "status": "failed", "error": {"message": "x"}}}},
            buffers), ("failed", {"turn_id": "t1", "reason": "x"}))
        self.assertEqual(remote_codex.map_notification(
            {"method": "item/commandExecution/requestApproval", "params": {}}, buffers)[0], "permission")

    def test_tui_args_attach_with_a_token_from_the_environment(self):
        args = remote_codex.tui_args(["--cd", "/w"], 4242)
        self.assertEqual(args[-4:], ["--remote", "ws://127.0.0.1:4242", "--remote-auth-token-env", remote_codex.TOKEN_ENV])
        self.assertIn("capability-token", remote_codex.server_argv("codex", 4242, "/t"))


class CodexDialogueTests(unittest.TestCase):
    def test_client_initializes_resumes_sends_and_interrupts(self):
        import queue
        from unittest import mock

        messages, calls = queue.Queue(), []
        log = mock.Mock()

        def send(raw):
            request = json.loads(raw)
            calls.append(request)
            method = request["method"]
            if "id" not in request:
                return
            result = {}
            if method == "thread/loaded/list":
                result = {"data": ["fake-thread"]}
            elif method == "thread/resume":
                result = {"thread": {"id": "fake-thread", "cwd": "/work"}}
            elif method == "turn/start":
                messages.put(json.dumps({"method": "turn/started", "params": {"turn": {"id": "fake-turn"}}}))
                messages.put(json.dumps({"method": "item/completed", "params": {
                    "item": {"id": "fake-item", "type": "agentMessage", "text": "fake reply"}}}))
            elif method == "turn/interrupt":
                messages.put(json.dumps({"method": "turn/completed", "params": {
                    "turn": {"id": "fake-turn", "status": "interrupted"}}}))
            messages.put(json.dumps({"id": request["id"], "result": result}))

        def receive():
            value = messages.get(timeout=5)
            if value is None:
                raise ws_client.WebSocketClosed("fake closed")
            return value

        with mock.patch.object(remote_codex, "WebSocket") as transport:
            transport.return_value.send_text.side_effect = send
            transport.return_value.recv_text.side_effect = receive
            transport.return_value.close.side_effect = lambda: messages.put(None)
            client = remote_codex.Client(4242, "fake-capability", log)
            try:
                client.send("fake prompt", "/work", sender="review-agent")
                client.interrupt()
                deadline = time.monotonic() + 5
                while not any(c.args[0] == "interrupted" for c in log.append.call_args_list):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            finally:
                client.close()
        self.assertEqual([c["method"] for c in calls], [
            "initialize", "initialized", "thread/loaded/list", "thread/resume", "turn/start", "turn/interrupt"])
        self.assertEqual(calls[-2]["params"], {
            "threadId": "fake-thread", "input": [{"type": "text", "text": "[review-agent] fake prompt"}]})
        self.assertEqual(calls[-1]["params"], {"threadId": "fake-thread", "turnId": "fake-turn"})
        self.assertEqual([c.args[0] for c in log.append.call_args_list],
                         ["queued", "working", "assistant", "interrupted"])
        self.assertEqual(log.append.call_args_list[0].kwargs,
                         {"source": "remote", "prompt": "fake prompt", "from": "review-agent"})
        self.assertEqual(log.append.call_args_list[2].kwargs["text"], "fake reply")


def _ws_echo_server():
    """A one-connection WebSocket server that checks the bearer token and echoes one message."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    seen = {}

    def serve():
        conn, _ = server.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        text = head.decode()
        seen["auth"] = "Authorization: Bearer tok" in text
        key = [line.split(": ", 1)[1] for line in text.split("\r\n") if line.lower().startswith("sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1((key + ws_client._GUID).encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        first, second = conn.recv(2)
        size = second & 0x7F
        if size == 126:
            size = struct.unpack("!H", conn.recv(2))[0]
        mask = conn.recv(4)
        payload = b""
        while len(payload) < size:
            payload += conn.recv(size - len(payload))
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        conn.sendall(bytes([0x89, 0]))  # a ping the client must answer transparently
        reply = b"echo:" + payload
        conn.sendall(bytes([0x81, 126]) + struct.pack("!H", len(reply)) + reply if len(reply) > 125
                     else bytes([0x81, len(reply)]) + reply)
        conn.recv(64)
        conn.close()
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1], seen


class WebSocketClientTests(unittest.TestCase):
    def test_roundtrip_with_bearer_token_ping_and_long_payload(self):
        port, seen = _ws_echo_server()
        ws = ws_client.WebSocket("127.0.0.1", port, headers={"Authorization": "Bearer tok"})
        message = json.dumps({"id": 1, "text": "x" * 300})
        ws.send_text(message)
        self.assertEqual(ws.recv_text(), "echo:" + message)
        ws.close()
        self.assertTrue(seen["auth"])


if __name__ == "__main__":
    unittest.main()


class AntigravityLaunchTests(unittest.TestCase):
    """provider_runtime hands an opted-in Antigravity launch to the switch loop."""

    def _session(self, home, remote=True):
        return {"name": "agy-demo", "provider": "antigravity", "authHome": home,
                "launch": {"remote_control": remote, "permission": "review"}}

    def test_only_an_opted_in_terminal_launch_is_taken_over(self):
        from unittest import mock

        from src import provider_runtime

        home, base = tempfile.mkdtemp(), tempfile.mkdtemp()
        with mock.patch.object(provider_runtime, "_stream_is_tty", return_value=True):
            plan = provider_runtime._remote_antigravity_plan(self._session(home), "launch", home, {}, base)
            self.assertIsNone(provider_runtime._remote_antigravity_plan(self._session(home, False), "launch", home, {}, base))
            self.assertIsNone(provider_runtime._remote_antigravity_plan(self._session(home), "login", home, {}, base))
        self.assertTrue(plan["command"].endswith("agy") or plan["command"] == "agy")
        self.assertEqual(plan["args"], ["--sandbox"])
        self.assertEqual(plan["options"]["cwd"], home)
        self.assertEqual(plan["options"]["env"]["HOME"], home)

    def test_the_tui_returns_on_the_conversation_the_loop_found(self):
        from unittest import mock

        from src import provider_runtime

        home, base = tempfile.mkdtemp(), tempfile.mkdtemp()
        spawned, seen = [], {}

        def fake_loop(**kwargs):
            adapter = kwargs["adapter"]
            seen["adapter"] = adapter
            kwargs["start_tui"](False)
            adapter.conversation_id = "conv-agy"
            kwargs["start_tui"](True)
            return 0

        with mock.patch.object(provider_runtime, "_stream_is_tty", return_value=True), \
                mock.patch.object(remote_claude, "run_loop", side_effect=fake_loop), \
                mock.patch.dict(os.environ, {"CDX_SCRIPT_ARGS": "", "CDX_SCRIPT_BIN": "script"}):
            provider_runtime._run_interactive_provider_process(
                self._session(home), "launch", spawn=lambda argv, **options: spawned.append(argv) or mock.Mock(pid=1),
                cwd=home, remote_base_dir=base)
        self.assertIsInstance(seen["adapter"], remote_antigravity.AntigravityAdapter)
        self.assertNotIn("--conversation", " ".join(spawned[0]))
        self.assertIn("--conversation conv-agy", " ".join(spawned[1]))


class KeyWatcherTests(unittest.TestCase):
    def test_terminal_replies_are_not_keypresses(self):
        # Focus-in plus a colour-scheme report, as the HQ terminal sent on 2026-11-13.
        self.assertFalse(remote_claude.typed(b"\x1b[I\x1b[?997;1n"))
        self.assertFalse(remote_claude.typed(b"\x1b[O\x1b[12;40R"))
        self.assertFalse(remote_claude.typed(b"\x1b]11;rgb:1414/1414/1414\x1b\\"))
        self.assertFalse(remote_claude.typed(b"\x1b]10;rgb:eeee/eeee/eeee\x07"))
        self.assertFalse(remote_claude.typed(b""))

    def test_real_keys_still_return_to_the_terminal(self):
        self.assertTrue(remote_claude.typed(b"a"))
        self.assertTrue(remote_claude.typed(b"\r"))
        self.assertTrue(remote_claude.typed(b"\x1b"))
        self.assertTrue(remote_claude.typed(b"\x1b[Ix"))


class ClaudeChannelTests(unittest.TestCase):
    """2026-11-13: messages enter the live TUI through a channel; nothing stops it."""

    LINES = [
        json.dumps({"type": "user", "message": {"role": "user", "content": "typed at the keyboard"}}),
        json.dumps({"type": "user", "isMeta": True, "origin": {"kind": "channel", "server": "cdx"},
                    "message": {"role": "user", "content": "<channel source=\"cdx\">\nping\n</channel>"}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "pong"}]}}),
        json.dumps({"type": "system", "subtype": "turn_duration"}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "keyboard turn"}]}}),
    ]

    def test_channel_turns_become_events_and_keyboard_turns_do_not(self):
        events = remote_claude.channel_events(self.LINES, {})
        self.assertEqual(events, [("working", {"prompt": "ping"}), ("assistant", {"text": "pong"}), ("done", {})])

    def test_typed_and_background_turns_reach_the_remote_chat(self):
        lines = [
            json.dumps({"type": "user", "origin": {"kind": "human"}, "message": {"content": "typed here"}}),
            json.dumps({"type": "user", "origin": {"kind": "human"}, "isMeta": True, "message": {"content": [{"type": "text", "text": "[Image]"}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "answer"}]}}),
            json.dumps({"type": "system", "subtype": "turn_duration"}),
            json.dumps({"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "<task-notification>done</task-notification>"}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "the job finished"}]}}),
            json.dumps({"type": "system", "subtype": "turn_duration"}),
        ]
        self.assertEqual(remote_claude.channel_events(lines, {}), [
            ("working", {"prompt": "typed here"}), ("assistant", {"text": "answer"}), ("done", {}),
            ("working", {"background": True}), ("assistant", {"text": "the job finished"}), ("done", {})])
        # A notification inside a running turn opens nothing new.
        state = {"turn": True}
        self.assertEqual(remote_claude.channel_events(lines[4:6], state), [("assistant", {"text": "the job finished"})])

    def test_event_preserves_messages_without_a_sender(self):
        for sender in (None, "", " \n\t", 10):
            with self.subTest(sender=sender):
                self.assertEqual(claude_channel.event("hello", sender)["params"], {"content": "hello"})

    def test_event_sanitizes_and_limits_the_sender(self):
        label = "web\u00a0chat " + "é" * 55
        sender = " \x00web\r\n\u00a0chat\x1b\x85\u2028 " + "é" * 60
        self.assertEqual(claude_channel.event("hello\nworld", sender)["params"],
                         {"content": f"[{label}] hello\nworld", "meta": {"from": label}})

    def test_the_server_answers_initialize_and_forwards_inbox_lines(self):
        inbox = os.path.join(tempfile.mkdtemp(), "inbox")
        open(inbox, "w").close()
        server = subprocess.Popen([sys.executable, claude_channel.__file__], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, env={**os.environ, claude_channel.INBOX_ENV: inbox})
        self.addCleanup(server.kill)
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                       "params": {"protocolVersion": "2025-06-18"}}) + "\n")
        server.stdin.flush()
        init = json.loads(server.stdout.readline())
        self.assertIn("claude/channel", init["result"]["capabilities"]["experimental"])
        self.assertEqual(init["result"]["serverInfo"]["name"], "cdx")
        with open(inbox, "a") as handle:
            handle.write(json.dumps({"text": "hello"}) + "\n")
        self.assertEqual(json.loads(server.stdout.readline()),
                         {"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {"content": "hello"}})
        with open(inbox, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"text": "hello again", "from": "web\u2028 chat"}, ensure_ascii=False) + "\n")
        self.assertEqual(json.loads(server.stdout.readline()), {
            "jsonrpc": "2.0", "method": "notifications/claude/channel",
            "params": {"content": "[web chat] hello again", "meta": {"from": "web chat"}}})

    def test_the_loop_keeps_one_tui_and_logs_the_channel_turn(self):
        base_dir, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        transcript, inbox = os.path.join(work, "t.jsonl"), os.path.join(work, "inbox")
        adapter = type("Adapter", (), {"conversation_id": "conv-1", "_transcript": lambda self: transcript})()
        starts, result = [], {}

        def start_tui(resume):
            starts.append(resume)
            return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

        def target():
            result["code"] = remote_claude.run_channel_loop(
                base_dir=base_dir, name="work", adapter=adapter, start_tui=start_tui, inbox=inbox)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        deadline = time.time() + 30
        while not os.path.exists(remote_control.endpoint_file(base_dir, "work")) and time.time() < deadline:
            time.sleep(0.1)
        remote_control.request(base_dir, "work", "send", "ping")
        remote_control.request(base_dir, "work", "send", "review", sender="review-\nagent\x00")
        # The loop opens the inbox before writing its line: under load the file exists empty.
        complete = lambda: os.path.exists(inbox) and pathlib.Path(inbox).read_text(encoding="utf-8").count("\n") == 2
        while not complete() and time.time() < deadline:
            time.sleep(0.1)
        with open(inbox, encoding="utf-8") as handle:
            self.assertEqual([json.loads(line) for line in handle],
                             [{"text": "ping"}, {"text": "review", "from": "review-agent"}])
        with open(transcript, "a") as handle:
            handle.write("\n".join(self.LINES[1:5]) + "\n")
        log = remote_control.events_file(base_dir, "work")
        def read():
            return [json.loads(line) for line in pathlib.Path(log).read_text(encoding="utf-8").splitlines()]

        while not any(row["event"] == "done" for row in read()) and time.time() < deadline:
            time.sleep(0.1)
        events = read()
        self.assertEqual([row["event"] for row in events], ["ready", "queued", "queued", "working", "assistant", "done"])
        self.assertEqual(events[1]["prompt"], "ping")
        self.assertNotIn("from", events[1])
        self.assertEqual((events[2]["prompt"], events[2]["from"]), ("review", "review-agent"))
        self.assertEqual(starts, [False], "one TUI for the whole launch")

    def test_channel_interrupt_sends_escape_and_cleans_up_the_endpoint(self):
        from unittest import mock

        base_dir, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        adapter = type("Adapter", (), {"conversation_id": "fake-channel", "_transcript": lambda self: None})()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        result = {}

        def target():
            result["code"] = remote_claude.run_channel_loop(
                base_dir=base_dir, name="work", adapter=adapter, start_tui=lambda resume: child,
                inbox=os.path.join(work, "inbox"), pane="fake-pane")

        with mock.patch.object(remote_claude, "confirm_dev_channel"), mock.patch.object(remote_claude, "_tmux") as tmux:
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not os.path.exists(remote_control.endpoint_file(base_dir, "work")):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                remote_control.request(base_dir, "work", "interrupt")
                while not tmux.called:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                tmux.assert_called_once_with("send-keys", "-t", "fake-pane", "Escape")
            finally:
                child.terminate()
                child.wait(timeout=5)
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), child.returncode)
        self.assertFalse(os.path.exists(remote_control.endpoint_file(base_dir, "work")))
