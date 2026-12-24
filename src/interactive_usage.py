"""Best-effort usage readers for interactive provider sessions.

- Claude and Codex expose per-session token counts in JSONL transcripts.
- Ollama exposes counts in the verbose terminal output captured by cdx.
- Antigravity exposes quota through interactive statusLine stdin (collected by
  antigravity_status), and per-run tokens through `agy -p --output-format json`
  (read by run_usage). Interactive per-run token counts remain unavailable;
  quota changes are not token measurements.
"""

import json
import os
import re
import time
from functools import cache, cached_property

from .run_usage import claude_usage_dedup_key, normalize_usage
from .shared_memory import claude_project_name
from .status_source import _normalize_terminal_transcript

# Readers stream JSONL line-by-line.  A 16 MiB cap excluded ordinary long
# Claude sessions (for example a five-hour session at 26 MiB) without saving
# meaningful memory; keep a bounded ceiling for genuinely pathological files.
MAX_TRANSCRIPT_BYTES = 128 * 1024 * 1024
#: The usage readers stream line by line and parse only lines that carry usage, so a long session's transcript
#: (a two-day Claude session reached 236 MB) is still counted; the whole-file readers keep the smaller bound.
MAX_USAGE_STREAM_BYTES = 2 * 1024 * 1024 * 1024
MAX_TRANSCRIPT_CANDIDATES = 1000
MAX_TRANSCRIPT_SCAN_SECONDS = 1

#: Codex repeats the conversation id at the end of each rollout filename.
_ROLLOUT_NAME = re.compile(r"^rollout-.*-([0-9a-fA-F-]{36})\.jsonl$")

#: Ollama's `--verbose` block, one per response. Captured from a real
#: `ollama run smollm2:135m --verbose` on 0.32.11:
#:
#:     total duration:       1.159523666s
#:     prompt eval count:    32 token(s)
#:     eval count:           58 token(s)
#:
#: `prompt eval count` is the prompt actually evaluated for that response and
#: `eval count` what it generated, so a multi-turn session contributes one
#: block per turn and they sum. Ollama reports no cache and no reasoning: it is
#: a local runner with no prompt cache to read from, so those fields stay
#: absent rather than zero.
_OLLAMA_PROMPT_TOKENS = re.compile(r"^\s*prompt eval count:\s*(\d+)\s*token", re.M)
_OLLAMA_EVAL_TOKENS = re.compile(r"^\s*eval count:\s*(\d+)\s*token", re.M)

#: How the transcript that produced a usage record was found. An id match is
#: the session's own transcript by construction; a recency match is a guess
#: that happened to be the newest file, and must not read as the same thing.
MATCH_CONVERSATION_ID = "conversation_id"
MATCH_RECENCY = "recency"
#: The run's own terminal capture -- no ambiguity to resolve.
MATCH_RUN_TRANSCRIPT = "run_transcript"


def extract_interactive_usage(provider, auth_home, started_at=None, conversation_id=None,
                              terminal_transcript=None):
    """Return this session's provider-native usage, and how it was found.

    Provider transcripts are not stable public APIs.  A missing or changed
    record is therefore ordinary absence, never a launch failure.

    Resolution is by conversation id whenever the session has one: cdx mints
    Claude's itself and passes it as `--session-id`, and observes Codex's back
    after a run, so the session's own transcript is addressable by name. The
    mtime scan that used to decide this returned whichever file in the whole
    provider home was touched most recently, which is why sessions reported
    three runs and eighteen output tokens -- they were being billed for an
    unrelated file.

    A session with an id whose transcript cannot be found reports absence
    rather than falling back to that scan: a wrong attribution is worse than a
    missing one, and it is the failure this replaces.
    """
    path, match = resolve_transcript(
        provider, auth_home, started_at, conversation_id, terminal_transcript)
    if not path:
        return None, None, None, None
    try:
        if os.path.getsize(path) > MAX_USAGE_STREAM_BYTES:
            return None, path, match, None
        with open(path, encoding="utf-8", errors="replace") as handle:
            usage, model = _READERS.get(provider, _claude_usage)(handle)
        return usage, path, match, model
    except OSError:
        return None, path, match, None


def resolve_transcript(provider, auth_home, started_at=None, conversation_id=None,
                       terminal_transcript=None, cwd=None):
    """The transcript belonging to this session, and how confidently."""
    if provider == "ollama":
        # No provider-native transcript exists to resolve. The run's own PTY
        # capture is the only record, and the caller already knows its path --
        # which makes this the most certain attribution of the three, not the
        # least: there is no file to pick wrongly.
        return (terminal_transcript, MATCH_RUN_TRANSCRIPT) if terminal_transcript else (None, None)
    if not auth_home:
        return None, None
    if conversation_id:
        path = _transcript_for_conversation(provider, auth_home, conversation_id)
        if _covers_run(path, started_at) or provider != "codex":
            return path, MATCH_CONVERSATION_ID
        # Codex mints its conversation id itself and cdx can only read it back
        # *after* the run, so at this point the session still names the
        # previous conversation. Its rollout is untouched by this run, and
        # differencing it yields a zero -- which is how a real codex turn came
        # to report no usage at all.
        #
        # Falling back to recency is safe here in a way it was not for Claude:
        # a Codex rollout lives under the session's own auth home, so the
        # newest one touched during this run is this session's current
        # conversation, not somebody else's file.
    path = _latest_transcript(provider, auth_home, started_at, cwd=cwd)
    return path, (MATCH_RECENCY if path else None)


def _covers_run(path, started_at):
    """Whether this transcript was written during the run, so it can hold it."""
    cutoff = _timestamp(started_at)
    if not path:
        return False
    if cutoff is None:
        return True
    try:
        return os.path.getmtime(path) >= cutoff
    except OSError:
        return False


def conversation_transcript(provider, auth_home, conversation_id):
    """The transcript file for this exact conversation, or None if it has none.

    Answers "does this conversation actually exist" without the fallbacks
    `resolve_transcript` applies: a caller asking whether a resume will work
    must not be told yes because some *other* conversation was found.
    """
    if not auth_home or not conversation_id:
        return None
    return _transcript_for_conversation(provider, auth_home, conversation_id)


def _transcript_for_conversation(provider, auth_home, conversation_id):
    if provider == "antigravity" and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", conversation_id):
        # agy 1.5's plain transcript holds TUI and piloted turns alike.
        path = os.path.join(auth_home, ".gemini", "antigravity-cli", "brain", conversation_id,
                            ".system_generated", "logs", "transcript_full.jsonl")
        if os.path.isfile(path):
            return path
    if provider == "codex":
        return _codex_rollout_for(auth_home, conversation_id)
    # Reuse, not reimplement: the background path already resolved a Claude
    # transcript by session id, and having two rules for the same lookup is
    # how they drift apart.
    from .provider_background import find_session_transcript

    return find_session_transcript(auth_home, conversation_id)


def _codex_rollout_for(auth_home, conversation_id):
    """Codex repeats its conversation id in the rollout filename."""
    root = os.path.join(auth_home, "sessions")
    if not os.path.isdir(root):
        return None
    for directory, _subdirs, names in os.walk(root):
        for name in names:
            match = _ROLLOUT_NAME.match(name)
            if match and match.group(1).lower() == str(conversation_id).lower():
                return os.path.join(directory, name)
    return None


def _transcript_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


class _TranscriptScanTimeout(Exception):
    pass


def _walk_jsonl(root, deadline, skip_subagents=False):
    for directory, subdirs, names in os.walk(root):
        if time.monotonic() >= deadline:
            raise _TranscriptScanTimeout
        if skip_subagents:
            subdirs[:] = [name for name in subdirs if name != "subagents"]
        for name in names:
            if time.monotonic() >= deadline:
                raise _TranscriptScanTimeout
            if name.endswith(".jsonl"):
                yield os.path.join(directory, name)


def _newest_transcript(paths, cutoff, mtime, matches, deadline=None):
    count = 0
    latest = None
    for path in paths:
        if deadline is not None and time.monotonic() >= deadline:
            raise _TranscriptScanTimeout
        modified = mtime(path)
        if modified is None or (cutoff is not None and modified < cutoff) or not matches(path):
            continue
        count += 1
        if count > MAX_TRANSCRIPT_CANDIDATES:
            return None
        candidate = (modified, path)
        if latest is None or candidate > latest:
            latest = candidate
    return latest[1] if latest else None


class TranscriptIndex:
    """Transcript lookups over one provider home for a single history command."""

    def __init__(self, provider, auth_home):
        self.provider = provider
        self.root = (os.path.join(auth_home, "sessions") if provider == "codex"
                     else os.path.join(auth_home, ".claude", "projects"))
        self._by_id = {}
        self._paths = []
        self._recent_paths = {None: []}
        self._mtime = cache(_transcript_mtime)
        self.codex_metadata = cache(_read_codex_metadata)
        self.realpath = cache(os.path.realpath)

    @cached_property
    def _directories(self):
        return os.walk(self.root)

    def _scan(self, deadline=None):
        for directory, _, names in self._directories:
            relative = os.path.relpath(directory, self.root)
            parts = [] if relative == "." else relative.split(os.sep)
            project = parts[0] if parts and self.provider == "claude" else None
            project_paths = self._recent_paths.setdefault(project, [])
            for name in names:
                if not name.endswith(".jsonl"):
                    continue
                path = os.path.join(directory, name)
                self._paths.append(path)
                if self.provider == "codex":
                    match = _ROLLOUT_NAME.match(name)
                    if match:
                        self._by_id.setdefault(match[1].lower(), path)
                else:
                    self._by_id.setdefault(name, path)
                # Identity searches include subagents. Scoped recency only prunes
                # subagents below the root of that scope.
                if "subagents" not in parts:
                    self._recent_paths[None].append(path)
                if project is not None and "subagents" not in parts[1:]:
                    project_paths.append(path)
            if deadline is not None and time.monotonic() >= deadline:
                return False
        return True

    def conversation(self, identifier):
        self._scan()
        key = str(identifier).lower() if self.provider == "codex" else f"{identifier}.jsonl"
        return self._by_id.get(key)

    def codex_paths(self, deadline):
        return self._paths if self._scan(deadline) else None

    def _project_paths(self, project, deadline):
        if project not in self._recent_paths:
            # os.walk does not descend into directory symlinks, but the
            # per-project walk can start at one.
            root = os.path.join(self.root, project)
            self._recent_paths[project] = []
            if os.path.isdir(root):
                self._recent_paths[project] = list(_walk_jsonl(root, deadline, skip_subagents=True))
        return self._recent_paths[project]

    def latest(self, started_at, cwd):
        deadline = time.monotonic() + MAX_TRANSCRIPT_SCAN_SECONDS
        if not self._scan(deadline):
            return None
        if cwd is not None:
            cwd = self.realpath(cwd)
        cutoff = _timestamp(started_at)
        scoped_codex = cwd is not None and self.provider == "codex"

        def matches(path):
            return not scoped_codex or _codex_matches_project(self.codex_metadata(path), cwd, self.realpath)

        try:
            if cwd is not None and self.provider == "claude":
                paths = self._project_paths(claude_project_name(cwd), deadline)
            elif cwd is not None or self.provider == "claude":
                paths = self._recent_paths[None]
            else:
                paths = self._paths
            return _newest_transcript(paths, cutoff, self._mtime, matches, deadline)
        except _TranscriptScanTimeout:
            return None


#: Which reader parses which provider's transcript. Claude is the default
#: because its shape is what an unknown provider is most likely to resemble.
_READERS = {}


def _read_codex_metadata(path):
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.loads(handle.readline(64 * 1024))
        payload = record.get("payload")
        if record.get("type") == "session_meta" and isinstance(payload, dict):
            return (payload.get("cwd"), record.get("timestamp") or payload.get("timestamp"),
                    payload.get("id") or payload.get("session_id"))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        pass
    return None


def _codex_matches_project(metadata, cwd, realpath):
    recorded = metadata[0] if metadata else None
    try:
        return isinstance(recorded, str) and os.path.isabs(recorded) and realpath(recorded) == cwd
    except (OSError, ValueError):
        return False


def _codex_matches_cwd(path, cwd):
    """Fail closed when the bounded session metadata cannot identify a project."""
    return _codex_matches_project(_read_codex_metadata(path), cwd, os.path.realpath)


def _latest_transcript(provider, auth_home, started_at, cwd=None):
    if not auth_home:
        return None
    root = os.path.join(auth_home, "sessions") if provider == "codex" else os.path.join(auth_home, ".claude", "projects")
    if cwd is not None:
        cwd = os.path.realpath(cwd)
        if provider != "codex":
            root = os.path.join(root, claude_project_name(cwd))
    if not os.path.isdir(root):
        return None
    cutoff = _timestamp(started_at)
    deadline = time.monotonic() + MAX_TRANSCRIPT_SCAN_SECONDS
    scoped_codex = cwd is not None and provider == "codex"
    paths = _walk_jsonl(root, deadline, skip_subagents=provider == "claude" or cwd is not None)
    try:
        return _newest_transcript(paths, cutoff, _transcript_mtime,
                                  lambda path: not scoped_codex or _codex_matches_cwd(path, cwd))
    except _TranscriptScanTimeout:
        # A partial scan cannot establish which transcript is newest.
        return None


_READERS.update({"codex": lambda handle: _codex_usage(handle),
                 "ollama": lambda handle: _ollama_usage(handle)})


def _timestamp(value):
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _ollama_usage(handle):
    """Token counts parsed out of ollama's `--verbose` blocks.

    Ollama has no provider-native transcript, so the only place these numbers
    exist is the terminal, and the only copy of the terminal is the PTY capture
    cdx already takes through `script`. That capture is not clean text -- a
    real one carries cursor show/hide sequences between individual words and
    carriage returns overwriting lines in place -- so it is normalized with the
    same helper the handoff reader uses before any pattern is applied.

    Returns no model: ollama runs locally and its models are not in any price
    table, so naming one would only invite pricing something that is free.
    """
    text = _normalize_terminal_transcript(handle.read())
    prompts = [int(value) for value in _OLLAMA_PROMPT_TOKENS.findall(text)]
    evals = [int(value) for value in _OLLAMA_EVAL_TOKENS.findall(text)]
    if not prompts and not evals:
        return None, None
    return normalize_usage(
        input_tokens=sum(prompts) if prompts else None,
        output_tokens=sum(evals) if evals else None,
    ), None


def _codex_usage(handle):
    """The conversation's cumulative usage, and the model serving it latest."""
    latest = None
    model = None
    for line in handle:
        try:
            record = json.loads(line)
            payload = record.get("payload") or {}
            if payload.get("model"):
                model = payload["model"]
            usage = ((payload.get("info") or {}).get("total_token_usage") or {}) if payload.get("type") == "token_count" else {}
            if not isinstance(usage, dict) or not usage:
                continue
            # Codex counts cached tokens inside `input_tokens`; reduce to the
            # uncached remainder so the field means what run_usage says it
            # means. Same subset check as the headless reader: a cached count
            # larger than the input count is not a subset, so that record is
            # left alone rather than forced to zero.
            reported_input = _number(usage.get("input_tokens"))
            cache_read = _number(usage["cached_input_tokens"]) if usage.get("cached_input_tokens") is not None else None
            cache_write = _number(usage["cache_write_input_tokens"]) if usage.get("cache_write_input_tokens") is not None else None
            cached = (cache_read or 0) + (cache_write or 0)
            latest = normalize_usage(
                provider="codex",
                input_tokens=reported_input - cached if cached <= reported_input else reported_input,
                cache_creation_tokens=cache_write,
                cache_read_tokens=cache_read,
                output_tokens=_number(usage.get("output_tokens")),
                reasoning_tokens=_number(usage.get("reasoning_output_tokens")) or None,
            )
        except (AttributeError, TypeError, ValueError):
            # AttributeError: a line that is valid JSON but not an object
            # ([], "x", "message": "x") is skipped like any malformed line.
            continue
    return latest, model


def _claude_usage(handle):
    """Sum Claude's per-message usage across the transcript.

    Cache creation and cache read are kept apart rather than summed on the way
    in: they cost 1.25x (2x for one-hour writes) and 0.1x of uncached input, so
    fusing them here would destroy the only information a cost-aware figure
    needs. Claude reports no
    separate reasoning count -- thinking is billed as output and is already
    inside `output_tokens` -- so that field stays absent by design.
    """
    totals = {"input_tokens": 0, "cache_creation_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    missing = set(totals)
    long_ttl = None
    seen = set()
    model = None
    for line in handle:
        if '"usage"' not in line:
            continue
        try:
            record = json.loads(line)
            message = record.get("message") or {}
            usage = message.get("usage") or {}
            if record.get("type") != "assistant" or not usage:
                continue
            identifier = claude_usage_dedup_key(record)
            if identifier is not None:
                if identifier in seen:
                    continue
                seen.add(identifier)
            for source, target in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
                                   ("cache_creation_input_tokens", "cache_creation_tokens"),
                                   ("cache_read_input_tokens", "cache_read_tokens")):
                if usage.get(source) is not None:
                    missing.discard(target)
            totals["input_tokens"] += _number(usage.get("input_tokens"))
            totals["cache_creation_tokens"] += _number(usage.get("cache_creation_input_tokens"))
            totals["cache_read_tokens"] += _number(usage.get("cache_read_input_tokens"))
            totals["output_tokens"] += _number(usage.get("output_tokens"))
            split = usage.get("cache_creation")
            if isinstance(split, dict) and "ephemeral_1h_input_tokens" in split:
                long_ttl = (long_ttl or 0) + _number(split["ephemeral_1h_input_tokens"])
            if isinstance(message.get("model"), str) and not message["model"].startswith("<"):
                model = message["model"]
        except (AttributeError, TypeError, ValueError):
            # AttributeError: a line that is valid JSON but not an object
            # ([], "x", "message": "x") is skipped like any malformed line.
            continue
    if not seen and not any(totals.values()):
        return None, model
    return normalize_usage(**{k: None if k in missing else v for k, v in totals.items()},
                           cache_creation_1h_tokens=long_ttl), model


def _number(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


#: The quantities a provider actually reports. The other fields of a usage
#: record are derived by `normalize_usage` and must never be differenced.
MEASURED_KEYS = (
    "input_tokens",
    "cache_creation_tokens",
    "cache_creation_1h_tokens",
    "cache_read_tokens",
    "output_tokens",
    "reasoning_tokens",
)


def usage_delta(cumulative, previous, provider=None):
    """What this run added to a transcript that already held `previous`.

    Both readers return a *cumulative* figure: Claude's is the sum over the
    whole transcript file, Codex's is its own running total for the
    conversation. Storing that on every run and summing across runs billed a
    resumed session for its entire history once per resume -- one observed
    session's cache read went from 2.6M to 7.6M on a single additional launch.

    Returns None when the difference cannot be trusted: a transcript that
    shrank, rotated, or was replaced produces a negative component, and there
    is no arithmetic that recovers the truth from that. Absence is recoverable
    on the next run; a fabricated number is not.
    """
    if not isinstance(cumulative, dict):
        return None
    if not isinstance(previous, dict):
        return None
    parts = {}
    for key in MEASURED_KEYS:
        now = cumulative.get(key)
        before = previous.get(key)
        if now is None:
            parts[key] = None
            continue
        if before is None and key == "cache_creation_1h_tokens" and previous.get("cache_creation_tokens"):
            # The previous figure predates the split: its writes are unknown,
            # not zero, so this run's share cannot be told apart.
            parts[key] = None
            continue
        difference = now - (before or 0)
        if difference < 0:
            return None
        parts[key] = difference
    return normalize_usage(**parts, provider=provider)


def transcript_predates_run(path, started_at):
    """Whether this transcript already existed before the run began.

    Decides what the *first* run against a given transcript may record. A
    transcript created during the run is wholly this run's work, so its total
    is the run's usage. One that predates the run holds history cdx never
    measured, and attributing all of it to this run would commit the very
    over-count the delta exists to prevent -- so that run reports absence and
    only leaves the baseline behind for its successor.
    """
    cutoff = _timestamp(started_at)
    if cutoff is None or not path:
        return False
    try:
        stat = os.stat(path)
    except OSError:
        return False
    # st_birthtime where the platform records it (macOS, some BSDs); st_ctime
    # elsewhere, where it means metadata change and is an upper bound on
    # creation -- which errs toward "predates", the conservative answer.
    created = getattr(stat, "st_birthtime", None)
    if created is None:
        created = stat.st_ctime
    return created < cutoff


_USAGE_PARTS = ("input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens", "reasoning_tokens")


def daily_usage(provider, path, since=None, until=None):
    """This transcript's usage split by local calendar day, between two epoch seconds.

    A session that runs for days used to be counted whole on its launch day, so
    `cdx stats --today` missed a long session's work today and filed it days
    back. Claude records usage per message, Codex as a running total: either
    way each record carries its own time, so the day it belongs to is read,
    never estimated. Returns {"YYYY-MM-DD": usage} or None when unreadable.
    """
    try:
        if not path or os.path.getsize(path) > MAX_USAGE_STREAM_BYTES:
            return None
        with open(path, encoding="utf-8", errors="replace") as handle:
            if provider == "codex":
                return _codex_days(handle, since, until)
            if provider == "claude":
                return _claude_days(handle, since, until)
    except OSError:
        return None
    return None


def _day(stamp):
    from datetime import datetime
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")


def _claude_days(handle, since, until):
    days, seen = {}, set()
    for line in handle:
        if '"usage"' not in line:
            continue
        try:
            record = json.loads(line)
            usage = (record.get("message") or {}).get("usage") or {}
            if record.get("type") != "assistant" or not usage:
                continue
            stamp = _timestamp(record.get("timestamp"))
            if stamp is None or (since is not None and stamp < since) or (until is not None and stamp > until):
                continue
            identifier = claude_usage_dedup_key(record)
            if identifier is not None:
                if identifier in seen:
                    continue
                seen.add(identifier)
            day = days.setdefault(_day(stamp), dict.fromkeys(_USAGE_PARTS, 0))
            day["input_tokens"] += _number(usage.get("input_tokens"))
            day["cache_creation_tokens"] += _number(usage.get("cache_creation_input_tokens"))
            day["cache_read_tokens"] += _number(usage.get("cache_read_input_tokens"))
            day["output_tokens"] += _number(usage.get("output_tokens"))
        except (AttributeError, TypeError, ValueError):
            continue
    return {day: normalize_usage(**{**parts, "reasoning_tokens": None}) for day, parts in sorted(days.items())}


def _codex_days(handle, since, until):
    # Running totals: a day's usage is its last total minus the last total before it.
    before, last = None, {}
    for line in handle:
        if '"token_count"' not in line:
            continue
        try:
            record = json.loads(line)
            payload = record.get("payload") or {}
            usage = ((payload.get("info") or {}).get("total_token_usage") or {}) if payload.get("type") == "token_count" else {}
            stamp = _timestamp(record.get("timestamp"))
            if not isinstance(usage, dict) or not usage or stamp is None or (until is not None and stamp > until):
                continue
            reported = _number(usage.get("input_tokens"))
            read, write = _number(usage.get("cached_input_tokens")), _number(usage.get("cache_write_input_tokens"))
            total = {"input_tokens": reported - read - write if read + write <= reported else reported,
                     "cache_creation_tokens": write, "cache_read_tokens": read,
                     "output_tokens": _number(usage.get("output_tokens")),
                     "reasoning_tokens": _number(usage.get("reasoning_output_tokens"))}
            if since is not None and stamp < since:
                before = total
            else:
                last[_day(stamp)] = total
        except (AttributeError, TypeError, ValueError):
            continue
    days, previous = {}, before or dict.fromkeys(_USAGE_PARTS, 0)
    for day in sorted(last):
        current = last[day]
        days[day] = normalize_usage(provider="codex", **{k: max(0, current[k] - previous[k]) for k in _USAGE_PARTS})
        previous = current
    return days
