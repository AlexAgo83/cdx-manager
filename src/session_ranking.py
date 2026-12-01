"""The single rule for ordering sessions by desirability.

cdx used to answer "which session should this work go to" twice, with two
algorithms that disagreed: one behind `cdx select` and `cdx run --provider`,
another behind `cdx next`, the `cdx status` recommendation, and `cdx ready`.
Each knew something the other did not — the first honored the user's
`--priority` and filtered by provider, the second understood credits and reset
scheduling — so the answer depended on which command you asked.

This module is the merge. Every selector calls `rank_sessions`; the callers
differ only in the options they pass and what they do with the result.
"""

from .config import PROVIDER_OLLAMA, PROVIDER_RUN_CAPACITIES, REASONING_EFFORT_VALUES
from .quota_provenance import DEFAULT_RUN_COST, trusted_available_pct

# Below this, a session has nothing useful left in its window.
USABLE_AVAILABLE_THRESHOLD = 5
RUN_COST_MARGIN = 1.5

# Usability classes, best first.
USABLE_TIER = 3
BLOCKED_WITH_RESET_TIER = 2
RESET_KNOWN_TIER = 1
UNKNOWN_TIER = 0

# Compared in order, best first. `cdx select` publishes this as its
# `selection_policy`, built from these tuples, so the published policy cannot
# describe an order the code does not apply.
#
# The order after the leading factors depends on whether the session can be
# used right now, which the recommendation ranking already did and which is
# worth keeping: for a session you can use, what matters is cost and headroom;
# for one you cannot, what matters is when it comes back.
LEADING_FACTORS = ("usability", "priority", "avoid_provider")
USABLE_FACTORS = ("credits", "availability", "reset")
BLOCKED_FACTORS = ("reset", "credits", "availability")
TRAILING_FACTORS = ("reasoning_effort", "idle", "least_recently_used", "name")

RANKING_FACTORS = LEADING_FACTORS + USABLE_FACTORS + TRAILING_FACTORS


def factor_order(usable):
    """The factors, in the order they are compared, for one usability class."""
    return LEADING_FACTORS + (USABLE_FACTORS if usable else BLOCKED_FACTORS) + TRAILING_FACTORS

FACTOR_DESCRIPTIONS = {
    "usability": "usable now, then blocked with a known reset, then reset known, then unknown",
    "priority": "higher configured --priority first",
    "avoid_provider": "other providers first at equal priority when --avoid-provider is set",
    "credits": "sessions without credits first, to spend included quota before paid credits",
    "availability": "higher remaining availability first",
    "reset": "earlier known reset first",
    "reasoning_effort": "lower configured reasoning effort first, to leave stronger sessions free",
    "idle": "sessions with no run in progress first",
    "least_recently_used": "sessions used least recently first, including sessions never used",
    "name": "session name, so the order is deterministic",
}

# Candidate filters, which exclude rather than order. Kept separate because
# describing them as ranking stages is what made the old published policy wrong.
FILTER_DESCRIPTIONS = {
    "enabled": "disabled sessions are never candidates",
    "policy": "only sessions with the use policy",
    "provider": "only sessions for the requested provider (when a provider is given)",
    "authenticated": "logged-out sessions are never candidates; they cannot serve work",
    "min_reasoning_effort": "only sessions configured at or above the requested effort (when given)",
    "require_ready": "require confirmed authentication when --require-ready is set",
    "excluded": "omit sessions named in --exclude",
    "capacity": "exclude sessions at their automatic run capacity",
    "quota_fresh": "require fresh measured quota for providers with quota windows",
    "availability": (
        f"require positive availability, at least --min-available and {RUN_COST_MARGIN:g} times the estimated run cost, "
        "and exclude rate-limited sessions"
    ),
}


def reasoning_rank(value):
    try:
        return REASONING_EFFORT_VALUES.index(str(value or "low").lower())
    except ValueError:
        return -1


def _is_usable_now(row):
    if row.get("rate_limit_reached"):
        return False
    available = trusted_available_pct(row)
    return available is not None and available > USABLE_AVAILABLE_THRESHOLD


def _usability_tier(row, now_ts, reset_ts):
    """Higher is better.

    Preserved from the recommendation ranking, which distinguished "blocked but
    coming back at a known time" from "blocked with no information". The
    headless ranking flattened both into "unavailable", losing the distinction
    that makes `cdx next` useful.
    """
    if _is_usable_now(row):
        return USABLE_TIER
    if reset_ts is not None and reset_ts >= now_ts:
        return BLOCKED_WITH_RESET_TIER
    if reset_ts is not None:
        return RESET_KNOWN_TIER
    return UNKNOWN_TIER


def _factor_values(row, now_ts, reset_timestamp_fn, avoid_provider, automatic):
    """This row's value for each factor, already oriented so higher is better."""
    reset_ts = reset_timestamp_fn(row) if row.get("quota_fresh", True) is True else None
    available = trusted_available_pct(row)
    try:
        priority = int(row.get("priority") or 0)
    except (TypeError, ValueError):
        priority = 0
    return {
        "usability": USABLE_TIER if automatic else _usability_tier(row, now_ts, reset_ts),
        # Ranked inside a usability tier, never across one: a session that
        # cannot serve the request does not become the right choice by being
        # preferred. Priority expresses which usable session to favour.
        "priority": priority,
        "avoid_provider": int(row.get("provider") != avoid_provider) if avoid_provider else 0,
        # Sessions *without* credits first: spend the included quota before
        # burning paid credits. Inverting this is an easy mistake — the factor
        # is named for what it looks at, not for what it prefers.
        "credits": 0 if row.get("credits") is not None else 1,
        "availability": float(available) if available is not None else -1.0,
        "reset": -reset_ts if reset_ts is not None else float("-inf"),
        # Negated: the weakest configured session that still clears the floor
        # wins, so a stronger one stays free for work that needs it. This was
        # previously implied by an un-negated term in a sort tuple; it is a
        # deliberate cost preference and is stated here rather than inferred.
        "reasoning_effort": -reasoning_rank(row.get("reasoning_effort")),
        "idle": int(row.get("running_runs", 0) == 0),
        "least_recently_used": -row.get("last_used_ts", float("-inf")),
        "name": row.get("session_name") or "",
    }


def _sort_key(values):
    # Sessions are bucketed by usability first, so every candidate compared
    # beyond that point shares a usability class and therefore a factor order.
    key = []
    for factor in factor_order(values["usability"] == USABLE_TIER):
        value = values[factor]
        # Names sort ascending; every other factor is "higher is better", so
        # they are negated to sort descending under one ascending sort.
        key.append(value if factor == "name" else _negate(value))
    return tuple(key)


def _negate(value):
    return -value if isinstance(value, (int, float)) else value


def deciding_factor(winner_values, runner_up_values):
    """The first factor that separated the winner from the runner-up.

    Returns None when there was nobody to compare against, so a caller can say
    "only candidate" instead of naming a factor that decided nothing.
    """
    if runner_up_values is None:
        return None
    for factor in factor_order(winner_values["usability"] == USABLE_TIER):
        if winner_values[factor] != runner_up_values[factor]:
            return factor
    return None


def candidate_rows(rows, provider=None, require_ready=False, min_reasoning_effort=None):
    """Rows eligible for selection, applying the filters described above.

    Logged-out sessions are excluded unconditionally. The headless path used to
    admit them unless `--require-ready` was passed, so `cdx select` could return
    a session that could not possibly run anything.
    """
    return [
        row for row in rows
        if _candidate_rejection(row, provider, require_ready, min_reasoning_effort) is None
    ]


def _candidate_rejection(row, provider, require_ready, min_reasoning_effort, *, automatic=False):
    if row.get("enabled", True) is False:
        return "enabled", "Session is disabled."
    if row.get("policy", "use") != "use":
        return "policy", f"Policy is {row['policy']}. Automatic selection requires use."
    if provider is not None and row.get("provider") != provider:
        return "provider", f"Session is not a {provider} session."
    if _row_is_logged_out(row):
        return "authenticated", "Session is logged out."
    if min_reasoning_effort and reasoning_rank(row.get("reasoning_effort")) < reasoning_rank(min_reasoning_effort):
        return "min_reasoning_effort", f"Configured reasoning effort is below {min_reasoning_effort}."
    if require_ready and not _row_is_authenticated(row):
        return "require_ready", "Authentication is not confirmed."
    if require_ready and not automatic and not _row_has_availability(row):
        return "require_ready", "Session has no availability left."
    return None


def _row_is_logged_out(row):
    if row.get("provider") in ("antigravity", PROVIDER_OLLAMA):
        return False
    return str(row.get("auth_status") or "").strip().lower() == "logged_out"


def _row_is_authenticated(row):
    return (
        row.get("provider") in ("antigravity", PROVIDER_OLLAMA)
        or str(row.get("auth_status") or "").strip().lower() == "authenticated"
    )


def _row_has_availability(row):
    if row.get("rate_limit_reached"):
        # The provider says this account cannot serve a task, whatever the
        # percentage windows read.
        return False
    available = trusted_available_pct(row)
    if available is None:
        # Advisory callers can surface a session with unknown quota.
        return True
    try:
        return float(available) > 0
    except (TypeError, ValueError):
        return False


def _session_capacity(row):
    capacity = PROVIDER_RUN_CAPACITIES.get(row.get("provider"), 1)
    maximum = row.get("max_parallel")
    return min(capacity, maximum) if maximum is not None else capacity


def _automatic_rejection(row, exclude, min_available, mean_cost):
    if row["session_name"] in exclude:
        return "excluded", "Session is excluded by --exclude.", {}
    capacity = row["capacity"]
    running = row["running_runs"]
    if running >= capacity:
        reason = "Automatic capacity is zero (--max-parallel 0)." if capacity == 0 else (
            f"Session is full ({running} running, capacity {capacity})."
        )
        return "capacity", reason, {
            "running_runs": running, "capacity": capacity,
        }
    if row.get("provider") == PROVIDER_OLLAMA:
        return None
    if row.get("quota_fresh") is not True:
        reason = row.get("quota_reason") or "Quota unavailable"
        return "quota_fresh", reason, {"quota_reason": reason}
    available = trusted_available_pct(row)
    if row.get("rate_limit_reached"):
        available = 0
    required = max(min_available, RUN_COST_MARGIN * mean_cost)
    row["required_available_pct"] = required
    if available is None or available <= 0 or available < required:
        reading = f"{available:g}%" if available is not None else "unknown"
        return "availability", f"Availability is {reading}. At least {required:g}% and a positive balance are required.", {
            "available_pct": available, "required_available_pct": required,
        }
    return None


def _automatic_candidates(rows, stats, *, provider, require_ready, min_reasoning_effort, exclude, min_available):
    candidates, rejected = [], []
    for row in rows:
        name = row["session_name"]
        session_stats = stats.get(name, {})
        row = {
            **row,
            "capacity": _session_capacity(row),
            "running_runs": session_stats.get("running_runs", 0),
            "last_used_ts": max(row.get("last_used_ts", float("-inf")), session_stats.get("last_used_ts", float("-inf"))),
        }
        rejection = _candidate_rejection(row, provider, require_ready, min_reasoning_effort, automatic=True)
        if rejection:
            code, reason = rejection
            details = {"policy": row["policy"]} if code == "policy" else {}
        else:
            rejection = _automatic_rejection(row, exclude, min_available, session_stats.get("mean_cost", DEFAULT_RUN_COST))
            if not rejection:
                candidates.append(row)
                continue
            code, reason, details = rejection
        rejected.append({"session": name, "provider": row.get("provider"), "code": code, "reason": reason, **details})
    return candidates, rejected


def rank_sessions(rows, now_ts, reset_timestamp_fn, provider=None, require_ready=False, min_reasoning_effort=None, *,
                  stats=None, exclude=(), min_available=USABLE_AVAILABLE_THRESHOLD, avoid_provider=None, rejected=None):
    """Return candidate rows best-first and the factor that separated the top two."""
    automatic = stats is not None
    if automatic:
        candidates, rejections = _automatic_candidates(
            rows, stats, provider=provider, require_ready=require_ready, min_reasoning_effort=min_reasoning_effort,
            exclude=exclude, min_available=min_available,
        )
        if rejected is not None:
            rejected.extend(rejections)
    else:
        candidates = candidate_rows(rows, provider, require_ready, min_reasoning_effort)
    scored = [
        (row, _factor_values(row, now_ts, reset_timestamp_fn, avoid_provider, automatic))
        for row in candidates
    ]
    scored.sort(key=lambda item: _sort_key(item[1]))
    ordered = [row for row, _values in scored]
    if not scored:
        return ordered, None
    runner_up = scored[1][1] if len(scored) > 1 else None
    return ordered, deciding_factor(scored[0][1], runner_up)


def selection_policy():
    """The published description of the ranking, built from the ranking itself.

    Derived rather than written, so a change to `RANKING_FACTORS` changes what
    `cdx select` reports without anyone remembering to edit a string. The
    previous hand-written policy omitted the reasoning-effort tie-break and
    described a candidate filter as a sort stage.
    """
    return {
        "factors": [
            {"name": factor, "description": FACTOR_DESCRIPTIONS[factor]}
            for factor in RANKING_FACTORS
        ],
        "filters": [
            {"name": name, "description": description}
            for name, description in FILTER_DESCRIPTIONS.items()
        ],
        "usable_order": list(factor_order(True)),
        "blocked_order": list(factor_order(False)),
        "summary": "_then_".join(factor_order(True)),
    }
