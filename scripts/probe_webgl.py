"""Print the WebGL renderer from headless Chromium inside workspace isolation."""

import argparse
import html
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from src.workspace_sandbox import sandbox_command

PAGE = """<!doctype html><body><script>
const canvas = document.createElement('canvas');
const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
let renderer = 'WebGL unavailable';
if (gl) {
    const debug = gl.getExtension('WEBGL_debug_renderer_info');
    renderer = gl.getParameter(debug ? debug.UNMASKED_RENDERER_WEBGL : gl.RENDERER);
}
const result = document.createElement('pre');
result.id = 'renderer';
result.textContent = renderer;
document.body.appendChild(result);
</script>"""


def main(argv=None, *, stdout=None, stderr=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cwd', type=Path, required=True, help='Isolated workspace directory')
    parser.add_argument('--chromium', default='chromium', help='Chromium executable in a permitted toolchain')
    parser.add_argument('--gpu', action='store_true', help='Opt in to host GPU passthrough')
    args = parser.parse_args(argv)
    command = [args.chromium, '--headless', '--ozone-platform=headless', '--no-sandbox',
               '--use-gl=angle', '--use-angle=gl', '--enable-webgl', '--ignore-gpu-blocklist',
               '--disable-software-rasterizer', '--disable-background-networking',
               '--user-data-dir=/tmp/cdx-webgl', '--dump-dom', '--virtual-time-budget=5000',
               'data:text/html,' + quote(PAGE)]
    try:
        command, env = sandbox_command(command, args.cwd, network=False, writable=False, gpu=args.gpu)
        result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=45)
        match = re.search(r'<pre id="renderer">([^<]*)</pre>', result.stdout)
        if result.returncode or not match:
            raise RuntimeError('Chromium WebGL probe failed: ' + result.stderr.strip())
        renderer = html.unescape(match[1])
        print(renderer, file=stdout)
        return 1 if renderer == 'WebGL unavailable' else 0
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
