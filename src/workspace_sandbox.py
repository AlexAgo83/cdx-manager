"""Linux workspace confinement shared with the cdx-manager integration patch.

Expose tools, caches, one checkout and its isolated conversation transcripts.
Never expose the operator's home or host processes.
Provider authentication is the only credential deliberately passed to the provider.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

CACHE = Path.home() / ".cdx" / "shared-cache"

# Installed before any untrusted command, in the namespace owned by pasta.
NETWORK_RULES = """table inet mission_egress {
    chain output {
        type filter hook output priority 0; policy accept;
        oif "lo" accept
        ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8,
                   169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } reject
        ip6 daddr { ::1, fc00::/7, fe80::/10 } reject
    }
}
"""
PUBLIC_RESOLV_CONF = "nameserver 1.1.1.1\nnameserver 9.9.9.9\n"

# Keep the trusted setup outside the agent's filesystem/PID/user namespaces.
CLAUDE_STDIN_EXEC = """
import json
import os
import sys
token = json.loads(sys.stdin.buffer.readline())
os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
os.execv(sys.argv[1], sys.argv[1:])
"""

NETWORK_SETUP = r"""
import pathlib
import subprocess
import sys
import tempfile
try:
    subprocess.run([sys.argv[1], "-f", "-"], input=RULES, text=True,
                   check=True, timeout=15)
    with tempfile.TemporaryDirectory(prefix="mission-dns-") as directory:
        resolver = pathlib.Path(directory) / "resolv.conf"
        resolver.write_text(RESOLVER)
        args = sys.argv[2:]
        index = args.index("--")
        args[index:index] = ["--ro-bind", str(resolver), "/etc/resolv.conf"]
        status = subprocess.call(args)
except (OSError, subprocess.SubprocessError) as error:
    print("Isolated mission network setup failed: " + str(error), file=sys.stderr)
    sys.exit(1)
sys.exit(status)
"""


@contextmanager
def private_auth_home(auth):
    """Keep a sanitized credential in verified memory-backed, private storage."""
    location = Path('/dev/shm').resolve()
    mounts = [row.split() for row in Path('/proc/mounts').read_text().splitlines()]
    enclosing = [row for row in mounts if Path(row[1]) == location or Path(row[1]) in location.parents]
    if not enclosing or max(enclosing, key=lambda row: len(row[1]))[2] != 'tmpfs':
        raise RuntimeError('Isolated Codex runs require memory-backed /dev/shm')
    if auth.get('tokens', {}).get('refresh_token') != '':
        raise RuntimeError('Refusing a rotating sandbox credential')
    with tempfile.TemporaryDirectory(prefix='cdx-observation-', dir=location) as directory:
        path = Path(directory) / 'auth.json'
        with open(path, 'x', opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            json.dump(auth, handle)
        (Path(directory) / 'sessions').mkdir(mode=0o700)
        yield directory


ANTIGRAVITY_TOKEN_PATH = ".gemini/antigravity-cli/antigravity-oauth-token"
# Candidate endpoints extracted from agy 1.4.12; live acceptance is pending.
ANTIGRAVITY_DESTINATIONS = ("oauth2.googleapis.com", "cloudcode-pa.googleapis.com",
                            "daily-cloudcode-pa.googleapis.com")


def antigravity_token():
    path = Path.home() / ANTIGRAVITY_TOKEN_PATH
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise RuntimeError("Antigravity worker is not signed in; sign in once on the worker.") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or not info.st_size
            or any(parent.is_symlink() for parent in path.parents)):
        raise RuntimeError("Antigravity worker session file is unsafe; restore an owner-only regular token file.")
    return path


def antigravity_secrets():
    text = antigravity_token().read_text().strip()

    def values(value):
        if isinstance(value, dict):
            return [item for child in value.values() for item in values(child)]
        if isinstance(value, list):
            return [item for child in value for item in values(child)]
        return [value] if isinstance(value, str) and value else []

    try:
        return [text, *values(json.loads(text))]
    except ValueError:
        return [text]


@contextmanager
def antigravity_attempt(parent="/dev/shm"):
    import fcntl

    location = Path(parent).resolve()
    mounts = [row.split() for row in Path('/proc/mounts').read_text().splitlines()]
    enclosing = [row for row in mounts if Path(row[1]) == location or Path(row[1]) in location.parents]
    if not enclosing or max(enclosing, key=lambda row: len(row[1]))[2] != 'tmpfs':
        raise RuntimeError('Antigravity attempts require memory-backed storage')
    token = antigravity_token()
    # Lock the file itself without modifying it; every cdx attempt uses this inode.
    with token.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Antigravity worker session is busy with another attempt.") from None
        with tempfile.TemporaryDirectory(prefix="cdx-agy-", dir=parent) as directory:
            yield directory


def clean_env(source: dict) -> dict:
    allowed = ("PATH", "LANG", "LC_ALL", "TERM", "TZ")
    env = {key: source[key] for key in allowed if key in source}
    home = Path.home()
    # The box HOME is empty: expose installed tool bins and user site-packages (pip), read-only.
    nodes = sorted(home.glob(".nvm/versions/node/*/bin"),
                   key=lambda p: [int(n) for n in re.findall(r"\d+", p.parent.name)])
    tools = [str(p) for p in (home / ".cargo/bin", *nodes[-1:]) if p.is_dir()]
    env["PATH"] = os.pathsep.join([source.get("PATH", os.defpath), *tools, str(home / ".local/bin")])
    sites = sorted((home / ".local/lib").glob("python*/site-packages"))
    if sites:
        env["PYTHONPATH"] = os.pathsep.join(map(str, sites))
    env.update(HOME="/home/agent", XDG_CONFIG_HOME="/home/agent/.config",
               XDG_CACHE_HOME="/cache", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="",
               GH_CONFIG_DIR="/home/agent/.config/gh", NPM_CONFIG_CACHE="/cache/npm",
               PIP_CACHE_DIR="/cache/pip", UV_CACHE_DIR="/cache/uv",
               RTK_DB_PATH="/cache/rtk/history.db",
               # Cache users have different mount paths; their GC cannot identify each other's browsers.
               PLAYWRIGHT_BROWSERS_PATH="/cache/playwright", PLAYWRIGHT_SKIP_BROWSER_GC="1", CI="1")
    return env


def parse_ro_inputs(values):
    inputs = {}
    reserved = set(clean_env({})) | {"HOMEDRIVE", "HOMEPATH", "USERPROFILE", "PWD", "OLDPWD", "LANG", "LC_ALL", "TERM", "TZ", "PYTHONPATH", "AGY_CLI_DISABLE_AUTO_UPDATE"}
    for value in values:
        name, separator, path = value.partition("=")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise RuntimeError("--ro-input requires an environment variable name matching [A-Z][A-Z0-9_]*.")
        if (name in reserved or name.startswith(("CDX_", "CODEX_", "CLAUDE_", "ANTHROPIC_", "OPENAI_",
                                                "AGY_", "GEMINI_", "GOOGLE_", "AWS_", "AZURE_", "GIT_", "XDG_"))
                or re.search(r"(?:^|_)(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIALS?)(?:_|$)", name)):
            raise RuntimeError("--ro-input uses a reserved environment variable: " + name)
        if not separator or not path or "\x00" in path:
            raise RuntimeError("--ro-input requires NAME=PATH with a nonempty directory path.")
        if name in inputs:
            raise RuntimeError("--ro-input repeats an environment variable: " + name)
        inputs[name] = os.path.abspath(os.path.expanduser(path))
    return inputs


def configured_private_paths(source, *, extra_names=()):
    for name, value in source.items():
        if value and (name in ("CDX_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTHROPIC_CONFIG_DIR",
                               "XDG_CONFIG_HOME",
                               "GH_CONFIG_DIR", "DOCKER_CONFIG", "KUBECONFIG", "SSH_AUTH_SOCK",
                               "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GOOGLE_APPLICATION_CREDENTIALS",
                               "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", *extra_names)
                      or (name.endswith(("_PATH", "_FILE", "_DIR"))
                          and re.search(r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", name))):
            yield from (Path(part).expanduser() for part in value.split(os.pathsep) if part)


def validate_ro_inputs(inputs, tree, *, source=None, protected_paths=()):
    """Validate on the execution host without traversing input contents."""
    if not inputs:
        return {}
    if not hasattr(os, "getuid"):
        raise RuntimeError("--ro-input requires POSIX workspace isolation.")
    source = os.environ if source is None else source
    inputs = parse_ro_inputs([name + "=" + path for name, path in inputs.items()])
    home = Path.home()
    protected = [Path(tree), CACHE, home / ".cdx", home / "Library", *map(Path, protected_paths)]
    # Hidden home entries include provider configuration, SSH and cloud credentials.
    protected += list(home.glob(".*"))
    protected += [Path(path) for path in ("/proc", "/sys", "/dev", "/run", "/etc/shadow", "/etc/gshadow", "/etc/ssh", "/etc/ssl/private", "/etc/krb5.keytab")]
    protected += [home / name for name in (".config", ".local", ".ssh", ".aws", ".azure", ".codex", ".claude", ".gemini", ".gnupg")]
    protected.extend(configured_private_paths(source, extra_names=("XDG_DATA_HOME",)))
    protected = [path.resolve() for path in protected]
    validated = {}
    for name, value in inputs.items():
        path = Path(value)
        try:
            info = path.lstat()
        except OSError as error:
            raise RuntimeError("--ro-input directory is unavailable: " + value) from error
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError("--ro-input must be a directory owned by the current user, not a symlink: " + value)
        path = path.resolve()
        if any(path == other or path in other.parents or other in path.parents for other in protected):
            raise RuntimeError("--ro-input overlaps the workspace, configuration, state or credentials: " + value)
        validated[name] = str(path)
    return validated


def private_tool_entry(name):
    return bool(re.fullmatch(
        r"(?:\.(?:cdx|codex|claude|config|ssh|aws|azure|gemini|gnupg|git|kube|docker|cache|"
        r"npmrc|pypirc|netrc|git-credentials|env(?:\..*)?)|keyrings|id_(?:rsa|dsa|ecdsa|ed25519)|"
        r"(?:auth|oauth|credentials?|secrets?|tokens?|passwords?)(?:\.(?:json|toml|ya?ml|ini|txt|db))?|"
        r".+\.(?:key|p12|pfx)|(?:private|id_|.*secret|.*key).*\.pem)", name.lower()
    ))


def tool_link_route(link):
    """Track symlinks needed to reach the executable at its original path."""
    path = Path(link.anchor)
    remaining = list(link.parts[1:])
    aliases = {}
    while remaining:
        part, *remaining = remaining
        if part == "..":
            path = path.parent
            continue
        entry = path / part
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode):
            # resolve(strict=True) also rejects loops and dangling links.
            aliases[entry] = (entry.resolve(strict=True), info.st_uid)
            target = entry.readlink()
            if target.is_absolute():
                path = Path(target.anchor)
                target = target.relative_to(path)
            remaining = [*target.parts, *remaining]
        else:
            path = entry
    return path, aliases


def private_tool_paths(home, source, protected_paths):
    protected = set()
    defaults = (".cdx", ".config", ".ssh", ".codex", ".claude", ".gemini", ".aws", ".azure",
                ".gnupg", ".kube", ".docker", ".cache", ".local/state", ".local/share/keyrings")
    for path in (*configured_private_paths(source, extra_names=("XDG_STATE_HOME", "XDG_CACHE_HOME")),
                 *map(Path, protected_paths), *(home / name for name in defaults)):
        protected.add(path.absolute())
        try:
            protected.add(path.resolve())
        except (OSError, RuntimeError):
            continue
    return protected


def overlaps_paths(path, protected):
    return any(path == other or path in other.parents or other in path.parents for other in protected)


def tool_link_mounts(home, paths, protected):
    local_bin = home / ".local/bin"
    if local_bin not in paths:
        return [], {}
    uid = os.getuid()

    def safe_path(path):
        if home not in path.parents:
            return False
        parts = path.relative_to(home).parts
        # Hidden home trees are private unless they are known tool locations.
        return (all(not (part.startswith(".") and part not in
                         {".local", ".npm-global", ".npm-packages", ".nvm", ".cargo", ".rustup", ".venv"})
                    and not private_tool_entry(part) and part.lower() not in {"state", "logs", "cache"}
                    for part in parts)
                and not overlaps_paths(path, protected))

    def overlaps_private_entry(directory):
        def fail(error):
            raise error

        return any(private_tool_entry(name)
                   for _, directories, files in os.walk(directory, onerror=fail)
                   for name in (*directories, *files))

    directories = {}
    selected = set()
    links = {}
    mounted = [path.resolve() for path in paths]
    for link in sorted(local_bin.iterdir()):
        try:
            if not link.is_symlink():
                continue
            target, route = tool_link_route(link)
            info = target.stat()
            if (not safe_path(target) or not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                    or not os.access(target, os.X_OK)
                    or any(owner != uid or not safe_path(alias) or not safe_path(resolved)
                           for alias, (resolved, owner) in route.items())):
                continue
            if not any(target.is_relative_to(path) for path in mounted):
                directory = target.parent
                # Pick the package or venv root for entry points under bin/.
                containers = {"share", "lib", "opt", "tools", "venvs", "node_modules"}
                if (directory.name == "bin" and home in directory.parent.parents
                        and directory.parent.name not in {".local", ".npm-global", ".npm-packages", ".cargo", *containers}):
                    directory = directory.parent
                # npm entry points can live several directories below the package.
                for parent in target.parents:
                    scope = parent.parent
                    if ((scope.name == "node_modules" and not parent.name.startswith("@"))
                            or (scope.name.startswith("@") and scope.parent.name == "node_modules")):
                        directory = parent
                        break
                # A standalone executable in a shared container needs only a file bind.
                if directory == home or directory.name in containers:
                    directory = target
                if directory not in directories:
                    directories[directory] = (safe_path(directory) and directory.stat().st_uid == uid
                                              and (directory == target or not overlaps_private_entry(directory)))
                if not directories[directory]:
                    continue
                selected.add(directory)
            links.update({alias: resolved for alias, (resolved, _) in route.items()})
        except (OSError, RuntimeError):
            # Missing or unreadable installs should not prevent unrelated tools from launching.
            continue
    aliases = {alias: resolved for alias, resolved in links.items()
               if not any(alias.is_relative_to(path) for path in (*mounted, *selected))}
    return sorted(path for path in selected if not selected.intersection(path.parents)), aliases


def gpu_passthrough() -> tuple[list[str], dict]:
    """Expose only headless GPU device nodes and the WSL userspace bridge."""
    dxg = Path("/dev/dxg")
    env = {}
    libraries = None
    if dxg.exists():
        devices = [dxg]
        libraries = Path("/usr/lib/wsl/lib")
        if libraries.is_symlink() or not libraries.is_dir():
            raise RuntimeError("GPU passthrough requires /usr/lib/wsl/lib on WSL2")
        env = {"LD_LIBRARY_PATH": str(libraries), "GALLIUM_DRIVER": "d3d12",
               "MESA_D3D12_DEFAULT_ADAPTER_NAME": "NVIDIA"}
    else:
        devices = sorted(path for path in Path("/dev").glob("nvidia*")
                         if re.fullmatch(r"nvidia(?:[0-9]+|ctl|-uvm|-uvm-tools)", path.name))
        for path in sorted(Path("/dev/dri").glob("renderD*")):
            if not re.fullmatch(r"renderD[0-9]+", path.name):
                continue
            vendor = Path("/sys/class/drm") / path.name / "device/vendor"
            if vendor.is_file() and vendor.read_text().strip().lower() == "0x10de":
                devices.append(path)
        if not devices:
            raise RuntimeError("GPU passthrough requires /dev/dxg, NVIDIA devices or NVIDIA DRM render nodes")
    args = []
    for path in devices:
        if path.is_symlink() or not stat.S_ISCHR(path.lstat().st_mode):
            raise RuntimeError("GPU passthrough requires a non-symlink character device: " + str(path))
        args += ["--dev-bind", str(path), str(path)]
    if libraries:
        args += ["--ro-bind", str(libraries), str(libraries)]
    return args, env


def sandbox_command(command: list[str], tree: Path, *, network: bool, writable: bool = True,
                    gpu: bool = False, source: dict | None = None, auth_home: str = "", provider: str = "", observation_home: str = "", ollama_relay: str = "", claude_token_stdin: bool = False, conversation_home: str = "", settings_paths: tuple[str, ...] = (), ro_inputs: dict | None = None, protected_paths: tuple[str, ...] = (), signal_path: str = "") -> tuple[list[str], dict]:
    source = os.environ if source is None else source
    private_paths = (*protected_paths, *settings_paths, *filter(None, (auth_home, observation_home, conversation_home)))
    inputs = validate_ro_inputs(ro_inputs or {}, tree, source=source, protected_paths=private_paths)
    env = clean_env(source)
    binary = shutil.which(command[0], path=env["PATH"])
    bwrap = shutil.which("bwrap", path=source.get("PATH"))
    if not binary or not bwrap:
        raise RuntimeError("Workspace isolation requires bubblewrap and " + command[0])
    if tree.is_symlink() or not tree.is_dir():
        raise RuntimeError("Workspace must be a directory")
    tree = tree.resolve()
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / "rtk").mkdir(exist_ok=True)
    # Provider transport uses the same restricted egress, even for read-only tools.
    online = bool(network or (provider and provider != "ollama"))
    if online:
        pasta = shutil.which("pasta", path=source.get("PATH"))
        nft = shutil.which("nft", path=os.defpath + ":/usr/sbin:/sbin")
        python = shutil.which("python3", path=source.get("PATH"))
        if not pasta or not nft or not python:
            raise RuntimeError("Isolated mission networking requires pasta (passt), nftables and python3; no shared-network fallback")
    args = [bwrap, "--die-with-parent", "--new-session"]
    # pasta already created the network namespace. A new child user namespace and
    # dropped capabilities prevent the agent from changing its ancestor's nft rules.
    args += (["--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-uts", "--unshare-cgroup"]
             if online else ["--unshare-all"])
    args += ["--cap-drop", "ALL"]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/home/agent"]
    if (provider == "claude" and claude_token_stdin) or provider == "antigravity":
        if not observation_home:
            raise RuntimeError("Provider requires a volatile attempt home")
        args += ["--bind", observation_home, "/home/agent"]
    # An allowlist avoids overlooking another secret file or a credential symlink.
    paths = [Path(p) for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64")]
    home = Path.home()
    paths = [path for path in paths if path.exists()]
    tool_protected = private_tool_paths(home, source, (tree, CACHE, *private_paths))
    paths += [path for path in (home / ".nvm", home / ".local/share/claude", home / ".local/share/uv/python",
                                home / ".local/lib", home / ".cargo/bin", home / ".local/bin")
              if path.is_dir() and path.resolve() == path and path.stat().st_uid == os.getuid()
              and not overlaps_paths(path, tool_protected)]
    tool_paths, tool_aliases = tool_link_mounts(home, paths, tool_protected)
    paths.extend(tool_paths)
    for path in paths:
        args += ["--ro-bind", str(path), str(path)]
    for alias, target in tool_aliases.items():
        args += ["--symlink", str(target), str(alias)]
    for path in ("/etc/ssl", "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ld.so.cache",
                 "/etc/fonts", "/etc/passwd", "/etc/group", "/etc/alternatives"):
        if Path(path).exists() and not (online and path == "/etc/resolv.conf"):
            args += ["--ro-bind", path, path]
    if gpu:
        gpu_args, gpu_env = gpu_passthrough()
        args += gpu_args
        env.update(gpu_env)
    # Fail closed for a provider installed outside the explicitly permitted toolchains.
    resolved = Path(binary).resolve()
    if not any(resolved.is_relative_to(p.resolve()) for p in paths):
        raise RuntimeError("Executable is outside the permitted toolchains: " + str(resolved))
    args += ["--bind", str(CACHE), "/cache", "--bind" if writable else "--ro-bind", str(tree), str(tree)]
    if signal_path:
        env["CDX_SIGNAL_FILE"] = "/tmp/cdx-signals.jsonl"
        args += ["--bind", signal_path, env["CDX_SIGNAL_FILE"]]
    for name, path in inputs.items():
        destination = "/opt/inputs/" + name.lower()
        args += ["--ro-bind", path, destination]
        env[name] = destination
    marker = tree / ".git"
    if marker.is_file():
        text = marker.read_text().strip()
        if marker.is_symlink() or not text.startswith("gitdir: "):
            raise RuntimeError("Invalid worktree Git marker")
        gitdir = (tree / text.removeprefix("gitdir: ")).resolve()
        common = (gitdir / (gitdir / "commondir").read_text().strip()).resolve()
        # A writable marker must never turn into an arbitrary host-directory mount.
        if (common.name != ".git" or gitdir.parent != common / "worktrees"
                or common.is_relative_to(tree) or common.is_relative_to(CACHE.resolve())
                or Path((gitdir / "gitdir").read_text().strip()).resolve() != marker):
            raise RuntimeError("Invalid external worktree Git directory")
        # Use sandbox-owned parents rather than traversing private host homes.
        # Do not expose repository config (remote URLs/helpers/includes), hooks,
        # other worktrees, or the source checkout. Git remains read-only.
        private_git = Path("/home/agent/.git")
        args += ["--ro-bind", str(marker), str(marker), "--dir", str(private_git)]
        # Combine this worktree's HEAD/index with shared history, without any
        # commondir/gitdir pointers back into the host filesystem.
        for origin, names in (
            (gitdir, ["HEAD", "index", *[p.name for p in gitdir.glob("sharedindex.*")]]),
            (common, ["objects", "refs", "packed-refs", "shallow", *[p.name for p in common.glob("sharedindex.*")]]),
        ):
            for name in names:
                if (origin / name).exists():
                    args += ["--ro-bind", str(origin / name), str(private_git / name)]
        env.update(GIT_DIR=str(private_git), GIT_COMMON_DIR=str(private_git),
                   GIT_WORK_TREE=str(tree))
    elif marker.exists():
        raise RuntimeError("Expected an isolated git worktree")
    if conversation_home:
        storage = Path(conversation_home)
        if storage.is_symlink() or not storage.is_dir() or str(storage.resolve()) != str(storage):
            raise RuntimeError("Isolated conversation storage is unavailable")
        relative = "sessions" if provider == "codex" else ".claude/projects"
        destination = "/home/agent/.codex/sessions" if provider == "codex" else "/home/agent/.claude/projects"
        mount = storage / relative
        if not mount.is_dir() or mount.resolve() != mount:
            raise RuntimeError("Isolated conversation mount is unavailable")
        args += ["--bind", str(mount), destination]
    if provider == "codex":
        auth_path = Path(auth_home) / "auth.json"
        if json.loads(auth_path.read_text()).get('tokens', {}).get('refresh_token') != '':
            raise RuntimeError('Refusing a rotating sandbox credential')
        env["CODEX_HOME"] = "/home/agent/.codex"
        if observation_home and not conversation_home:
            # Fresh, volatile attempt storage; no host profile is exposed.
            args += ["--bind", observation_home, "/home/agent/.codex/sessions"]
        args += ["--ro-bind", str(Path(auth_home) / "auth.json"), "/home/agent/.codex/auth.json"]
    elif provider == "claude":
        token = source.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not token and not claude_token_stdin:
            raise RuntimeError("Isolated Claude runs require a cdx OAuth setup token")
        if claude_token_stdin:
            env["XDG_CACHE_HOME"] = "/home/agent/.cache"
            python = shutil.which("python3", path=os.defpath)
            if not python:
                raise RuntimeError("Remote Claude requires Python 3")
            command = [python, "-I", "-c", CLAUDE_STDIN_EXEC, binary, *command[1:]]
            binary = python
        else:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        env.update(CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    elif provider == "antigravity":
        token = antigravity_token()
        args += ["--ro-bind", str(token), "/home/agent/" + ANTIGRAVITY_TOKEN_PATH]
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        env["XDG_CACHE_HOME"] = "/home/agent/.cache"
    elif provider == "ollama":
        if not ollama_relay:
            raise RuntimeError("Isolated Ollama requires a supervisor-owned relay")
        args += ["--ro-bind", ollama_relay, "/run/cdx-ollama"]
    elif provider:
        raise RuntimeError("Unsupported isolated provider: " + provider)
    for settings_path in settings_paths:
        snapshot = Path(settings_path)
        if not snapshot.is_file() or snapshot.resolve() != snapshot:
            raise RuntimeError("Continuation settings snapshot is unavailable")
        args += ["--ro-bind", str(snapshot), str(snapshot)]
    args += ["--chdir", str(tree), "--", binary, *command[1:]]
    if online:
        rules = NETWORK_RULES
        if provider == "claude" and claude_token_stdin and not network:
            # Resolve on the trusted worker before pasta replaces the DNS namespace.
            addresses = {entry[4][0] for entry in socket.getaddrinfo("api.anthropic.com", 443, type=socket.SOCK_STREAM)}
            inference = []
            for family, values in (("ip", sorted(address for address in addresses if ":" not in address)),
                                   ("ip6", sorted(address for address in addresses if ":" in address))):
                if values:
                    inference.append(f"        {family} daddr {{ {', '.join(values)} }} tcp dport 443 accept")
            if not inference:
                raise RuntimeError("No Anthropic inference addresses")
            rules = rules.replace("policy accept", "policy drop").replace(
                "        oif", "        ct state established,related accept\n        oif")
            rules = rules.replace("    }\n}", "        ip daddr { 1.1.1.1, 9.9.9.9 } udp dport 53 accept\n"
                                  "        ip daddr { 1.1.1.1, 9.9.9.9 } tcp dport 53 accept\n"
                                  + "\n".join(inference) + "\n    }\n}")
        if provider == "antigravity":
            addresses = {entry[4][0] for host in ANTIGRAVITY_DESTINATIONS
                         for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
            if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                raise RuntimeError("Antigravity destinations must resolve to public addresses")
            rules = NETWORK_RULES.replace("policy accept", "policy drop")
            inference = []
            for family in ("ip", "ip6"):
                values = sorted(a for a in addresses if (":" in a) == (family == "ip6"))
                if values:
                    inference.append(f"        {family} daddr {{ {', '.join(values)} }} tcp dport 443 accept")
            rules = rules.replace("    }\n}", "        ip daddr { 1.1.1.1, 9.9.9.9 } udp dport 53 accept\n"
                                  "        ip daddr { 1.1.1.1, 9.9.9.9 } tcp dport 53 accept\n"
                                  + "\n".join(inference) + "\n    }\n}")
        setup = "RULES = " + repr(rules) + "\nRESOLVER = " + repr(PUBLIC_RESOLV_CONF) + "\n" + NETWORK_SETUP
        # Disable both directions explicitly: automatic host-loopback splicing
        # bypasses output filtering unless -T/-U are also disabled.
        args = [pasta, "--config-net", "--no-map-gw", "-t", "none", "-u", "none",
                "-T", "none", "-U", "none", "-q", "--", python, "-I", "-c", setup, nft, *args]
    return args, env
