"""CLI and wire contracts for the local polling server."""

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from src import cli, local_server
from src.agent_state import record
from src.local_client import FALLBACK, request, supported
from src.provider_background import BACKGROUND_PATH_PROVIDER
from src.remote_control import Endpoint
from src.run_registry import RunRegistry
from src.session_service import create_session_service
from src.session_store import create_session_store

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "cdx"
FALLBACK_RESULT = {"returncode": 2, "stdout": "", "stderr": FALLBACK + "\n"}

pytestmark = pytest.mark.skipif(not supported(), reason="Unix domain sockets required")


def _exchange(conn, payload):
    conn.sendall((json.dumps(payload) + "\n").encode())
    with conn.makefile("rb") as stream:
        return json.loads(stream.readline())


def _wire(path, argv, **payload):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(15)
        conn.connect(str(path))
        return _exchange(conn, {"argv": argv, **payload})


@pytest.fixture
def home(monkeypatch, tmp_path):
    # sockaddr_un is limited to 104 bytes on macOS, including the terminator.
    with tempfile.TemporaryDirectory(prefix="cdx-", dir="/tmp") as directory:
        path = Path(directory)
        monkeypatch.setenv("CDX_HOME", str(path))
        monkeypatch.setenv("CDX_DISABLE_UPDATE_CHECK", "1")
        monkeypatch.setenv("CDX_NO_HINTS", "1")
        monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.chdir(tmp_path)
        yield path


def _invoke(*argv, script=SCRIPT, stdin=b"", env=None, cwd=None):
    return subprocess.run(
        [sys.executable, str(script), *argv], input=stdin, capture_output=True,
        env=env, cwd=cwd, timeout=15, check=False,
    )


@contextmanager
def _server(path, script=SCRIPT, env=None):
    with subprocess.Popen(
        [sys.executable, str(script), "serve"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    if _wire(path, ["--version"])["returncode"] == 0:
                        break
                except (FileNotFoundError, ConnectionRefusedError):
                    time.sleep(0.01)
            else:
                pytest.fail(f"cdx serve did not become ready (exit {process.poll()})")
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            assert process.returncode == 0, (stdout, stderr)


@pytest.fixture
def polling(home):
    store = create_session_store(home)
    service = create_session_service({"store": store})
    session = service["create_session"]("work", "claude")
    auth_home = Path(session["authHome"])
    transcript = auth_home / ".claude" / "projects" / "example" / "example.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes((ROOT / "test" / "fixtures" / "conversation" / "claude.jsonl").read_bytes())
    store["update_session"]("work", lambda row: {**row, "enabled": False, "conversation": {"id": "example"}})
    cwd = str(Path.cwd())
    record({"service": service}, "work", {"session_id": "example"}, "userpromptsubmit", None, cwd, {})
    service["record_launch_history"]("work", {"status": "success", "cwd": cwd})
    output = home / "output.jsonl"
    output.write_text("first\nsecond\n", encoding="utf-8")
    registry = RunRegistry(home)
    registry.start("fixture-run", kind="assistant", session="work", provider="claude", model=None,
                   cwd=cwd, artifacts={"stdout_path": str(output)})
    registry.finish("fixture-run", status="succeeded")
    path = home / "state" / "serve.sock"
    with Endpoint(home, "work", status_fn=lambda: {"state": "waiting"}), _server(path):
        yield path


@pytest.mark.parametrize("argv", [
    ["status", "--json"], ["status", "--cached"],
    ["agents", "--json"], ["configs", "--json"], ["conversation", "work", "--json"],
    ["history", "work", "--cwd", ".", "--json"], ["send", "work", "--status", "--json"],
    ["runs", "--json"], ["run-status", "fixture-run", "--json"],
    ["run-tail", "fixture-run", "--lines", "1", "--json"], ["list", "--json"], ["ls"], [],
    ["conversation", "missing", "--json"], ["run-tail", "missing", "--json"], ["configs", "--wrong"],
], ids=[
    "status-json", "status-text", "agents", "configs", "conversation", "history", "send-status",
    "runs", "run-status", "run-tail", "list-json", "ls", "list-default", "json-error", "stdout-error", "text-error",
])
def test_served_output_matches_cli_process(polling, argv):
    expected = _invoke(*argv)
    actual = _wire(polling, argv)
    assert (actual["returncode"], actual["stdout"].encode(), actual["stderr"].encode()) == (
        expected.returncode, expected.stdout, expected.stderr,
    )


def test_stale_socket_permissions_and_duplicate_server(home):
    state = home / "state"
    state.mkdir(mode=0o755)
    path = state / "serve.sock"
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
    with _server(path):
        assert stat.S_IMODE(state.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert _invoke("serve", "--status").returncode == 0
        duplicate = _invoke("serve")
        assert duplicate.returncode == 1
        assert b"already owns" in duplicate.stderr
        assert _wire(path, ["--version"])["returncode"] == 0
    assert not path.exists()
    assert _invoke("serve", "--status").returncode == 1


def test_server_preserves_non_socket_and_refuses_live_foreign_listener(home):
    state = home / "state"
    state.mkdir()
    path = state / "serve.sock"
    path.write_text("keep this file", encoding="utf-8")
    assert _invoke("serve").returncode == 1
    assert path.read_text(encoding="utf-8") == "keep this file"
    path.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        assert b"live cdx server already owns" in _invoke("serve").stderr
        assert path.is_socket()


@pytest.mark.parametrize("argv", [
    ["unrecognized"], ["run", "--json"], ["start", "work"], ["set", "work", "--power", "high"],
    ["history", "backfill-projects", "--apply", "--json"],
    ["history", "backfill-models", "--apply", "--json"],
    ["send", "work", "--interrupt"], ["send", "work", "--stdin", "--json"],
])
def test_unknown_and_unsafe_commands_request_fallback(polling, argv):
    assert _wire(polling, argv, stdin="must stay local") == FALLBACK_RESULT


def test_delegated_run_reconciliation_requests_fallback(polling, home):
    registry = RunRegistry(home)
    registry.start("background", kind="assistant", session="work", provider="claude", model=None, cwd=str(home))
    registry.record_background("background", path=BACKGROUND_PATH_PROVIDER, provider_session_id="session-1",
                               provider_agent_id="agent-1")
    assert _wire(polling, ["runs", "--json"]) == FALLBACK_RESULT
    assert _wire(polling, ["run-status", "background", "--json"]) == FALLBACK_RESULT


def test_refresh_session_cache_after_disk_changes(polling, home):
    path = home / "sessions.json"
    assert '"work"' in _wire(polling, ["configs", "--json"])["stdout"]
    changed = json.loads(path.read_text(encoding="utf-8"))
    changed["sessions"][0]["name"] = "next"
    replacement = path.with_suffix(".tmp")
    replacement.write_text(json.dumps(changed), encoding="utf-8")
    replacement.replace(path)
    assert '"next"' in _wire(polling, ["configs", "--json"])["stdout"]
    path.unlink()
    assert json.loads(_wire(polling, ["configs", "--json"])["stdout"])["sessions"] == []


def test_call_uses_server_and_falls_back_in_process(monkeypatch, capsys):
    requests = []

    def answer(argv, *, match_context):
        requests.append((argv, match_context))
        if argv == ["configs", "--json"]:
            return {"returncode": 3, "stdout": "forwarded stdout", "stderr": "forwarded stderr"}
        return None

    monkeypatch.setattr("src.local_client.request", answer)
    assert cli.main(["call", "configs", "--json"]) == 3
    assert tuple(capsys.readouterr()) == ("forwarded stdout", "forwarded stderr")
    assert cli.main(["call", "--version"]) == 0
    assert capsys.readouterr().out == f"{cli.VERSION}\n"
    assert requests == [(["configs", "--json"], True), (["--version"], True)]


def test_client_falls_back_on_context_mismatch_or_missing_socket(polling, tmp_path, monkeypatch):
    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    assert request(["configs"], match_context=True) is None
    assert request(["configs"])["returncode"] == 0
    assert request(["set", "work"]) is None
    other = tmp_path / "other"
    other.mkdir()
    direct = _invoke("history", "--cwd", ".", "--json", cwd=other)
    via_call = _invoke("call", "history", "--cwd", ".", "--json", cwd=other)
    assert (via_call.returncode, via_call.stdout, via_call.stderr) == (direct.returncode, direct.stdout, direct.stderr)
    monkeypatch.setenv("CDX_HOME", str(other))
    assert request(["configs"]) is None


def test_call_preserves_stdin_when_server_rejects(home):
    env = dict(os.environ)
    with Endpoint(home, "work") as endpoint, _server(home / "state" / "serve.sock", env=env):
        complete = _invoke("call", "send", "work", "--stdin", "--json", stdin=b"hello via stdin", env=env)
        assert complete.returncode == 0, complete.stderr
        assert json.loads(complete.stdout)["action"] == "send"
        queued = endpoint.requests.get_nowait()
        assert queued["text"] == "hello via stdin"


def test_concurrent_requests_isolate_arguments_streams_and_options(monkeypatch):
    barrier = threading.Barrier(2)
    env = {"CDX_HOME": "/unused", "FIXTURE": "original"}

    def echo(argv, options):
        observed = options["env"]["FIXTURE"]
        options["env"]["FIXTURE"] = argv[-1]
        barrier.wait(timeout=10)
        assert options["cwd"] == "/polling"
        assert not options["stdin"]["isTTY"]
        options["stdout"].write(f"{argv[-1]}:{options['prompt_stdin'].read()}")
        options["stderr"].write(observed)
        return int(argv[-1])

    monkeypatch.setattr(cli, "main", echo)

    def execute(argv, stdin):
        return local_server._execute(argv, stdin, env, "/polling", {})

    with ThreadPoolExecutor(2) as commands, ThreadPoolExecutor(2) as connections:
        slots = threading.BoundedSemaphore(2)

        def ask(index):
            client, server = socket.socketpair()
            connections.submit(local_server._respond, server, commands, slots, execute, None, lambda: True)
            with client:
                client.settimeout(15)
                return _exchange(client, {"argv": ["status", str(index)], "stdin": f"input {index}\n"})

        with ThreadPoolExecutor(2) as callers:
            assert list(callers.map(ask, (1, 2))) == [
                {"returncode": 1, "stdout": "1:input 1\n", "stderr": "original"},
                {"returncode": 2, "stdout": "2:input 2\n", "stderr": "original"},
            ]
    assert env["FIXTURE"] == "original"


def test_invalid_request_and_command_timeout(polling):
    for payload in ({"argv": "status"}, {"timeout": -1}, {"timeout": float("nan")}, {"stdin": 123}):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(str(polling))
            assert _exchange(conn, {"argv": ["status"], **payload})["stderr"].startswith("Invalid request:")

    finished = threading.Event()
    with ThreadPoolExecutor(1) as commands, ThreadPoolExecutor(1) as connections:
        client, server = socket.socketpair()
        with client:
            client.settimeout(15)
            connections.submit(
                local_server._respond, server, commands, threading.BoundedSemaphore(1),
                lambda *_: finished.wait(timeout=10), None, lambda: True,
            )
            try:
                assert _exchange(client, {"argv": ["status"], "timeout": 0.1})["returncode"] == 124
            finally:
                finished.set()


@pytest.mark.parametrize("change", ["version-file", "launcher-link"])
def test_server_exits_when_installed_version_changes(home, tmp_path, change):
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "bin").mkdir()
    installed = tmp_path / "bin" / "cdx"
    shutil.copyfile(SCRIPT, installed)
    script = tmp_path / "cdx"
    script.symlink_to(installed)
    version = tmp_path / "VERSION"
    version.write_text("1.2.3\n", encoding="utf-8")
    path = home / "state" / "serve.sock"
    with _server(path, script=script) as process:
        assert _wire(path, ["--version"])["stdout"] == "1.2.3\n"
        if change == "version-file":
            version.write_text("1.2.4\n", encoding="utf-8")
        else:
            replacement = tmp_path / "new-cdx"
            replacement.symlink_to(SCRIPT)
            replacement.replace(script)
        try:
            _wire(path, ["--version"])
        except (OSError, ValueError):
            pass
        else:
            pytest.fail("The old server returned a response after the version changed")
        assert process.wait(timeout=15) == 0
        assert not path.exists()
