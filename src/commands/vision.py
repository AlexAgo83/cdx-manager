import json
import os
from datetime import datetime, timezone

from .. import remote_control
from ..claude_refresh import _refresh_claude_sessions
from ..cli_args import _parse_flag_args
from ..cli_helpers import _json_failure, _json_success, _write_json
from ..errors import CdxError
from ..fs_utils import atomic_write
from ..quota_provenance import measurement_age, quota_freshness_seconds
from ..run_registry import _registry_lock
from ..status_view import _parse_reset_timestamp

VISION_USAGE = "Usage: cdx vision [--set SESSION|--fallback S1,S2,...|--clear|--status|--resolve] [--json]"
VISION_NOTICE = "You are now Vision: watch for alerts about background agent runs and system incidents."


def _state_path(base_dir):
    return os.path.join(base_dir, "state", "vision", "role.json")


def read_vision_state(base_dir):
    path = _state_path(base_dir)
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return {"holder": None, "fallback": []}
    except (OSError, ValueError) as error:
        raise CdxError(f"Cannot read Vision state: {error}") from error
    if not isinstance(state, dict):
        raise CdxError(f"Invalid Vision state in {path}.")
    holder, fallback = state.get("holder"), state.get("fallback")
    if (holder is not None and not isinstance(holder, str)) or not isinstance(fallback, list) or not all(
        isinstance(name, str) for name in fallback
    ):
        raise CdxError(f"Invalid Vision state in {path}.")
    return {"holder": holder, "fallback": fallback}


def _update_vision(service, changes):
    base_dir = service["base_dir"]
    path = _state_path(base_dir)
    warnings = []
    try:
        with _registry_lock(path, label="Vision state"):
            previous = read_vision_state(base_dir)
            state = {**previous, **changes}
            if state != previous:
                atomic_write(path, json.dumps(state) + "\n")
            holder = state["holder"]
            if holder and holder != previous["holder"]:
                warning = _notify_holder(base_dir, holder)
                if warning:
                    warnings.append(warning)
    except OSError as error:
        raise CdxError(f"Cannot update Vision state: {error}") from error
    return state, warnings


def _notify_holder(base_dir, holder):
    try:
        remote_control.request(base_dir, holder, "status")
    except CdxError:
        return None
    try:
        remote_control.request(base_dir, holder, "send", VISION_NOTICE)
    except CdxError as error:
        return {"code": "vision_notice_failed", "message": str(error)}
    return None


def _usage_reason(ctx, session):
    service = ctx["service"]
    try:
        refresh = _refresh_claude_sessions(service, ctx.get("refresh_fn"), target_names=[session])
        if refresh["errors"]:
            return "usage_unknown"
        row = service["get_status_row"](session)
    except (CdxError, OSError):
        return "usage_unknown"

    now = datetime.now(timezone.utc)
    if row.get("rate_limit_reached"):
        limit = service.get("quota_freshness_seconds", quota_freshness_seconds(ctx.get("env")))
        age = measurement_age(row.get("updated_at"), now)
        if age is not None and age < limit:
            return "out_of_usage"

    if row.get("quota_fresh") is not True:
        return "usage_unknown"
    remaining = []
    for suffix in ("5h", "week"):
        value = row.get(f"remaining_{suffix}_pct")
        reset_iso = row.get(f"reset_{suffix}_at_iso") or ""
        reset = _parse_reset_timestamp(reset_iso) if "T" in reset_iso else None
        if value is not None and (reset is None or reset > now.timestamp()):
            remaining.append(value)
    if 0 in remaining:
        return "out_of_usage"
    return "available" if remaining else "usage_unknown"


def _resolve_vision(ctx, state):
    service = ctx["service"]
    candidates = []
    names = dict.fromkeys([state["holder"], *state["fallback"]])
    for name in filter(None, names):
        if not service["get_session"](name):
            reason = "unknown_session"
        else:
            try:
                remote_control.request(service["base_dir"], name, "status")
            except CdxError:
                reason = "endpoint_unavailable"
            else:
                reason = _usage_reason(ctx, name)
        candidates.append({"session": name, "reason": reason})
        if reason in ("available", "usage_unknown"):
            return name, candidates
    return None, candidates


def handle_vision(rest, ctx):
    parsed = _parse_flag_args(rest, {
        "--json": {"key": "json", "type": "bool"},
        "--set": {"key": "set", "type": "str"},
        "--fallback": {"key": "fallback", "type": "str"},
        "--clear": {"key": "clear", "type": "bool"},
        "--status": {"key": "status", "type": "bool"},
        "--resolve": {"key": "resolve", "type": "bool"},
    }, VISION_USAGE)
    if sum(parsed[key] is not None for key in ("set", "fallback", "clear", "status", "resolve")) > 1:
        raise CdxError(VISION_USAGE)

    service = ctx["service"]
    changes = {}
    if parsed["set"] is not None:
        changes["holder"] = parsed["set"]
        names = [parsed["set"]]
    elif parsed["fallback"] is not None:
        value = parsed["fallback"].strip()
        names = list(dict.fromkeys(name.strip() for name in value.split(","))) if value else []
        changes["fallback"] = names
    else:
        names = []
        if parsed["clear"]:
            changes["holder"] = None

    for name in names:
        if not service["get_session"](name):
            raise CdxError(f"Unknown session: {name}")

    warnings = []
    if changes:
        state, warnings = _update_vision(service, changes)
        message = "Vision settings saved."
    else:
        state = read_vision_state(service["base_dir"])
        target, candidates = _resolve_vision(ctx, state)
        state.update(target=target, candidates=candidates)
        message = "Vision status loaded."
        if parsed["resolve"] and target is None:
            if parsed["json"]:
                _write_json(ctx, _json_failure("vision", "no_vision_target", "No Vision session is available.", **state))
            return 1

    if parsed["json"]:
        _write_json(ctx, _json_success("vision", message, warnings=warnings, **state))
    elif parsed["resolve"]:
        ctx["out"](f"{state['target']}\n")
    else:
        ctx["out"](f"Vision holder: {state['holder'] or 'none'}\n")
        ctx["out"](f"Vision fallback: {', '.join(state['fallback']) or 'none'}\n")
        if not changes:
            ctx["out"](f"Vision target: {state['target'] or 'none'}\n")
            for candidate in state["candidates"]:
                ctx["out"](f"  {candidate['session']}: {candidate['reason'].replace('_', ' ')}\n")
        for warning in warnings:
            ctx["err"](f"Vision notice failed: {warning['message']}\n")
    return 0
