"""Owner-only Unix socket for polling with the normal CLI handlers."""

import io
import json
import os
import shutil
import signal
import socket
import stat
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import get_cdx_home
from .errors import CdxError, LocalServeFallback
from .local_client import DEFAULT_TIMEOUT, FALLBACK, MAX_TIMEOUT, context_digest, request, socket_path, supported
from .session_service import create_session_service
from .session_store import create_session_store

_COMMANDS = frozenset({
    "--json", "--version", "agents", "configs", "conversation", "history", "list",
    "ls", "run-status", "run-tail", "runs", "send", "status",
})
_WORKERS = 8
_MAX_REQUEST = 1024 * 1024
_IO_TIMEOUT = 5


def _result(returncode, stdout="", stderr=""):
    return {"returncode": returncode, "stdout": stdout, "stderr": stderr}


def _fallback():
    return _result(2, stderr=FALLBACK + "\n")


def _parse_request(line):
    if not line.endswith(b"\n") or len(line) > _MAX_REQUEST:
        raise ValueError("Expected one JSON line of at most 1 MiB.")
    payload = json.loads(line.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object.")
    argv = payload.get("argv")
    stdin = payload.get("stdin", "")
    timeout = payload.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(argv, list) or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv):
        raise ValueError("argv must be an array of strings without NUL characters.")
    if not isinstance(stdin, str):
        raise ValueError("stdin must be a string.")
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be a number in (0, {MAX_TIMEOUT}] seconds.")
    return argv, stdin, timeout, payload.get("context")


def _execute(argv, stdin, env, cwd, store):
    from .cli import _format_cli_error, main

    if argv and argv[0] not in _COMMANDS:
        return _fallback()
    stdout, stderr = io.StringIO(), io.StringIO()
    options = {
        "env": env.copy(), "cwd": cwd, "stdout": stdout, "stderr": stderr,
        "stdin": {"isTTY": False}, "prompt_stdin": io.StringIO(stdin), "local_serve": True,
    }
    try:
        options["service"] = create_session_service({"env": options["env"], "store": store})
        code = main(argv, options)
    except LocalServeFallback:
        return _fallback()
    except CdxError as error:
        print(_format_cli_error(argv, error, env=env, stderr=stderr), file=stderr)
        code = error.exit_code
    except Exception:
        stderr.write(traceback.format_exc())
        code = 1
    return _result(code, stdout.getvalue(), stderr.getvalue())


def _private_directory(path):
    home = path.parent
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = home.stat()
    if base.st_uid != os.geteuid() or base.st_mode & 0o022:
        raise CdxError(f"CDX_HOME must be owned by the current user and writable only by that user: {home}")
    path.mkdir(mode=0o700, exist_ok=True)
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid():
        raise CdxError(f"Expected a state directory owned by the current user: {path}")
    path.chmod(0o700)


@contextmanager
def _listener(path):
    import fcntl

    _private_directory(path.parent)
    lock = os.open(path.parent / "serve.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        entry = os.fstat(lock)
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid():
            raise CdxError("Expected a serve lock file owned by the current user.")
        os.fchmod(lock, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CdxError(f"A cdx server already owns {path}.") from None
        try:
            entry = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.geteuid():
                raise CdxError(f"Expected a socket owned by the current user: {path}")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise CdxError(f"A live cdx server already owns {path}.")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            bound = path.lstat()
            try:
                path.chmod(0o600)
                listener.listen(32)
                listener.settimeout(0.25)
                yield listener
            finally:
                with suppress(FileNotFoundError):
                    if os.path.samestat(bound, path.lstat()):
                        path.unlink()
    finally:
        os.close(lock)


def _installation_check(env, stopping):
    from .cli import VERSION, _resolve_version

    entry = Path(sys.argv[0]).absolute()
    watched = [entry]
    # The npm wrapper starts Python using the resolved package path. Also
    # watch its PATH entry if it belongs to this installation.
    path_entry = shutil.which("cdx", path=env.get("PATH", ""))
    if path_entry and Path(path_entry).resolve().parent == entry.resolve().parent:
        watched.append(Path(path_entry).absolute())
    targets = [os.path.realpath(path) for path in watched]

    def current():
        if stopping.is_set():
            return False
        if _resolve_version() != VERSION or any(os.path.realpath(path) != target for path, target in zip(watched, targets)):
            stopping.set()
            return False
        return True

    return current


def _respond(conn, commands, command_slots, execute, context, current):
    with conn:
        conn.settimeout(_IO_TIMEOUT)
        try:
            with conn.makefile("rb") as stream:
                line = stream.readline(_MAX_REQUEST + 1)
            if not line or not current():
                return
            try:
                argv, stdin, timeout, requested_context = _parse_request(line)
            except (ValueError, RecursionError) as error:
                result = _result(2, stderr=f"Invalid request: {error}\n")
            else:
                if requested_context is not None and requested_context != context:
                    result = _fallback()
                elif not command_slots.acquire(blocking=False):
                    result = _fallback()
                else:
                    deadline = time.monotonic() + timeout

                    def run():
                        if current() and time.monotonic() < deadline:
                            return execute(argv, stdin)
                        return _result(124, stderr="cdx serve: request timed out.\n")

                    future = commands.submit(run)
                    future.add_done_callback(lambda _: command_slots.release())
                    try:
                        result = future.result(timeout=max(0, deadline - time.monotonic()))
                    except FutureTimeout:
                        result = _result(124, stderr="cdx serve: request timed out.\n")
            if current():
                conn.sendall((json.dumps(result) + "\n").encode("ascii"))
        except OSError:
            pass


def _serve(path, env, cwd):
    stopping = threading.Event()
    current = _installation_check(env, stopping)
    context = context_digest(cwd, env)
    store = create_session_store(get_cdx_home(env), cache_sessions=True)
    connections = threading.BoundedSemaphore(_WORKERS * 2)
    command_slots = threading.BoundedSemaphore(_WORKERS * 2)

    def execute(argv, stdin):
        return _execute(argv, stdin, env, cwd, store)

    old_handlers = {sig: signal.signal(sig, lambda *_: stopping.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with (
            ThreadPoolExecutor(max_workers=_WORKERS) as commands,
            ThreadPoolExecutor(max_workers=_WORKERS * 2) as clients,
            _listener(path) as listener,
        ):
            while current():
                if not connections.acquire(timeout=0.25):
                    continue
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    connections.release()
                    continue
                client = clients.submit(_respond, conn, commands, command_slots, execute, context, current)
                client.add_done_callback(lambda _: connections.release())
    finally:
        stopping.set()
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    return 0


def handle_serve(args, options):
    if args not in ([], ["--status"]):
        raise CdxError("Usage: cdx serve [--status]")
    if not supported():
        raise CdxError("cdx serve requires a Unix platform with Unix domain sockets.")
    if args:
        response = request(["--version"], timeout=1)
        if not response or response["returncode"]:
            raise CdxError("cdx serve is not running.")
        version = response["stdout"].strip()
        options.get("stdout", sys.stdout).write(f"cdx serve is running (version {version}).\n")
        return 0
    env = dict(os.environ)
    try:
        return _serve(socket_path(env), env, os.getcwd())
    except OSError as error:
        raise CdxError(f"cdx serve: {error}") from None
