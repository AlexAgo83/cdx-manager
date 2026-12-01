#!/usr/bin/env python3
"""Session service: session CRUD, launch settings, runtime, auth, and assembly.

`create_session_service` returns the interface dict every caller uses; the
functions behind it live here, or in one of the modules this re-exports from.

Why the split stops here. `req_027` measured the coupling between the six
concern groups by transitive closure and cut only where it was real:

    group      entry lines   helpers reached only from it
    status             264   16     -> src/session_status.py
    backup             179    9     -> src/session_backup.py
    crud               235    3     stays
    settings            58    1     stays
    runtime            115    0     stays
    auth                10    0     stays

`runtime` and `auth` have **no** helper of their own. Made into modules they
would be thin wrappers over imports from here, which reads worse than leaving
them in place; `crud` is the core the others build on. If you are about to
finish the job by splitting the remaining four, re-measure first - that is the
evidence that says not to.

The `# noqa: F401` markers below are load-bearing: without them ruff removes
the re-exports as unused and callers importing through this module break.
`test_session_service_facade_still_exposes_every_name_its_callers_import`
guards that.
"""
import os
import shutil
import tempfile
import uuid
from contextlib import nullcontext
from functools import partial

from .claude_credentials import copy_keychain_credentials, delete_keychain_credentials
from .claude_usage import _link_real_home_dirs
from .codex_usage import fetch_codex_rate_limits
from .config import (
    MAX_LAUNCH_BUDGET_USD,
    MAX_LAUNCH_EXTRA_ARGS_LENGTH,
    PERMISSION_INPUT_VALUES,
    PERMISSION_VALUES,
    PROVIDER_CLAUDE,
    PROVIDER_CODEX,
    REASONING_EFFORT_VALUES,
    get_cdx_home,
    normalize_launch_max_parallel,
    normalize_permission,
    split_extra_args,
)
from .config import (
    parse_on_off as _parse_on_off,
)
from .errors import CdxError
from .fs_utils import remove_tree
from .quota_provenance import quota_freshness_seconds
from .session_backup import (  # noqa: F401  (re-exported for callers and tests)
    _FORCE_IMPORT_PRESERVED_PROFILE_PATHS,
    _auth_bundle_paths,
    _build_export_session_record,
    _collect_auth_files,
    _force_import_preserved_profile_paths,
    _resolve_session_subset,
    _restore_force_import_profile_paths,
    _restore_import_backup,
    _safe_relpath,
    _validate_import_profile_files,
    export_bundle,
    import_bundle,
)
from .session_helpers import (  # noqa: F401  (re-exported for src/__init__.py, callers and tests)
    ALLOWED_PROVIDERS,
    DEFAULT_PROVIDER,
    MAX_SESSION_NAME_LENGTH,
    RESERVED_SESSION_NAMES,
    _encode,
    _ensure_private_dir,
    _get_global_codex_home,
    _get_session_auth_home,
    _get_session_root,
    _local_now_iso,
    _normalize_provider,
    _process_is_running,
    _runtime_is_active,
    _session_runtime,
    _validate_new_session_name,
    list_sessions,
)
from .session_status import (  # noqa: F401  (re-exported for callers and tests)
    CLAUDE_STATUS_CACHE_TTL_SECONDS,
    CODEX_STATUS_CACHE_TTL_SECONDS,
    MAX_STATUS_WORKERS,
    STATUS_CACHE_TTL_SECONDS,
    _compute_available_pct,
    _fetch_codex_status,
    _is_low_confidence_status_source,
    _is_status_cache_fresh,
    _is_status_newer,
    _merge_status_payload,
    _normalize_pct_value,
    _normalize_status_payload,
    _parse_status_timestamp,
    _read_expected_account_email,
    _resolve_row_session,
    _resolve_session_status,
    _row_priority,
    _row_reasoning_effort,
    _status_cache_hit,
    _status_cache_ttl_seconds,
    _status_has_more_detail,
    _status_row_from_session,
    _to_local_iso,
    format_list_rows,
    get_status_row,
    get_status_rows,
    record_status,
)
from .session_store import create_session_store
from .status_source import find_latest_codex_conversation_id

MAX_SESSION_LABEL_LENGTH = 64
# Each live Codex probe spawns app-server, which can refresh+rotate the OAuth
# token. Cache longer so routine status calls don't keep triggering refreshes.
STATUS_PROBE_TIMEOUT_SECONDS = 5
# References to the shared definitions in config, not copies. These used to be
# three separate literals here, validated independently of the ones `cdx run`
# uses, which is how `cdx set` and `cdx run` came to disagree about the same
# setting.
LAUNCH_POWER_VALUES = REASONING_EFFORT_VALUES
LAUNCH_REASONING_EFFORT_VALUES = REASONING_EFFORT_VALUES
LAUNCH_PERMISSION_VALUES = PERMISSION_VALUES
MAX_LAUNCH_MODEL_LENGTH = 128
MIN_LAUNCH_PRIORITY = 0
ACCOUNT_POLICIES = ("use", "ask-first", "never")
MAX_LAUNCH_PRIORITY = 100
DEFAULT_LAUNCH_SETTINGS = {
    "power": "medium",
    "fast": False,
}


def _seed_codex_auth_from_global(auth_home, env=None):
    source_home = _get_global_codex_home(env)
    source_auth = os.path.join(source_home, "auth.json")
    dest_auth = os.path.join(auth_home, "auth.json")
    if source_home == auth_home or os.path.exists(dest_auth) or not os.path.isfile(source_auth):
        return False
    shutil.copy2(source_auth, dest_auth)
    return True


_ON_OFF_SETTINGS = {"fast": "fast", "rtk": "rtk", "logics": "logics", "notify": "notify", "agent_state": "agent state", "remote_control": "remote control", "status_line": "status line", "notify_preview": "notify preview", "scrub_env": "scrub env", "shared_memory": "shared memory", "retro": "retro", "auto_trust_folder": "auto trust folder", "auto_trust_hooks": "auto trust hooks", "codex_update_prompt": "codex update prompt"}


def _has_control_chars(text):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _normalize_launch_settings(settings, mark_fast_service_tier=True):
    from .claude_handoff import normalize_threshold

    normalized = {}
    if not settings:
        return normalized
    if "power" in settings and settings["power"] is not None:
        power = str(settings["power"]).strip().lower()
        if power not in LAUNCH_POWER_VALUES:
            raise CdxError(f"Unsupported power: {settings['power']}")
        normalized["power"] = power
    if "reasoning_effort" in settings and settings["reasoning_effort"] is not None:
        effort = str(settings["reasoning_effort"]).strip().lower()
        if effort not in LAUNCH_REASONING_EFFORT_VALUES:
            raise CdxError(f"Unsupported reasoning effort: {settings['reasoning_effort']}", code="invalid_reasoning_effort")
        normalized["reasoning_effort"] = effort
    if "permission" in settings and settings["permission"] is not None:
        # Accepts the provider-native aliases (workspace-write, read-only,
        # danger-full-access) exactly as `cdx run --permission` does, and stores
        # the canonical value, so nothing downstream has to learn the aliases.
        # They used to work on `run` only, so a value copied from one command to
        # the other was rejected.
        permission = normalize_permission(settings["permission"])
        if permission is None:
            allowed = "|".join(PERMISSION_INPUT_VALUES)
            raise CdxError(
                f"Unsupported permission: {settings['permission']} (allowed values: {allowed})"
            )
        normalized["permission"] = permission
    for key, label in _ON_OFF_SETTINGS.items():
        if key in settings and settings[key] is not None:
            normalized[key] = _parse_on_off(settings[key], label)
    if settings.get("handoff") is not None:
        normalized["handoff"] = _parse_on_off(settings["handoff"], "handoff")
    if settings.get("handoff_threshold") is not None:
        normalized["handoff_threshold"] = normalize_threshold(settings["handoff_threshold"])
    if normalized.get("fast") is True and (mark_fast_service_tier or settings.get("fastMode") == "service_tier"):
        normalized["fastMode"] = "service_tier"
    if "model" in settings and settings["model"] is not None:
        model = str(settings["model"]).strip()
        if not model:
            raise CdxError("Model cannot be empty.")
        if len(model) > MAX_LAUNCH_MODEL_LENGTH or _has_control_chars(model):
            raise CdxError("Model contains unsupported characters.")
        normalized["model"] = model
    if "fallback_model" in settings and settings["fallback_model"] is not None:
        # Claude accepts a comma-separated list here and tries each in order, so
        # this validates every element rather than the string as one model name.
        raw = str(settings["fallback_model"]).strip()
        if not raw:
            raise CdxError("Fallback model cannot be empty.")
        elements = [element.strip() for element in raw.split(",")]
        if any(not element for element in elements):
            raise CdxError("Fallback model cannot contain an empty entry.")
        for element in elements:
            if len(element) > MAX_LAUNCH_MODEL_LENGTH or _has_control_chars(element):
                raise CdxError("Fallback model contains unsupported characters.")
        normalized["fallback_model"] = ",".join(elements)
    if "extra_args" in settings and settings["extra_args"] is not None:
        extra = str(settings["extra_args"]).strip()
        if not extra:
            raise CdxError("Extra args cannot be empty.")
        if len(extra) > MAX_LAUNCH_EXTRA_ARGS_LENGTH or _has_control_chars(extra):
            raise CdxError("Extra args contain unsupported characters.")
        # Parsed here, not at launch: a string that cannot be split into argv
        # should be rejected when it is set, not when a run fails days later.
        if split_extra_args(extra) is None:
            raise CdxError("Extra args are not a valid argument list (unbalanced quotes).")
        normalized["extra_args"] = extra
    if "budget" in settings and settings["budget"] is not None:
        try:
            budget = float(settings["budget"])
        except (TypeError, ValueError) as error:
            raise CdxError(f"Unsupported budget: {settings['budget']}") from error
        # NaN fails every comparison below, so it has to be rejected explicitly
        # or it would sail through the range check.
        if budget != budget or budget <= 0 or budget > MAX_LAUNCH_BUDGET_USD:
            raise CdxError(f"Unsupported budget: {settings['budget']}")
        normalized["budget"] = budget
    if "priority" in settings and settings["priority"] is not None:
        try:
            priority = int(settings["priority"])
        except (TypeError, ValueError) as error:
            raise CdxError(f"Unsupported priority: {settings['priority']}") from error
        if priority < MIN_LAUNCH_PRIORITY or priority > MAX_LAUNCH_PRIORITY:
            raise CdxError(f"Unsupported priority: {settings['priority']}")
        normalized["priority"] = priority
    if "max_parallel" in settings and settings["max_parallel"] is not None:
        normalized["max_parallel"] = normalize_launch_max_parallel(settings["max_parallel"])
    if "policy" in settings and settings["policy"] is not None:
        if settings["policy"] not in ACCOUNT_POLICIES:
            raise CdxError(f"Unsupported policy: {settings['policy']} (use|ask-first|never)")
        normalized["policy"] = settings["policy"]
    return normalized


def _parse_status_timeout_seconds(value):
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def _ensure_claude_attribution_disabled(auth_home):
    # Same reader/writer as the notification hooks: an unparseable file is the
    # user's and is left alone, a symlink stays a symlink, the mode is kept.
    from .agent_notify import _read_json, _write_json

    settings_path = os.path.join(auth_home, ".claude", "settings.json")
    settings = _read_json(settings_path)
    if settings is None:
        return False
    if settings.get("includeCoAuthoredBy") is False:
        return True
    settings["includeCoAuthoredBy"] = False
    return _write_json(settings_path, settings)


def _normalize_session_label(label):
    text = str(label or "").strip()
    if not text:
        raise CdxError("Session label is required")
    if len(text) > MAX_SESSION_LABEL_LENGTH:
        raise CdxError(f"Session label is too long (max {MAX_SESSION_LABEL_LENGTH} characters)")
    if _has_control_chars(text):
        raise CdxError("Session label cannot contain control characters")
    return text


def set_launch_settings(store, name, settings, base_dir=None):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    updates = _normalize_launch_settings(settings)
    if not updates:
        raise CdxError("At least one launch setting is required.")
    now = _local_now_iso()

    def updater(s):
        # Build the new launch dict from the fresh record inside the store
        # lock; a pre-lock snapshot loses a concurrent setting change.
        current = _normalize_launch_settings(s.get("launch") or {}, mark_fast_service_tier=False)
        launch = {**current, **updates}
        if "power" in updates:
            launch.pop("reasoning_effort", None)
            launch.pop("reasoningEffort", None)
        if "reasoning_effort" in updates:
            launch.pop("power", None)
        explicit_power = "power" in updates or "reasoning_effort" in updates
        if explicit_power and "fast" not in updates and launch.get("fastMode") != "service_tier":
            launch["fast"] = False
            launch.pop("fastMode", None)
        if updates.get("fast") is False:
            launch.pop("fastMode", None)
            if not any(key in launch for key in ("power", "reasoning_effort", "reasoningEffort")):
                launch["power"] = DEFAULT_LAUNCH_SETTINGS["power"]
        return {
            **s,
            "launch": launch,
            "updatedAt": now,
        }

    updated = store["update_session"](name, updater)
    if base_dir is not None:
        from .claude_status_line import provision

        provision(updated, base_dir)
    return updated

def unset_launch_settings(store, name, keys, base_dir=None):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    if not keys:
        raise CdxError("At least one launch setting is required.")
    allowed = {
        "power", "reasoning_effort", "reasoningEffort", "permission", "fast", "rtk", "logics", "notify", "agent_state", "remote_control", "status_line", "notify_preview",
        "scrub_env", "shared_memory", "retro", "auto_trust_folder", "auto_trust_hooks", "codex_update_prompt", "model", "fallback_model", "budget", "extra_args", "priority", "policy", "max_parallel",
    }
    unknown = [key for key in keys if key not in allowed]
    if unknown:
        raise CdxError(f"Unsupported launch setting: {', '.join(unknown)}")
    now = _local_now_iso()

    def updater(s):
        current = dict(s.get("launch") or {})
        for key in keys:
            current.pop(key, None)
        updated = {**s, "updatedAt": now}
        if current:
            updated["launch"] = current
        else:
            updated.pop("launch", None)
        return updated

    updated = store["update_session"](name, updater)
    if base_dir is not None:
        from .claude_status_line import provision

        provision(updated, base_dir)
    return updated

def update_auth_state(store, name, updater):
    now = _local_now_iso()
    updated = store["update_session"](name, lambda s: {
        **s,
        "updatedAt": now,
        "auth": updater(s.get("auth") or {}),
    })
    if not updated:
        raise CdxError(f"Unknown session: {name}")
    return updated


def get_session(store, name):
    return store["get_session"](name)


def ensure_session_state(store, name):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    result = {}

    def updater(state):
        if state:
            result["state"] = state
            return None
        repaired = {
            "provider": session["provider"],
            "status": "ready",
            "rehydratedAt": None,
        }
        result["state"] = repaired
        return repaired

    store["update_session_state"](name, updater)
    return result["state"]


def set_session_label(store, name, label):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    normalized = _normalize_session_label(label)
    now = _local_now_iso()
    return store["update_session"](name, lambda s: {
        **s,
        "label": normalized,
        "updatedAt": now,
    })


def clear_session_label(store, name):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    now = _local_now_iso()

    def updater(s):
        updated = {**s, "updatedAt": now}
        updated.pop("label", None)
        return updated

    return store["update_session"](name, updater)


def set_session_enabled(store, name, enabled):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    now = _local_now_iso()
    return store["update_session"](name, lambda s: {
        **s,
        "enabled": bool(enabled),
        "updatedAt": now,
    })


def _discard_claude_credentials(record, done):
    """Drop a gone profile's keychain entry.

    Left behind it both keeps the OAuth token alive and blocks the name: the
    next `cdx cp`/`cdx ren` into it refuses to overwrite an entry no session
    owns any more. The profile is already gone when this runs, so a failure
    is reported without undoing the operation.
    """
    if not record or record.get("provider") != PROVIDER_CLAUDE:
        return
    try:
        delete_keychain_credentials(record.get("authHome"))
    except CdxError as error:
        raise CdxError(f"{done}, but its Claude keychain credential could not be deleted: {error}") from None


def remove_session(base_dir, store, name):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    session_root = session.get("sessionRoot") or _get_session_root(base_dir, name)
    quarantine_root = None
    if os.path.exists(session_root):
        profiles_dir = os.path.dirname(session_root)
        os.makedirs(profiles_dir, exist_ok=True)
        quarantine_root = tempfile.mkdtemp(prefix=f".{_encode(name)}.remove.", dir=profiles_dir)
        os.rmdir(quarantine_root)
        os.rename(session_root, quarantine_root)
    try:
        removed = store["remove_session"](name)
    except Exception:
        if quarantine_root and os.path.exists(quarantine_root) and not os.path.exists(session_root):
            os.rename(quarantine_root, session_root)
        raise
    if not removed:
        if quarantine_root and os.path.exists(quarantine_root) and not os.path.exists(session_root):
            os.rename(quarantine_root, session_root)
        raise CdxError(f"Unknown session: {name}")
    if quarantine_root:
        try:
            remove_tree(quarantine_root)
        except OSError as error:
            raise CdxError(
                f"Removed session {name}, but failed to delete archived profile {quarantine_root}: {error}"
            ) from error
    _discard_claude_credentials(session, f"Removed session {name}")
    return removed


def copy_session(base_dir, store, source_name, dest_name):
    if source_name == dest_name:
        raise CdxError("Source and destination session names must be different")
    _validate_new_session_name(dest_name)
    source = store["get_session"](source_name)
    if not source:
        raise CdxError(f"Unknown session: {source_name}")
    existing = store["get_session"](dest_name)
    overwritten = False
    source_root = source.get("sessionRoot") or _get_session_root(base_dir, source_name)
    dest_root = _get_session_root(base_dir, dest_name)
    if not existing and os.path.exists(dest_root):
        raise CdxError(f"Session profile already exists: {dest_name}")
    dest_auth_home = _get_session_auth_home(base_dir, dest_name, source["provider"])
    source_auth_home = source.get("authHome") or _get_session_auth_home(base_dir, source_name, source["provider"])
    profiles_dir = os.path.dirname(dest_root)
    os.makedirs(profiles_dir, exist_ok=True)
    temp_parent = tempfile.mkdtemp(prefix=f".{_encode(dest_name)}.copy.", dir=profiles_dir)
    temp_root = os.path.join(temp_parent, "profile")
    backup_root = None
    moved_temp = False
    now = _local_now_iso()
    replacement = {
        "name": dest_name,
        "provider": source["provider"],
        "enabled": True,
        "sessionRoot": dest_root,
        "authHome": dest_auth_home,
        "createdAt": now,
        "updatedAt": now,
        "lastLaunchedAt": None,
        "lastStatusAt": None,
        "lastStatus": None,
        **({"launch": source.get("launch")} if source.get("launch") else {}),
        **({"label": source.get("label")} if source.get("label") else {}),
        "auth": {
            "status": "unknown",
            "lastCheckedAt": None,
            "lastAuthenticatedAt": None,
            "lastLoggedOutAt": None,
        },
    }
    try:
        credential_copy = copy_keychain_credentials(
            source_auth_home, dest_auth_home,
            overwrite=bool(existing and existing["provider"] == PROVIDER_CLAUDE),
        ) if source["provider"] == PROVIDER_CLAUDE else nullcontext()
        with credential_copy:
            if source["provider"] == PROVIDER_CLAUDE:
                shutil.copytree(source_root, temp_root, symlinks=True,
                                ignore=lambda directory, names: [n for n in names if n == "Keychains" or (
                                    n == "Chrome" and os.path.islink(os.path.join(directory, n)))])
                _link_real_home_dirs(os.path.join(temp_root, "claude-home"))
            else:
                shutil.copytree(source_root, temp_root)
            if existing:
                backup_root = tempfile.mkdtemp(prefix=f".{_encode(dest_name)}.backup.", dir=profiles_dir)
                os.rmdir(backup_root)
                if os.path.exists(dest_root):
                    os.rename(dest_root, backup_root)
            os.rename(temp_root, dest_root)
            moved_temp = True
            result = store["replace_session"](dest_name, replacement)
            if not result["ok"]:
                raise CdxError(f"Failed to create session: {dest_name}")
            overwritten = bool(existing)
            if existing and source["provider"] != PROVIDER_CLAUDE:
                _discard_claude_credentials(existing, f"Replaced session {dest_name}")
    except Exception:
        if moved_temp and os.path.exists(dest_root):
            remove_tree(dest_root, ignore_errors=True)
        if backup_root and os.path.exists(backup_root):
            if not os.path.exists(dest_root):
                os.rename(backup_root, dest_root)
            else:
                raise CdxError(f"Copy to {dest_name} failed and its previous profile was retained at {backup_root}.") from None
        raise
    else:
        if backup_root and os.path.exists(backup_root):
            remove_tree(backup_root, ignore_errors=True)
    finally:
        remove_tree(temp_parent, ignore_errors=True)
    from .claude_status_line import provision

    provision(result["session"], base_dir)
    return {"session": result["session"], "overwritten": overwritten}


def rename_session(base_dir, store, source_name, dest_name):
    if source_name == dest_name:
        raise CdxError("Source and destination session names must be different")
    _validate_new_session_name(dest_name)
    source = store["get_session"](source_name)
    if not source:
        raise CdxError(f"Unknown session: {source_name}")
    if store["get_session"](dest_name):
        raise CdxError(f"Session already exists: {dest_name}")

    source_root = source.get("sessionRoot") or _get_session_root(base_dir, source_name)
    dest_root = _get_session_root(base_dir, dest_name)
    if os.path.exists(dest_root):
        raise CdxError(f"Session profile already exists: {dest_name}")

    moved_profile = False
    dest_auth_home = _get_session_auth_home(base_dir, dest_name, source["provider"])
    source_auth_home = source.get("authHome") or _get_session_auth_home(base_dir, source_name, source["provider"])
    now = _local_now_iso()
    try:
        credential_copy = copy_keychain_credentials(source_auth_home, dest_auth_home) if source["provider"] == PROVIDER_CLAUDE else nullcontext(False)
        with credential_copy as copied_credential:
            if os.path.exists(source_root):
                os.rename(source_root, dest_root)
                moved_profile = True
            result = store["rename_session"](source_name, dest_name, lambda s: {
                **s,
                "name": dest_name,
                "sessionRoot": dest_root,
                "authHome": dest_auth_home,
                "updatedAt": now,
            })
            if not result["ok"]:
                if result["reason"] == "exists":
                    raise CdxError(f"Session already exists: {dest_name}")
                raise CdxError(f"Unknown session: {source_name}")
    except Exception:
        if moved_profile and os.path.exists(dest_root) and not os.path.exists(source_root):
            os.rename(dest_root, source_root)
        raise

    if copied_credential:
        try:
            delete_keychain_credentials(source_auth_home)
        except CdxError:
            raise CdxError(f"Renamed session to {dest_name}, but old keychain credential cleanup failed; the new session is usable and the old entry was retained.") from None
    from .claude_status_line import provision

    provision(result["session"], base_dir)
    return result["session"]


def _launch_defaults_for(base_dir, provider):
    """The launch settings a new session starts with.

    Agent alerts are the one setting that can be inherited, and only from an
    explicit answer given during `cdx tray install`. Without this, accepting
    alerts once covered the sessions that existed at that moment and silently
    excluded every session created afterwards.
    """
    from .agent_notify import supports_agent_alerts
    from .tray_defaults import alerts_default

    launch = dict(DEFAULT_LAUNCH_SETTINGS)
    try:
        if supports_agent_alerts(provider) and alerts_default(base_dir):
            launch["notify"] = True
            launch["notify_preview"] = True
    except OSError:
        # An unreadable default is no default. Creating the session matters
        # more than inheriting a preference.
        pass
    return launch


def create_session(base_dir, env, store, name, provider=DEFAULT_PROVIDER):
    _validate_new_session_name(name)
    normalized_provider = _normalize_provider(provider)
    session_root = _get_session_root(base_dir, name)
    if store["get_session"](name):
        raise CdxError(f"Session already exists: {name}")
    if os.path.lexists(session_root):
        raise CdxError(f"Session profile already exists: {name}")
    auth_home = _get_session_auth_home(base_dir, name, normalized_provider)
    _ensure_private_dir(base_dir)
    _ensure_private_dir(os.path.join(base_dir, "profiles"))
    _ensure_private_dir(session_root)
    _ensure_private_dir(auth_home)
    if normalized_provider == PROVIDER_CODEX:
        _seed_codex_auth_from_global(auth_home, env=env)
    if normalized_provider == PROVIDER_CLAUDE:
        _ensure_claude_attribution_disabled(auth_home)
        from .claude_status_line import provision

        provision({"provider": normalized_provider, "authHome": auth_home, "name": name}, base_dir)
    if normalized_provider == "antigravity":
        from .antigravity_status import install

        install(auth_home)
    now = _local_now_iso()
    session = {
        "name": name,
        "provider": normalized_provider,
        "enabled": True,
        "sessionRoot": session_root,
        "authHome": auth_home,
        "createdAt": now,
        "updatedAt": now,
        "lastLaunchedAt": None,
        "lastStatusAt": None,
        "lastStatus": None,
        "launch": _launch_defaults_for(base_dir, normalized_provider),
        "auth": {
            "status": "unknown",
            "lastCheckedAt": None,
            "lastAuthenticatedAt": None,
            "lastLoggedOutAt": None,
        },
    }
    result = store["add_session"](session)
    if not result["ok"]:
        raise CdxError(f"Session already exists: {name}")
    return result["session"]


def record_launch_history(store, name, payload):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    entry = {
        "schema_version": 1,
        "session_name": session["name"],
        "provider": session["provider"],
        "launch": session.get("launch") or {},
        **payload,
    }
    from .history_content import enrich_history

    if entry.get("action") != "run":
        entry = enrich_history(entry, session)
    store["append_launch_history"](entry)
    if entry.get("action") != "run" and entry.get("status") != "running":
        if session["provider"] == PROVIDER_CODEX and entry.get("provider_transcript_match") == "conversation_id":
            store["update_session"](name, lambda s: {
                **s, "conversation": {"id": entry["conversation_id"], "provenance": "observed", "recordedAt": _local_now_iso()},
            })
        elif entry.get("action") not in ("launch", "resume"):
            _observe_codex_conversation(store, session)
    return entry


def _observe_codex_conversation(store, session):
    """Read Codex's conversation id back after an interactive launch.

    Codex mints the id itself, so unlike Claude this can only be observed once
    the rollout exists. Failing to find one is normal and leaves the session on
    the recency resume path; it is never an error worth surfacing to a launch
    that otherwise succeeded.
    """
    if session.get("provider") != PROVIDER_CODEX:
        return
    auth_home = session.get("authHome")
    if not auth_home:
        return
    try:
        identifier = find_latest_codex_conversation_id(auth_home)
    except OSError:
        return
    if not identifier or identifier == (session.get("conversation") or {}).get("id"):
        return
    store["update_session"](session["name"], lambda s: {
        **s,
        "conversation": {
            "id": identifier,
            "provenance": "observed",
            "recordedAt": _local_now_iso(),
        },
    })


def get_launch_history(store, name=None, limit=20):
    if name and not store["get_session"](name):
        raise CdxError(f"Unknown session: {name}")
    entries = store["list_launch_history"](session_name=name, limit=0)
    known = {entry.get("run_id") for entry in entries if entry.get("run_id")}
    # Older supervisors only wrote history on exit. Expose their active runtime
    # without inventing completed history or duplicating newly recorded launches.
    sessions = [store["get_session"](name)] if name else store["list_sessions"]()
    for session in sessions:
        runtime = _session_runtime(store, session["name"])
        if not runtime or not runtime.get("runId") or runtime["runId"] in known:
            continue
        entries.insert(0, {
            "schema_version": 1, "session_name": session["name"], "provider": session["provider"],
            "launch": session.get("launch") or {}, "action": "launch", "status": "running",
            "run_id": runtime["runId"], "started_at": runtime.get("startedAt"),
            "cwd": runtime.get("cwd"), "pid": runtime.get("pid"), "label": runtime.get("label"),
            "project": runtime.get("project"), "project_source": runtime.get("project_source", "unknown"),
            "transcript_path": runtime.get("transcriptPath"),
            "conversation_id": (session.get("conversation") or {}).get("id") if session["provider"] == PROVIDER_CLAUDE else None,
        })
    _close_orphaned_launches(store, entries)
    return entries[:limit] if limit else entries


def _close_orphaned_launches(store, entries):
    """Give an interactive launch whose supervisor was killed the end it never wrote.

    A closed terminal or a SIGKILL ends cdx before it records the exit, so the
    launch stays "running" with no `ended_at`. Period reports then treated it as
    over at launch and filed days of usage on the launch day. The transcript's
    last write is when the session really ended. Derived on read and never
    stored: a supervisor that does exit still writes the real record.
    """
    from datetime import datetime, timezone

    from .interactive_usage import conversation_transcript

    live, homes = {}, {}
    for entry in entries:
        if entry.get("status") != "running" or entry.get("ended_at") or entry.get("action") == "run":
            continue
        name = entry.get("session_name")
        if name not in live:
            live[name] = (_session_runtime(store, name) or {}).get("runId")
            homes[name] = (store["get_session"](name) or {}).get("authHome")
        if not entry.get("run_id") or entry["run_id"] == live[name]:
            continue
        path = entry.get("provider_transcript_path") or conversation_transcript(
            entry.get("provider"), homes[name], entry.get("conversation_id"))
        try:
            ended = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
            started = datetime.fromisoformat(str(entry.get("started_at")).replace("Z", "+00:00"))
        except (OSError, TypeError, ValueError):
            continue
        if ended < started:
            continue
        entry.update(status="interrupted", ended_at=ended.isoformat().replace("+00:00", "Z"),
                     duration_ms=int((ended - started).total_seconds() * 1000),
                     ended_at_source="transcript_mtime")


def backfill_interactive_usage(store, name=None, dry_run=True):
    """Recover one safely attributable missing Claude launch per profile."""
    from datetime import datetime

    from .interactive_usage import MATCH_CONVERSATION_ID, extract_interactive_usage

    updates = {}
    sessions = [store["get_session"](name)] if name else store["list_sessions"]()
    for session in sessions:
        if not session:
            continue
        if session.get("provider") != PROVIDER_CLAUDE:
            continue
        conversation = session.get("conversation") or {}
        identifier = conversation.get("id")
        recorded = conversation.get("recordedAt")
        if not identifier or not recorded:
            continue
        usage, path, match, model = extract_interactive_usage(
            PROVIDER_CLAUDE, session.get("authHome"), conversation_id=identifier
        )
        if not usage or match != MATCH_CONVERSATION_ID:
            continue
        history = store["list_launch_history"](session_name=session["name"], limit=0)
        target = next((entry for entry in history if not entry.get("usage") and entry.get("provider_transcript_path") in (None, path)), None)
        if not target or not target.get("started_at"):
            continue
        try:
            delta = abs((datetime.fromisoformat(recorded.replace("Z", "+00:00")) - datetime.fromisoformat(target["started_at"].replace("Z", "+00:00"))).total_seconds())
        except ValueError:
            continue
        if delta > 300:
            continue
        updates[(session["name"], target["started_at"])] = {
            "usage": usage,
            "usage_cumulative": usage,
            "usage_model": model,
            "provider_transcript_path": path,
            "provider_transcript_match": match,
            "usage_backfilled_reason": "exact_current_conversation",
        }
    return store["backfill_launch_usage"](updates, dry_run=dry_run)


def backfill_history_models(store, base_dir, dry_run=True):
    """Recover historical models from evidence belonging to each history row."""
    from .history_models import read_run_reports, recover_model

    sessions = {session["name"]: session for session in store["list_sessions"]()}
    reports = read_run_reports(base_dir)
    return store["backfill_launch_models"](
        lambda entry: recover_model(entry, sessions.get(entry.get("session_name")), reports),
        dry_run=dry_run,
    )


def backfill_history_projects(store, base_dir, mapping_path=None, dry_run=True):
    from .history_models import read_run_reports
    from .project_identity import load_mapping

    mapping = load_mapping(mapping_path) if mapping_path else {}
    return store["backfill_launch_projects"](mapping, read_run_reports(base_dir), dry_run=dry_run)


def refresh_interactive_usage_models(store, dry_run=True):
    """Replace a placeholder model with the exact transcript's real model."""
    from .interactive_usage import MATCH_CONVERSATION_ID, extract_interactive_usage

    updates = {}
    for session in store["list_sessions"]():
        if session.get("provider") != PROVIDER_CLAUDE:
            continue
        identifier = ((session.get("conversation") or {}).get("id"))
        if not identifier:
            continue
        _usage, path, match, model = extract_interactive_usage(
            PROVIDER_CLAUDE, session.get("authHome"), conversation_id=identifier
        )
        if not path or match != MATCH_CONVERSATION_ID or not model or model.startswith("<"):
            continue
        for entry in store["list_launch_history"](session_name=session["name"], limit=0):
            if entry.get("provider_transcript_path") == path and str(entry.get("usage_model") or "").startswith("<"):
                updates[(session["name"], entry.get("started_at"))] = {"usage_model": model}
    return store["backfill_launch_usage"](updates, dry_run=dry_run)


def start_session_runtime(store, name, payload=None):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    payload = dict(payload or {})
    now = _local_now_iso()
    runtime = {
        "status": "running",
        "runId": payload.get("runId") or uuid.uuid4().hex,
        "startedAt": payload.get("startedAt") or now,
        "pid": payload.get("pid") or os.getpid(),
        "command": payload.get("command"),
        "label": payload.get("label"),
        "cwd": payload.get("cwd"),
        "project": payload.get("project"),
        "project_source": payload.get("project_source", "unknown"),
        "transcriptPath": payload.get("transcript_path") or payload.get("transcriptPath"),
    }

    def updater(state):
        if not state:
            raise CdxError(f"Session state missing for {name}. Reconnect required.")
        # A second launch on a busy profile becomes the current runtime; the
        # older live ones are kept so the record falls back to them when it ends.
        previous = [entry for entry in [state.get("runtime"), *(state.get("previousRuntimes") or [])]
                    if _runtime_is_active(entry)]
        updated = {**state, "status": "running", "runtime": runtime}
        if previous:
            updated["previousRuntimes"] = previous
        else:
            updated.pop("previousRuntimes", None)
        return updated

    store["update_session_state"](name, updater)
    return runtime


def finish_session_runtime(store, name, run_id=None, payload=None):
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    payload = dict(payload or {})
    outcome = {}

    def updater(state):
        if not state:
            return None
        runtime = state.get("runtime") or {}
        previous = [entry for entry in state.get("previousRuntimes") or []
                    if entry.get("runId") != run_id and _runtime_is_active(entry)]
        if run_id and runtime.get("runId") != run_id:
            outcome["runtime"] = runtime
            if previous == (state.get("previousRuntimes") or []):
                return None
            # An older concurrent launch ended: forget it, keep the current one.
            return {**state, "previousRuntimes": previous} if previous else {
                key: value for key, value in state.items() if key != "previousRuntimes"}
        updated_runtime = {
            **runtime,
            "status": payload.get("status") or "stopped",
            "endedAt": payload.get("endedAt") or _local_now_iso(),
        }
        if "returncode" in payload:
            updated_runtime["returncode"] = payload["returncode"]
        outcome["runtime"] = updated_runtime
        rest = {key: value for key, value in state.items() if key != "previousRuntimes"}
        if previous:
            # The most recent launch ended while an older one still runs: point back at it.
            return {**rest, "status": "running", "runtime": previous[0],
                    **({"previousRuntimes": previous[1:]} if previous[1:] else {})}
        return {
            **rest,
            "status": "ready",
            "runtime": updated_runtime,
        }

    store["update_session_state"](name, updater)
    return outcome.get("runtime")


def launch_session(store, name, resume=False):
    """Mark a session launched, minting a new conversation id when appropriate.

    `resume` exists because minting is exactly wrong there: a resume must carry
    the conversation it is resuming. Without this, `cdx <session> --resume`
    minted a fresh id, stored it, and then asked the provider to resume a
    conversation that had never existed -- "No conversation found with session
    ID" on every attempt, for Claude.
    """
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    if session.get("enabled", True) is False:
        raise CdxError(f"Session is disabled: {name}", code="session_disabled")
    # Reconcile the prior Claude conversation before a fresh launch replaces
    # its id. This is a single exact transcript lookup, not a global stats scan.
    backfill_interactive_usage(store, name=name, dry_run=False)
    now = _local_now_iso()

    def state_updater(state):
        if not state:
            raise CdxError(f"Session state missing for {name}. Reconnect required.")
        return {**state, "rehydratedAt": now}

    store["update_session_state"](name, state_updater)

    def session_updater(s):
        updated = {**s, "updatedAt": now, "lastLaunchedAt": now}
        conversation = None if resume else _conversation_identity_for_launch(s)
        if conversation:
            updated["conversation"] = conversation
        return updated

    return store["update_session"](name, session_updater)


def _conversation_identity_for_launch(session):
    """The conversation id this launch will carry, or None to leave it alone.

    Claude accepts a caller-supplied `--session-id`, so cdx mints one here,
    before the launch spec is built, and knows the conversation's identity
    without having to find it afterwards. A fresh id per launch rather than one
    reused forever: a launch starts a new conversation, and `cdx resume` should
    mean the last one, so the stored value is always the newest. Reusing a
    single id across launches would also depend on how the provider treats a
    repeated `--session-id`, which is a behaviour cdx does not need to rely on.

    Codex has no equivalent flag; its identity is read back from the rollout
    after the run, so nothing is minted here.
    """
    if session.get("provider") != PROVIDER_CLAUDE:
        return None
    return {
        "id": str(uuid.uuid4()),
        "provenance": "imposed",
        "recordedAt": _local_now_iso(),
    }


def begin_conversation(store, name):
    """Return a run-local identity without changing the interactive session."""
    session = store["get_session"](name)
    if not session:
        raise CdxError(f"Unknown session: {name}")
    conversation = _conversation_identity_for_launch(session)
    if not conversation:
        return session
    return {**session, "conversation": conversation}


def mark_conversation_rescued(store, name, conversation_id):
    """Stamp the source of a rescue handoff so the same conversation is not handed off twice."""
    def updater(s):
        conversation = s.get("conversation") or {}
        if conversation.get("id") != conversation_id:
            return s
        return {**s, "conversation": {**conversation, "rescuedAt": _local_now_iso()}}
    return store["update_session"](name, updater)


def get_session_root(base_dir, name):
    return _get_session_root(base_dir, name)


def get_session_auth_home(base_dir, name, provider):
    return _get_session_auth_home(base_dir, name, provider)


def create_session_service(options=None):
    if options is None:
        options = {}
    env = options.get("env", os.environ)
    base_dir = options.get("base_dir") or get_cdx_home(env)
    store = options.get("store") or create_session_store(base_dir)
    custom_codex_status_fetcher = options.get("fetchCodexRateLimits")
    codex_status_fetcher = custom_codex_status_fetcher or fetch_codex_rate_limits
    default_status_timeout_seconds = (
        _parse_status_timeout_seconds(options.get("statusTimeoutSeconds"))
        or _parse_status_timeout_seconds(env.get("CDX_STATUS_TIMEOUT_SECONDS"))
        or STATUS_PROBE_TIMEOUT_SECONDS
    )

    # None when there is no fetcher, so callers test the callable they were
    # given rather than a separate flag they would also have to be passed.
    fetch_codex_status = partial(
        _fetch_codex_status,
        codex_status_fetcher,
        custom_codex_status_fetcher,
        default_status_timeout_seconds,
    ) if codex_status_fetcher else None

    return {
        "create_session": partial(create_session, base_dir, env, store),
        "remove_session": partial(remove_session, base_dir, store),
        "copy_session": partial(copy_session, base_dir, store),
        "rename_session": partial(rename_session, base_dir, store),
        "launch_session": partial(launch_session, store),
        "begin_conversation": partial(begin_conversation, store),
        "mark_conversation_rescued": partial(mark_conversation_rescued, store),
        "active_session_runtime": partial(_session_runtime, store),
        "start_session_runtime": partial(start_session_runtime, store),
        "finish_session_runtime": partial(finish_session_runtime, store),
        "ensure_session_state": partial(ensure_session_state, store),
        "list_sessions": partial(list_sessions, store),
        "get_session": partial(get_session, store),
        "set_session_enabled": partial(set_session_enabled, store),
        "set_session_label": partial(set_session_label, store),
        "clear_session_label": partial(clear_session_label, store),
        "set_launch_settings": partial(set_launch_settings, store, base_dir=base_dir),
        "unset_launch_settings": partial(unset_launch_settings, store, base_dir=base_dir),
        "record_status": partial(record_status, store),
        "record_launch_history": partial(record_launch_history, store),
        "get_launch_history": partial(get_launch_history, store),
        "drop_unvouched_usage": store["drop_unvouched_usage"],
        "backfill_interactive_usage": partial(backfill_interactive_usage, store),
        "refresh_interactive_usage_models": partial(refresh_interactive_usage_models, store),
        "backfill_history_models": partial(backfill_history_models, store, base_dir),
        "backfill_history_projects": partial(backfill_history_projects, store, base_dir),
        "update_auth_state": partial(update_auth_state, store),
        "get_status_row": partial(get_status_row, store, base_dir, env, fetch_codex_status),
        "get_status_rows": partial(get_status_rows, store, base_dir, env, fetch_codex_status),
        "quota_freshness_seconds": quota_freshness_seconds(env),
        "format_list_rows": partial(format_list_rows, store),
        "get_session_auth_home": partial(get_session_auth_home, base_dir),
        "get_session_root": partial(get_session_root, base_dir),
        "export_bundle": partial(export_bundle, base_dir, store),
        "import_bundle": partial(import_bundle, base_dir, store),
        "base_dir": base_dir,
        "normalize_provider": _normalize_provider,
    }
