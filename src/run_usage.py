"""What a cdx usage record means, and the only place that decides it.

Three code paths read provider usage -- this module for headless stdout,
`interactive_usage` for a terminal launch, `provider_background` for a native
background close-out -- and each used to compute the fields its own way. They
disagreed in every direction at once: one dropped cache from the total, one
counted it twice, one omitted the cached field entirely. All three wrote into
the same launch history and the same `cdx stats` column, so the table mixed
definitions without saying so.

The definitions below are therefore normative, not a suggestion:

  Antigravity exception: the native input/cache/thinking relationship is not
  established by the measured CLI output. Preserve its counters and reported
  total rather than inventing a subset relationship or recomputing that total.

  input_tokens          Uncached input only. Claude reports it this way
                        natively; Codex does not, so its cache-inclusive count
                        is reduced here rather than left for a reader to guess.
  cache_creation_tokens Tokens written to the provider's prompt cache.
  cache_creation_1h_tokens
                        The part of cache_creation_tokens written with
                        Anthropic's one-hour TTL, which costs 2x instead of
                        1.25x. A subset, never added to a total; absent when
                        the provider does not report the split.
  cache_read_tokens     Tokens served from it.
  cached_input_tokens   cache_creation + cache_read. Kept because it is a
                        published field of `cdx run --json`, and because the
                        stats table shows one CACHE column. It is a derived
                        sum, never a source.
  cache_hit_ratio       cache_read / (input + cache_creation + cache_read).
                        None when input, reads, or writes are unreported (except
                        Codex writes), or total input is zero.
  output_tokens         Generated tokens.
  reasoning_tokens      Reasoning counted separately by the provider. Codex
                        reports one; Claude does not and never will -- it bills
                        thinking as output, so those tokens are already inside
                        output_tokens. An empty REASON column for Claude is
                        correct, not a gap to fill.
  total_tokens          input + cache_creation + cache_read + output. Cache is
                        the bulk of real consumption, so a total that excludes
                        it is not a slightly-wrong total, it is a different
                        quantity.

Cache creation and cache read are separate fields because they cost very
differently -- 1.25x (2x for a one-hour TTL) and 0.1x of uncached input -- and
a weighted figure cannot recover the split once they are summed.

Absence stays absent: `None` means "not reported", which is not zero. Only
`normalize_usage` derives the cache sum, total, and hit ratio, so no
caller can invent a fourth arithmetic.
"""

import json
import math

from .errors import CdxError

#: Order matters only for readability; every consumer addresses these by name.
TOKEN_USAGE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_creation_tokens",
    "cache_creation_1h_tokens",
    "cache_read_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)
USAGE_KEYS = (*TOKEN_USAGE_KEYS, "cache_hit_ratio")
#: Derived values are never read from a provider, except Antigravity's native total.
DERIVED_USAGE_KEYS = ("cached_input_tokens", "total_tokens", "cache_hit_ratio")
SUPPORTED_PROVIDERS = {"claude", "codex", "ollama", "antigravity"}


def empty_usage():
    return dict.fromkeys(USAGE_KEYS)


def normalize_usage(input_tokens=None, cache_creation_tokens=None, cache_read_tokens=None,
                    output_tokens=None, reasoning_tokens=None, cache_creation_1h_tokens=None, provider=None):
    """Build a usage record from the four measured quantities.

    The derived fields are computed here and only here. A record whose parts are
    all absent stays fully absent rather than becoming a row of zeros: a session
    cdx could not measure must not read as a session that spent nothing.
    """
    parts = {
        "input_tokens": _non_negative(input_tokens),
        "cache_creation_tokens": _non_negative(cache_creation_tokens),
        "cache_read_tokens": _non_negative(cache_read_tokens),
        "output_tokens": _non_negative(output_tokens),
        "reasoning_tokens": _non_negative(reasoning_tokens),
    }
    if all(value is None for value in parts.values()):
        return empty_usage()
    long_ttl = _non_negative(cache_creation_1h_tokens)
    if long_ttl is not None:
        # A subset of the writes; more than the writes is not a subset.
        long_ttl = min(long_ttl, parts["cache_creation_tokens"] or 0)
    parts["cache_creation_1h_tokens"] = long_ttl
    cached = _sum_present(parts["cache_creation_tokens"], parts["cache_read_tokens"])
    total = _sum_present(
        parts["input_tokens"],
        parts["cache_creation_tokens"],
        parts["cache_read_tokens"],
        parts["output_tokens"],
    )
    return {**parts, "cached_input_tokens": cached, "total_tokens": total,
            "cache_hit_ratio": cache_hit_ratio(parts, provider=provider)}


def cache_hit_ratio(usage, provider=None):
    """Cache reads divided by all input, or None without a reported read split.

    Missing writes leave Claude's denominator unknown. Only Codex can recover
    the denominator from its cache-inclusive input total when writes are absent.
    An empty input has no defined hit ratio.
    """
    read = _non_negative(usage.get("cache_read_tokens"))
    uncached = _non_negative(usage.get("input_tokens"))
    writes = _non_negative(usage.get("cache_creation_tokens"))
    if read is None or uncached is None or (writes is None and provider != "codex"):
        return None
    total = uncached + read + (writes or 0)
    return read / total if total else None


def summarize_cache_usage(entries):
    """Nullable measured sums and an input-weighted ratio over covered runs."""
    keys = ("input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens")
    sums = dict.fromkeys(keys)
    reads = inputs = measured = 0
    for entry in entries:
        usage = entry.get("usage") or {}
        if not is_vouched(usage):
            continue
        usage = coerce_usage(usage, provider=entry.get("provider"))
        for key in keys:
            value = usage.get(key)
            if value is not None:
                sums[key] = (sums[key] or 0) + value
        if usage["cache_hit_ratio"] is not None:
            measured += 1
            reads += usage["cache_read_tokens"]
            inputs += usage["input_tokens"] + usage["cache_read_tokens"] + (usage.get("cache_creation_tokens") or 0)
    return {**sums, "cache_hit_ratio": reads / inputs if inputs else None,
            "measured_runs": measured, "measured_input_tokens": inputs, "measured_cache_read_tokens": reads}


def format_cache_ratio(ratio):
    return "cache n/d" if ratio is None else f"cache {ratio * 100:.0f} %"


#: What a cached token costs relative to one uncached input token.
#:
#: Defaults for rows without an explicit cache-read price. Newer models can
#: discount reads further; both stats and currency use the table's rate.
#: Anthropic's one-hour cache TTL costs 2x instead. Claude transcripts report
#: that split as `cache_creation.ephemeral_1h_input_tokens`; Claude Code writes
#: most of its cache that way, so pricing every write at 1.25x understated
#: them by up to 1.6x. A record without the split keeps the 1.25x rate.
CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25
CACHE_WRITE_1H_MULTIPLIER = 2.0

#: What an output token costs relative to an uncached input one, when the model
#: is unknown. Current model ratios vary, so an unknown model is priced at the
#: low known ratio: understating a cost cdx is guessing at is the safer direction.
DEFAULT_OUTPUT_MULTIPLIER = 5.0


def price_entry(model, prices=None):
    """This model's rates. Claude Code records a context variant such as
    `claude-opus-5-5[1m]`, which is billed at the base model's rates."""
    table = prices if prices is not None else token_prices()[0]
    model = model or ""
    return table.get(model) or table.get(model.split("[", 1)[0])


def output_multiplier(model, prices=None):
    """This model's output-to-input price ratio."""
    entry = price_entry(model, prices)
    if not entry:
        return DEFAULT_OUTPUT_MULTIPLIER
    return entry["output"] / entry["input"] if entry["input"] else None


def cache_read_multiplier(model, prices=None):
    """This model's cache-read/input ratio, with the legacy fallback."""
    entry = price_entry(model, prices)
    if not entry:
        return CACHE_READ_MULTIPLIER
    if not entry["input"]:
        return None
    if "cache_read" not in entry:
        return CACHE_READ_MULTIPLIER
    return entry["cache_read"] / entry["input"] if entry["input"] else None


def weighted_usage(usage, model=None, prices=None):
    """Consumption in uncached-input-equivalent tokens, or None if unknown.

    A raw token total ranks a cache read equal to an output token worth fifty
    times more, and cache reads are typically the overwhelming majority of
    tokens -- so a raw total is very nearly a measure of cache reads alone.
    That is not the ranking anyone reading `cdx stats` is looking for.

    Output and cache-read ratios come from the model that served the run.
    Cache writes use the one-hour rate for the part the provider reported as
    one-hour, the five-minute rate for the rest.

    `reasoning_tokens` is deliberately excluded: Codex reports it as a subset
    of its output, and counting it would bill those tokens twice.
    """
    if not isinstance(usage, dict):
        return None
    weights = {
        "input_tokens": 1.0,
        "cache_creation_tokens": CACHE_WRITE_MULTIPLIER,
        "cache_creation_1h_tokens": CACHE_WRITE_1H_MULTIPLIER - CACHE_WRITE_MULTIPLIER,
        "cache_read_tokens": cache_read_multiplier(model, prices),
        "output_tokens": output_multiplier(model, prices),
    }
    present = []
    for key, weight in weights.items():
        value = _long_ttl_writes(usage) if key == "cache_creation_1h_tokens" else usage.get(key)
        if value is not None:
            if weight is None and value:
                return None
            present.append((weight or 0) * value)
    if not present:
        return None
    return int(round(sum(present)))


#: List prices in dollars per million tokens: uncached input and output. The
#: cache classes are derived from the input rate by the multipliers above, an
#: invariant that holds on both vendors, so two numbers price a model.
#:
#: This is the one genuinely perishable input in cdx's usage accounting.
#: Override with CDX_TOKEN_PRICES (JSON: model -> {"input": x, "output": y})
#: rather than editing code, and treat an unknown model as unpriced instead of
#: assuming a tier. `scripts/check_token_prices.py` re-checks this table
#: against published pricing and a staleness test fails when nobody has;
#: `logics/runbook/run_005_maintaining_the_token_price_table.md` records where the numbers live and which
#: vendor pages refuse to be read.
#:
#: Anthropic and OpenAI figures come from the vendors' own references, checked
#: on the review date below.
#:
#: Not modelled: OpenAI's long-context tier, which increases the rates
#: above a 272K-token request. cdx records tokens per run, not per request, so
#: it cannot tell which requests crossed that line -- long-context Codex work
#: is therefore under-costed here, and knowingly so.
DEFAULT_TOKEN_PRICES = {
    # Anthropic
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cache_read": 0.25},
    "claude-mythos-5-1": {"input": 10.0, "output": 50.0, "cache_read": 0.25},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.2},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.1},
    "claude-fable-5": {"input": 10.0, "output": 50.0},
    "claude-mythos-5": {"input": 10.0, "output": 50.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0},
    "claude-opus-4-8": {"input": 5.0, "output": 25.0},
    "claude-opus-4-7": {"input": 5.0, "output": 25.0},
    "claude-opus-4-6": {"input": 5.0, "output": 25.0},
    "claude-opus-4-5": {"input": 5.0, "output": 25.0},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "claude-sonnet-4-5": {"input": 3.0, "output": 15.0},
    "claude-sonnet-4-5-20250929": {"input": 3.0, "output": 15.0},
    # ponytail: Haiku 5.5 costs 5x for prompts over 100K tokens; a run's usage
    # does not say how its prompts were sized, so this is the base tier.
    "claude-haiku-5-5": {"input": 0.1, "output": 0.5, "cache_read": 0.01},
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0},
    "claude-haiku-4-5-20251001": {"input": 1.0, "output": 5.0},
    # OpenAI
    "gpt-6.2-astra": {"input": 8.0, "output": 40.0, "cache_read": 0.4},
    "gpt-6.2-sol": {"input": 2.0, "output": 10.0, "cache_read": 0.1},
    "gpt-6.1-sol": {"input": 2.0, "output": 10.0, "cache_read": 0.1},
    "gpt-6-sol": {"input": 2.0, "output": 10.0},
    "gpt-6-luna": {"input": 0.1, "output": 0.5},
    "gpt-6-astra": {"input": 10.0, "output": 50.0},
    "gpt-5.6": {"input": 4.0, "output": 20.0},
    "gpt-5.6-sol": {"input": 4.0, "output": 20.0},
    "gpt-5.6-terra": {"input": 2.0, "output": 12.0},
    "gpt-5.6-luna": {"input": 0.2, "output": 1.2},
    "gpt-5.5": {"input": 5.0, "output": 30.0},
    "gpt-5.5-2026-04-23": {"input": 5.0, "output": 30.0},
    "gpt-5.4": {"input": 2.5, "output": 15.0},
    "gpt-5.4-2026-03-05": {"input": 2.5, "output": 15.0},
    "gpt-5.4-mini": {"input": 0.75, "output": 4.5},
    "gpt-5.4-mini-2026-03-17": {"input": 0.75, "output": 4.5},
    "gpt-5.4-nano": {"input": 0.2, "output": 1.25},
    "gpt-5.4-nano-2026-03-17": {"input": 0.2, "output": 1.25},
    "gpt-5.3-codex": {"input": 1.75, "output": 14.0},
}
TOKEN_PRICES_REVIEWED = "2026-10-22"
#: How long a review stays fresh before the staleness test asks for another.
TOKEN_PRICES_MAX_AGE_DAYS = 90
TOKEN_PRICES_ENV = "CDX_TOKEN_PRICES"


def token_prices(env=None):
    """The price table in force, and where it came from."""
    import os

    environment = env if env is not None else os.environ
    raw = environment.get(TOKEN_PRICES_ENV)
    if raw:
        try:
            overrides = json.loads(raw)
        except ValueError as error:
            raise CdxError(f"{TOKEN_PRICES_ENV} must be a JSON object of model rates.") from error
        if not isinstance(overrides, dict):
            raise CdxError(f"{TOKEN_PRICES_ENV} must be a JSON object of model rates.")
        merged = {**DEFAULT_TOKEN_PRICES}
        for name, entry in overrides.items():
            if not isinstance(entry, dict) or not {"input", "output"} <= entry.keys():
                raise CdxError(f"{TOKEN_PRICES_ENV}: {name} requires input and output rates.")
            rates = {}
            for key in ("input", "output", "cache_read"):
                if key not in entry:
                    continue
                value = entry[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    value = float("nan")
                if not math.isfinite(value) or value < 0:
                    raise CdxError(f"{TOKEN_PRICES_ENV}: {name}.{key} must be a finite nonnegative rate.")
                rates[key] = value
            merged[str(name)] = rates
        return merged, TOKEN_PRICES_ENV
    return dict(DEFAULT_TOKEN_PRICES), f"built-in, reviewed {TOKEN_PRICES_REVIEWED}"


def estimate_cost(usage, model, prices=None):
    """Dollars this usage would list at, or None when it cannot be priced.

    Each token class is priced directly rather than through the weighted
    figure. That shortcut was only correct while every model shared one
    output-to-input ratio, and they do not.

    A run with mixed observed models and no measured per-model breakdown has
    no usage_model, so its usage remains visible but unpriced.

    Explicitly measured zero usage costs zero at any rate. Otherwise an
    unknown or absent model yields None.
    """
    if not isinstance(usage, dict):
        return None
    if usage.get("total_tokens") == 0 and all(usage.get(key) in (None, 0) for key in TOKEN_USAGE_KEYS):
        return 0.0
    rate = price_entry(model, prices) if model else None
    if rate is None:
        return None
    per_million = {
        "input_tokens": rate["input"],
        "cache_read_tokens": rate.get("cache_read", rate["input"] * CACHE_READ_MULTIPLIER),
        "cache_creation_tokens": rate["input"] * CACHE_WRITE_MULTIPLIER,
        "output_tokens": rate["output"],
    }
    present = [
        price * usage[key] for key, price in per_million.items()
        if usage.get(key) is not None
    ]
    if not present:
        return None
    long_ttl = _long_ttl_writes(usage) or 0
    present.append(rate["input"] * (CACHE_WRITE_1H_MULTIPLIER - CACHE_WRITE_MULTIPLIER) * long_ttl)
    return sum(present) / 1_000_000


def cost_fields(usage, model, prices=None, *, models=(), attribution=None):
    """Explain nullable estimates consistently on every JSON surface."""
    cost = estimate_cost(usage, model, prices)
    reason = None
    if cost is None:
        if attribution == "continuation_usage_unavailable":
            reason = "attempt_usage_unavailable"
        elif not _has_usage(usage):
            reason = "usage_not_measured"
        elif len(set(models)) > 1:
            reason = "mixed_models_without_counters"
        elif not model:
            reason = "model_not_observed"
        else:
            reason = "model_price_unknown"
    return {"cost_usd": cost, "cost_status": "estimated" if cost is not None else "unknown",
            "cost_reason": reason}


def _long_ttl_writes(usage):
    """One-hour cache writes, bounded by the writes they are a part of."""
    long_ttl = usage.get("cache_creation_1h_tokens")
    if not isinstance(long_ttl, (int, float)) or isinstance(long_ttl, bool) or long_ttl <= 0:
        return None
    writes = usage.get("cache_creation_tokens")
    return min(long_ttl, writes) if isinstance(writes, (int, float)) and not isinstance(writes, bool) else None


def claude_usage_dedup_key(record):
    """What identifies one *billed* Claude API response in a transcript.

    Not the record's `uuid`. A Claude Code transcript writes the same assistant
    response under several uuids -- measured on one real 2741-row transcript:
    2741 distinct uuids for 1765 distinct responses, so 36% of the rows were
    repeats of a call the account paid for once. Summing per uuid inflated that
    file's tokens by about 1.55x against an independent reader of the same
    bytes.

    The billed unit is the API response, so the key is the message id paired
    with the request that produced it. `uuid` remains the fallback for records
    that carry neither, which is the older transcript shape.

    Returns None when the record carries no identity at all. That means "cannot
    prove this is a repeat", and the caller must count it: two identity-less
    records collapsing into one would discard usage that was really spent,
    which is a worse error than counting a duplicate.
    """
    message = record.get("message") or {}
    message_id = message.get("id")
    request_id = record.get("requestId")
    if message_id and request_id:
        return ("api", message_id, request_id)
    if message_id:
        return ("message", message_id)
    uuid = record.get("uuid")
    return ("uuid", uuid) if uuid else None


def is_vouched(usage):
    """Whether this record was written under the current field definition.

    Records that predate it are not imprecise, they are fictitious: the reader
    picked whichever transcript had the newest mtime and re-read all of it on
    every launch. They are filtered out of aggregates rather than displayed,
    because a wrong figure carries the same authority as a right one.

    The marker is the presence of `cache_creation_tokens`, which
    `normalize_usage` always emits and nothing before it did. Deliberately not
    `usage_cumulative`: headless runs legitimately have none.
    """
    return isinstance(usage, dict) and "cache_creation_tokens" in usage


def coerce_usage(usage, provider=None):
    """Bring an already-built usage record onto the canonical shape.

    For boundaries that receive a record rather than measure one -- the run
    registry, which publishes what it stores. Missing fields become absent
    rather than zero, and the derived figures are recomputed from the parts, so
    a record built before this definition existed cannot carry a stale total
    into the JSON surfaces.
    """
    if not isinstance(usage, dict):
        return None
    record = normalize_usage(
        provider=provider,
        input_tokens=usage.get("input_tokens"),
        cache_creation_tokens=usage.get("cache_creation_tokens"),
        cache_read_tokens=usage.get("cache_read_tokens"),
        output_tokens=usage.get("output_tokens"),
        reasoning_tokens=usage.get("reasoning_tokens"),
        cache_creation_1h_tokens=usage.get("cache_creation_1h_tokens"),
    )
    if provider == "antigravity":
        record["total_tokens"] = _first_int(usage.get("total_tokens"))
    if record["cached_input_tokens"] is None:
        # A legacy record carrying only the fused figure: keep it visible rather
        # than dropping a number someone already recorded, but leave the split
        # absent because it genuinely is not recoverable.
        record["cached_input_tokens"] = _first_int(usage.get("cached_input_tokens"))
    return record


def _non_negative(value):
    parsed = _first_int(value)
    return parsed


def _sum_present(*values):
    present = [value for value in values if value is not None]
    if not present:
        return None
    return sum(present)


def extract_run_conversation_id(provider, stdout_path):
    """Read identity from this run's output, never from transcript recency."""
    if not stdout_path:
        return None
    try:
        with open(stdout_path, encoding="utf-8", errors="replace") as handle:
            records = _parse_json_records(handle.read())
    except OSError:
        return None
    key = "thread_id" if provider == "codex" else "session_id"
    ids = {r[key] for r in records if isinstance(r, dict) and isinstance(r.get(key), str) and r[key]}
    return next(iter(ids)) if len(ids) == 1 else None


def extract_run_usage(provider, stdout_path):
    return extract_run_observation(provider, stdout_path)[0]


def extract_run_observation(provider, stdout_path, auth_home=None, *, evidence=None, models_out=None):
    if not stdout_path or not provider:
        return empty_usage(), None
    if provider not in SUPPORTED_PROVIDERS:
        return empty_usage(), None
    try:
        with open(stdout_path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return empty_usage(), None
    if not text.strip():
        return empty_usage(), None

    records = _parse_json_records(text)
    if not records:
        return empty_usage(), None

    usage = _extract_usage_from_records(records, provider=provider)
    if (provider == "codex" and evidence is not None and evidence.get("stdout_path") == str(stdout_path)
            and evidence.get("usage") == usage and evidence.get("thread_id") == extract_run_conversation_id(provider, stdout_path)
            and not _has_usage(usage)):
        usage = evidence.get("measurement_usage") or usage
    if not _has_usage(usage):
        return empty_usage(), None
    models = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        message = record.get("message")
        model = record.get("model") or (message.get("model") if isinstance(message, dict) else None)
        if isinstance(model, str) and model and _has_usage(_find_usage(record, provider=provider)):
            models.add(model)
        model_usage = record.get("modelUsage")
        if isinstance(model_usage, dict):
            models.update(model_usage)
    if provider == "codex" and evidence is not None:
        # Only the supervisor supplies this snapshot, never a file in the checkout.
        if (evidence.get("stdout_path") == str(stdout_path)
                and evidence.get("thread_id") == extract_run_conversation_id(provider, stdout_path)
                and (evidence.get("measurement_usage") or evidence.get("usage")) == usage):
            models.update(evidence.get("models") or [])
        else:
            return usage, None
    elif provider == "codex" and auth_home:
        models.update(_codex_run_models(records, auth_home))
    if models_out is not None:
        models_out.extend(sorted(models))
    return usage, next(iter(models)) if len(models) == 1 else None


def _codex_run_models(records, auth_home):
    # Exec's token totals belong to this run; a rollout's totals may include
    # earlier turns. Read only model evidence from the exact thread's rollout.
    from .interactive_usage import MAX_TRANSCRIPT_BYTES, conversation_transcript

    thread_ids = {record.get("thread_id") for record in records
                  if isinstance(record, dict) and record.get("type") == "thread.started"
                  and isinstance(record.get("thread_id"), str) and record["thread_id"]}
    if len(thread_ids) != 1:
        return set()
    path = conversation_transcript("codex", auth_home, next(iter(thread_ids)))
    if not path:
        return set()
    models = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read(MAX_TRANSCRIPT_BYTES + 1)
            if len(text) > MAX_TRANSCRIPT_BYTES:
                return set()
            for line in text.splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "turn_context":
                    continue
                payload = record.get("payload")
                model = payload.get("model") if isinstance(payload, dict) else None
                if not isinstance(model, str) or not model:
                    return set()
                models.add(model)
    except OSError:
        return set()
    return models


def _parse_json_records(text):
    stripped = text.strip()
    try:
        return [json.loads(stripped)]
    except json.JSONDecodeError:
        pass

    records = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            # A single truncated/noisy line must not discard the usage
            # carried by every other valid JSONL record in the stream.
            continue
    return records


def _extract_usage_from_records(records, provider=None):
    latest = None
    for record in records:
        candidate = _find_usage(record, provider=provider)
        if _has_usage(candidate):
            latest = candidate
    return latest or empty_usage()


def _find_usage(value, provider=None):
    if isinstance(value, dict):
        direct = _usage_from_dict(value, provider=provider)
        if _has_usage(direct):
            return direct
        for child in value.values():
            found = _find_usage(child, provider=provider)
            if _has_usage(found):
                return found
    if isinstance(value, list):
        for child in value:
            found = _find_usage(child, provider=provider)
            if _has_usage(found):
                return found
    return empty_usage()


def _usage_from_dict(value, provider=None):
    """Map one provider usage object onto the canonical fields.

    This used to fold the cache counts into `input_tokens` *and* report them
    again as `cached_input_tokens`, so IN and CACHE both counted the same
    tokens. The fix is not arithmetic in this function: it is that the split
    parts go to `normalize_usage`, which owns every derived figure.
    """
    if provider == "ollama":
        prompt = _first_int(value.get("prompt_eval_count"))
        output = _first_int(value.get("eval_count"))
        return {**normalize_usage(input_tokens=prompt, output_tokens=output),
                "prompt_eval_count": prompt, "eval_count": output}
    usage = value.get("usage") if isinstance(value.get("usage"), dict) else value
    if not isinstance(usage, dict):
        return empty_usage()

    if provider == "antigravity":
        # agy reports thinking separately. Without a documented cache subset
        # relationship, retain its input count and its measured total verbatim.
        record = normalize_usage(
            input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
            cache_read_tokens=usage.get("cache_read_tokens"), reasoning_tokens=usage.get("thinking_tokens"),
        )
        record["total_tokens"] = _first_int(usage.get("total_tokens"))
        return record

    cache_creation = _first_int(usage.get("cache_creation_input_tokens"))
    if cache_creation is None:
        cache_creation = _first_int(usage.get("cache_write_input_tokens"))
    cache_read = _first_int(usage.get("cache_read_input_tokens"))
    if cache_read is None:
        # Codex's cached input count measures reads, independently of writes.
        cache_read = _first_int(usage.get("cached_input_tokens"))

    input_tokens = _int_value(usage.get("input_tokens"), usage.get("prompt_tokens"))
    input_tokens = _uncached_input(input_tokens, cache_read, usage)

    return normalize_usage(
        provider=provider,
        input_tokens=input_tokens,
        cache_creation_tokens=cache_creation,
        cache_creation_1h_tokens=_nested_int(usage, "cache_creation", "ephemeral_1h_input_tokens"),
        cache_read_tokens=cache_read,
        output_tokens=_int_value(usage.get("output_tokens"), usage.get("completion_tokens")),
        reasoning_tokens=_int_value(
            usage.get("reasoning_tokens"),
            usage.get("reasoning_output_tokens"),
            _nested_int(usage, "output_tokens_details", "reasoning_tokens"),
            _nested_int(usage, "completion_tokens_details", "reasoning_tokens"),
        ),
    )


def _uncached_input(input_tokens, cache_read, usage):
    """Reduce a cache-inclusive input count to its uncached remainder.

    Two dialects reach this function. Anthropic reports `input_tokens` as the
    uncached remainder already and carries the `cache_*_input_tokens` pair.
    OpenAI-shaped records -- Codex among them -- report a bare
    `cached_input_tokens` that is a *subset* of `input_tokens`, so leaving it
    alone would count those tokens in both IN and CACHE.

    The subset relationship is the assumption, and it is checked rather than
    trusted: a record where the cached count exceeds the input count cannot be
    a subset, so that record is left alone instead of being forced to zero.
    Guessing wrong in that direction would silently erase real input tokens,
    which is the failure this whole definition exists to stop.
    """
    if input_tokens is None:
        return input_tokens
    if usage.get("cache_creation_input_tokens") is not None:
        return input_tokens
    if usage.get("cache_read_input_tokens") is not None:
        return input_tokens
    if usage.get("cached_input_tokens") is None and usage.get("cache_write_input_tokens") is None:
        return input_tokens
    cached = (cache_read or 0) + (_first_int(usage.get("cache_write_input_tokens")) or 0)
    if cached > input_tokens:
        return input_tokens
    return input_tokens - cached


def _nested_int(value, parent, child):
    nested = value.get(parent)
    if not isinstance(nested, dict):
        return None
    return nested.get(child)


def _first_int(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _int_value(*values):
    parsed = [_first_int(value) for value in values]
    parsed = [value for value in parsed if value is not None]
    if not parsed:
        return None
    return sum(parsed)


def _has_usage(usage):
    return isinstance(usage, dict) and any(usage.get(key) is not None for key in USAGE_KEYS)


def antigravity_outcome(info):
    """Fail closed on missing completion, authentication errors and refused tools."""
    if info.get("timed_out") or info.get("budget_exceeded"):
        return info
    try:
        with open(info["stdout_path"], encoding="utf-8") as handle:
            records = _parse_json_records(handle.read())
        with open(info["stderr_path"], encoding="utf-8") as handle:
            error_text = handle.read().lower()
    except OSError:
        records, error_text = [], ""
    def objects(value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                yield from objects(child)
        elif isinstance(value, list):
            for child in value:
                yield from objects(child)

    statuses = [record.get("status") for record in records if isinstance(record, dict) and "status" in record]
    errors = [record.get("error") for record in objects(records) if record.get("error")]
    text = json.dumps(errors if statuses and statuses[-1] == "SUCCESS" else records).lower() + error_text
    expired = any(word in text for word in ("invalid_grant", "unauthenticated", "session expired", "token expired",
                                          "login required", "sign in", "not authenticated", "authentication required"))
    refused = any(record.get(key) for record in objects(records)
                  for key in ("permission_denials", "refused_actions", "denied_actions"))
    refused = refused or any(str(record.get("status", "")).upper() in ("REFUSED", "DENIED", "PERMISSION_DENIED")
                             for record in objects(records))
    if expired:
        code, message = "antigravity_session_expired", "Antigravity worker session has expired; sign in again on the worker."
    elif refused:
        code, message = "antigravity_action_refused", "Antigravity refused one or more requested actions."
    elif not statuses or statuses[-1] != "SUCCESS":
        code, message = "antigravity_status_failed", "Antigravity did not report JSON status SUCCESS."
    else:
        return info
    return {**info, "returncode": info.get("returncode") or 1, "provider_error": code, "provider_message": message}
