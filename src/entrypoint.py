"""Start the full CLI only when the polling socket cannot answer a call."""

import os
import sys


def cli_entry():
    argv = sys.argv[1:]
    if argv[:1] == ["call"] and len(argv) > 1:
        argv = argv[1:]
        if not any(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
            from .local_server import try_call

            response = try_call(argv, os.environ, os.getcwd())
            if response is not None:
                sys.stdout.write(response["stdout"])
                sys.stderr.write(response["stderr"])
                raise SystemExit(response["returncode"])

    from .cli import cli_entry as run_cli

    run_cli(argv)
