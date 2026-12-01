"""Process isolation for bounded quota probes."""

import os
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress


@contextmanager
def probe_process(command, *, popen_factory=None, **options):
    if popen_factory is not None:
        process = popen_factory(command, **options)
        try:
            yield process
        finally:
            process.terminate()
            _reap(process)
        return
    if os.name == "nt":
        with _windows_probe_process(command, **options) as process:
            yield process
        return
    process = subprocess.Popen(command, start_new_session=True, **options)
    try:
        yield process
    finally:
        # The group may outlive its leader and still hold the probe's stdout.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        _reap(process)


def _reap(process):
    with suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=1)


@contextmanager
def _windows_probe_process(command, **options):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process = None
    try:
        # Gate the launcher until it is in the job so even a fast-exiting CLI
        # shim cannot spawn a child outside it.
        forward_stdin = options.pop("stdin", None) == subprocess.PIPE
        launcher = (
            "import os, subprocess, sys\n"
            "if os.read(0, 1) == b'1':\n"
            "    stdin = sys.stdin if sys.argv[1] == '1' else subprocess.DEVNULL\n"
            "    sys.exit(subprocess.call(sys.argv[2:], stdin=stdin, stdout=sys.stdout, stderr=sys.stderr))\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", launcher, "1" if forward_stdin else "0", *command],
            stdin=subprocess.PIPE, **options,
        )
        if not kernel.AssignProcessToJobObject(job, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        process.stdin.write("1" if options.get("text") else b"1")
        process.stdin.flush()
        if not forward_stdin:
            process.stdin.close()
        yield process
    finally:
        kernel.TerminateJobObject(job, 1)
        kernel.CloseHandle(job)
        if process is not None:
            with suppress(OSError):
                process.kill()
            _reap(process)
