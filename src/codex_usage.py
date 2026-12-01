import contextlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone

from .quota_probe import probe_process
from .quota_provenance import quota_windows
from .status_source import _is_zero_credit_balance

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

CODEX_AUTH_LOCK_NAME = ".cdx-auth.lock"


@contextlib.contextmanager
def codex_auth_lock(auth_home, blocking=False, timeout_seconds=None, retry_interval_seconds=0.05, strict=False):
    """Serialize codex token refreshes per CODEX_HOME.

    Codex rotates its OAuth refresh_token on refresh and invalidates the old
    one. If a status probe and an interactive session refresh the same
    auth.json concurrently, one rotates the token from under the other and that
    session gets logged out. This flock makes them take turns. Yields True when
    the lock is held, False when a non-blocking acquire found it already taken.
    ponytail: POSIX flock only; on Windows (no fcntl) this is a no-op.
    """
    if strict and (not auth_home or fcntl is None):
        raise OSError("A POSIX authentication lock is required")
    if not auth_home or fcntl is None:
        yield True
        return
    try:
        os.makedirs(auth_home, exist_ok=True)
        handle = open(os.path.join(auth_home, CODEX_AUTH_LOCK_NAME), "w")
    except OSError:
        if strict:
            raise
        yield True
        return
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    while True:
        flags = fcntl.LOCK_EX if blocking and timeout_seconds is None else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(handle, flags)
            break
        except OSError:
            if not blocking or (deadline is not None and time.monotonic() >= deadline):
                handle.close()
                yield False
                return
            time.sleep(retry_interval_seconds)
    try:
        yield True
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()

MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _format_reset_date(unix_seconds):
    if unix_seconds is None:
        return None
    try:
        dt = datetime.fromtimestamp(int(unix_seconds), tz=timezone.utc).astimezone()
    except (TypeError, ValueError, OSError):
        return None
    return f"{MONTH_ABBR[dt.month - 1]} {dt.day} {str(dt.hour).zfill(2)}:{str(dt.minute).zfill(2)}"


def _format_timestamp(unix_seconds):
    if unix_seconds is None:
        return None
    try:
        return datetime.fromtimestamp(int(unix_seconds), tz=timezone.utc).astimezone().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _remaining_from_used_percent(value):
    if value is None:
        return None
    try:
        return max(0, min(100, round(100 - float(value))))
    except (TypeError, ValueError):
        return None


def _get_window(snapshot, duration_mins):
    for key in ("primary", "secondary"):
        window = snapshot.get(key) or {}
        if window.get("windowDurationMins") == duration_mins:
            return window
        if window.get("window_minutes") == duration_mins:
            return window
    return {}


def normalize_codex_rate_limit_snapshot(snapshot, reset_credits=None):
    if not snapshot:
        return None

    five_hour = _get_window(snapshot, 300)
    weekly = _get_window(snapshot, 10080)
    credits = snapshot.get("credits")
    credit_balance = None
    if isinstance(credits, dict):
        credit_balance = credits.get("balance")
        if not credits.get("hasCredits") and not credits.get("unlimited") and _is_zero_credit_balance(credit_balance):
            credit_balance = None
    elif credits is not None:
        credit_balance = credits

    reset_5h_at = _format_reset_date(five_hour.get("resetsAt") or five_hour.get("resets_at"))
    reset_week_at = _format_reset_date(weekly.get("resetsAt") or weekly.get("resets_at"))
    reset_credits = reset_credits or {}
    available_count = reset_credits.get("availableCount", reset_credits.get("available_count"))
    try:
        available_count = max(0, int(available_count)) if available_count is not None else None
    except (TypeError, ValueError):
        available_count = None
    credit_rows = []
    for credit in reset_credits.get("credits") or []:
        if not isinstance(credit, dict) or credit.get("status") not in (None, "available"):
            continue
        credit_rows.append({
            "id": credit.get("id"),
            "title": credit.get("title"),
            "description": credit.get("description"),
            "granted_at": _format_timestamp(credit.get("grantedAt", credit.get("granted_at"))),
            "expires_at": _format_timestamp(credit.get("expiresAt", credit.get("expires_at"))),
        })

    raw_status_text = json.dumps(snapshot, sort_keys=True)
    status = {
        "remaining_5h_pct": _remaining_from_used_percent(
            five_hour.get("usedPercent", five_hour.get("used_percent"))
        ),
        "remaining_week_pct": _remaining_from_used_percent(
            weekly.get("usedPercent", weekly.get("used_percent"))
        ),
        "credits": credit_balance,
        "reset_credits_available": available_count,
        "reset_credits": credit_rows,
        "reset_5h_at": reset_5h_at,
        "reset_week_at": reset_week_at,
        "reset_at": reset_week_at or reset_5h_at,
        "updated_at": datetime.now().astimezone().isoformat(),
        "raw_status_text": raw_status_text,
        "source_ref": "api:codex-app-server-rate-limits",
    }
    status["quota_windows"] = quota_windows(status, "codex")
    return status


def _reader_thread(stream, output):
    try:
        for line in stream:
            output.put(line)
    finally:
        output.put(None)


def _read_response(output, request_id, timeout):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            line = output.get(timeout=remaining)
        except queue.Empty:
            break
        if line is None:
            break
        try:
            message = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if message.get("id") == request_id:
            return message
    return None


def _write_json_line(process, payload):
    process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
    process.stdin.flush()


def fetch_codex_rate_limit_diagnostic(session, timeout=5, popen_factory=None):
    auth_home = session.get("authHome")
    if not auth_home:
        return {"ok": False, "reason": "missing_auth_home", "status": None}
    # Back off to cached status rather than racing an interactive session's
    # token refresh (which would log it out). The launcher holds this lock for
    # the whole session, so a busy account simply skips the live probe.
    with codex_auth_lock(auth_home) as acquired:
        if not acquired:
            return {"ok": False, "reason": "auth_locked", "status": None}
        return _probe_codex_rate_limit_diagnostic(session, auth_home, timeout, popen_factory)


def diagnostic_needs_codex_login(diagnostic):
    """Classify known auth failures without returning provider text."""
    text = json.dumps(diagnostic.get("response") or {}).lower()
    return any(marker in text for marker in (
        "not logged in", "unauthorized", "authentication token is expired",
        "token_expired", "invalid_grant", "http 401",
    ))


def _probe_codex_rate_limit_diagnostic(session, auth_home, timeout=5, popen_factory=None):
    diagnostic = _request_codex_app_server(
        auth_home,
        "account/rateLimits/read",
        None,
        "rate_limits_read_failed",
        timeout=timeout,
        popen_factory=popen_factory,
    )
    if not diagnostic["ok"]:
        return diagnostic
    response = diagnostic["response"]
    result = response.get("result") or {}
    by_limit = result.get("rateLimitsByLimitId") or {}
    snapshot = by_limit.get("codex") or result.get("rateLimits")
    status = normalize_codex_rate_limit_snapshot(snapshot, result.get("rateLimitResetCredits"))
    if not status:
        return {
            "ok": False,
            "reason": "missing_rate_limits",
            "status": None,
            "response": response,
        }
    return {"ok": True, "reason": None, "status": status, "response": response}


@contextlib.contextmanager
def codex_app_server(auth_home, timeout=5, popen_factory=None, env=None, *, total_timeout=False):
    """A fresh stdio `codex app-server` for this home, as `request(method, params)`.

    Each call returns the matching response, or None after `timeout` seconds.
    The server is stopped on exit; spawning errors reach the caller.
    """
    env = {**(env or os.environ), "CODEX_HOME": auth_home}
    output = queue.Queue()
    # Resolved like a launch, so an npm `codex.cmd` shim is found on Windows.
    command = "codex" if popen_factory else shutil.which("codex", path=env.get("PATH")) or "codex"
    deadline = time.monotonic() + timeout if total_timeout else None
    with probe_process(
        [command, "app-server", "--listen", "stdio://"],
        popen_factory=popen_factory,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True, encoding="utf-8", errors="replace",
        bufsize=1,
    ) as process:
        next_id = iter(range(1, 1 << 30))

        def request(method, params):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            request_id = next(next_id)
            _write_json_line(process, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return _read_response(output, request_id, timeout if deadline is None else deadline - time.monotonic())

        thread = threading.Thread(target=_reader_thread, args=(process.stdout, output), daemon=True)
        thread.start()
        yield request


def codex_initialize_params():
    return {
        "clientInfo": {"name": "cdx-manager", "version": "0"},
        "capabilities": {"experimentalApi": True},
    }


def _request_codex_app_server(auth_home, method, params, failure_reason, timeout=5, popen_factory=None):
    try:
        with codex_app_server(auth_home, timeout=timeout, popen_factory=popen_factory, total_timeout=True) as request:
            initialized = request("initialize", codex_initialize_params())
            if not initialized or initialized.get("error"):
                return {
                    "ok": False,
                    "reason": "initialize_failed",
                    "status": None,
                    "response": initialized,
                }
            response = request(method, params)
            if not response or response.get("error"):
                return {
                    "ok": False,
                    "reason": failure_reason,
                    "status": None,
                    "response": response,
                }
            return {"ok": True, "reason": None, "status": None, "response": response}
    except FileNotFoundError as error:
        return {"ok": False, "reason": "codex_cli_not_found", "status": None, "error": str(error)}
    except (OSError, ValueError, BrokenPipeError) as error:
        return {"ok": False, "reason": "probe_failed", "status": None, "error": str(error)}


def fetch_codex_rate_limits(session, timeout=5, popen_factory=None, diagnostic=False):
    result = fetch_codex_rate_limit_diagnostic(
        session,
        timeout=timeout,
        popen_factory=popen_factory,
    )
    if result.get("ok"):
        return result.get("status")
    if diagnostic:
        reason = "login_expired" if diagnostic_needs_codex_login(result) else result.get("reason")
        return {"_quota_error": reason or "probe_failed"}
    return None


def consume_codex_rate_limit_reset_credit(session, idempotency_key, credit_id=None, timeout=5, popen_factory=None):
    auth_home = session.get("authHome")
    if not auth_home:
        return {"ok": False, "reason": "missing_auth_home", "outcome": None}
    with codex_auth_lock(auth_home) as acquired:
        if not acquired:
            return {"ok": False, "reason": "auth_locked", "outcome": None}
        params = {"idempotencyKey": idempotency_key}
        if credit_id:
            params["creditId"] = credit_id
        diagnostic = _request_codex_app_server(
            auth_home,
            "account/rateLimitResetCredit/consume",
            params,
            "reset_consume_failed",
            timeout=timeout,
            popen_factory=popen_factory,
        )
        result = (diagnostic.get("response") or {}).get("result") or {}
        return {**diagnostic, "outcome": result.get("outcome")}
