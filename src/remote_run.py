"""Controller-owned remote provider credentials and SSH transport."""

import base64
import json
import math
import os
import pathlib
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .codex_usage import _request_codex_app_server, codex_auth_lock
from .errors import CdxError
from .run_registry import utc_now_iso
from .run_signals import normalize_signal, prepare_signal_file


def token_expiry(token):
    try:
        part = token.split('.')[1]
        expiry = float(json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))['exp'])
        if not math.isfinite(expiry) or expiry <= 0:
            raise ValueError('Invalid expiration')
        return expiry
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise CdxError('Cannot determine remote access token expiration; log in on the controller.') from error


def needs_refresh(auth, now):
    try:
        refreshed = datetime.fromisoformat(auth['last_refresh'].replace('Z', '+00:00')).timestamp()
    except (ValueError, KeyError, TypeError):
        return True
    return now - refreshed > 7 * 86400 or token_expiry(auth['tokens']['access_token']) - now < 86400


def refresh_auth(home):
    result = _request_codex_app_server(home, 'account/read', {'refreshToken': True}, 'refresh_failed', timeout=30)
    if not result.get('ok'):
        raise CdxError('Controller Codex credential refresh failed; log in on the controller.')


def temporary_auth(home, now=None):
    now = time.time() if now is None else now
    try:
        auth = json.loads((pathlib.Path(home) / 'auth.json').read_text())
        if needs_refresh(auth, now):
            refresh_auth(home)
            auth = json.loads((pathlib.Path(home) / 'auth.json').read_text())
            if needs_refresh(auth, now):
                raise CdxError('Controller refresh did not produce a fresh remote credential.')
        tokens = {key: auth['tokens'][key] for key in ('access_token', 'id_token', 'account_id')}
        tokens['refresh_token'] = ''
        result = {'tokens': tokens, 'last_refresh': auth['last_refresh']}
        rotating = auth['tokens'].get('refresh_token')
        if result['tokens']['refresh_token'] != '' or (rotating and rotating in json.dumps(result)):
            raise CdxError('Refusing to send a refresh token to a worker.')
        return result
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CdxError('Cannot read controller Codex OAuth credentials; log in on the controller.') from error


def nonsecret_config(home):
    # Copy only known scalar preferences. Provider URLs, hooks, env and arbitrary
    # config entries can contain secrets or refer to controller-only programs.
    path = pathlib.Path(home) / 'config.toml'
    if not path.exists():
        return ''
    allowed = {'model', 'model_reasoning_effort', 'service_tier', 'personality',
               'model_context_window', 'model_auto_compact_token_limit'}
    lines = []
    for line in path.read_text().splitlines():
        if line.lstrip().startswith('['):
            break
        key, sep, value = line.partition('=')
        if sep and key.strip() in allowed and re.fullmatch(r'\s*("[a-zA-Z0-9_. /-]+"|[0-9]+)\s*', value):
            lines.append(line)
    return '\n'.join(lines) + '\n'


def worker_input():
    # One JSON line frames the source, leaving the next line for the payload.
    directory = pathlib.Path(__file__).parent
    source = 'SANDBOX_SOURCE = ' + repr((directory / 'workspace_sandbox.py').read_text()) + '\n'
    from .interactive_usage import MAX_TRANSCRIPT_BYTES, MAX_TRANSCRIPT_SCAN_SECONDS
    modules = {name: (directory / (name + '.py')).read_text()
               for name in ('errors', 'run_usage', 'run_observation')}
    source += 'OBSERVATION_MODULES = ' + repr(modules) + '\n'
    source += f'OBSERVATION_LIMITS = {MAX_TRANSCRIPT_BYTES, MAX_TRANSCRIPT_SCAN_SECONDS!r}\n'
    source += 'OLLAMA_SOURCE = ' + repr((directory / 'ollama_remote.py').read_text()) + '\n'
    source += 'SIGNAL_SOURCE = ' + repr((directory / 'run_signals.py').read_text()) + '\n'
    source += (directory / 'remote_worker.py').read_text()
    return json.dumps(source).encode() + b'\n'


def ssh_command(target, mode, remote_prefix=None):
    if not re.fullmatch(r'[a-zA-Z0-9_@.:[\]-]+', target) or target.startswith('-'):
        raise CdxError('Invalid --remote SSH target; use a host alias or user@host.')
    prefix = (remote_prefix or '').strip()
    if prefix and not re.fullmatch(r'[a-zA-Z0-9_./:=+ -]+', prefix):
        raise CdxError('Invalid --remote-prefix; use a plain command prefix such as wsl.exe -d Ubuntu --.')
    if mode not in ('probe', 'run'):
        raise CdxError('Invalid remote worker mode.')
    # Double quotes work in both POSIX sh and cmd.exe. The bootstrap contains
    # no embedded double quotes, shell expansions, or worker source in argv.
    command = (prefix + ' ' if prefix else '') + 'python3 -u -c "import sys,json;exec(json.loads(sys.stdin.buffer.readline()))" ' + mode
    if len(command) > 8000:
        raise CdxError('Remote command prefix exceeds the Windows command-line limit.')
    # A probe must fail fast; a run lasts up to an hour and the worker stops its agent on EOF, so a
    # busy or briefly unreachable host must not end it: 10 s without an answer killed runs (2026-12-11).
    alive = ('5', '1') if mode == 'probe' else ('15', '8')
    return ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'ConnectionAttempts=1',
            '-o', 'ServerAliveInterval=' + alive[0], '-o', 'ServerAliveCountMax=' + alive[1], target, command]


def preflight(target, env=None, *, remote_prefix=None, isolate_workspace=False, cwd=None, network=False, writable=True, provider="codex", model=None, ro_inputs=None, gpu=False):
    payload = {'isolate_workspace': isolate_workspace, 'cwd': cwd, 'network': network, 'writable': writable}
    if gpu:
        payload['gpu'] = True
    if ro_inputs:
        payload['ro_inputs'] = ro_inputs
    if provider in ('ollama', 'claude', 'antigravity'):
        payload.update(provider=provider, model=model)
    if provider in ('claude', 'antigravity'):
        payload['isolate_workspace'] = True
    try:
        local = ('ollama-http' if provider == 'ollama' else
                 subprocess.check_output(['agy' if provider == 'antigravity' else provider, '--version'], env=env, stderr=subprocess.DEVNULL, timeout=10).decode().strip())
        result = subprocess.run(ssh_command(target, 'probe', remote_prefix), env=env,
                                input=worker_input() + json.dumps(payload).encode() + b'\n',
                                capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CdxError('Remote worker unreachable or provider unavailable.', code='remote_unavailable') from error
    if result.returncode:
        if provider == 'antigravity' and result.returncode == 120:
            raise CdxError('Antigravity worker is not signed in or its session file is unsafe; sign in once on the worker.',
                           code='antigravity_not_signed_in')
        if ro_inputs and result.returncode == 119:
            raise CdxError('Invalid remote --ro-input: require existing user-owned directories without top-level symlinks '
                           'or overlap with the workspace, configuration, state or credentials.', code='invalid_ro_input')
        if provider == 'ollama':
            raise CdxError('Remote Ollama unavailable: check the installed local model, loopback API and isolation dependencies.',
                           code='remote_unavailable')
        message = ('Remote workspace isolation unavailable; requires bubblewrap, pasta, nftables, working namespaces and a valid checkout.'
                   if payload['isolate_workspace'] else 'Remote worker unreachable or missing Python 3, provider CLI or memory-backed /dev/shm.')
        raise CdxError(message, code='remote_unavailable')
    if local != result.stdout.decode().strip():
        raise CdxError('Remote provider CLI version mismatch; install the controller version on the worker.', code='remote_version_mismatch')
    return local


@contextmanager
def remote_auth_lock(home):
    try:
        with codex_auth_lock(home, strict=True) as acquired:
            if not acquired:
                raise CdxError('Codex profile is busy on the controller or a worker.', code='session_busy')
            yield
    except OSError as error:
        raise CdxError('Unable to hold the controller authentication lock.', code='auth_lock_failed') from error


def run_remote(session, target, version, cwd=None, env_override=None, initial_prompt=None,
               timeout_seconds=None, run_id=None, attempt=1, budget_check=None, remote_prefix=None, **_):
    from .provider_runtime import (
        _build_headless_launch_spec,
        _combine_headless_transcript,
        _headless_artifact_paths,
        _headless_run_info,
        _restore_signal_handlers,
        _route_termination_to_interrupt,
    )

    paths = _headless_artifact_paths(session, run_id, attempt)
    session = {**session, 'signal_path': paths['signal_path']}
    if session['provider'] == 'ollama':
        launch = session.get('launch') or {}
        spec = {'command': 'ollama-http', 'args': [], 'env': {}}
        payload = {'provider': 'ollama', 'model': launch.get('model'), 'prompt': initial_prompt,
                   'cwd': cwd, 'isolate_workspace': bool(launch.get('isolate_workspace'))}
    elif session['provider'] == 'antigravity':
        spec = _build_headless_launch_spec(session, cwd, env_override, initial_prompt)
        payload = {'provider': 'antigravity', 'args': spec['args'], 'cwd': cwd,
                   'version': version, 'isolate_workspace': True, 'network': False,
                   'writable': (session.get('launch') or {}).get('permission') != 'review'}
    elif session['provider'] == 'claude':
        from .claude_remote_token import read_token
        token = read_token(session)
        spec = _build_headless_launch_spec(session, cwd, env_override, initial_prompt)
        if token in json.dumps(spec['args']):
            raise CdxError('Refusing a credential embedded in the remote prompt or configuration.')
        if '--bare' in spec['args']:
            raise CdxError('Remote Claude OAuth runs do not support --bare.')
        index = spec['args'].index('--') if '--' in spec['args'] else len(spec['args'])
        # Bubblewrap owns tool permissions, matching isolated local headless runs.
        spec['args'][index:index] = ['--permission-mode', 'bypassPermissions']
        payload = {'provider': 'claude', 'token': token, 'args': spec['args'], 'cwd': cwd,
                   'version': version, 'isolate_workspace': True,
                   'network': bool((session.get('launch') or {}).get('network_access')),
                   'writable': (session.get('launch') or {}).get('permission') != 'review'}
    else:
        home = session['authHome']
        with remote_auth_lock(home):
            auth = temporary_auth(home)
            if auth['tokens'].get('refresh_token') != '':
                raise CdxError('Refusing to send a refresh token to a worker.')
            spec = _build_headless_launch_spec(session, cwd, env_override, initial_prompt)
            if (session.get('launch') or {}).get('network_access'):
                index = spec['args'].index('--') if '--' in spec['args'] else len(spec['args'])
                spec['args'][index:index] = ['-c', 'sandbox_workspace_write.network_access=true']
            config = nonsecret_config(home)
            launch_text = json.dumps(spec['args']) + config
            if any(value and value in launch_text for value in auth['tokens'].values()):
                raise CdxError('Refusing a credential embedded in the remote prompt or configuration.')
            payload = {'auth': auth, 'config': config, 'args': spec['args'], 'cwd': cwd,
                       'version': version, 'expires_at': token_expiry(auth['tokens']['access_token']),
                       'isolate_workspace': bool((session.get('launch') or {}).get('isolate_workspace')),
                       'network': bool((session.get('launch') or {}).get('network_access')),
                       'writable': (session.get('launch') or {}).get('permission') != 'review'}
            rotating = json.loads((pathlib.Path(home) / 'auth.json').read_text())['tokens'].get('refresh_token')
            if rotating and rotating in json.dumps(payload):
                raise CdxError('Refusing to send a refresh token to a worker.')
    if (session.get('launch') or {}).get('gpu'):
        payload['gpu'] = True
    if (session.get('launch') or {}).get('ro_inputs'):
        payload['ro_inputs'] = session['launch']['ro_inputs']
    paths['remote'] = target
    start = datetime.now(timezone.utc)
    child = receiver = out = err = signals = None
    cancelled = timed_out = budget_exceeded = credential_expired = False
    handlers = _route_termination_to_interrupt()
    observation_ready = threading.Event()
    observation_lock = threading.Lock()

    def receive(source, output):
        for line in source:
            try:
                frame = json.loads(line)
                if frame.get('stream') == 'stdout':
                    with observation_lock:
                        observation_ready.clear()
                        output.write(frame['data'])
                        output.flush()
                elif frame.get('stream') == 'observation':
                    evidence = frame['evidence']
                    evidence.update(stdout_path=paths['stdout_path'], run_id=paths['run_id'], attempt_id=paths.get('attempt_id'))
                    with observation_lock:
                        paths['usage_evidence'] = evidence
                        observation_ready.set()
                elif frame.get('stream') == 'signal':
                    record = normalize_signal(frame.get('signal'))
                    if record is not None:
                        record['first_seen_at'] = utc_now_iso()
                        signals.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
                        signals.flush()
            except (ValueError, TypeError, KeyError, AttributeError):
                continue

    try:
        prepare_signal_file(paths['signal_path'])
        signals = open(paths['signal_path'], 'a', encoding='utf-8', errors='backslashreplace')
        out = open(paths['stdout_path'], 'w', encoding='utf-8')
        err = open(paths['stderr_path'], 'w', encoding='utf-8')
        child = subprocess.Popen(ssh_command(target, 'run', remote_prefix), env={**os.environ, **(env_override or {})},
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        receiver = threading.Thread(target=receive, args=(child.stdout, out))
        receiver.start()
        child.stdin.write(worker_input() + json.dumps(payload).encode() + b'\n')
        child.stdin.flush()
        deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
        while child.poll() is None:
            if time.time() >= payload.get('expires_at', float('inf')):
                credential_expired = True
                break
            with observation_lock:
                if budget_check and observation_ready.is_set():
                    observation_ready.clear()
                    exceeded = budget_check(paths)
                else:
                    exceeded = False
            if exceeded:
                budget_exceeded = True
                break
            if deadline and time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.1)
    except KeyboardInterrupt:
        cancelled = True
    except (OSError, ValueError) as error:
        raise CdxError('Remote SSH transport failed.', code='remote_unavailable') from error
    finally:
        if child:
            # EOF makes the worker stop its process group and remove the home.
            try:
                child.stdin.close()
            except (OSError, BrokenPipeError):
                pass
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        if receiver:
            receiver.join()
        if out:
            out.close()
        if err:
            err.close()
        if signals:
            signals.close()
        _restore_signal_handlers(handlers)
        _combine_headless_transcript(paths)
    info = {**_headless_run_info(paths, spec, start, child.returncode), 'remote': target,
            'timed_out': timed_out, 'budget_exceeded': budget_exceeded}
    if cancelled:
        error = CdxError('Remote run was cancelled.', 130)
        error.cancelled = True
        error.run_info = {**info, 'returncode': 130}
        raise error
    if credential_expired or time.time() >= payload.get('expires_at', float('inf')) or child.returncode == 123:
        error = CdxError('Remote temporary credential expired; start a new run from the controller.', code='remote_credential_expired')
        error.run_info = info
        raise error
    if child.returncode == 255 and not (timed_out or budget_exceeded):
        error = CdxError('Remote SSH connection failed or was lost.', code='remote_unavailable')
        error.run_info = info
        raise error
    if timed_out or budget_exceeded:
        info['returncode'] = 125 if budget_exceeded else 124
    if session['provider'] == 'antigravity':
        from .run_usage import antigravity_outcome
        info = antigravity_outcome(info)
        if child.returncode in (120, 121):
            info.update(returncode=1, provider_error='antigravity_not_signed_in' if child.returncode == 120 else 'antigravity_session_busy',
                        provider_message='Antigravity worker is not signed in.' if child.returncode == 120 else 'Antigravity worker session is busy.')
    return info
