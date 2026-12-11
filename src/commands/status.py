"""Status domain commands: status, next, config, configs, last, history, stats.

Split out of cli_commands.py. Moved verbatim; re-exported by cli_commands.
"""

import json
import os
import re
import threading
import time
from contextlib import ExitStack
from datetime import datetime

from ..claude_refresh import _refresh_claude_sessions
from ..cli_args import (
    LAST_USAGE,
    SESSIONS_USAGE,
    STATUS_USAGE,
    _filter_history_period,
    _has_history_period,
    _parse_config_args,
    _parse_configs_args,
    _parse_flag_args,
    _parse_history_args,
    _parse_json_flag,
    _parse_next_args,
    _parse_stats_args,
    _parse_timeout_seconds,
    _public_history_period,
)
from ..cli_helpers import (
    _format_launch_config,
    _format_launch_setting_value,
    _format_launch_settings_hint,
    _json_failure,
    _json_success,
    _local_now_iso,
    _make_status_progress,
    _update_notice_warnings,
    _write_json,
    _write_update_notice,
)
from ..cli_hints import write_hint
from ..cli_render import _dim, _info, _pad_table, _style, _warn
from ..commands.launch import handle_launch
from ..commands.vision import read_vision_state
from ..config import PROVIDER_CLAUDE
from ..errors import CdxError, LocalServeFallback
from ..provider_runtime import (
    AUTH_PROBE_AUTHENTICATED,
    AUTH_PROBE_DEGRADED,
    AUTH_PROBE_TIMEOUT_SECONDS,
    _get_auth_home,
    _has_local_claude_auth,
    _probe_provider_auth_status,
)
from ..quota_provenance import QUOTA_PROBE_TIMEOUT_SECONDS, mark_quota_unavailable, quota_freshness_seconds
from ..rtk_savings import rtk_saved
from ..run_registry import _registry_lock
from ..run_usage import (
    TOKEN_USAGE_KEYS,
    cache_hit_ratio,
    cost_fields,
    estimate_cost,
    format_cache_ratio,
    is_vouched,
    normalize_usage,
    summarize_cache_usage,
    token_prices,
    weighted_usage,
)
from ..session_processes import discover_session_processes
from ..session_status import session_paths
from ..status_view import _format_status_detail, _format_status_rows, format_priority_instruction, recommend_priority_rows


def _format_next_pct(value):
    return "n/a" if value is None else f"{value}%"

def _next_action(row):
    instruction = format_priority_instruction(row, "first")
    return "refresh" if instruction.startswith("refresh ") else "use"

def _format_next_selection(session, row, use_color=False):

    action = _next_action(row)
    command = f"cdx status {session['name']} --refresh" if action == "refresh" else f"cdx {session['name']}"
    rows = [[_style(value, "1", use_color) for value in ["SESSION", "PROVIDER", "OK", "5H", "WEEK", "REASON"]]]
    rows.append([
        _style(session["name"], "36", use_color),
        _dim(session.get("provider") or "-", use_color),
        _format_next_pct(row.get("available_pct")),
        _format_next_pct(row.get("remaining_5h_pct")),
        _format_next_pct(row.get("remaining_week_pct")),
        format_priority_instruction(row, "first"),
    ])
    return "\n".join([
        _style("Next assistant:", "1", use_color),
        _pad_table(rows),
        "",
        f"{_style('Run:', '1', use_color)} {_style(command, '36', use_color)}",
    ])

def handle_next(rest, ctx):
    parsed = _parse_next_args(rest)
    rows = ctx["service"]["get_status_rows"](force_refresh=parsed["refresh"])
    priority = recommend_priority_rows(rows)
    if not priority:
        message = "No usable session status yet."
        if parsed["json"]:
            _write_json(ctx, _json_failure("next", "no_suitable_session", message, selection_policy="status_priority"))
            return 1
        ctx["out"](f"{_warn(message, ctx['use_color'])}\n")
        return 1
    row = priority[0]
    session_name = row.get("session_name")
    session = ctx["service"]["get_session"](session_name)
    if not session:
        message = f"Selected status row has no matching session: {session_name}"
        if parsed["json"]:
            _write_json(ctx, _json_failure("next", "missing_session", message, selection_policy="status_priority", row=row))
            return 1
        raise CdxError(message)
    action = _next_action(row)
    message = f"Selected next session {session['name']}"
    if parsed["json"]:
        _write_json(ctx, _json_success(
            "next",
            message,
            session=session,
            row=row,
            recommended_action=action,
            command=f"cdx status {session['name']} --refresh" if action == "refresh" else f"cdx {session['name']}",
            reason=format_priority_instruction(row, "first"),
            selection_policy="status_priority",
        ))
        return 0
    ctx["out"](f"{_format_next_selection(session, row, ctx['use_color'])}\n")
    return 0

def _format_launch_configs(sessions, use_color=False):
    from ..cli_render import _dim, _style

    if not sessions:
        return "\n".join([
            _style("Launch settings:", "1", use_color),
            "No sessions.",
            "",
            _dim(_format_launch_settings_hint(), use_color),
        ])
    # The table is already nine columns wide, so the two headless-only settings
    # follow the LABEL convention from the session list: shown once somebody
    # uses them, absent otherwise.
    has_headless = any(
        (session.get("launch") or {}).get(key) is not None
        for session in sessions
        for key in ("fallback_model", "budget")
    )
    has_extra = any((session.get("launch") or {}).get("extra_args") for session in sessions)
    headers = ["SESSION", "PROVIDER", "POWER", "PERMISSION", "FAST", "RTK", "LOGICS", "ALERTS", "MODEL"]
    if has_headless:
        headers += ["FALLBACK", "BUDGET"]
    if has_extra:
        headers.append("EXTRA ARGS")
    headers.append("PRIORITY")
    rows = [[_style(value, "1", use_color) for value in headers]]
    for session in sessions:
        launch = session.get("launch") or {}
        row = [
            _style(session["name"], "36", use_color),
            _dim(session.get("provider") or "-", use_color),
            _format_launch_setting_value(launch, "power", use_color),
            _format_launch_setting_value(launch, "permission", use_color),
            _format_launch_setting_value(launch, "fast", use_color),
            _format_launch_setting_value(launch, "rtk", use_color),
            _format_launch_setting_value(launch, "logics", use_color),
            _format_launch_setting_value(launch, "notify", use_color),
            _format_launch_setting_value(launch, "model", use_color),
        ]
        if has_headless:
            row.append(_format_launch_setting_value(launch, "fallback_model", use_color))
            row.append(_format_launch_setting_value(launch, "budget", use_color))
        if has_extra:
            row.append(_format_launch_setting_value(launch, "extra_args", use_color))
        row.append(_format_launch_setting_value(launch, "priority", use_color))
        rows.append(row)
    lines = [
        _style("Launch settings:", "1", use_color),
        _pad_table(rows),
        "",
    ]
    if has_headless:
        lines.append(_dim(
            "FALLBACK and BUDGET apply to headless Claude runs only "
            "(cdx run); the provider accepts them with --print alone.",
            use_color,
        ))
    if has_extra:
        lines.append(_dim(
            "EXTRA ARGS are passed to the provider unchanged and unvalidated. "
            "cdx does not check them, and cdx schema does not describe them.",
            use_color,
        ))
    lines.append(_dim(_format_launch_settings_hint(), use_color))
    return "\n".join(lines)

def _format_usd(amount):
    if not amount:
        return "-"
    return f"${amount:,.2f}" if amount >= 0.01 else "<$0.01"


def _format_duration_ms(value):
    if value is None:
        return "-"
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return str(value)
    if amount < 1000:
        return f"{amount}ms"
    seconds = amount / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    remaining = int(seconds % 60)
    if minutes < 60:
        return f"{minutes}m {remaining:02d}s"
    hours = minutes // 60
    remaining_minutes = minutes % 60
    if hours < 24:
        return f"{hours}h {remaining_minutes:02d}m"
    days = hours // 24
    remaining_hours = hours % 24
    return f"{days}d {remaining_hours:02d}h"

def _summarize_history(entries):
    by_session = {}
    for entry in entries:
        name = entry.get("session_name") or "-"
        row = by_session.setdefault(name, {
            "session_name": name,
            "provider": entry.get("provider") or "-",
            "launches": 0,
            "successes": 0,
            "failures": 0,
            "duration_ms": 0,
            "last_started_at": None,
        })
        row["launches"] += 1
        if entry.get("status") == "success":
            row["successes"] += 1
        elif entry.get("status") == "failed":
            row["failures"] += 1
        try:
            row["duration_ms"] += int(entry.get("duration_ms") or 0)
        except (TypeError, ValueError):
            pass
        started = entry.get("started_at")
        if started and (not row["last_started_at"] or started > row["last_started_at"]):
            row["last_started_at"] = started
            row["provider"] = entry.get("provider") or row["provider"]
    return sorted(
        by_session.values(),
        key=lambda item: (item["duration_ms"], item.get("last_started_at") or "", item["session_name"]),
        reverse=True,
    )

def _token_value(usage, key):
    if not isinstance(usage, dict):
        return None
    value = usage.get(key)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None

def _summarize_stats(entries):
    rows = {}
    for entry in entries:
        name = entry.get("session_name") or "-"
        row = rows.setdefault(name, {
            "session_name": name,
            "provider": set(),
            "launches": 0,
            "successes": 0,
            "failures": 0,
            "duration_ms": 0,
            "usage_runs": 0,
            "cost_usd": 0.0,
            "weighted_tokens": 0,
            "weighted_runs": 0,
            "unweighted_runs": 0,
            "priced_runs": 0,
            "unpriced_models": set(),
            "unpriced_reasons": {},
            "unvouched_runs": 0,
            "subscription_runs": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_creation_1h_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "last_started_at": None,
            "_entries": [],
        })
        row["_entries"].append(entry)
        row["launches"] += 1
        if entry.get("provider"):
            row["provider"].add(entry["provider"])
        if entry.get("status") == "success":
            row["successes"] += 1
        elif entry.get("status") == "failed":
            row["failures"] += 1
        try:
            row["duration_ms"] += int(entry.get("duration_ms") or 0)
        except (TypeError, ValueError):
            pass
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else {}
        if usage and not is_vouched(usage):
            # Written before the definition existed, so the figures are
            # fictitious rather than merely old. Excluded from every total and
            # counted, so the exclusion is visible instead of silent.
            row["unvouched_runs"] += 1
            usage = {}
        parsed_usage = {
            key: _token_value(usage, key)
            for key in TOKEN_USAGE_KEYS
        }
        if any(value is not None for value in parsed_usage.values()):
            row["usage_runs"] += 1
            if entry.get("plan") == "subscription":
                row["subscription_runs"] += 1
            for key, value in parsed_usage.items():
                row[key] += value or 0
            # Priced per run, against the model that served it. A run whose
            # model cdx never saw stays unpriced rather than being charged at a
            # default tier, and `priced_runs` says how much of the figure is
            # actually covered.
            # Weighted per entry, not on the summed row: output and cache-read
            # ratios vary by model, and a session's runs can span models.
            weighted = weighted_usage(entry.get("usage"), entry.get("usage_model"))
            if weighted is None:
                row["unweighted_runs"] += 1
            else:
                row["weighted_tokens"] += weighted
                row["weighted_runs"] += 1
            cost = estimate_cost(entry.get("usage"), entry.get("usage_model"))
            if cost is not None:
                row["cost_usd"] += cost
                row["priced_runs"] += 1
            else:
                reason = cost_fields(usage, entry.get("usage_model"), models=entry.get("usage_models", (entry.get("usage_evidence") or {}).get("models", [])), attribution=entry.get("usage_attribution"))["cost_reason"]
                row["unpriced_reasons"][reason] = row["unpriced_reasons"].get(reason, 0) + 1
            if cost is None and entry.get("usage_model"):
                # Named the model but could not price it. Recording which one
                # turns an unexplained "-" into something actionable: that
                # string is exactly what CDX_TOKEN_PRICES needs a key for.
                row["unpriced_models"].add(entry["usage_model"])
        started = entry.get("started_at")
        if started and (not row["last_started_at"] or started > row["last_started_at"]):
            row["last_started_at"] = started
    for row in rows.values():
        # Every provider seen, not the last one: a project or model row often
        # spans several.
        row["provider"] = "+".join(sorted(row["provider"])) or "-"
        # Derive from the summed parts rather than summing each run's stored
        # total. Records written before the definition was settled carry a
        # total that excluded cache, and adding those to correct ones produced
        # a row that contradicted itself -- CACHE in the hundreds of millions
        # beside a TOTAL in the low millions.
        #
        # Those records also lack the creation/read split, so the fused
        # `cached_input_tokens` is the one field both eras share. Where the
        # split is missing it is read as cache read: that is what the
        # overwhelming majority of cached tokens are, and weighting the whole
        # of it at the creation rate would overstate legacy sessions by more
        # than reading it as reads understates them.
        group_entries = row.pop("_entries")
        row["cache_usage"] = summarize_cache_usage(group_entries)
        row["cache_hit_ratio"] = row["cache_usage"]["cache_hit_ratio"]
        row["run_types"] = {
            kind: {"runs": len(subset), **summarize_cache_usage(subset)}
            for kind, subset in (
                ("continued", [e for e in group_entries if e.get("parent_run_id")]),
                ("cold", [e for e in group_entries if not e.get("parent_run_id")]),
            )
        }
        split = row["cache_creation_tokens"] + row["cache_read_tokens"]
        legacy_cache = max(0, row["cached_input_tokens"] - split)
        derived = normalize_usage(
            input_tokens=row["input_tokens"],
            cache_creation_tokens=row["cache_creation_tokens"],
            cache_read_tokens=row["cache_read_tokens"] + legacy_cache,
            output_tokens=row["output_tokens"],
        )
        row["total_tokens"] = derived["total_tokens"] or 0
        # What a person reads as "tokens used": every cache read re-reads the whole context on each turn, so on a
        # long session it was 99.9 % of the total and hid what was actually sent and written.
        row["working_tokens"] = row["total_tokens"] - row["cache_read_tokens"] - legacy_cache
        row["unpriced_models"] = sorted(row["unpriced_models"])
    return sorted(
        rows.values(),
        # Ranked by what a session cost, not by how many tokens it moved: a
        # cache read is 0.1x an uncached input token and an output token is 5x,
        # so a raw total sorts a cache-heavy session above one that spent far
        # more on generation.
        key=lambda item: (item["weighted_tokens"], item["duration_ms"], item.get("last_started_at") or "", item["session_name"]),
        reverse=True,
    )

def _merge_cache_usage(summaries):
    totals = {}
    for key in ("input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens",
                "measured_runs", "measured_input_tokens", "measured_cache_read_tokens"):
        values = [s[key] for s in summaries if s[key] is not None]
        totals[key] = sum(values) if values else (0 if key.startswith("measured_") else None)
    inputs = totals["measured_input_tokens"]
    totals["cache_hit_ratio"] = totals["measured_cache_read_tokens"] / inputs if inputs else None
    return totals


def _stats_totals(rows):
    cache = _merge_cache_usage([row["cache_usage"] for row in rows])
    return {
        "cache_usage": cache,
        "cache_hit_ratio": cache["cache_hit_ratio"],
        "run_types": {
            kind: {"runs": sum(row["run_types"][kind]["runs"] for row in rows),
                   **_merge_cache_usage([row["run_types"][kind] for row in rows])}
            for kind in ("cold", "continued")
        },
        "sessions": len(rows),
        "launches": sum(row["launches"] for row in rows),
        "successes": sum(row["successes"] for row in rows),
        "failures": sum(row["failures"] for row in rows),
        "duration_ms": sum(row["duration_ms"] for row in rows),
        "usage_runs": sum(row["usage_runs"] for row in rows),
        **{key: sum(row[key] for row in rows) for key in TOKEN_USAGE_KEYS},
        "weighted_tokens": sum(row["weighted_tokens"] for row in rows),
        "weighted_runs": sum(row["weighted_runs"] for row in rows),
        "unweighted_runs": sum(row["unweighted_runs"] for row in rows),
        "cost_usd": sum(row["cost_usd"] for row in rows),
        "priced_runs": sum(row["priced_runs"] for row in rows),
        "unpriced_models": sorted({m for row in rows for m in row["unpriced_models"]}),
        "unvouched_runs": sum(row["unvouched_runs"] for row in rows),
        "subscription_runs": sum(row["subscription_runs"] for row in rows),
        "working_tokens": sum(row["working_tokens"] for row in rows),
    }

def _format_history_period(period):
    if not _has_history_period(period or {}):
        return None
    start = _format_period_display(period.get("from")) or "beginning"
    end = _format_period_display(period.get("to")) or "now"
    return f"Period: {start} -> {end}"

def _format_period_display(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return parsed.strftime("%Y-%m-%d %H:%M")

def _format_history_summary(entries, period=None, use_color=False, active_sessions=None):
    from ..cli_render import _format_relative_age

    active_sessions = active_sessions or set()
    summary = _summarize_history(entries)
    if not summary:
        return "No launch history for this period." if _has_history_period(period or {}) else "No launch history."
    rows = [[_style(value, "1", use_color) for value in ["SESSION", "PROV.", "LAUNCHES", "OK", "FAIL", "TIME", "LAST"]]]
    for row in summary:
        session_name = row["session_name"]
        display_name = f"{session_name}*" if session_name in active_sessions else session_name
        rows.append([
            _style(display_name, "36", use_color),
            _dim(row["provider"], use_color),
            _style(str(row["launches"]), "1", use_color),
            _style(str(row["successes"]), "32" if row["successes"] else "2", use_color),
            _style(str(row["failures"]), "31" if row["failures"] else "2", use_color),
            _style(_format_duration_ms(row["duration_ms"]), "33" if row["duration_ms"] else "2", use_color),
            _dim(_format_relative_age(row.get("last_started_at")), use_color),
        ])
    lines = [_style("Assistant time:", "1", use_color)]
    period_line = _format_history_period(period or {})
    if period_line:
        lines.extend([_dim(period_line, use_color), ""])
    lines.append(_pad_table(rows))
    return "\n".join(lines)

def _format_history(entries, use_color=False, active_sessions=None):
    from ..cli_render import _format_relative_age

    active_sessions = active_sessions or set()
    if not entries:
        return "No launch history."
    rows = [[_style(value, "1", use_color) for value in ["SESSION", "PROV.", "RESULT", "DURATION", "WHEN", "TOKENS", "TRANSCRIPT"]]]
    for entry in entries:
        transcript_path = entry.get("transcript_path")
        session_name = entry.get("session_name") or "-"
        display_name = f"{session_name}*" if session_name in active_sessions else session_name
        status = entry.get("status") or "-"
        status_color = "32" if status == "success" else "31" if status == "failed" else "2"
        rows.append([
            _style(display_name, "36", use_color),
            _dim(entry.get("provider") or "-", use_color),
            _style(status, status_color, use_color),
            _style(_format_duration_ms(entry.get("duration_ms")), "33" if entry.get("duration_ms") else "2", use_color),
            _dim(_format_relative_age(entry.get("started_at")), use_color),
            _dim(f"{_format_token_count((entry.get('usage') or {}).get('total_tokens'))} "
                 f"{format_cache_ratio((entry.get('usage') or {}).get('cache_hit_ratio'))}", use_color),
            _dim(os.path.basename(transcript_path) if transcript_path else "-", use_color),
        ])
    return "\n".join([
        _style("Recent launches:", "1", use_color),
        _pad_table(rows),
        "",
        _dim("Full transcript paths and cwd are available with --json.", use_color),
    ])

def _format_token_count(value):
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return "-"
    if amount >= 1000000:
        return f"{amount / 1000000:.1f}M"
    if amount >= 1000:
        return f"{amount / 1000:.1f}K"
    return str(amount)

def _format_rtk_saved(rtk):
    saved = _format_token_count(rtk["saved_tokens"])
    share = f" ({rtk['saved_tokens'] * 100 // rtk['input_tokens']}% of their output)" if rtk["input_tokens"] else ""
    return f"rtk saved {saved} tokens on {rtk['commands']:,} commands{share}."


def _stats_group(entry, by):
    """The recorded source repository or serving model a run is counted under."""
    if by == "project":
        from ..project_identity import recorded_project

        return recorded_project(entry) or "-"
    model = entry.get("usage_model") or "-"
    return model.removesuffix("[1m]") if model.startswith("claude-") else model


def _project_labels(paths):
    """The shortest trailing part of each folder that still tells it apart, so
    /a/app and /b/app read as a/app and b/app rather than both as app."""
    parts = {path: [p for p in re.split(r"[/\\]", path) if p] for path in paths}
    labels = {}
    for path, segments in parts.items():
        for n in range(1, len(segments) + 1):
            label = "/".join(segments[-n:])
            if not any(other != path and "/".join(rest[-n:]) == label for other, rest in parts.items()):
                break
        else:
            label = path
        labels[path] = label
    return labels


def _format_stats(rows, totals, period=None, use_color=False, active_sessions=None, group_label="SESSION"):
    from ..cli_render import _format_relative_age

    active_sessions = active_sessions or set()
    if not rows:
        return "No launch stats for this period." if _has_history_period(period or {}) else "No launch stats."
    table = [[_style(value, "1", use_color) for value in [
        group_label, "PROV.", "RUNS", "USAGE", "IN", "CACHE", "OUT", "REASON", "TOTAL", "COST~", "USD~", "TIME", "LAST"
    ]]]
    for row in rows:
        session_name = row["session_name"]
        display_name = f"{session_name}*" if session_name in active_sessions else session_name
        table.append([
            _style(display_name, "36", use_color),
            _dim(row["provider"], use_color),
            _style(str(row["launches"]), "1", use_color),
            _style(str(row["usage_runs"]), "32" if row["usage_runs"] else "2", use_color),
            _style(_format_token_count(row["input_tokens"]), "96" if row["input_tokens"] else "2", use_color),
            _style(_format_token_count(row["cached_input_tokens"]) if row["cache_usage"]["cache_read_tokens"] is not None
                   or row["cache_usage"]["cache_creation_tokens"] is not None else "n/d",
                   "96" if row["cached_input_tokens"] else "2", use_color),
            _style(_format_token_count(row["output_tokens"]), "96" if row["output_tokens"] else "2", use_color),
            _style(_format_token_count(row["reasoning_tokens"]), "95" if row["reasoning_tokens"] else "2", use_color),
            _style(_format_token_count(row["working_tokens"]), "96" if row["working_tokens"] else "2", use_color),
            _style(_format_token_count(row["weighted_tokens"]) if row["weighted_runs"] else "-",
                   "1;95" if row["weighted_runs"] else "2", use_color),
            # A plan is not billed per token: the list price stays in --json and in the totals line.
            _style("plan" if row["usage_runs"] and row["subscription_runs"] == row["usage_runs"]
                   else _format_usd(row["cost_usd"]) if row["priced_runs"] else "-",
                   "2" if row["usage_runs"] and row["subscription_runs"] == row["usage_runs"]
                   else "1;33" if row["priced_runs"] else "2", use_color),
            _style(_format_duration_ms(row["duration_ms"]), "33" if row["duration_ms"] else "2", use_color),
            _dim(_format_relative_age(row.get("last_started_at")), use_color),
        ])
    lines = [_style("Assistant stats:", "1", use_color)]
    period_line = _format_history_period(period or {})
    if period_line:
        lines.extend([_dim(period_line, use_color), ""])
    lines.append(_pad_table(table))
    lines.extend([
        "",
        _dim(
            "Totals: "
            f"{totals['launches']} runs, {totals['usage_runs']} with usage, "
            f"{_format_token_count(totals['working_tokens'])} tokens + {_format_token_count(totals['cache_read_tokens'])} cache reads "
            f"{format_cache_ratio(totals.get('cache_hit_ratio'))} "
            f"({_format_token_count(totals['weighted_tokens']) if totals['weighted_runs'] else '-'} cost-equivalent"
            + (f" on {totals['weighted_runs']}/{totals['usage_runs']} measured runs"
               if totals["usage_runs"] else "")
            + (f", {_format_usd(totals['cost_usd'])} at list"
               + (f" ({totals['subscription_runs']} on a plan, not billed per token)" if totals["subscription_runs"] else "")
               + f" on {totals['priced_runs']} priced run"
               f"{'s' if totals['priced_runs'] != 1 else ''} [{token_prices()[1]}]"
               if totals["priced_runs"] else ", no run priced")
            + (f"; no price for {', '.join(totals['unpriced_models'])}"
               if totals["unpriced_models"] else "") + "), "
            + (f"{totals['unvouched_runs']} run"
               f"{'s' if totals['unvouched_runs'] != 1 else ''} excluded "
               f"(recorded before cdx could measure them; cdx repair clears these), "
               if totals["unvouched_runs"] else "")
            + f"{_format_duration_ms(totals['duration_ms'])}.",
            use_color,
        ),
    ])
    return "\n".join(lines)

def _active_session_names(ctx):
    return {
        row["name"]
        for row in ctx["service"]["format_list_rows"]()
        if row.get("active")
    }

def handle_config(rest, ctx):
    parsed = _parse_config_args(rest)
    if "send_uploads" in parsed:
        from ..send_uploads import configure_uploads

        directory = configure_uploads(ctx["service"]["base_dir"], parsed["send_uploads"], ctx["cwd"])
        message = f"Send upload directory set to {directory}."
        if parsed["json"]:
            _write_json(ctx, _json_success("config", message, send_upload_dir=directory))
        else:
            ctx["out"](message + "\n")
        return 0
    session = ctx["service"]["get_session"](parsed["name"])
    if not session:
        raise CdxError(
            f"Unknown session: {parsed['name']}. Run cdx configs to inspect existing sessions or "
            f"cdx add {parsed['name']} to create it."
        )
    if parsed.get("settings"):
        if session["provider"] != PROVIDER_CLAUDE:
            raise CdxError("Automatic handoff requires a Claude profile.")
        session = ctx["service"]["set_launch_settings"](session["name"], parsed["settings"])
    message = f"Launch settings for {parsed['name']}"
    if parsed["json"]:
        _write_json(ctx, _json_success("config", message, session=session, launch=session.get("launch") or {}))
        return 0
    ctx["out"](f"{_format_launch_config(session, ctx['use_color'])}\n")
    return 0

def handle_configs(rest, ctx):
    parsed = _parse_configs_args(rest)
    sessions = ctx["service"]["list_sessions"]()
    message = f"Listed launch settings for {len(sessions)} session{'s' if len(sessions) != 1 else ''}"
    if parsed["json"]:
        _write_json(ctx, _json_success("configs", message, count=len(sessions), sessions=sessions))
        return 0
    ctx["out"](f"{_format_launch_configs(sessions, ctx['use_color'])}\n")
    return 0

def handle_history(rest, ctx):
    if rest and rest[0] == "backfill-projects":
        usage = "Usage: cdx history backfill-projects [--mapping FILE] [--dry-run | --apply] [--json]"
        parsed = _parse_flag_args(rest[1:], {
            "--mapping": {"key": "mapping", "type": "str", "default": None},
            "--dry-run": {"key": "dry_run", "type": "bool", "default": False},
            "--apply": {"key": "apply", "type": "bool", "default": False},
            "--json": {"key": "json", "type": "bool", "default": False},
        }, usage)
        if parsed["apply"] and parsed["dry_run"]:
            raise CdxError(usage)
        if parsed["apply"] and ctx.get("options", {}).get("local_serve"):
            raise LocalServeFallback
        result = ctx["service"]["backfill_history_projects"](mapping_path=parsed["mapping"], dry_run=not parsed["apply"])
        if parsed["json"]:
            payload = (_json_failure("history", "project_attribution_conflict", "Conflicting project evidence; no changes applied.", **result)
                       if result["conflicting"] else _json_success("history", "Backfilled history projects", **result))
            _write_json(ctx, payload)
        else:
            mode = "Dry run" if result["dry_run"] else "Not applied (conflicts)" if result["conflicting"] else "Applied"
            ctx["out"](f"{mode}: {result['recovered']} recovered; {result['unchanged']} unchanged; "
                       f"{result['unresolved']} unresolved; {result['conflicting']} conflicting.\n")
        return 1 if result["conflicting"] else 0
    if rest and rest[0] == "backfill-models":
        usage = "Usage: cdx history backfill-models [--dry-run | --apply] [--json]"
        parsed = _parse_flag_args(rest[1:], {
            "--dry-run": {"key": "dry_run", "type": "bool", "default": False},
            "--apply": {"key": "apply", "type": "bool", "default": False},
            "--json": {"key": "json", "type": "bool", "default": False},
        }, usage)
        if parsed["apply"] and parsed["dry_run"]:
            raise CdxError(usage)
        if parsed["apply"] and ctx.get("options", {}).get("local_serve"):
            raise LocalServeFallback
        result = ctx["service"]["backfill_history_models"](dry_run=not parsed["apply"])
        if parsed["json"]:
            _write_json(ctx, _json_success("history", "Backfilled history models", **result))
        else:
            mode = "Dry run" if result["dry_run"] else "Applied"
            ctx["out"](f"{mode}: {result['candidates']} missing models; {result['still_unknown']} still unknown; {result['backfilled']} written.\n")
            for kind, count in result["recoverable"].items():
                ctx["out"](f"Recoverable from {kind}: {count}\n")
            for reason, count in result["unknown_reasons"].items():
                ctx["out"](f"Unknown ({reason}): {count}\n")
            for sample in result["samples"]:
                ctx["out"](f"  {sample['session_name']} {sample['run_id'] or sample['started_at']}: {sample['model'] or sample['reason']} ({sample['evidence'] or 'no evidence'})\n")
            if result["backup_path"]:
                ctx["out"](f"Backup: {result['backup_path']}\n")
        return 0
    now_fn = ctx["options"].get("now") or time.time
    now = datetime.fromtimestamp(now_fn()).astimezone()
    parsed = _parse_history_args(rest, now=now)
    has_period = _has_history_period(parsed["period"])
    filtered = has_period or parsed["cwd"] is not None or parsed["interactive"]
    limit = 0 if parsed["summary"] or filtered else parsed["limit"]
    entries = ctx["service"]["get_launch_history"](parsed["name"], limit=limit)
    entries = _filter_history_period(entries, parsed["period"])
    if parsed["cwd"] is not None:
        cwd = os.path.realpath(os.path.expanduser(parsed["cwd"]))
        entries = [entry for entry in entries if entry.get("cwd")
                   and os.path.realpath(os.path.expanduser(entry["cwd"])) == cwd]
    if parsed["interactive"]:
        entries = [entry for entry in entries if entry.get("action") != "run"
                   and not entry.get("detached") and not entry.get("detach")
                   and not str(entry.get("label") or "").startswith("mission:")
                   and "--detach" not in (entry.get("args") or [])]
    if filtered and not parsed["summary"]:
        entries = entries[:parsed["limit"]]
    from ..history_content import enrich_history

    entries = [enrich_history(entry, ctx["service"]["get_session"](entry.get("session_name")) or {}) for entry in entries]
    entries = [{**entry, "parent_run_id": entry.get("parent_run_id"),
                **cost_fields(entry.get("usage") if is_vouched(entry.get("usage")) else None, entry.get("usage_model"),
                              models=entry.get("usage_models", (entry.get("usage_evidence") or {}).get("models", [])), attribution=entry.get("usage_attribution")),
                "usage": {**entry["usage"], "cache_hit_ratio": cache_hit_ratio(entry["usage"], provider=entry.get("provider")) if is_vouched(entry["usage"]) else None}
                if isinstance(entry.get("usage"), dict) else entry.get("usage")} for entry in entries]
    message = (
        f"Listed launch history for {parsed['name']}"
        if parsed["name"]
        else "Listed launch history"
    )
    if parsed["json"]:
        payload = {"history": entries, "period": _public_history_period(parsed["period"])}
        if parsed["summary"]:
            payload["summary"] = _summarize_history(entries)
        _write_json(ctx, _json_success("history", message, **payload))
        return 0
    active_sessions = _active_session_names(ctx)
    if parsed["summary"]:
        ctx["out"](f"{_format_history_summary(entries, period=parsed['period'], use_color=ctx['use_color'], active_sessions=active_sessions)}\n")
        return 0
    ctx["out"](f"{_format_history(entries, use_color=ctx['use_color'], active_sessions=active_sessions)}\n")
    return 0

def _sum_usage(days):
    from ..run_usage import normalize_usage
    keys = ("input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens", "reasoning_tokens")
    return normalize_usage(**{k: sum((d.get(k) or 0) for d in days) if any(d.get(k) is not None for d in days) else None
                              for k in keys})


def _split_by_day(entries, period, ctx, now, every=False):
    """Count a long or still-running session on the days it actually worked.

    Usage used to be filed whole on the launch day, and a session still running
    had none at all, so `--today` missed a two-day session's work today. For a
    run that spans several days, or has not ended, the transcript is read again
    and split by the time of each record (interactive_usage.daily_usage). With a
    period, only the days inside it count; without one, a live run gets its
    usage so far. Derived on read, never stored. Runs of one day are unchanged.
    """
    from ..interactive_usage import conversation_transcript, daily_usage

    def stamp(value):
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    lo = datetime.fromtimestamp(period["from_ts"]).strftime("%Y-%m-%d") if period.get("from_ts") is not None else None
    hi = datetime.fromtimestamp(period["to_ts"]).strftime("%Y-%m-%d") if period.get("to_ts") is not None else None
    homes, out = {}, []
    for entry in entries:
        started = stamp(entry.get("started_at")) if entry.get("started_at") else None
        ended = stamp(entry.get("ended_at")) if entry.get("ended_at") else None
        live = ended is None and not entry.get("usage")
        provider = entry.get("provider")
        if started is None or provider not in ("claude", "codex") or entry.get("action") == "run":
            out.append(entry)
            continue
        one_day = ended is not None and datetime.fromtimestamp(started).date() == datetime.fromtimestamp(ended).date()
        if one_day or not (live or lo or hi or every):
            out.append(entry)
            continue
        name = entry.get("session_name")
        if name not in homes:
            homes[name] = (ctx["service"]["get_session"](name) or {}).get("authHome")
        path = entry.get("provider_transcript_path") or conversation_transcript(provider, homes[name], entry.get("conversation_id"))
        days = daily_usage(provider, path, since=started, until=ended)
        if not days:
            out.append(entry)
            continue
        kept = [usage for day, usage in days.items() if (lo is None or day >= lo) and (hi is None or day <= hi)]
        # shortcut: a period is clipped to whole local days, so --since 3h counts all of today; per-record bounds if that matters.
        extra = {"duration_ms": int((now.timestamp() - started) * 1000)} if live and not entry.get("duration_ms") else {}
        out.append({**entry, **extra, "usage": _sum_usage(kept) if kept else {}, "usage_days": days, "usage_split": "by_day"})
    return out


def _day_pieces(entries, period):
    """`--by day`: one row per local day. A run split by day (see _split_by_day) gives one piece per day it worked,
    each counted as a run active that day; any other run counts on the day it started."""
    lo = datetime.fromtimestamp(period["from_ts"]).strftime("%Y-%m-%d") if period.get("from_ts") is not None else None
    hi = datetime.fromtimestamp(period["to_ts"]).strftime("%Y-%m-%d") if period.get("to_ts") is not None else None
    pieces = []
    for entry in entries:
        days = entry.get("usage_days")
        if days:
            first = min(days)
            # The run's time stays on its first day so the period's TIME is not counted once per day.
            pieces.extend({**entry, "session_name": day, "usage": usage, **({} if day == first else {"duration_ms": 0})}
                          for day, usage in days.items() if (lo is None or day >= lo) and (hi is None or day <= hi))
            continue
        try:
            day = datetime.fromisoformat(str(entry.get("started_at")).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
        except ValueError:
            day = "-"
        pieces.append({**entry, "session_name": day})
    return pieces


def _subscriptions(names, ctx):
    """Profiles paid by a plan rather than per token: a Claude login (Max or Pro) or a ChatGPT-signed Codex."""
    from ..claude_credentials import claude_auth_type

    plans = set()
    for name in names:
        session = ctx["service"]["get_session"](name) or {}
        home = session.get("authHome")
        try:
            if session.get("provider") == "claude" and home and claude_auth_type(home):
                plans.add(name)
            elif session.get("provider") == "codex" and home:
                with open(os.path.join(home, "auth.json"), encoding="utf-8") as handle:
                    if json.load(handle).get("auth_mode") == "chatgpt":
                        plans.add(name)
        except (OSError, ValueError, AttributeError):
            continue
    return plans


def handle_stats(rest, ctx):
    now_fn = ctx["options"].get("now") or time.time
    now = datetime.fromtimestamp(now_fn()).astimezone()
    parsed = _parse_stats_args(rest, now=now)
    entries = ctx["service"]["get_launch_history"](parsed["name"], limit=0)
    entries = _filter_history_period(entries, parsed["period"])
    entries = _split_by_day(entries, parsed["period"], ctx, now, every=parsed["by"] == "day")
    plans = _subscriptions({e.get("session_name") for e in entries if e.get("session_name")}, ctx)
    entries = [{**e, "plan": "subscription" if e.get("session_name") in plans else None} for e in entries]
    if parsed["by"] == "day":
        entries = _day_pieces(entries, parsed["period"])
    elif parsed["by"] != "session":
        # Same accounting, another key: each run is regrouped, never re-priced.
        entries = [{**entry, "session_name": _stats_group(entry, parsed["by"])} for entry in entries]
    rows = _summarize_stats(entries)
    if parsed["by"] == "day":
        rows.sort(key=lambda row: row["session_name"])
    if parsed["by"] == "project":
        labels = _project_labels([row["session_name"] for row in rows])
        for row in rows:
            row["project"] = row["session_name"]
            row["session_name"] = labels[row["project"]]
    totals = _stats_totals(rows)
    # rtk cannot tell which session a command ran in, so only the unfiltered view shows it.
    rtk = None if parsed["name"] else rtk_saved(ctx["service"]["base_dir"], parsed["period"], env=ctx.get("env"))
    message = (
        f"Calculated stats for {parsed['name']}"
        if parsed["name"]
        else "Calculated stats"
    )
    if parsed["json"]:
        _write_json(ctx, _json_success(
            "stats",
            message,
            period=_public_history_period(parsed["period"]),
            stats=rows,
            totals=totals,
            group_by=parsed["by"],
            rtk=rtk,
            accounting={
                "launches_unit": "history_attempts",
                "period_policy": "per_day_split",
                "weighted_coverage": "weighted_runs/usage_runs",
                "price_coverage": "priced_runs/usage_runs",
                "price_basis": token_prices()[1],
            },
        ))
        return 0
    active_sessions = _active_session_names(ctx) if parsed["by"] == "session" else set()
    ctx["out"](f"{_format_stats(rows, totals, period=parsed['period'], use_color=ctx['use_color'], active_sessions=active_sessions, group_label=parsed['by'].upper())}\n")
    if rows and rtk and rtk["commands"]:
        ctx["out"](f"{_dim(_format_rtk_saved(rtk), ctx['use_color'])}\n")
    return 0

def _resolve_last_launch_session(ctx):
    for entry in ctx["service"]["get_launch_history"](limit=0):
        name = entry.get("session_name")
        if not name:
            continue
        session = ctx["service"]["get_session"](name)
        if session:
            return session
    raise CdxError("No launch history yet. Run cdx <name> first.")

def handle_last(rest, ctx):
    json_flag, args = _parse_json_flag(rest)
    if args:
        raise CdxError(LAST_USAGE)
    session = _resolve_last_launch_session(ctx)
    if not json_flag:
        message = f"Launching last session: {session['name']}"
        ctx["out"](f"{_info(message, ctx['use_color'])}\n")
    return handle_launch(session["name"], ctx, on_busy="ask")

def _collect_status_rows(service, name, **options):
    if name is not None:
        return [service["get_status_row"](name, **options)]
    return service["get_status_rows"](**options)


def _fresh_status_rows(ctx, name, progress_callback, timeout):
    service = ctx["service"]

    def read_rows():
        return _collect_status_rows(service, name, cache_only=True)

    def needs_probe(row):
        return (
            row["quota_fresh"] is False
            and row["enabled"]
            and row["auth_status"] != "logged_out"
            and row["provider"] in ("claude", "codex")
        )

    rows = read_rows()
    if not any(map(needs_probe, rows)):
        return rows, []

    path = os.path.join(service["base_dir"], "state", "quota-refresh")
    with ExitStack() as stack:
        try:
            stack.enter_context(_registry_lock(path, timeout_seconds=0, label="quota refresh"))
        except CdxError as error:
            if error.exit_code != 75:
                raise
            try:
                stack.enter_context(_registry_lock(path, timeout_seconds=60, label="quota refresh"))
            except CdxError as error:
                if error.exit_code != 75:
                    raise
            # A caller that waited shares the previous attempt, even if its probe failed.
            return read_rows(), []

        rows = read_rows()
        stale = [row for row in rows if needs_probe(row)]
        if not stale:
            return rows, []
        timeout = min(QUOTA_PROBE_TIMEOUT_SECONDS, timeout) if timeout is not None else QUOTA_PROBE_TIMEOUT_SECONDS
        claude_names = {row["session_name"] for row in stale if row["provider"] == "claude"}
        codex_names = {row["session_name"] for row in stale if row["provider"] == "codex"}
        errors = []
        if claude_names:
            errors = _refresh_claude_sessions(
                service, ctx.get("refresh_fn"), target_names=claude_names, force=True, probe_timeout_seconds=timeout,
            )["errors"]
        options = dict(progress_callback=progress_callback, status_timeout_seconds=timeout)
        if name is None:
            options.update(force_refresh=True, refresh_names=codex_names)
        else:
            options.update(force_refresh=name in codex_names, cache_only=name not in codex_names)
        return _collect_status_rows(service, name, **options), errors


def handle_status(rest, ctx):
    parsed = _parse_flag_args(rest, {
        "--json": {"key": "json", "type": "bool", "default": False},
        "--small": {"key": "small", "type": "bool", "default": False},
        "-s": {"key": "small", "type": "bool", "default": False},
        "--refresh": {"key": "refresh", "type": "bool", "default": False},
        "--cached": {"key": "cached", "type": "bool", "default": False},
        "--fresh": {"key": "fresh", "type": "bool", "default": False},
        "--timeout": {"key": "timeout", "type": "str", "default": None, "transform": lambda value: _parse_timeout_seconds(value, STATUS_USAGE)},
    }, STATUS_USAGE, positionals_key="args", max_positionals=1)
    args = parsed["args"]
    name = args[0] if args else None
    if parsed["small"] and (parsed["json"] or name is not None):
        raise CdxError(STATUS_USAGE)
    if sum(parsed[key] for key in ("refresh", "cached", "fresh")) > 1:
        raise CdxError(STATUS_USAGE)

    service = ctx["service"]
    holder = read_vision_state(service["base_dir"])["holder"]
    limit = service.get("quota_freshness_seconds", quota_freshness_seconds(ctx.get("env")))
    progress = None if parsed["json"] else _make_status_progress(ctx)
    auth_errors = []
    if parsed["fresh"]:
        rows, refresh_errors = _fresh_status_rows(ctx, name, progress, parsed["timeout"])
    else:
        refresh_errors = []
        if not parsed["cached"]:
            auth_refresh = _refresh_claude_auth_states(
                service, target_names=args, spawn_sync=ctx.get("spawn_sync"), env_override=ctx.get("env"),
            )
            auth_errors = auth_refresh.get("errors", [])
            refresh_errors = _refresh_claude_sessions(
                service, ctx.get("refresh_fn"), target_names=args, force=parsed["refresh"],
                already_auth_refreshed=auth_refresh.get("probed"),
            ).get("errors", [])
        rows = _collect_status_rows(
            service, name, progress_callback=progress, force_refresh=parsed["refresh"],
            cache_only=parsed["cached"], status_timeout_seconds=parsed["timeout"],
        )

    quota_errors = {item["session"]: item.get("reason") or "quota_read_failed" for item in refresh_errors}
    quota_errors.update({item["session"]: "auth_probe_failed" for item in auth_errors})
    for row in rows:
        if row.get("session_name") in quota_errors:
            mark_quota_unavailable(row, quota_errors[row["session_name"]], limit)
    refresh_errors = [{"session": item.get("session"), "error": str(item.get("error"))} for item in refresh_errors]
    if parsed["json"]:
        warnings = [
            *({
                "code": "claude_auth_probe_failed",
                "session": item.get("session") or "unknown",
                "message": item.get("error") or "unknown error",
            } for item in auth_errors),
            *_refresh_warning_payloads(refresh_errors, rows),
            *_update_notice_warnings(ctx),
        ]
        message = f"Collected status for {name}" if name is not None else "Collected session status rows"
        data = {"session": rows[0]} if name is not None else {"rows": rows}
        _write_json(ctx, _json_success("status", message, warnings=warnings, vision=holder, quota_freshness_seconds=limit, **data))
        return 0
    if name is not None:
        ctx["out"](f"{_format_status_detail(rows[0], use_color=ctx['use_color'])}\n")
    else:
        ctx["out"](f"{_format_status_rows(rows, use_color=ctx['use_color'], small=parsed['small'])}\n")
    if holder:
        ctx["out"](f"Vision: {holder}\n")
    _write_refresh_warnings(refresh_errors, ctx, rows=rows)
    _write_update_notice(ctx)
    write_hint(ctx)
    return 0


def _refresh_claude_auth_states(service, target_names=None, spawn_sync=None, env_override=None):
    target_names = set(target_names or [])
    candidates = [
        session for session in service["list_sessions"]()
        if session["provider"] == PROVIDER_CLAUDE
        and session.get("enabled", True) is not False
        and (not target_names or session["name"] in target_names)
        # A copied or imported session starts "unknown": probe it too, or it never leaves that state.
        and (session.get("auth") or {}).get("status") in ("authenticated", "logged_out", "unknown", None)
    ]
    if not candidates:
        return {"updated": [], "errors": [], "probed": set()}

    errors = []
    results = {}
    threads = []
    # Sessions without a local credentials file are the ones whose probe
    # below actually spawns `claude auth status` (see _probe_provider_auth_status);
    # the Claude usage refresh right after this call spawns that exact same
    # command again to refresh its own on-disk copy before reading it. Track
    # them so the caller can skip that second, redundant spawn.
    probed = {
        session["name"] for session in candidates
        if not _has_local_claude_auth(_get_auth_home(session))
    }

    # The probe itself is the slow part (a subprocess spawn per session on a
    # cache miss); it doesn't touch shared state, so it's safe to run
    # concurrently, same as the sibling Claude usage refresh right after this
    # call. Side effects (service["update_auth_state"]) still run serially,
    # after every thread has joined.
    def probe(session):
        try:
            results[session["name"]] = _probe_provider_auth_status(
                session,
                spawn_sync=spawn_sync,
                env_override=env_override,
            )
        except Exception as error:
            errors.append({"session": session["name"], "error": str(error)})

    for session in candidates:
        t = threading.Thread(target=probe, args=(session,), daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join(timeout=AUTH_PROBE_TIMEOUT_SECONDS + 1)

    results = dict(results)
    errors = list(errors)

    updated = []
    now = _local_now_iso()
    for session in candidates:
        auth_status = results.get(session["name"])
        if auth_status is None:
            continue
        if auth_status == AUTH_PROBE_DEGRADED:
            errors.append({
                "session": session["name"],
                "error": "Auth probe timed out; authentication status is degraded.",
            })
            # A timed-out probe never finished running `claude auth status`,
            # so its on-disk credentials aren't necessarily fresh - don't
            # tell the caller this session's auth refresh can be skipped.
            probed.discard(session["name"])
            continue
        service["update_auth_state"](session["name"], lambda auth, auth_status=auth_status, now=now: {
            **auth,
            "status": "authenticated" if auth_status == AUTH_PROBE_AUTHENTICATED else "logged_out",
            "lastCheckedAt": now,
            **({"lastAuthenticatedAt": now} if auth_status == AUTH_PROBE_AUTHENTICATED else {}),
        })
        updated.append(session["name"])
    for session in candidates:
        if session["name"] not in results:
            # Probe raised/never completed for this session (exception or a
            # join() that outran an unresponsive thread); same reasoning as
            # the degraded case above.
            probed.discard(session["name"])
    return {"updated": updated, "errors": errors, "probed": probed}

def _rows_by_session(rows):
    return {
        row.get("session_name"): row
        for row in (rows or [])
        if row.get("session_name")
    }

def _is_invalid_claude_usage_auth(error):
    text = str(error or "").lower()
    if "http 401" not in text:
        return False
    return "invalid authentication credentials" in text or "oauth access token has expired" in text

def _has_valid_local_claude_auth(item, rows_by_name):
    session = item.get("session")
    row = rows_by_name.get(session)
    return bool(row and row.get("provider") == PROVIDER_CLAUDE and row.get("auth_status") == "authenticated")

def _refresh_warning_payloads(refresh_errors, rows=None):
    rows_by_name = _rows_by_session(rows)
    warnings = []
    for item in refresh_errors:
        session = item.get("session") or "unknown"
        error = item.get("error") or "unknown error"
        warning = {
            "code": "claude_refresh_failed",
            "session": session,
            "message": error,
        }
        if _is_invalid_claude_usage_auth(error) and _has_valid_local_claude_auth(item, rows_by_name):
            warning.update({
                "auth_status": "authenticated",
                "status_freshness": "stale",
                "message": (
                    "Claude quota refresh failed, but local Claude auth is still valid; "
                    f"cached quota may be stale. Original error: {error}"
                ),
            })
        warnings.append(warning)
    return warnings

def _format_refresh_warning(item, rows_by_name):
    session = item.get("session") or "unknown"
    error = item.get("error") or "unknown error"
    if _is_invalid_claude_usage_auth(error) and _has_valid_local_claude_auth(item, rows_by_name):
        return (
            f"Warning: Claude quota refresh failed for {session}, but local auth is still valid; "
            f"cached quota may be stale. ({error})"
        )
    return f"Warning: Claude refresh failed for {session}: {error}"

def _write_refresh_warnings(refresh_errors, ctx, stream="out", rows=None):
    write = ctx["err"] if stream == "err" and "err" in ctx else ctx["out"]
    rows_by_name = _rows_by_session(rows)
    for item in refresh_errors:
        write(f"{_warn(_format_refresh_warning(item, rows_by_name), ctx['use_color'])}\n")


def handle_sessions(rest, ctx):
    """Interactive sessions cdx launched that are still running, or every account.

    Preserve the runtime cdx records at launch. A dead runtime is dropped by
    the same check `cdx status` uses for `active`. `--all` adds the
    idle enabled accounts, so a caller can resolve any account's directories.
    """
    json_flag, args = _parse_json_flag(rest)
    include_all = "--all" in args
    args = [arg for arg in args if arg != "--all"]
    if not json_flag or args:
        raise CdxError(SESSIONS_USAGE)
    service = ctx["service"]
    sessions = service["list_sessions"]()
    processes = discover_session_processes(sessions)
    rows = []
    for session in sessions:
        if session.get("enabled", True) is False:
            continue
        runtime = service["active_session_runtime"](session["name"]) or {}
        if not runtime and not include_all:
            continue
        rows.append({
            "session": session["name"],
            "provider": session["provider"],
            "active": bool(runtime),
            "pid": runtime.get("pid"),
            "cwd": runtime.get("cwd"),
            "started_at": runtime.get("startedAt"),
            "runtime_id": runtime.get("runId"),
            "conversation_id": (session.get("conversation") or {}).get("id"),
            "processes": processes[session["name"]],
            **session_paths(session),
        })
    _write_json(ctx, _json_success("sessions", "Sessions loaded.", sessions=rows))
    return 0
