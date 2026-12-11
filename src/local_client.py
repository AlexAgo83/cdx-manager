"""Small standard-library client for the local polling socket."""

import hashlib
import json
import os
import socket
import stat
from pathlib import Path

from .config import get_cdx_home

FALLBACK = "not served, run the CLI"
DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 3600


def socket_path(env=None):
    return Path(os.path.realpath(get_cdx_home(env))) / "state" / "serve.sock"


def supported():
    return os.name == "posix" and hasattr(socket, "AF_UNIX")


def context_digest(cwd, env):
    # Shell bookkeeping varies with the launcher and has no effect on polling.
    values = sorted((key, value) for key, value in env.items() if key not in {"_", "SHLVL"})
    return hashlib.sha256(json.dumps([cwd, values]).encode("ascii")).hexdigest()


def request(argv, *, stdin=None, timeout=None, match_context=False):
    """Return a response dict, or None when the CLI should handle the call."""
    if not supported():
        return None
    payload = {"argv": list(argv)}
    if stdin is not None:
        payload["stdin"] = stdin
    if timeout is not None:
        payload["timeout"] = timeout
    try:
        path = socket_path()
        uid = os.geteuid()
        home = path.parent.parent.stat()
        directory = path.parent.lstat()
        entry = path.lstat()
        if (home.st_uid != uid or home.st_mode & 0o022
                or directory.st_uid != uid or directory.st_mode != (stat.S_IFDIR | 0o700)
                or entry.st_uid != uid or entry.st_mode != (stat.S_IFSOCK | 0o600)):
            return None
        if match_context:
            payload["context"] = context_digest(os.getcwd(), os.environ)
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect(str(path))
            wait = timeout if isinstance(timeout, (int, float)) and 0 < timeout <= MAX_TIMEOUT else DEFAULT_TIMEOUT
            conn.settimeout(wait + 2)
            conn.sendall((json.dumps(payload) + "\n").encode("ascii"))
            with conn.makefile("rb") as stream:
                response = json.loads(stream.readline())
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(response, dict) and type(response.get("returncode")) is int
            and isinstance(response.get("stdout"), str) and isinstance(response.get("stderr"), str)):
        if response == {"returncode": 2, "stdout": "", "stderr": FALLBACK + "\n"}:
            return None
        return response
    return None
