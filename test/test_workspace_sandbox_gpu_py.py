"""GPU argument generation for local and shipped isolation, without GPU hardware."""

import io
import json
import shutil
import stat
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import probe_webgl
from src import workspace_sandbox
from src.cli_args import _parse_run_args
from src.commands.runs import _detached_child_argv
from src.errors import CdxArgumentError
from src.remote_run import worker_input

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux GPU confinement')


@pytest.fixture(params=['local', 'shipped-worker'])
def implementation(request, monkeypatch, tmp_path):
    if request.param == 'local':
        module = workspace_sandbox
    else:
        worker = {'__name__': 'gpu_worker'}
        exec(json.loads(worker_input()), worker)
        namespace = {'__name__': 'gpu_sandbox'}
        exec(worker['SANDBOX_SOURCE'], namespace)
        module = types.SimpleNamespace(**namespace)
    monkeypatch.setitem(module.sandbox_command.__globals__, 'CACHE', tmp_path / 'cache')
    monkeypatch.setattr(shutil, 'which', lambda name, path=None: '/usr/bin/' + name)
    return module


@pytest.fixture
def gpu_host(monkeypatch):
    devices = set()
    directories = set()
    vendors = {}
    symlinks = set()
    original = {name: getattr(Path, name) for name in ('exists', 'is_dir', 'is_symlink', 'lstat', 'glob', 'is_file', 'read_text')}

    def gpu_path(path):
        return str(path).startswith(('/dev/dxg', '/dev/nvidia', '/dev/dri', '/usr/lib/wsl', '/sys/class/drm'))

    monkeypatch.setattr(Path, 'exists', lambda p: str(p) in devices | directories if gpu_path(p) else original['exists'](p))
    monkeypatch.setattr(Path, 'is_dir', lambda p: str(p) in directories if gpu_path(p) else original['is_dir'](p))
    monkeypatch.setattr(Path, 'is_symlink', lambda p: str(p) in symlinks if gpu_path(p) else original['is_symlink'](p))
    monkeypatch.setattr(Path, 'lstat', lambda p: types.SimpleNamespace(st_mode=stat.S_IFCHR) if str(p) in devices else original['lstat'](p))
    monkeypatch.setattr(Path, 'glob', lambda p, pattern: iter(Path(value) for value in sorted(devices) if Path(value).parent == p)
                        if str(p) in ('/dev', '/dev/dri') else original['glob'](p, pattern))
    monkeypatch.setattr(Path, 'is_file', lambda p: str(p) in vendors if str(p).startswith('/sys/class/drm') else original['is_file'](p))
    monkeypatch.setattr(Path, 'read_text', lambda p, *a, **kw: vendors[str(p)] if str(p) in vendors else original['read_text'](p, *a, **kw))
    return devices, directories, vendors, symlinks


def test_gpu_off_preserves_arguments_and_environment(implementation, gpu_host, tmp_path):
    devices, directories, _, _ = gpu_host
    devices.add('/dev/dxg')
    directories.add('/usr/lib/wsl/lib')
    source = {'PATH': '/usr/bin', 'LD_LIBRARY_PATH': '/host/private', 'GALLIUM_DRIVER': 'fake',
              'MESA_D3D12_DEFAULT_ADAPTER_NAME': 'Intel'}
    expected = implementation.sandbox_command(['true'], tmp_path, network=False, source=source)
    actual = implementation.sandbox_command(['true'], tmp_path, network=False, gpu=False, source=source)
    assert actual == expected
    args, env = actual
    assert '--dev-bind' not in args
    assert '/usr/lib/wsl/lib' not in args
    assert not {'LD_LIBRARY_PATH', 'GALLIUM_DRIVER', 'MESA_D3D12_DEFAULT_ADAPTER_NAME'} & env.keys()


@pytest.mark.parametrize('network', [False, True])
def test_wsl_gpu_adds_only_dxg_and_libraries(implementation, gpu_host, tmp_path, network):
    devices, directories, _, _ = gpu_host
    devices.update(('/dev/dxg', '/dev/nvidia0', '/dev/dri/renderD128'))
    directories.add('/usr/lib/wsl/lib')
    baseline, clean = implementation.sandbox_command(['true'], tmp_path, network=network)
    args, env = implementation.sandbox_command(['true'], tmp_path, network=network, gpu=True)
    added = ['--dev-bind', '/dev/dxg', '/dev/dxg', '--ro-bind', '/usr/lib/wsl/lib', '/usr/lib/wsl/lib']
    index = args.index('--dev-bind')
    assert args[index:index + len(added)] == added
    assert args[:index] + args[index + len(added):] == baseline
    assert env == {**clean, 'LD_LIBRARY_PATH': '/usr/lib/wsl/lib', 'GALLIUM_DRIVER': 'd3d12',
                   'MESA_D3D12_DEFAULT_ADAPTER_NAME': 'NVIDIA'}
    assert '--cap-drop' in args and 'ALL' in args


def test_native_gpu_uses_individual_nvidia_nodes_only(implementation, gpu_host, tmp_path):
    devices, _, vendors, _ = gpu_host
    devices.update(('/dev/nvidia0', '/dev/nvidiactl', '/dev/nvidia-uvm', '/dev/nvidia-uvm-tools',
                    '/dev/nvidia-modeset', '/dev/nvidia-caps', '/dev/dri/card0',
                    '/dev/dri/renderD128', '/dev/dri/renderD129'))
    vendors.update({'/sys/class/drm/renderD128/device/vendor': '0x8086\n',
                    '/sys/class/drm/renderD129/device/vendor': '0x10de\n'})
    baseline, clean = implementation.sandbox_command(['true'], tmp_path, network=False)
    args, env = implementation.sandbox_command(['true'], tmp_path, network=False, gpu=True)
    expected = ['/dev/nvidia-uvm', '/dev/nvidia-uvm-tools', '/dev/nvidia0', '/dev/nvidiactl', '/dev/dri/renderD129']
    added = [value for path in expected for value in ('--dev-bind', path, path)]
    index = args.index('--dev-bind')
    assert args[index:index + len(added)] == added
    assert args[:index] + args[index + len(added):] == baseline
    assert env == clean


@pytest.mark.parametrize('failure', ['missing-device', 'missing-libraries', 'device-symlink', 'library-symlink', 'regular-file'])
def test_gpu_fails_closed(implementation, gpu_host, tmp_path, monkeypatch, failure):
    devices, directories, _, symlinks = gpu_host
    if failure != 'missing-device':
        devices.add('/dev/dxg')
    if failure != 'missing-libraries':
        directories.add('/usr/lib/wsl/lib')
    if failure == 'device-symlink':
        symlinks.add('/dev/dxg')
    if failure == 'library-symlink':
        symlinks.add('/usr/lib/wsl/lib')
    if failure == 'regular-file':
        monkeypatch.setattr(Path, 'lstat', lambda p: types.SimpleNamespace(st_mode=stat.S_IFREG))
    with pytest.raises(RuntimeError, match='GPU passthrough requires'):
        implementation.sandbox_command(['true'], tmp_path, network=False, gpu=True)


def test_probe_prints_renderer_from_sandbox(tmp_path):
    output = io.StringIO()
    with patch.object(probe_webgl, 'sandbox_command', return_value=(['fake-bwrap'], {'CI': '1'})) as sandbox, \
            patch.object(probe_webgl.subprocess, 'run', return_value=types.SimpleNamespace(
                returncode=0, stdout='<pre id="renderer">ANGLE (NVIDIA, D3D12)</pre>', stderr='')) as run:
        assert probe_webgl.main(['--cwd', str(tmp_path), '--gpu'], stdout=output) == 0
    assert output.getvalue() == 'ANGLE (NVIDIA, D3D12)\n'
    assert sandbox.call_args.kwargs == {'network': False, 'writable': False, 'gpu': True}
    assert '--disable-software-rasterizer' in sandbox.call_args.args[0]
    assert run.call_args.args[0] == ['fake-bwrap']
    assert run.call_args.kwargs['env'] == {'CI': '1'}


@pytest.mark.parametrize('stdout', ['', '<pre id="renderer">WebGL unavailable</pre>'])
def test_probe_reports_failure(tmp_path, stdout):
    with patch.object(probe_webgl, 'sandbox_command', return_value=(['fake-bwrap'], {})), \
            patch.object(probe_webgl.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=stdout, stderr='')):
        assert probe_webgl.main(['--cwd', str(tmp_path)], stdout=io.StringIO(), stderr=io.StringIO()) == 1


def test_run_gpu_requires_isolation_and_survives_detach():
    base = ['work', '--cwd', '.', '--prompt', 'Probe WebGL', '--json']
    assert _parse_run_args(base)['gpu'] is False
    with pytest.raises(CdxArgumentError, match='--gpu requires --isolate-workspace'):
        _parse_run_args([*base, '--gpu'])
    parsed = _parse_run_args([*base, '--isolate-workspace', '--gpu', '--detach'])
    child = _parse_run_args(_detached_child_argv(parsed, '/prompt.txt', 'work', '.')[1:])
    assert child['gpu'] is True and child['isolate_workspace'] is True
