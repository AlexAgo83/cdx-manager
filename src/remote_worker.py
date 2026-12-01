"""Self-contained Linux worker, framed over SSH stdin before the run payload."""

import fcntl
import json
import os
import pathlib
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from contextlib import ExitStack
from datetime import datetime, timezone

# Supplied by the controller before this module is executed.
SANDBOX_SOURCE = globals().get('SANDBOX_SOURCE', '')
OLLAMA_SOURCE = globals().get('OLLAMA_SOURCE', '')
SIGNAL_SOURCE = globals().get('SIGNAL_SOURCE', '')
OBSERVATION_MODULES = globals().get('OBSERVATION_MODULES', {})
OBSERVATION_LIMITS = globals().get('OBSERVATION_LIMITS', (128 * 1024 * 1024, 1))


def observation_runtime():
    # Load only controller-owned readers, with no worker installation required.
    package = types.ModuleType('cdx_observation')
    package.__path__ = []
    sys.modules[package.__name__] = package
    for name, source in OBSERVATION_MODULES.items():
        module = types.ModuleType(package.__name__ + '.' + name)
        module.__package__ = package.__name__
        sys.modules[module.__name__] = module
        exec(compile(source, name + '.py', 'exec'), module.__dict__)
    return sys.modules[package.__name__ + '.run_usage'], sys.modules[package.__name__ + '.run_observation']


def version(provider="codex"):
    return subprocess.check_output(["agy" if provider == "antigravity" else provider, "--version"], stderr=subprocess.DEVNULL, timeout=10).decode().strip()


def storage():
    mounts = [row.split() for row in pathlib.Path('/proc/mounts').read_text().splitlines()]
    location = pathlib.Path('/dev/shm').resolve()
    enclosing = [row for row in mounts if pathlib.Path(row[1]) == location or pathlib.Path(row[1]) in location.parents]
    if not enclosing or max(enclosing, key=lambda row: len(row[1]))[2] != 'tmpfs':
        raise RuntimeError("Remote execution requires memory-backed /dev/shm")
    root = pathlib.Path('/dev/shm') / f'cdx-remote-{os.getuid()}'
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("Unsafe remote credential directory")
    return root


def allocate(root):
    # Serialize sweep and allocation so another launcher cannot sweep a new home.
    with open(root / '.sweep', 'a') as sweep:
        fcntl.flock(sweep, fcntl.LOCK_EX)
        for path in root.glob('run-*'):
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                with open(path / '.live', 'a') as live:
                    fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    shutil.rmtree(path)
            except (BlockingIOError, FileNotFoundError):
                continue
        home = pathlib.Path(tempfile.mkdtemp(prefix='run-', dir=root))
        live = open(home / '.live', 'a')
        fcntl.flock(live, fcntl.LOCK_EX)
    return home, live


def isolation_probe_command(payload, home, env):
    # Execute exactly the local confinement implementation, shipped over stdin.
    namespace = {'__name__': 'cdx_workspace_sandbox'}
    exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
    provider = payload.get('provider', 'codex')
    return namespace['sandbox_command'](
        ['agy' if provider == 'antigravity' else provider, '--version'], pathlib.Path(payload['cwd']), network=payload['network'],
        writable=payload['writable'], source=env, auth_home=str(home), provider=provider,
        observation_home=str(home) if provider in ('claude', 'antigravity') else str(home / 'sessions'),
        claude_token_stdin=provider == 'claude', gpu=payload.get('gpu', False), ro_inputs=payload.get('ro_inputs'))


def probe(root, payload):
    if not payload.get('isolate_workspace'):
        print(version())
        return 0
    if payload.get('provider') == 'antigravity':
        namespace = {'__name__': 'cdx_workspace_sandbox'}
        exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
        try:
            namespace['antigravity_token']()
        except RuntimeError:
            print('Antigravity worker is not signed in or its session file is unsafe.', file=sys.stderr)
            return 120
    # Exercise mounts, namespaces and the nft setup with a dummy home before
    # the controller reads or sends a credential. Binary presence is insufficient.
    with tempfile.TemporaryDirectory(prefix='probe-', dir=root) as directory:
        home = pathlib.Path(directory)
        (home / 'auth.json').write_text(json.dumps({'tokens': {'refresh_token': ''}}))
        os.chmod(home / 'auth.json', 0o600)
        (home / 'sessions').mkdir()
        command, env = isolation_probe_command(payload, home, dict(os.environ))
        result = subprocess.run(command, env=env, input=b'"probe-only"\n' if payload.get('provider') == 'claude' else b'',
                                capture_output=True, timeout=20)
        if result.returncode:
            raise RuntimeError('Remote workspace isolation unavailable')
        print(result.stdout.decode().strip())
        return 0


def main():
    payload = json.loads(sys.stdin.buffer.readline())
    if payload.get('ro_inputs'):
        namespace = {'__name__': 'cdx_workspace_sandbox'}
        exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
        try:
            payload['ro_inputs'] = namespace['validate_ro_inputs'](
                payload['ro_inputs'], pathlib.Path(payload['cwd']), source=dict(os.environ))
        except (OSError, RuntimeError):
            # Keep user-controlled values out of worker diagnostics.
            print('Invalid --ro-input: require existing user-owned directories without top-level symlinks or overlap '
                  'with the workspace, configuration, state or credentials.', file=sys.stderr)
            return 119
    if payload.get('provider') == 'ollama':
        namespace = {'__name__': 'cdx_ollama_remote'}
        exec(compile(OLLAMA_SOURCE, 'ollama_remote.py', 'exec'), namespace)
        return namespace['run'](payload, SANDBOX_SOURCE, probe=sys.argv[-1] == 'probe')
    root = storage()
    if sys.argv[-1] == 'probe':
        return probe(root, payload)
    provider = payload.get('provider', 'codex')
    agy = provider == 'antigravity'
    claude = provider == 'claude'
    auth = payload.get('auth')
    if not (claude or agy) and auth['tokens'].get('refresh_token') != '':
        raise RuntimeError('Refusing a rotating remote credential')
    if version(provider) != payload['version']:
        raise RuntimeError('Remote Codex CLI version mismatch')
    child = None
    stopped = threading.Event()

    def stop(*_):
        stopped.set()
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            except ProcessLookupError:
                pass

    def disconnected():
        while os.read(0, 1):
            pass
        stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGINT, stop)
    home, live = allocate(root)
    auth_context = ExitStack()
    try:
        if stopped.is_set():
            return 130
        os.umask(0o077)
        signals = {'__name__': 'cdx_run_signals'}
        exec(compile(SIGNAL_SOURCE, 'run_signals.py', 'exec'), signals)
        signal_path = str(home / 'signals' / 'signals.jsonl')
        signals['prepare_signal_file'](signal_path)
        if agy:
            namespace = {'__name__': 'cdx_workspace_sandbox'}
            exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
            try:
                attempt_home = auth_context.enter_context(namespace['antigravity_attempt'](home))
            except RuntimeError as error:
                print(str(error), file=sys.stderr)
                return 121 if 'busy' in str(error) else 120
            command, env = namespace['sandbox_command'](
                ['agy', *payload['args']], pathlib.Path(payload['cwd']), network=False,
                writable=payload['writable'], source=dict(os.environ), provider='antigravity',
                signal_path=signal_path,
                observation_home=attempt_home, gpu=payload.get('gpu', False), ro_inputs=payload.get('ro_inputs'))
        elif claude:
            claude_home = home / 'claude-home'
            claude_home.mkdir(mode=0o700)
            if not payload.get('isolate_workspace') or '--bare' in payload['args']:
                raise RuntimeError('Remote Claude requires isolated OAuth execution')
            namespace = {'__name__': 'cdx_workspace_sandbox'}
            exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
            command, env = namespace['sandbox_command'](
                ['claude', *payload['args']], pathlib.Path(payload['cwd']), network=payload['network'],
                writable=payload['writable'], source=dict(os.environ), provider='claude',
                signal_path=signal_path,
                observation_home=str(claude_home), claude_token_stdin=True, gpu=payload.get('gpu', False), ro_inputs=payload.get('ro_inputs'))
        else:
            (home / 'auth.json').write_text(json.dumps(auth))
            os.chmod(home / 'auth.json', 0o600)
            (home / 'config.toml').write_text('cli_auth_credentials_store = "file"\n' + payload['config'])
            env = {key: value for key, value in os.environ.items()
                   if key not in ('OPENAI_API_KEY', 'OPENAI_ACCESS_TOKEN', 'CODEX_ACCESS_TOKEN', 'CODEX_API_KEY', 'CODEX_HOME')}
            env['CODEX_HOME'] = str(home)
            env[signals['SIGNAL_ENV']] = signal_path
            command = ['codex', *payload['args']]
            if payload.get('isolate_workspace'):
                (home / 'sessions').mkdir(mode=0o700)
                args = payload['args'][:]
                while '-s' in args:
                    index = args.index('-s')
                    del args[index:index + 2]
                if '--dangerously-bypass-approvals-and-sandbox' not in args:
                    index = args.index('--') if '--' in args else len(args)
                    args[index:index] = ['--dangerously-bypass-approvals-and-sandbox']
                namespace = {'__name__': 'cdx_workspace_sandbox'}
                exec(compile(SANDBOX_SOURCE, 'workspace_sandbox.py', 'exec'), namespace)
                command, env = namespace['sandbox_command'](
                    ['codex', *args], pathlib.Path(payload['cwd']), network=payload['network'],
                    writable=payload['writable'], source=env, auth_home=str(home), provider='codex',
                    signal_path=signal_path,
                    observation_home=str(home / 'sessions'), gpu=payload.get('gpu', False), ro_inputs=payload.get('ro_inputs'))
            elif payload['writable'] and '--dangerously-bypass-approvals-and-sandbox' not in command:
                index = command.index('--') if '--' in command else len(command)
                command[index:index] = ['--add-dir', str(pathlib.Path(signal_path).parent)]
        started_at = datetime.now(timezone.utc).isoformat()
        child = subprocess.Popen(command, cwd=payload['cwd'], env=env,
                                 stdin=subprocess.PIPE if claude else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
        if claude:
            child.stdin.write(json.dumps(payload['token']).encode() + b'\n')
            child.stdin.close()
        if stopped.is_set():
            stop()
        threading.Thread(target=disconnected, daemon=True).start()
        secrets = (namespace['antigravity_secrets']() if agy else
                   [payload['token']] if claude else
                   [value for value in auth['tokens'].values() if isinstance(value, str) and value])

        output_lock = threading.Lock()
        usage_reader, observation_reader = observation_runtime()
        stdout_path = home / 'stdout.jsonl'
        stdout_path.touch(mode=0o600)
        signal_offset = 0

        def forward_signals():
            nonlocal signal_offset
            records, signal_offset = signals['read_signals'](signal_path, signal_offset, secrets=secrets)
            if records:
                with output_lock:
                    for record in records:
                        print(json.dumps({'stream': 'signal', 'signal': record}), flush=True)

        def snapshot():
            if claude or agy:
                return
            # Read the same exact-thread evidence as the local supervisor before
            # volatile storage is removed. Only normalized metadata is exported.
            with output_lock:
                usage = usage_reader.extract_run_usage('codex', stdout_path)
                identifier = usage_reader.extract_run_conversation_id('codex', stdout_path)
                evidence = {'source': 'isolated_codex_rollout', 'thread_id': identifier,
                            'started_at': started_at, 'usage': usage, 'models': [], 'turns': []}
                if identifier:
                    paths = []
                    deadline = time.monotonic() + OBSERVATION_LIMITS[1]
                    for directory, subdirs, names in os.walk(home / 'sessions'):
                        if time.monotonic() > deadline:
                            paths = []
                            break
                        subdirs[:] = [name for name in subdirs if name != 'subagents']
                        paths.extend(pathlib.Path(directory) / name for name in names
                                     if name.startswith('rollout-') and name.endswith(f'-{identifier}.jsonl'))
                        if len(paths) > 1:
                            break
                    if len(paths) == 1:
                        evidence = observation_reader.codex_rollout_evidence(home, paths[0], evidence, OBSERVATION_LIMITS[0])
                event = json.dumps({'stream': 'observation', 'evidence': evidence})
                for secret in secrets:
                    event = event.replace(secret, '[REDACTED]')
                print(event, flush=True)

        def forward(source, target):
            for line in iter(source.readline, b''):
                for secret in secrets:
                    line = line.replace(secret.encode(), b'[REDACTED]')
                with output_lock:
                    if target is sys.stdout:
                        with stdout_path.open('ab') as capture:
                            capture.write(line)
                        # Frame provider output so it cannot forge supervisor evidence.
                        print(json.dumps({'stream': 'stdout', 'data': line.decode('utf-8', errors='replace')}), flush=True)
                    else:
                        target.buffer.write(line)
                        target.buffer.flush()

        threads = [threading.Thread(target=forward, args=pair) for pair in
                   ((child.stdout, sys.stdout), (child.stderr, sys.stderr))]
        for thread in threads:
            thread.start()
        while child.poll() is None:
            try:
                child.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                forward_signals()
                snapshot()
        result = child.returncode
        for thread in threads:
            thread.join()
        forward_signals()
        snapshot()
        if time.time() >= payload.get('expires_at', float('inf')):
            print('Remote temporary credential expired; start a new run from the controller.', file=sys.stderr)
            return 123
        return 130 if stopped.is_set() else result
    finally:
        stop()
        shutil.rmtree(home)
        live.close()
        auth_context.close()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        # Never render exception values: input and provider errors may contain credentials.
        print('Remote worker setup or execution failed; check Python, provider CLI, cwd, /dev/shm and isolation dependencies.', file=sys.stderr)
        sys.exit(126)
