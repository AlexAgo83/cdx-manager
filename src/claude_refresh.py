import inspect
import threading
from datetime import datetime, timezone

from .claude_usage import ClaudeAuthInvalidError, bounded_claude_quota_probe, refresh_claude_session_status
from .config import PROVIDER_CLAUDE
from .errors import CdxError

CLAUDE_REFRESH_TTL_SECONDS = 10 * 60


def _parse_timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _is_stale(session, now=None, ttl_seconds=CLAUDE_REFRESH_TTL_SECONDS):
    status = session.get("lastStatus") or {}
    updated_at = _parse_timestamp(status.get("updated_at") or session.get("lastStatusAt"))
    if not updated_at:
        return True
    now = now or datetime.now(timezone.utc).astimezone()
    return (now - updated_at.astimezone(now.tzinfo)).total_seconds() >= ttl_seconds


def _refresh_claude_sessions(service, refresh_fn=None, target_names=None, force=False, ttl_seconds=CLAUDE_REFRESH_TTL_SECONDS, already_auth_refreshed=None, probe_timeout_seconds=None):
    refresh_fn = refresh_fn or refresh_claude_session_status
    bounded_probe = probe_timeout_seconds is not None and refresh_fn is refresh_claude_session_status
    already_auth_refreshed = already_auth_refreshed or set()
    target_names = set(target_names or [])
    sessions = service["list_sessions"]()
    claude_sessions = [
        s for s in sessions
        if s["provider"] == PROVIDER_CLAUDE
        and s.get("enabled", True) is not False
        and (s.get("auth") or {}).get("status") != "logged_out"
        and (not target_names or s["name"] in target_names)
        and (force or _is_stale(s, ttl_seconds=ttl_seconds))
    ]
    if not claude_sessions:
        return {"refreshed": [], "errors": []}

    errors = []
    results = {}
    completed = set()

    threads = []

    def fetch(s):
        try:
            # The auth-probe phase right before this one already ran
            # `claude auth status` for this session (see
            # commands/status.py:_refresh_claude_auth_states), which is the
            # exact side effect this refresh needs before reading
            # credentials from disk. Skip re-running it - but only when
            # refresh_fn is the real default, since a caller-injected
            # refresh_fn (tests, mocks) may not accept auth_refresher.
            if bounded_probe:
                usage = bounded_claude_quota_probe(s, timeout=probe_timeout_seconds)
            elif refresh_fn is refresh_claude_session_status and s["name"] in already_auth_refreshed:
                usage = refresh_fn(s, auth_refresher=lambda _auth_home: None, diagnostic=True)
            elif refresh_fn is refresh_claude_session_status:
                usage = refresh_fn(s, diagnostic=True)
            else:
                usage = refresh_fn(s)
            if inspect.isawaitable(usage):
                raise CdxError("Claude refresh function returned an awaitable from a sync callable.")
            if usage and usage.get("_quota_error"):
                errors.append({"session": s["name"], "error": CdxError("Claude quota unavailable"), "reason": usage["_quota_error"]})
            elif usage:
                results[s["name"]] = usage
        except Exception as e:
            errors.append({"session": s["name"], "error": e,
                           "reason": "login_expired" if isinstance(e, ClaudeAuthInvalidError) else "quota_read_failed"})
        finally:
            completed.add(s["name"])

    for s in claude_sessions:
        t = threading.Thread(target=fetch, args=(s,), daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join(timeout=None if bounded_probe else 10)

    # A worker that outlived its join can still insert into results/errors;
    # snapshot both so late writes can't mutate what we iterate.
    results = dict(results)
    errors = list(errors)

    completed = set(completed)
    for session in claude_sessions:
        if session["name"] not in completed:
            errors.append({"session": session["name"], "error": CdxError("Claude quota read timed out"), "reason": "probe_timeout"})

    recorded = []
    for name, usage in results.items():
        try:
            service["record_status"](name, usage)
            recorded.append(name)
        except (CdxError, OSError):
            errors.append({"session": name, "error": CdxError(f"Failed to record Claude status for {name}")})
    return {"refreshed": sorted(recorded), "errors": errors}
