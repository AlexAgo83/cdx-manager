"""Additive quota evidence; never infer a measurement from a missing value."""

import math
import os
from datetime import datetime, timezone

from .config import PROVIDER_OLLAMA

DEFAULT_QUOTA_FRESHNESS_SECONDS = 600
DEFAULT_RUN_COST = 10
QUOTA_PROBE_TIMEOUT_SECONDS = 60
SOURCES = {"codex_rate_limits", "claude_probe", "claude_statusline", "cache", "unknown"}
WINDOW_FIELDS = {"5h": "remaining_5h_pct", "weekly": "remaining_week_pct"}


def quota_freshness_seconds(env=None):
    if env is None:
        env = os.environ
    try:
        seconds = float(env.get("CDX_QUOTA_FRESHNESS_SECONDS", ""))
    except (TypeError, ValueError):
        return DEFAULT_QUOTA_FRESHNESS_SECONDS
    return seconds if math.isfinite(seconds) and seconds > 0 else DEFAULT_QUOTA_FRESHNESS_SECONDS


def _observation_time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def measurement_age(value, now):
    stamp = value if isinstance(value, datetime) else _observation_time(value)
    age = (now - stamp).total_seconds() if stamp else -1
    return age if age >= 0 else None


def quota_windows(status, provider, reason=None, now=None, *, limit=None):
    status = status or {}
    now = now or datetime.now(timezone.utc)
    limit = quota_freshness_seconds() if limit is None else limit
    source = {
        "api:codex-app-server-rate-limits": "codex_rate_limits",
        "api:anthropic-ratelimit-headers": "claude_probe",
        "claude:statusline": "claude_statusline",
    }.get(status.get("source_ref"), "cache")
    windows = {}
    for name, field in WINDOW_FIELDS.items():
        evidence = (status.get("quota_windows") or {}).get(name) or {}
        value = status.get(field)
        # An explicit null observation takes precedence over the row timestamp.
        observed = _observation_time(evidence.get("observed_at", status.get("updated_at"))) if value is not None else None
        age = measurement_age(observed, now)
        window_reason = reason or ("missing_window" if value is None else evidence.get("reason"))
        availability = evidence.get("availability", "measured")
        if reason or value is None or availability not in ("measured", "stale", "unavailable"):
            availability = "unavailable"
        elif availability == "measured" and (age is None or age >= limit):
            availability = "stale"
        window_source = evidence.get("source", source) if value is not None else "unknown"
        windows[name] = {
            "source": window_source if window_source in SOURCES else "unknown",
            "observed_at": observed.isoformat() if observed else None,
            "availability": availability,
            "reason": window_reason,
        }
    return windows


def set_quota_freshness(row, limit, now=None):
    now = now or datetime.now(timezone.utc)
    reason = None
    has_quota = row.get("provider") != PROVIDER_OLLAMA
    if has_quota:
        reason = "Quota unavailable"
        for name, field in WINDOW_FIELDS.items():
            if row.get(field) is None:
                continue
            window = row["quota_windows"][name]
            age = measurement_age(window["observed_at"], now)
            if window["availability"] == "unavailable":
                reason = f"{name} window unavailable"
            elif age is None:
                reason = f"{name} measurement date unknown"
            elif age >= limit:
                elapsed = f"{int(age // 60)} min" if age >= 60 else f"{int(age)} s"
                reason = f"{name} measurement is {elapsed} old"
            elif window["availability"] != "measured":
                reason = f"{name} window {window['availability'] or 'unavailable'}"
            else:
                reason = None
                continue
            break
    row["quota_fresh"] = reason is None if has_quota else None
    if reason is None:
        row.pop("quota_reason", None)
    else:
        row["quota_reason"] = reason


def mark_quota_unavailable(row, reason, limit):
    for window in row.get("quota_windows", {}).values():
        window.update(availability="unavailable", reason=reason)
    set_quota_freshness(row, limit)


def trusted_available_pct(row):
    return row.get("available_pct") if row.get("quota_fresh", True) is True else None


def quota_snapshot(row):
    resets = {"5h": "reset_5h_at_iso", "weekly": "reset_week_at_iso"}
    return {
        name: {
            "remaining_pct": row[field],
            "reset_at": row.get(resets[name]),
            **(row.get("quota_windows") or {}).get(name, {}),
        }
        for name, field in WINDOW_FIELDS.items()
        if row.get(field) is not None
    }


def measured_run_cost(run):
    before, after = run.get("quota_start"), run.get("quota_end")
    started = _observation_time(run.get("started_at"))
    if not isinstance(before, dict) or not isinstance(after, dict) or not before:
        return None
    if before.keys() != after.keys() or not started or run.get("quota_overlap") or len(run.get("occupancies") or []) > 1:
        return None
    costs = []
    for window in before:
        first, last = before[window], after[window]
        if not isinstance(first, dict) or not isinstance(last, dict):
            return None
        if first.get("availability") != "measured" or last.get("availability") != "measured":
            return None
        first_at = _observation_time(first.get("observed_at"))
        last_at = _observation_time(last.get("observed_at"))
        reset_at = str(first.get("reset_at") or "")
        reset = _observation_time(reset_at) if "T" in reset_at else None
        # A re-read of the same observation or a date-only reset cannot
        # establish a measured change within one quota window.
        if (not first_at or not last_at or not reset or reset != _observation_time(last.get("reset_at"))
                or not first_at < last_at < reset or last_at < started):
            return None
        first_pct, last_pct = first.get("remaining_pct"), last.get("remaining_pct")
        if not all(isinstance(pct, (int, float)) and 0 <= pct <= 100 for pct in (first_pct, last_pct)):
            return None
        if last_pct > first_pct:
            return None
        costs.append(first_pct - last_pct)
    return max(costs)
