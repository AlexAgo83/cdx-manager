"""Integration contracts for the local polling socket."""

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Barrier, Event, Thread

import pytest

from src import local_server
from src.remote_control import endpoint_file
from src.run_registry import RunRegistry
from src.session_service import create_session_service

pytestmark = pytest.mark.skipif(not local_server._supported(), reason="requires POSIX Unix sockets")
ROOT = Path(__file__).resolve().parents[1]
CDX = ROOT / "bin" / "cdx"


@pytest.fixture
def home():
    # Keep paths independent of the test name and below sockaddr_un's limit.
    with tempfile.TemporaryDirectory(prefix="cdx-serve-") as directory:
        base = Path(directory)
        env = {**os.environ, "CDX_HOME": directory, "CDX_DISABLE_UPDATE_CHECK": "1", "CDX_NO_HINTS": "1", "NO_COLOR": "1"}
        state = base / "state"
        state.mkdir(mode=0o755)
        (state / "disk-cleanup-check.json").write_text(json.dumps({"last_checked_at": datetime.now(timezone.utc).isoformat()}))
        yield env, state / local_server.SOCKET_NAME


def _cli(env, argv, stdin="", entry=CDX, cwd=ROOT):
    completed = subprocess.run([sys.executable, str(entry), *argv], env=env, cwd=cwd,
                               input=stdin.encode(), capture_output=True, timeout=20)
    return {"returncode": completed.returncode, "stdout": completed.stdout.decode(), "stderr": completed.stderr.decode()}


def _request(path, argv, **payload):
    return local_server._exchange(path, {"argv": argv, **payload}, 15)


@contextmanager
def _server(env, path, entry=CDX):
    with subprocess.Popen([sys.executable, str(entry), "serve"], env=env, cwd=ROOT, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and proc.poll() is None:
                if local_server._request(path, {"argv": local_server.STATUS_ARGS}, 2):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError(f"server did not start (exit code {proc.poll()})")
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                _, errors = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            assert proc.returncode == 0, errors.decode()


@contextmanager
def _remote(env, *, barrier=None, entered=None, release=None):
    class Status(StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            assert request["op"] == "status"
            if barrier:
                barrier.wait(timeout=10)
            if entered:
                entered.set()
                assert release.wait(timeout=10)
            self.wfile.write(b'{"ok": true, "status": "idle"}\n')

    with ThreadingTCPServer(("127.0.0.1", 0), Status) as server:
        for name in ("work", "other"):
            Path(endpoint_file(env["CDX_HOME"], name)).write_text(json.dumps({
                "pid": os.getpid(), "port": server.server_address[1], "secret": "fake-local",
            }))
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=10)


@pytest.fixture
def polling(home):
    env, path = home
    service = create_session_service({"env": env})
    session = service["create_session"]("work", "claude")
    conversation = Path(session["authHome"]) / ".claude" / "projects" / "example" / "example.jsonl"
    conversation.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "test" / "fixtures" / "conversation" / "claude.jsonl", conversation)
    service["record_launch_history"]("work", {"action": "run", "status": "success", "cwd": str(ROOT)})
    agents = path.parent / "agents"
    agents.mkdir()
    (agents / "work.json").write_text(json.dumps({
        "session": "work", "state": "waiting", "updated_at": datetime.now(timezone.utc).isoformat(),
    }))
    artifact = path.parent / "output.log"
    artifact.write_text("first\nsecond — café\n")
    registry = RunRegistry(env["CDX_HOME"])
    registry.start("run-fixture", kind="assistant", session="work", provider="claude", model=None,
                   cwd=str(ROOT), artifacts={"stdout_path": str(artifact)})
    registry.finish("run-fixture", status="succeeded")
    with _remote(env), _server(env, path):
        yield env, path


@pytest.mark.parametrize("argv", [
    ["status", "--cached", "--json"], ["status", "--cached"], ["agents", "--json"], ["configs", "--json"],
    ["conversation", "work", "--conversation", "example", "--json"], ["history", "work", "--cwd", ".", "--json"],
    ["send", "work", "--status", "--json"], ["runs", "--json"], ["run-status", "run-fixture", "--json"],
    ["run-tail", "run-fixture", "--json"], ["list", "--json"], ["ls"], ["--json"], [],
    ["conversation", "missing", "--json"], ["run-tail", "missing", "--json"], ["agents", "--bad"],
])
def test_served_output_matches_cli(polling, argv):
    env, path = polling
    expected = _cli(env, argv, "ignored stdin")
    assert _request(path, argv, stdin="ignored stdin") == expected


def test_concurrent_requests_overlap(home):
    env, path = home
    with _remote(env, barrier=Barrier(2)), _server(env, path), ThreadPoolExecutor(2) as pool:
        first = pool.submit(_request, path, ["send", "work", "--status", "--json"], stdin="first")
        second = pool.submit(_request, path, ["send", "other", "--status", "--json"], stdin="second")
        for future, name in [(first, "work"), (second, "other")]:
            result = future.result(timeout=15)
            assert result["returncode"] == 0, result
            assert json.loads(result["stdout"])["message"] == f"Status of {name}."
            assert result["stderr"] == ""


def test_request_streams_are_isolated(monkeypatch):
    from src import cli

    barrier = Barrier(2)

    def fake_cli(argv, options):
        options["stdout"].write(argv[0])
        barrier.wait(timeout=10)
        options["stderr"].write(options["prompt_stdin"].read())
        return int(argv[1])

    monkeypatch.setattr(cli, "_run_cli", fake_cli)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(local_server._run_request, ["agents", "0"], "first", {})
        second = pool.submit(local_server._run_request, ["history", "1"], "second", {})
        assert first.result(timeout=15) == {"returncode": 0, "stdout": "agents", "stderr": "first"}
        assert second.result(timeout=15) == {"returncode": 1, "stdout": "history", "stderr": "second"}


def test_timeout_keeps_other_requests_available(home):
    env, path = home
    entered, release = Event(), Event()
    with _remote(env, entered=entered, release=release), _server(env, path), ThreadPoolExecutor(1) as pool:
        try:
            response = pool.submit(_request, path, ["send", "work", "--status"], timeout=2)
            assert entered.wait(timeout=10)
            assert response.result(timeout=10)["returncode"] == 124
            assert _request(path, ["agents", "--json"])["returncode"] == 0
        finally:
            release.set()


@pytest.mark.parametrize("argv", [
    ["unknown-command"], ["add", "new"], ["start", "work"], ["run", "--detach"],
    ["send", "work", "--status", "message"], ["send", "work", "--stdin"], ["send", "work", "--interrupt"],
    ["history", "backfill-projects", "--apply"], ["history", "backfill-models", "--apply"],
])
def test_unsupported_command_requests_cli_fallback(polling, argv):
    _, path = polling
    assert _request(path, argv) == {"returncode": 126, "stdout": "", "stderr": local_server.NOT_SERVED}


@pytest.mark.parametrize("fields", [{"argv": "agents"}, {"stdin": 0}, {"timeout": -1}, {"timeout": float("nan")}])
def test_bad_request_keeps_server_available(home, fields):
    env, path = home
    with _server(env, path):
        result = local_server._exchange(path, {"argv": ["agents"], **fields}, 10)
        assert result["returncode"] == 2
        assert _request(path, ["agents"])["returncode"] == 0


def test_status_permissions_and_stale_socket(home):
    env, path = home
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
    assert _cli(env, ["serve", "--status"])["returncode"] == 1
    with _server(env, path):
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert _cli(env, ["serve", "--status"])["stdout"] == local_server.RUNNING
        second = _cli(env, ["serve"])
        assert second["returncode"] == 1
        assert "Another cdx server owns" in second["stderr"]
    assert not path.exists()
    assert _cli(env, ["serve", "--status"])["returncode"] == 1


def test_refuses_to_replace_other_files_or_live_socket(home):
    env, path = home
    path.write_text("keep this")
    assert _cli(env, ["serve"])["returncode"] == 1
    assert path.read_text() == "keep this"
    path.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        assert "Another cdx server owns" in _cli(env, ["serve"])["stderr"]
        assert path.is_socket()


def test_session_cache_observes_cli_writes_and_file_replacements(home):
    env, path = home
    argv = ["configs", "--json"]
    with _server(env, path):
        assert json.loads(_request(path, argv)["stdout"])["sessions"] == []
        create_session_service({"env": env})["create_session"]("work", "claude")
        assert _request(path, argv) == _cli(env, argv)
        assert _cli(env, ["label", "work", "Example"])["returncode"] == 0
        assert _request(path, argv) == _cli(env, argv)
        storage = path.parent.parent / "sessions.json"
        original = storage.stat()
        replacement = storage.with_suffix(".new")
        replacement.write_text(storage.read_text().replace('"name": "work"', '"name": "demo"'))
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        replacement.replace(storage)
        sessions = json.loads(_request(path, argv)["stdout"])["sessions"]
        assert [session["name"] for session in sessions] == ["demo"]
        storage.unlink()
        assert json.loads(_request(path, argv)["stdout"])["sessions"] == []


def test_call_uses_socket_only_for_matching_context(home, tmp_path):
    env, path = home
    path.parent.chmod(0o700)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen()
        listener.settimeout(10)
        with subprocess.Popen([sys.executable, str(CDX), "call", "agents", "--json"], cwd=ROOT, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(10)
                request = json.loads(stream.readline())
                assert request["argv"] == ["agents", "--json"]
                conn.sendall(b'{"returncode":3,"stdout":"socket output\\n","stderr":"socket error\\n"}\n')
            assert proc.communicate(timeout=10) == (b"socket output\n", b"socket error\n")
            assert proc.returncode == 3
    path.unlink()
    create_session_service({"env": env})["create_session"]("work", "claude")
    with _server(env, path):
        assert _cli(env, ["call", "disable", "work"])["returncode"] == 0
        for other_env, cwd in ((env, tmp_path), ({**env, "CLICOLOR_FORCE": "1"}, ROOT)):
            assert _cli(other_env, ["call", "configs", "--json"], cwd=cwd) == _cli(other_env, ["configs", "--json"], cwd=cwd)
            assert _request(path, ["configs", "--json"], context=local_server._context_key(other_env, str(cwd)))["returncode"] == 126
    assert _cli(env, ["call", "configs", "--json"]) == _cli(env, ["configs", "--json"])


@pytest.mark.parametrize("replace_launcher", [False, True])
def test_version_change_exits_cleanly(home, tmp_path, replace_launcher):
    env, path = home
    install = tmp_path / "install"
    shutil.copytree(ROOT / "src", install / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (install / "bin").mkdir()
    shutil.copyfile(CDX, install / "bin" / "cdx")
    version = install / "VERSION"
    version.write_text("1.0.0\n")
    launcher = tmp_path / "cdx"
    launcher.symlink_to(install / "bin" / "cdx")
    with _server(env, path, entry=launcher) as proc:
        if replace_launcher:
            replacement = tmp_path / "new-cdx"
            replacement.write_text("# New launcher\n")
            launcher.unlink()
            launcher.symlink_to(replacement)
        else:
            version.write_text("1.0.1\n")
        assert proc.wait(timeout=15) == 0
        assert not path.exists()
