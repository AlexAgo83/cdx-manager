"""Owner-only Unix socket for polling the CLI in a warm interpreter."""

import errno
import hashlib
import io
import json
import os
import signal
import socket
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, current_thread, main_thread

from .config import get_cdx_home
from .errors import CdxError

SOCKET_NAME = "cdx.sock"
NOT_SERVED = "cdx: not served, run the CLI\n"
STATUS_ARGS = ["serve", "--status"]
RUNNING = "cdx serve is running.\n"
WORKERS = 8
MAX_REQUEST_BYTES = 1024 * 1024
READ_TIMEOUT = 5
DEFAULT_TIMEOUT = 30
POLL_INTERVAL = 0.25
TIMED_OUT = "cdx serve: request timed out.\n"


def _socket_path(env):
    return Path(os.path.abspath(get_cdx_home(env))) / "state" / SOCKET_NAME


def _supported():
    return os.name == "posix" and hasattr(socket, "AF_UNIX")


def _served(argv):
    if not argv:
        return True
    command, *args = argv
    if command == "send":
        args = [arg for arg in args if arg != "--json"][1:]
        if args[:1] == ["--pid"]:
            args = args[2:]
        return args == ["--status"]
    if command == "history":
        return args[:1] not in (["backfill-projects"], ["backfill-models"])
    return command in {
        "--json", "agents", "configs", "conversation", "list", "ls", "runs", "run-status", "run-tail", "status",
    } and (command != "--json" or not args)


def _context_key(env, cwd):
    # Shell invocation bookkeeping does not affect command behavior.
    values = {key: value for key, value in env.items() if key not in {"_", "SHLVL"}}
    return hashlib.sha256(json.dumps([cwd, values], sort_keys=True).encode()).hexdigest()


def _result(returncode, stdout="", stderr=""):
    return {"returncode": returncode, "stdout": stdout, "stderr": stderr}


def _encode(payload):
    return (json.dumps(payload) + "\n").encode("utf-8")


def _private(path, kind, mode):
    info = path.lstat()
    return kind(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def _exchange(path, payload, timeout):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(min(timeout, READ_TIMEOUT))
        conn.connect(str(path))
        conn.settimeout(timeout)
        conn.sendall(_encode(payload))
        with conn.makefile("rb") as stream:
            line = stream.readline()
    response = json.loads(line)
    if (not isinstance(response, dict) or type(response.get("returncode")) is not int
            or not all(isinstance(response.get(field), str) for field in ("stdout", "stderr"))):
        raise ValueError("Invalid cdx serve response")
    return response


def _request(path, payload, timeout):
    if _supported():
        try:
            if _private(path.parent, stat.S_ISDIR, 0o700) and _private(path, stat.S_ISSOCK, 0o600):
                return _exchange(path, payload, timeout)
        except (OSError, ValueError):
            pass
    return None


def try_call(argv, env, cwd):
    """Return CLI streams and exit code, or None when the caller must run locally."""
    if not _served(argv):
        return None
    response = _request(_socket_path(env), {"argv": argv, "context": _context_key(env, cwd)}, DEFAULT_TIMEOUT + READ_TIMEOUT)
    if response and response["stderr"] != NOT_SERVED:
        return response
    return None


def _decode_request(line):
    if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
        raise ValueError("expected one JSON line of at most 1 MiB")
    request = json.loads(line)
    if not isinstance(request, dict):
        raise ValueError("expected a JSON object")
    argv = request.get("argv")
    stdin = request.get("stdin", "")
    timeout = request.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(argv, list) or not all(isinstance(arg, str) and "\0" not in arg for arg in argv):
        raise ValueError("argv must be a list of strings without NUL bytes")
    if not isinstance(stdin, str):
        raise ValueError("stdin must be a string")
    if type(timeout) not in (float, int) or not 0 < timeout <= 3600:
        raise ValueError("timeout must be a number of seconds in (0, 3600]")
    return argv, stdin, timeout, request.get("context")


def _run_request(argv, stdin, options):
    from .cli import _run_cli

    stdout, stderr = io.StringIO(), io.StringIO()
    request_options = {**options, "stdin": {"isTTY": False}, "prompt_stdin": io.StringIO(stdin), "stdout": stdout, "stderr": stderr}
    returncode = _run_cli(argv, request_options)
    return _result(returncode, stdout.getvalue(), stderr.getvalue())


def _identity(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None


@contextmanager
def _listener(path):
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = path.parent.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.geteuid():
        raise CdxError(f"cdx serve requires an owner-controlled state directory: {path.parent}")
    path.parent.chmod(0o700)
    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        lock_info = os.fstat(lock)
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.geteuid():
            raise CdxError("cdx serve requires an owner-controlled lock file.")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CdxError(f"Another cdx server owns {path}.") from None
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            _remove_stale_socket(path)
            listener.bind(str(path))
            bound = path.lstat()
            try:
                path.chmod(0o600)
                listener.listen(WORKERS * 2)
                listener.settimeout(POLL_INTERVAL)
                yield listener
            finally:
                try:
                    if os.path.samestat(bound, path.lstat()):
                        path.unlink()
                except FileNotFoundError:
                    pass
    finally:
        os.close(lock)


def _remove_stale_socket(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise CdxError(f"Refusing to replace {path}: expected an owner-controlled socket.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(POLL_INTERVAL)
        try:
            probe.connect(str(path))
        except OSError as error:
            if error.errno != errno.ECONNREFUSED:
                raise
        else:
            raise CdxError(f"Another cdx server owns {path}.")
    path.unlink()


@contextmanager
def _stop_on_signal(stopping):
    if current_thread() is not main_thread():
        yield
        return

    def stop(_signal, _frame):
        stopping.set()

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _serve(path, env):
    from . import cli
    from .session_service import create_session_service
    from .session_store import create_session_store

    stopping = Event()
    entry = Path(os.path.abspath(sys.argv[0]))
    module = Path(cli.__file__)
    initial = _identity(entry), _identity(module)
    cwd = os.getcwd()
    context = _context_key(env, cwd)
    base_dir = get_cdx_home(env)
    service = create_session_service({"env": env, "base_dir": base_dir, "store": create_session_store(base_dir, cache_sessions=True)})
    options = {"env": env, "cwd": cwd, "service": service}
    status_lock, runs_lock = Lock(), Lock()
    slots = BoundedSemaphore(WORKERS * 2)

    def current():
        if not stopping.is_set() and (initial != (_identity(entry), _identity(module)) or cli._resolve_version() != cli.VERSION):
            stopping.set()
        return not stopping.is_set()

    def run(argv, stdin, deadline):
        command = argv[0] if argv else "ls"
        # Preserve the CLI's probe, notice and reconciliation side effects,
        # without racing another request through the same refresh.
        lock = status_lock if command in {"status", "list", "ls", "--json"} else None
        if command in {"runs", "run-status"}:
            lock = runs_lock
        if lock is not None and not lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return _result(124, stderr=TIMED_OUT)
        try:
            if time.monotonic() >= deadline:
                return _result(124, stderr=TIMED_OUT)
            if current():
                return _run_request(argv, stdin, options)
        finally:
            if lock is not None:
                lock.release()

    def handle(conn):
        try:
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(READ_TIMEOUT)
                line = stream.readline(MAX_REQUEST_BYTES + 1)
                if not line or not current():
                    return
                try:
                    argv, stdin, timeout, caller_context = _decode_request(line)
                except ValueError as error:
                    response = _result(2, stderr=f"cdx serve: {error}.\n")
                else:
                    if argv == STATUS_ARGS:
                        response = _result(0, stdout=RUNNING)
                    elif not _served(argv) or caller_context not in (None, context):
                        response = _result(126, stderr=NOT_SERVED)
                    else:
                        deadline = time.monotonic() + timeout
                        future = commands.submit(run, argv, stdin, deadline)
                        try:
                            response = future.result(timeout=max(0, deadline - time.monotonic()))
                        except FutureTimeout:
                            future.cancel()
                            response = _result(124, stderr=TIMED_OUT)
                        except Exception as error:
                            response = _result(1, stderr=f"cdx serve: {type(error).__name__}: {error}\n")
                if response is not None and current():
                    conn.sendall(_encode(response))
        except OSError:
            pass
        finally:
            slots.release()

    with _stop_on_signal(stopping), ThreadPoolExecutor(WORKERS) as commands, ThreadPoolExecutor(WORKERS * 2) as clients, _listener(path) as listener:
        while current():
            if not slots.acquire(timeout=POLL_INTERVAL):
                continue
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                slots.release()
                continue
            clients.submit(handle, conn)


def handle_serve(args, env, stdout):
    if args not in ([], ["--status"]):
        raise CdxError("Usage: cdx serve [--status]")
    if not _supported():
        raise CdxError("cdx serve requires a POSIX Unix domain socket.")
    path = _socket_path(env)
    if args:
        response = _request(path, {"argv": STATUS_ARGS}, READ_TIMEOUT)
        if response == _result(0, stdout=RUNNING):
            stdout.write(RUNNING)
            return 0
        stdout.write("cdx serve is not running.\n")
        return 1
    try:
        _serve(path, dict(env))
    except OSError as error:
        raise CdxError(f"Cannot serve on {path}: {error}") from error
    return 0
