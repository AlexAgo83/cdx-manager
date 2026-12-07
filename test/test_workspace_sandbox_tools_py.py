"""Real Git/RTK probes use disposable repositories and synthetic secrets only."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src import workspace_sandbox
from src.remote_run import worker_input
from src.run_signals import prepare_signal_file

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux bubblewrap confinement')


@pytest.fixture(params=['local', 'shipped-worker'])
def implementation(request):
    if request.param == 'local':
        return workspace_sandbox
    namespace = {'__name__': 'sandbox_tools_worker'}
    exec(json.loads(worker_input()), namespace)
    sandbox = {'__name__': 'sandbox_tools'}
    exec(namespace['SANDBOX_SOURCE'], sandbox)
    import types
    return types.SimpleNamespace(**sandbox)


@pytest.fixture
def repository(tmp_path):
    source = tmp_path / 'private' / 'source'
    source.mkdir(parents=True, mode=0o700)
    tree = tmp_path / 'mission'
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
               GIT_AUTHOR_NAME='Sandbox Test', GIT_AUTHOR_EMAIL='sandbox@example.invalid',
               GIT_COMMITTER_NAME='Sandbox Test', GIT_COMMITTER_EMAIL='sandbox@example.invalid')

    def git(*args):
        return subprocess.run(['git', '-C', str(source), *args], env=env, check=True, capture_output=True, text=True).stdout

    git('init')
    (source / 'tracked.txt').write_text('original\n' * 100)
    git('add', 'tracked.txt')
    git('commit', '-m', 'sandbox history')
    git('branch', 'history-branch')
    git('gc', '--prune=now')
    git('pack-refs', '--all')
    git('worktree', 'add', '-b', 'mission', str(tree))
    # Host includes and authenticated remote URLs must not enter the Git view.
    git('config', 'include.path', '/sandbox-must-not-read-host-config')
    git('config', 'remote.origin.url', 'ssh://synthetic-secret@example.invalid/repo')
    key = tmp_path / 'operator' / '.ssh' / 'id_ed25519'
    key.parent.mkdir(parents=True)
    key.write_text('SYNTHETIC PRIVATE KEY: never an operator secret\n')
    return source, tree, key


@pytest.mark.parametrize('writable', [True, False])
def test_tool_mounts_and_environment(repository, tmp_path, implementation, monkeypatch, writable):
    source, tree, key = repository
    cache = tmp_path / 'cache'
    monkeypatch.setattr(workspace_sandbox, 'CACHE', cache)
    # Shipped code carries its own globals.
    implementation.sandbox_command.__globals__['CACHE'] = cache
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/' + name)
    signal_path = tmp_path / 'artifacts' / 'signals.jsonl'
    prepare_signal_file(signal_path)
    args, env = implementation.sandbox_command(['git', 'status'], tree, network=False, writable=writable, signal_path=str(signal_path),
                                               source={'PATH': '/usr/bin', 'RTK_DB_PATH': str(key), 'SSH_AUTH_SOCK': str(key)})
    assert env['PATH'].endswith(str(Path.home() / '.local/bin'))
    assert env['RTK_DB_PATH'] == '/cache/rtk/history.db'
    assert (cache / 'rtk').is_dir()
    assert 'SSH_AUTH_SOCK' not in env
    assert env['GIT_DIR'] == '/home/agent/.git'
    assert env['GIT_COMMON_DIR'] == '/home/agent/.git'
    assert env['GIT_WORK_TREE'] == str(tree)
    assert str(source / '.git') not in args
    assert str(source / '.git' / 'config') not in args
    assert str(source / '.git' / 'objects') in args
    assert str(source / '.git' / 'refs') in args
    assert str(source / '.git' / 'packed-refs') in args
    assert str(key) not in args
    assert env['CDX_SIGNAL_FILE'] == '/tmp/cdx-signals.jsonl'
    index = args.index(str(signal_path))
    assert args[index - 1:index + 2] == ['--bind', str(signal_path), env['CDX_SIGNAL_FILE']]
    assert str(signal_path.parent) not in args
    assert args[args.index(str(tree)) + 1:].count('--bind') == 1


def test_real_git_with_selected_metadata(repository, tmp_path, implementation, monkeypatch):
    """Check the metadata subset with real Git even on namespace-less runners."""
    _, tree, _ = repository
    cache = tmp_path / 'cache'
    monkeypatch.setattr(workspace_sandbox, 'CACHE', cache)
    implementation.sandbox_command.__globals__['CACHE'] = cache
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/' + name)
    args, env = implementation.sandbox_command(['git', 'status'], tree, network=False)
    view = tmp_path / 'git-view'
    view.mkdir()
    for index, arg in enumerate(args):
        if arg == '--ro-bind' and args[index + 2].startswith('/home/agent/.git/'):
            origin = Path(args[index + 1])
            target = view / Path(args[index + 2]).relative_to('/home/agent/.git')
            if origin.is_dir():
                shutil.copytree(origin, target)
            else:
                shutil.copyfile(origin, target)
    env.update(GIT_DIR=str(view), GIT_COMMON_DIR=str(view))
    for command in (['log', '-1'], ['show', 'HEAD'], ['diff'], ['status'], ['blame', 'tracked.txt'],
                    ['branch', '-a'], ['rev-parse', '--show-toplevel']):
        result = subprocess.run(['git', *command], cwd=tree, env=env, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
    result = subprocess.run(['git', 'remote', '-v'], cwd=tree, env=env, text=True, capture_output=True, check=True)
    assert result.stdout == ''


@pytest.mark.parametrize('writable', [True, False])
def test_real_sandbox_git_rtk_and_secret_boundary(repository, tmp_path, implementation, monkeypatch, writable):
    required = os.environ.get('CDX_REQUIRE_SANDBOX_TESTS') == '1'

    def unavailable(reason):
        if required:
            pytest.fail(reason)
        pytest.skip(reason)

    if not shutil.which('bwrap'):
        unavailable('bubblewrap is unavailable')
    source, tree, key = repository
    cache = tmp_path / 'cache'
    monkeypatch.setattr(workspace_sandbox, 'CACHE', cache)
    implementation.sandbox_command.__globals__['CACHE'] = cache
    probe_args, probe_env = implementation.sandbox_command(['true'], tree, network=False)
    probe = subprocess.run(probe_args, env=probe_env, capture_output=True, text=True, timeout=15)
    if probe.returncode and ('Operation not permitted' in probe.stderr or 'No permissions' in probe.stderr):
        unavailable('bubblewrap namespaces unavailable: ' + probe.stderr.strip())
    assert probe.returncode == 0, probe.stderr
    rtk = Path(shutil.which('rtk') or Path.home() / '.local/bin/rtk')
    if not rtk.is_file():
        unavailable('install real rtk in ~/.local/bin or PATH')
    # The sandbox mounts ~/.local/bin of HOME only; a cdx profile shell has its own
    # HOME, so point HOME at the home that holds the rtk found on PATH.
    if rtk.parent.name == 'bin' and rtk.parent.parent.name == '.local':
        monkeypatch.setenv('HOME', str(rtk.parent.parent.parent))
    # PATH deliberately omits ~/.local/bin, as on noninteractive SSH launches.
    tool_env = {'PATH': os.defpath, 'GH_TOKEN': 'synthetic-secret', 'GIT_CONFIG_GLOBAL': str(key)}
    script = r'''
import json, os, pathlib, sqlite3, subprocess, sys

def git(*args):
    return subprocess.check_output(['git', *args], text=True, stderr=subprocess.STDOUT)

assert 'sandbox history' in git('log', '-1', '--oneline')
assert 'original' in git('show', 'HEAD:tracked.txt')
assert 'Sandbox Test' in git('blame', 'tracked.txt')
assert 'history-branch' in git('branch', '-a')
assert git('rev-parse', '--show-toplevel').strip() == os.getcwd()
assert git('status', '--porcelain') == ''
assert git('diff') == ''
with open(os.environ['CDX_SIGNAL_FILE'], 'a', encoding='utf-8') as output:
    output.write(json.dumps({'level': 'warning', 'text': 'Signal from the sandbox'}) + '\n')
if sys.argv[3] == 'True':
    pathlib.Path('tracked.txt').write_text('changed\n')
    assert '+changed' in git('diff')
    assert 'tracked.txt' in git('status', '--porcelain')
else:
    try:
        pathlib.Path('tracked.txt').write_text('changed\n')
    except OSError:
        pass
    else:
        raise AssertionError('review checkout is writable')
assert git('remote', '-v') == ''
assert git('config', '--get', 'credential.helper').strip() == ''
assert subprocess.run(['git', 'config', '--get', 'include.path']).returncode == 1
assert subprocess.run(['git', 'add', 'tracked.txt'], capture_output=True).returncode != 0
for name in (sys.argv[1], '/home/agent/.ssh/id_ed25519', '/home/agent/.gitconfig', sys.argv[2]):
    try:
        pathlib.Path(name).read_bytes()
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError('host path readable: ' + name)
subprocess.run(['rtk', '--version'], check=True)
subprocess.run(['rtk', 'git', 'log', '--oneline'], check=True)
subprocess.run(['rtk', 'git', 'status'], check=True)
subprocess.run(['rtk', 'gain'], check=True)
db = pathlib.Path(os.environ['RTK_DB_PATH'])
assert db.is_file()
with sqlite3.connect(db) as connection:
    assert connection.execute('select count(*) from commands').fetchone()[0] > 0
'''
    signal_path = tmp_path / 'artifacts' / 'signals.jsonl'
    prepare_signal_file(signal_path)
    args, env = implementation.sandbox_command(
        ['python3', '-c', script, str(key), str(source / '.git/config'), str(writable)], tree,
        network=False, writable=writable, source=tool_env, signal_path=str(signal_path))
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (cache / 'rtk/history.db').is_file()
    assert json.loads(signal_path.read_text()) == {'level': 'warning', 'text': 'Signal from the sandbox'}


def test_user_toolchains_are_mounted_read_only_and_discoverable(tmp_path, implementation, monkeypatch):
    home = tmp_path / 'operator'
    for name in ('.local/bin', '.local/lib/python3.12/site-packages', '.local/share/uv/python',
                 '.cargo/bin', '.nvm/versions/node/v9.11.2/bin', '.nvm/versions/node/v22.1.0/bin', '.ssh'):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv('HOME', str(home))
    tree = tmp_path / 'checkout'
    tree.mkdir()
    cache = tmp_path / 'cache'
    monkeypatch.setattr(workspace_sandbox, 'CACHE', cache)
    implementation.sandbox_command.__globals__['CACHE'] = cache
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/' + name)
    args, env = implementation.sandbox_command(['python3'], tree, network=False, source={'PATH': '/usr/bin'})
    for name in ('.local/lib', '.local/share/uv/python', '.cargo/bin'):
        index = args.index(str(home / name))
        assert args[index - 1:index + 2] == ['--ro-bind', str(home / name), str(home / name)]
    assert str(home) not in args and str(home / '.ssh') not in args
    assert env['PYTHONPATH'] == str(home / '.local/lib/python3.12/site-packages')
    assert env['PATH'].split(os.pathsep) == ['/usr/bin', str(home / '.cargo/bin'),
                                             str(home / '.nvm/versions/node/v22.1.0/bin'), str(home / '.local/bin')]


@pytest.fixture
def linked_tools(tmp_path, implementation, monkeypatch):
    home = tmp_path / 'operator'
    local_bin = home / '.local/bin'
    local_bin.mkdir(parents=True)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setitem(implementation.sandbox_command.__globals__, 'CACHE', tmp_path / 'cache')
    tree = tmp_path / 'checkout'
    tree.mkdir()

    def executable(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755)
        return path

    cdx = home / '.local/share/cdx-manager/1.2.3'
    executable(cdx / 'bin/cdx', '#!/bin/sh\ncat "$(dirname "$(readlink -f "$0")")/../VERSION"\n')
    (cdx / 'VERSION').write_text('1.2.3\n')
    (cdx.parent / 'current').symlink_to(cdx, target_is_directory=True)
    (local_bin / 'cdx').symlink_to('../share/cdx-manager/current/bin/cdx')

    pipx = home / '.local/share/pipx/venvs/example'
    python = shutil.which('python3', path=os.defpath)
    subprocess.run([python, '-m', 'venv', '--without-pip', str(pipx)], check=True)
    executable(pipx / 'bin/pipx-example', f'#!{pipx}/bin/python\nimport sys\nprint(sys.prefix)\n')
    (local_bin / 'pipx-example').symlink_to(pipx / 'bin/pipx-example')
    executable(pipx.parent / 'unrelated/bin/unused', '#!/bin/sh\nexit 0\n')

    uv = home / '.local/share/uv/tools/example'
    (local_bin / 'uv-example').symlink_to(executable(uv / 'bin/example', '#!/bin/sh\necho uv\n'))
    npm = home / '.npm-global/lib/node_modules/@scope/example'
    (local_bin / 'logics-manager').symlink_to(executable(npm / 'dist/cli.mjs', '#!/bin/sh\necho npm\n'))

    blocked = {
        'cdx-state': home / '.cdx/bin/example',
        'config': home / '.config/bin/example',
        'pipx-logs': pipx.parent.parent / 'logs/example',
        'outside': tmp_path / 'outside/bin/example',
        'auth-file': home / 'tools/with-auth/bin/example',
        'config-override': home / 'tools/custom-config/bin/example',
        'state-alias': home / 'tools/redirected-state/bin/example',
    }
    for name, path in blocked.items():
        (local_bin / name).symlink_to(executable(path, '#!/bin/sh\nexit 0\n'))
    (blocked['auth-file'].parents[1] / 'auth.json').write_text('{"value": "fake credential"}\n')
    (home / '.local/state').symlink_to(blocked['state-alias'].parents[1], target_is_directory=True)
    (local_bin / 'dangling').symlink_to(home / 'missing')
    (local_bin / 'cycle').symlink_to('cycle')
    source = {'PATH': os.defpath, 'XDG_DATA_HOME': str(home / '.local/share'),
              'XDG_CONFIG_HOME': str(blocked['config-override'].parents[1])}
    return home, tree, source, (cdx, pipx, uv, npm), blocked


def test_linked_tool_mounts_use_only_selected_installations(linked_tools, implementation, monkeypatch):
    home, tree, source, packages, blocked = linked_tools
    which = shutil.which
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/bwrap'
                        if name == 'bwrap' else which(name, path=path))
    args, _ = implementation.sandbox_command(['cdx'], tree, network=False, source=source)
    mounts = {Path(args[i + 1]) for i, arg in enumerate(args) if arg == '--ro-bind'}
    assert {path for path in mounts if path.is_relative_to(home)} == {home / '.local/bin', *packages}
    assert args[-1] == str(home / '.local/bin/cdx')
    alias = args.index('--symlink')
    assert args[alias + 1:alias + 3] == [str(packages[0]), str(packages[0].parent / 'current')]
    for name, path in blocked.items():
        assert not any(path.is_relative_to(mount) for mount in mounts)
        with pytest.raises(RuntimeError, match='outside the permitted toolchains'):
            implementation.sandbox_command([name], tree, network=False, source=source)


def test_linked_tool_target_must_be_owned_by_operator(linked_tools, implementation, monkeypatch):
    _, tree, source, (cdx, _, _, _), _ = linked_tools
    stat_path = Path.stat

    def foreign_target(path, *, follow_symlinks=True):
        info = stat_path(path, follow_symlinks=follow_symlinks)
        if path == cdx / 'bin/cdx':
            return os.stat_result((*info[:4], os.getuid() + 1, *info[5:]))
        return info

    monkeypatch.setattr(Path, 'stat', foreign_target)
    which = shutil.which
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/bwrap'
                        if name == 'bwrap' else which(name, path=path))
    with pytest.raises(RuntimeError, match='outside the permitted toolchains'):
        implementation.sandbox_command(['cdx'], tree, network=False, source=source)


def test_linked_tools_run_inside_sandbox(linked_tools, implementation):
    required = os.environ.get('CDX_REQUIRE_SANDBOX_TESTS') == '1'

    def unavailable(reason):
        if required:
            pytest.fail(reason)
        pytest.skip(reason)

    home, tree, source, (_, pipx, _, _), blocked = linked_tools
    if not shutil.which('bwrap', path=source['PATH']):
        unavailable('bubblewrap is unavailable')
    command = '''
set -eu
test "$(cdx)" = 1.2.3
test "$(pipx-example)" = "$1"
test "$(uv-example)" = uv
test "$(logics-manager)" = npm
if touch "$1/must-not-write"; then exit 1; fi
shift
for target do
    test ! -e "$target"
done
'''
    args, env = implementation.sandbox_command(
        ['sh', '-c', command, 'sh', str(pipx), *map(str, blocked.values()),
         str(home / '.local/share/pipx/venvs/unrelated')], tree, network=False, source=source)
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode and result.stderr.startswith('bwrap:') and (
            'Operation not permitted' in result.stderr or 'No permissions' in result.stderr):
        unavailable('bubblewrap namespaces unavailable: ' + result.stderr.strip())
    assert result.returncode == 0, result.stdout + result.stderr
