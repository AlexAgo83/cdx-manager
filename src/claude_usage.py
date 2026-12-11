import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

try:  # POSIX only; the keychain wiring below is macOS-specific anyway.
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None

from .claude_credentials import read_keychain_credentials
from .errors import CdxError
from .quota_probe import probe_process
from .quota_provenance import QUOTA_PROBE_TIMEOUT_SECONDS, quota_windows

MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
CLAUDE_STATUS_PROBE_MODEL = os.environ.get("CDX_CLAUDE_STATUS_MODEL", "claude-haiku-4-5-20251001")
CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS = 15


class ClaudeAuthInvalidError(CdxError):
    pass


def _clean_oauth_token(token):
    if not token:
        return None
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", str(token)).strip()
    if not text or text.startswith("<") or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    return text


def _decode_jwt_claims(token):
    if not token or "." not in str(token):
        return {}
    parts = str(token).split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload + padding)
        return json.loads(decoded.decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _read_claude_credentials(auth_home):
    # An unusable keychain is only an error when no credential file answers
    # either: a locked keychain must not read as a logged-out profile, and
    # must not hide a credential that is sitting on disk.
    keychain_error = None
    try:
        keychain = read_keychain_credentials(auth_home)
    except CdxError as error:
        keychain, keychain_error = None, error
    if keychain is not None:
        creds = keychain.get("claudeAiOauth")
        token = _clean_oauth_token(creds.get("accessToken")) if isinstance(creds, dict) else None
        if token:
            return {**creds, "accessToken": token}
        keychain_error = CdxError("Claude keychain OAuth credential is malformed.")
    cred_path = os.path.join(auth_home, ".claude", ".credentials.json")
    try:
        with open(cred_path, encoding="utf-8") as f:
            data = json.load(f)
        creds = data.get("claudeAiOauth") if isinstance(data, dict) else None
        token = _clean_oauth_token(creds.get("accessToken")) if isinstance(creds, dict) else None
        if token:
            return {**creds, "accessToken": token}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass

    anthropic_cred_path = os.path.join(auth_home, "credentials", "default.json")
    try:
        with open(anthropic_cred_path, encoding="utf-8") as f:
            data = json.load(f)
        token = _clean_oauth_token(data.get("access_token") if isinstance(data, dict) else None)
        if token:
            return {"accessToken": token}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass

    if keychain_error is not None:
        raise keychain_error
    return None


def claude_profile_store_dir(auth_home):
    """Where `ANTHROPIC_CONFIG_DIR` points: the credential directory, not the home.

    Claude Code treats `ANTHROPIC_CONFIG_DIR` as the root of its profile store
    and refuses every write beneath it, so whatever this returns is denied to
    the agent's own file-writing tools. Pointing it at `auth_home` denied the
    entire profile home -- `.claude/projects/*/memory`, `.claude/settings.json`,
    `.npm`, `.cargo` -- which is far more than a sign-in store and cost agents
    their memory and settings with no gain.

    No gain, because the variable does not locate credentials: measured on
    Claude Code 2.1.268, `HOME` alone authenticates and this variable alone does
    not. It only draws the deny boundary, so it belongs on the directory that
    actually holds a credential -- `_write_claude_oauth_token` puts the
    setup-token fallback in `auth_home/credentials/default.json`.

    Not covered, and deliberately: `auth_home/.claude/.credentials.json`, which
    Claude Code writes where no OS keyring answers. It cannot be: it sits under
    `.claude` beside the memory and settings this narrowing exists to free, and
    `_secure_storage_overrides` explains why that directory cannot move. It
    keeps its 0600 mode; on macOS it does not exist at all, the login keychain
    holding the credential instead.
    """
    return os.path.join(auth_home, "credentials")


# Real-home directories a redirected profile home must still reach on macOS.
# Keychains: the login keychain (else a "Keychain Not Found" dialog on every launch).
# Chrome: Claude in Chrome looks for its extension and installs its native-messaging
# host under $HOME/Library/Application Support/Google/Chrome; without the link,
# `claude --chrome` sees no extension and Chrome never finds the host.
# Linux keeps Chrome under ~/.config (XDG), also resolved from HOME. Windows needs
# nothing: the host is registered in the registry and Chrome lives in
# %LOCALAPPDATA%, which profile isolation does not redirect.
_MACOS_SHARED_DIRS = (
    ("Library", "Keychains"),
    ("Library", "Application Support", "Google", "Chrome"),
)
_LINUX_SHARED_DIRS = ((".config", "google-chrome"),)


def _link_real_home_dirs(auth_home):
    """Link the real-home directories in `_MACOS_SHARED_DIRS` (or `_LINUX_SHARED_DIRS`) into a redirected home.

    Profile isolation redirects HOME (see `_home_env_overrides`), so these
    paths do not exist in the profile home. A real directory already there is
    left alone. Failure is non-fatal, and deliberately quiet: the profile
    simply keeps working without that integration.
    """
    shared = _MACOS_SHARED_DIRS if sys.platform == "darwin" else _LINUX_SHARED_DIRS if sys.platform.startswith("linux") else ()
    if not shared or pwd is None:
        return
    try:
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except (KeyError, OSError):
        return
    for parts in shared:
        source = os.path.join(real_home, *parts)
        if not os.path.isdir(source):
            continue
        link = os.path.join(auth_home, *parts)
        if os.path.realpath(link) == os.path.realpath(source):
            continue
        if os.path.exists(link) and not os.path.islink(link):
            continue
        try:
            os.makedirs(os.path.dirname(link), exist_ok=True)
            if os.path.islink(link):
                os.unlink(link)
            os.symlink(source, link)
        except OSError:
            continue


def _secure_storage_overrides(auth_home):
    """Key Claude Code's credential storage to this profile.

    Claude Code names its stored credential from
    `CLAUDE_SECURESTORAGE_CONFIG_DIR`, falling back to `CLAUDE_CONFIG_DIR`,
    which cdx clears to keep profile credentials isolated. With neither set,
    every profile writes the same entry, so any store shared between profiles
    would have them overwrite each other. Only macOS reads such a store today
    (the login keychain, reached through `/usr/bin/security`); Windows
    Credential Manager sits behind an opt-in flag and Linux has no keyring
    backend, so elsewhere this is inert but keeps profiles isolated should that
    change.

    The value must be the config dir Claude Code would have resolved on its own
    -- `<home>/.claude`, since cdx leaves `CLAUDE_CONFIG_DIR` unset -- because
    the variable overrides that directory as well as naming the entry. Any
    other value would also move where credentials are read from.
    """
    _link_real_home_dirs(auth_home)
    return {"CLAUDE_SECURESTORAGE_CONFIG_DIR": os.path.join(auth_home, ".claude")}


def _home_env_overrides(auth_home):
    overrides = {
        "HOME": auth_home,
        "ANTHROPIC_CONFIG_DIR": claude_profile_store_dir(auth_home),
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
    }
    if sys.platform == "win32":
        overrides["USERPROFILE"] = auth_home
        overrides["HOMEDRIVE"] = os.path.splitdrive(auth_home)[0] or "C:"
        overrides["HOMEPATH"] = os.path.splitdrive(auth_home)[1] or auth_home
    overrides.update(_secure_storage_overrides(auth_home))
    return overrides


def _refresh_claude_cli_credentials(auth_home, runner=None, env=None):
    if not auth_home:
        return
    if os.environ.get("CDX_CLAUDE_SKIP_AUTH_STATUS_REFRESH") == "1":
        return
    runner = runner or subprocess.run
    command = ["claude", "auth", "status"]
    run_env = {**(env or os.environ), **_home_env_overrides(auth_home)}
    try:
        runner(
            command,
            env=run_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return


def _format_reset_date(unix_seconds):
    try:
        dt = datetime.fromtimestamp(unix_seconds, tz=timezone.utc).astimezone()
    except (TypeError, ValueError, OSError):
        return None
    return f"{MONTH_ABBR[dt.month - 1]} {dt.day} {str(dt.hour).zfill(2)}:{str(dt.minute).zfill(2)}"


def _parse_reset_epoch(value):
    # The reset headers are unix seconds today, but an RFC3339 value must
    # not abort the whole refresh.
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


CLAUDE_ACCESS_TOKEN_EXPIRY_SKEW_SECONDS = 60


def _current_epoch_seconds():
    return datetime.now(timezone.utc).timestamp()


def _parse_epoch_seconds(value):
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return _parse_reset_epoch(value)
    # Claude CLI persists expiresAt in milliseconds since epoch.
    return num / 1000 if num > 1e12 else num


def _access_token_expired(creds, now=None):
    expires_at = _parse_epoch_seconds(creds.get("expiresAt")) if isinstance(creds, dict) else None
    if expires_at is None:
        return False
    now = _current_epoch_seconds() if now is None else now
    return now >= expires_at - CLAUDE_ACCESS_TOKEN_EXPIRY_SKEW_SECONDS


def _safe_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _remaining_from_utilization(value):
    if value is None:
        return None
    try:
        return max(0, min(100, round((1 - float(value)) * 100)))
    except (TypeError, ValueError):
        return None


def _read_http_error_message(error):
    try:
        body = error.read().decode("utf-8", errors="replace")
    except (AttributeError, OSError, UnicodeDecodeError):
        body = ""
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body.strip()
    detail = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("type")
        if message:
            return str(message)
    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("detail")
        if message:
            return str(message)
    return body.strip()


def fetch_claude_rate_limit_headers(access_token):
    body = json.dumps({
        "model": CLAUDE_STATUS_PROBE_MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {access_token}",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            headers = {k.lower(): v for k, v in resp.getheaders()}
    except urllib.error.HTTPError as e:
        headers = {k.lower(): v for k, v in e.headers.items()}
        if e.code == 401:
            message = _read_http_error_message(e)
            suffix = f": {message}" if message else ""
            raise ClaudeAuthInvalidError(f"Claude usage unavailable (HTTP {e.code}{suffix})") from e
        if (
            "anthropic-ratelimit-unified-5h-utilization" not in headers
            and "anthropic-ratelimit-unified-7d-utilization" not in headers
        ):
            message = _read_http_error_message(e)
            suffix = f": {message}" if message else ""
            raise CdxError(f"Claude usage unavailable (HTTP {e.code}{suffix})") from e
    except urllib.error.URLError:
        return None

    util_5h = headers.get("anthropic-ratelimit-unified-5h-utilization")
    reset_5h = headers.get("anthropic-ratelimit-unified-5h-reset")
    util_7d = headers.get("anthropic-ratelimit-unified-7d-utilization")
    reset_7d = headers.get("anthropic-ratelimit-unified-7d-reset")

    if util_5h is None and util_7d is None:
        return None

    utilization_5h = _safe_float(util_5h)
    utilization_7d = _safe_float(util_7d)

    reset_5h_at = _format_reset_date(_parse_reset_epoch(reset_5h)) if reset_5h else None
    reset_week_at = _format_reset_date(_parse_reset_epoch(reset_7d)) if reset_7d else None
    reset_at = reset_week_at or reset_5h_at

    status = {
        "remaining_5h_pct": _remaining_from_utilization(utilization_5h),
        "remaining_week_pct": _remaining_from_utilization(utilization_7d),
        "reset_5h_at": reset_5h_at,
        "reset_week_at": reset_week_at,
        "reset_at": reset_at,
        "updated_at": datetime.now().astimezone().isoformat(),
        "raw_status_text": None,
        "source_ref": "api:anthropic-ratelimit-headers",
    }
    status["quota_windows"] = quota_windows(status, "claude")
    return status


def refresh_claude_session_status(session, auth_refresher=None, diagnostic=False):
    auth_home = session.get("authHome", "")
    refresher = auth_refresher or _refresh_claude_cli_credentials
    refresher(auth_home)
    creds = _read_claude_credentials(auth_home)
    if not creds or not creds.get("accessToken"):
        return {"_quota_error": "login_required"} if diagnostic else None
    if _access_token_expired(creds):
        # ponytail: `claude auth status` doesn't refresh an expired access
        # token (verified no-op) and only a real Claude Code invocation does.
        # Probing anyway just reproduces a 401 we can already predict
        # offline, so skip it and retain the cached observation time.
        return {"_quota_error": "login_expired"} if diagnostic else None
    status = fetch_claude_rate_limit_headers(creds["accessToken"])
    return status or ({"_quota_error": "quota_read_failed"} if diagnostic else None)


def bounded_claude_quota_probe(session, timeout=QUOTA_PROBE_TIMEOUT_SECONDS):
    # Bound the CLI credential preflight and HTTP request together, including
    # DNS resolution and any child holding the preflight's output pipes.
    command = [
        sys.executable, "-I", "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        f"from {__package__}.claude_usage import _write_quota_probe_result; "
        "_write_quota_probe_result(sys.argv[2])",
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        session.get("authHome") or "",
    ]
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as output:
        try:
            with probe_process(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL) as process:
                exit_code = process.wait(timeout=max(0, deadline - time.monotonic()))
            if exit_code == 0:
                output.seek(0)
                return json.load(output)
        except subprocess.TimeoutExpired:
            return {"_quota_error": "probe_timeout"}
        except (OSError, ValueError):
            pass
    return {"_quota_error": "quota_read_failed"}


def _write_quota_probe_result(auth_home):
    try:
        result = refresh_claude_session_status({"authHome": auth_home}, diagnostic=True)
    except ClaudeAuthInvalidError:
        result = {"_quota_error": "login_expired"}
    except CdxError:
        result = {"_quota_error": "quota_read_failed"}
    json.dump(result, sys.stdout)
