import hashlib
import math
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from .quota_provenance import _observation_time

ACTIVITY_TAIL_BYTES = 100_000
DEFAULT_STALL_IDLE_SECONDS = 15 * 60
_LOCK_WAIT = re.compile(rb"^\s*waiting for (?:test )?lock\b", re.IGNORECASE)


def stall_idle_seconds(env):
    try:
        seconds = float(env.get("CDX_RUN_STALL_IDLE_SECONDS", ""))
    except (TypeError, ValueError):
        return DEFAULT_STALL_IDLE_SECONDS
    return seconds if math.isfinite(seconds) and seconds > 0 else DEFAULT_STALL_IDLE_SECONDS


def read_file_tail(path, limit):
    with open(path, "rb") as handle:
        start = max(0, handle.seek(0, os.SEEK_END) - limit)
        handle.seek(start)
        return handle.read(limit), start, os.fstat(handle.fileno()).st_mtime


def observe_output(run, now):
    """Return a registry snapshot of the last meaningful stdout change."""
    previous = run.get("_output_activity") or {}
    path = (run.get("artifacts") or {}).get("stdout_path")
    if not path:
        return previous
    try:
        tail, offset, mtime = read_file_tail(path, ACTIVITY_TAIL_BYTES)
    except OSError:
        return previous

    size = offset + len(tail)
    same_path = path == previous.get("path")
    old_size = previous.get("size", 0) if same_path else 0
    lines = tail.splitlines(keepends=True)
    if offset and len(lines) > 1:
        # A leading fragment can be the end of a lock-wait line whose prefix
        # fell outside the window. Keep single-line tails for large JSON events.
        offset += len(lines.pop(0))

    digest = hashlib.sha256()
    meaningful = False
    for line in lines:
        if not _LOCK_WAIT.match(line) and line.strip():
            digest.update(line)
            # Appending wait lines shifts the window and can change its digest
            # by pushing older work out. Only examine new bytes during growth.
            new_bytes = line[max(0, old_size - offset):] if size > old_size else line
            meaningful |= bool(new_bytes.strip())
        offset += len(line)

    fingerprint = digest.hexdigest()
    last_activity = previous.get("last_activity_at")
    if meaningful and (size > old_size or not same_path or fingerprint != previous.get("digest")):
        upper_bound = min(now, _observation_time(run.get("ended_at")) or now)
        modified = min(upper_bound, datetime.fromtimestamp(mtime, timezone.utc))
        previous_time = _observation_time(last_activity)
        if previous_time and modified <= previous_time:
            # A coarse or preserved mtime can hide a confirmed content change.
            modified = max(upper_bound, previous_time)
        last_activity = modified.isoformat().replace("+00:00", "Z")
    return {"path": path, "size": size, "digest": fingerprint, "last_activity_at": last_activity}


def recent_median_durations(runs, now):
    durations = defaultdict(list)
    cutoff = now - timedelta(days=3)
    for run in runs:
        if run.get("status") != "succeeded":
            continue
        ended = _observation_time(run.get("ended_at"))
        seconds = run.get("duration_seconds")
        if ended and cutoff <= ended <= now and isinstance(seconds, (int, float)) and 0 < seconds < math.inf:
            durations[run.get("kind") or "assistant"].append(seconds)
    return {kind: median(samples) for kind, samples in durations.items()}


def stall_reason(run, last_activity, now, idle_seconds, median_durations):
    if run.get("status") != "running":
        return None
    started = _observation_time(run.get("started_at"))
    idle_since = _observation_time(last_activity) or started
    if idle_since and (now - idle_since).total_seconds() > idle_seconds:
        return "no_activity"
    typical = median_durations.get(run.get("kind") or "assistant")
    if started and typical and (now - started).total_seconds() > 3 * typical:
        return "duration_exceeded"
    return None
