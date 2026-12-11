import json
import os
import sys
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from .errors import CdxError
from .fs_utils import atomic_write
from .run_registry import REGISTRY_LOCK_TIMEOUT_SECONDS, _acquire_posix_lock, _acquire_windows_lock


def _ensure_dir(path):
    Path(path).mkdir(parents=True, exist_ok=True)
    _restrict_dir_permissions(path)


def _restrict_dir_permissions(path):
    if sys.platform == "win32":
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _read_json(file_path, fallback):
    try:
        with open(file_path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return fallback
    except json.JSONDecodeError as error:
        raise CdxError(f"Corrupt JSON file: {file_path}") from error


def _write_json(file_path, value):
    _ensure_dir(os.path.dirname(file_path))
    atomic_write(file_path, json.dumps(value, indent=2) + "\n")


def _fsync_directory(directory):
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _file_lock(lock_path):
    import sys
    _ensure_dir(os.path.dirname(lock_path))
    with open(lock_path, "a", encoding="utf-8") as lock:
        if sys.platform == "win32":
            import msvcrt
            # Bounded wait, not LK_LOCK's ten one-second tries (see run_registry).
            _acquire_windows_lock(lock, REGISTRY_LOCK_TIMEOUT_SECONDS, "session store")
            try:
                yield
            finally:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as error:
                    raise CdxError(f"Failed to unlock session store: {error}") from error
        else:
            try:
                import fcntl
            except ImportError as error:
                raise CdxError("Session store locking requires fcntl on this platform") from error
            _acquire_posix_lock(lock, REGISTRY_LOCK_TIMEOUT_SECONDS, "session store")
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                except OSError as error:
                    raise CdxError(f"Failed to unlock session store: {error}") from error


def create_session_store(base_dir, *, cache_sessions=False):
    store_file = os.path.join(base_dir, "sessions.json")
    lock_file = os.path.join(base_dir, ".sessions.lock")
    state_dir = os.path.join(base_dir, "state")
    launch_history_file = os.path.join(state_dir, "launch_history.jsonl")
    cached_identity = None
    cached_sessions = None

    def _state_file_path(name):
        return os.path.join(state_dir, f"{_encode(name)}.json")

    def _encode(name):
        from urllib.parse import quote
        return quote(name, safe="")

    def _load():
        nonlocal cached_identity, cached_sessions
        if cache_sessions:
            try:
                entry = os.stat(store_file)
            except FileNotFoundError:
                cached_identity = cached_sessions = None
                return []
            identity = (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)
            if identity != cached_identity:
                cached_sessions = _read_json(store_file, {"version": 1, "sessions": []}).get("sessions", [])
                cached_identity = identity
            # Callers can mutate nested session data after releasing the store lock.
            return deepcopy(cached_sessions)
        data = _read_json(store_file, {"version": 1, "sessions": []})
        return data.get("sessions", [])

    def _save(sessions):
        _write_json(store_file, {"version": 1, "sessions": sessions})

    def _read_session_state_unlocked(name):
        return _read_json(_state_file_path(name), None)

    def _write_session_state_unlocked(name, state):
        _write_json(_state_file_path(name), state)

    def _remove_session_state_unlocked(name):
        try:
            os.remove(_state_file_path(name))
        except FileNotFoundError:
            pass

    def _default_state(session):
        return {
            "provider": session["provider"],
            "status": "ready",
            "rehydratedAt": None,
        }

    def list_sessions():
        with _file_lock(lock_file):
            return sorted(_load(), key=lambda session: session.get("name", ""))

    def get_session(name):
        with _file_lock(lock_file):
            for s in _load():
                if s.get("name") == name:
                    return s
        return None

    def add_session(session):
        with _file_lock(lock_file):
            sessions = _load()
            if any(s.get("name") == session["name"] for s in sessions):
                return {"ok": False, "session": None}
            _write_session_state_unlocked(session["name"], _default_state(session))
            sessions.append(session)
            try:
                _save(sessions)
            except Exception:
                _remove_session_state_unlocked(session["name"])
                raise
            return {"ok": True, "session": session}

    def update_session(name, updater):
        with _file_lock(lock_file):
            sessions = _load()
            for i, s in enumerate(sessions):
                if s.get("name") == name:
                    sessions[i] = updater(s)
                    _save(sessions)
                    return sessions[i]
            return None

    def remove_session(name):
        with _file_lock(lock_file):
            sessions = _load()
            for i, s in enumerate(sessions):
                if s.get("name") == name:
                    removed = sessions.pop(i)
                    old_state = _read_session_state_unlocked(name)
                    _remove_session_state_unlocked(name)
                    try:
                        _save(sessions)
                    except Exception:
                        if old_state is not None:
                            _write_session_state_unlocked(name, old_state)
                        raise
                    return removed
            return None

    def rename_session(source_name, dest_name, updater):
        with _file_lock(lock_file):
            sessions = _load()
            source_index = None
            for i, s in enumerate(sessions):
                if s.get("name") == source_name:
                    source_index = i
                elif s.get("name") == dest_name:
                    return {"ok": False, "session": None, "reason": "exists"}
            if source_index is None:
                return {"ok": False, "session": None, "reason": "missing"}

            updated = updater(sessions[source_index])
            source_state_path = _state_file_path(source_name)
            dest_state_path = _state_file_path(dest_name)
            moved_state = False
            try:
                os.replace(source_state_path, dest_state_path)
                moved_state = True
            except FileNotFoundError:
                pass
            sessions[source_index] = updated
            try:
                _save(sessions)
            except Exception:
                if moved_state:
                    os.replace(dest_state_path, source_state_path)
                raise
            return {"ok": True, "session": updated, "reason": None}

    def replace_session(name, session):
        with _file_lock(lock_file):
            sessions = _load()
            old_state = _read_session_state_unlocked(name)
            old_session = None
            replaced = False
            for i, existing in enumerate(sessions):
                if existing.get("name") == name:
                    old_session = existing
                    sessions[i] = session
                    replaced = True
                    break
            if not replaced:
                sessions.append(session)
            _write_session_state_unlocked(session["name"], _default_state(session))
            try:
                _save(sessions)
            except Exception:
                if old_state is None:
                    _remove_session_state_unlocked(session["name"])
                else:
                    _write_session_state_unlocked(session["name"], old_state)
                if old_session is not None:
                    for i, existing in enumerate(sessions):
                        if existing.get("name") == name:
                            sessions[i] = old_session
                            break
                raise
            return {"ok": True, "session": session, "replaced": replaced}

    def read_session_state(name):
        with _file_lock(lock_file):
            return _read_session_state_unlocked(name)

    def write_session_state(name, state):
        with _file_lock(lock_file):
            _write_session_state_unlocked(name, state)

    def update_session_state(name, updater):
        # Read-modify-write under one lock; separate read/write calls let a
        # concurrent writer's update be clobbered between the two.
        with _file_lock(lock_file):
            state = _read_session_state_unlocked(name)
            updated = updater(state)
            if updated is not None:
                _write_session_state_unlocked(name, updated)
            return updated

    def append_launch_history(entry):
        with _file_lock(lock_file):
            _ensure_dir(state_dir)
            if entry.get("run_id") and entry.get("action") in ("launch", "resume"):
                try:
                    with open(launch_history_file, encoding="utf-8") as handle:
                        lines = handle.readlines()
                except FileNotFoundError:
                    lines = []
                for index, line in enumerate(lines):
                    try:
                        previous = json.loads(line)
                    except ValueError:
                        continue
                    if (previous.get("run_id") == entry["run_id"]
                            and previous.get("session_name") == entry.get("session_name")
                            and previous.get("action") in ("launch", "resume")):
                        lines[index] = json.dumps({**previous, **entry}, separators=(",", ":")) + "\n"
                        atomic_write(launch_history_file, "".join(lines))
                        _fsync_directory(state_dir)
                        return
            with open(launch_history_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, separators=(",", ":")))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            _fsync_directory(state_dir)

    def drop_unvouched_usage(dry_run=True):
        """Strip usage from launch-history records written before the definition.

        Those records are not imprecise, they are fictitious: the reader picked
        whichever transcript had the newest mtime and re-read all of it on
        every launch, so one session reported 206.6M cached tokens for a period
        in which its own conversation consumed 33,608.

        They cannot be recomputed -- a run's true usage is the increment its
        transcript gained while it ran, and nothing recorded the transcript's
        state at that moment. So the figures go and everything else stays: a
        run that happened still happened, with its duration, status and time.

        The discriminator is the absence of `cache_creation_tokens`, which
        `normalize_usage` always emits and nothing before it did. Not the
        absence of `usage_cumulative`: headless runs legitimately have none,
        and keying on it would drop correct records.
        """
        with _file_lock(lock_file):
            try:
                with open(launch_history_file, encoding="utf-8") as handle:
                    lines = handle.readlines()
            except FileNotFoundError:
                return {"scanned": 0, "dropped": 0, "dry_run": dry_run}
            scanned = dropped = 0
            rewritten = []
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except ValueError:
                    # Unreadable lines are left exactly as they are: this
                    # removes figures, it does not tidy the file.
                    rewritten.append(line)
                    continue
                scanned += 1
                usage = entry.get("usage")
                if isinstance(usage, dict) and "cache_creation_tokens" not in usage:
                    dropped += 1
                    entry.pop("usage", None)
                    entry.pop("usage_cumulative", None)
                    entry["usage_dropped_reason"] = "recorded_before_field_definition"
                    line = json.dumps(entry, separators=(",", ":")) + "\n"
                rewritten.append(line)
            if not dry_run and dropped:
                _ensure_dir(state_dir)
                atomic_write(launch_history_file, "".join(rewritten))
                _fsync_directory(state_dir)
            return {"scanned": scanned, "dropped": dropped, "dry_run": dry_run}

    def backfill_launch_usage(updates, dry_run=True):
        """Apply pre-validated usage updates to otherwise empty history rows."""
        with _file_lock(lock_file):
            try:
                with open(launch_history_file, encoding="utf-8") as handle:
                    lines = handle.readlines()
            except FileNotFoundError:
                return {"scanned": 0, "backfilled": 0, "dry_run": dry_run}
            scanned = backfilled = 0
            rewritten = []
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except ValueError:
                    rewritten.append(line)
                    continue
                scanned += 1
                update = updates.get((entry.get("session_name"), entry.get("started_at")))
                if update and (not entry.get("usage") or str(entry.get("usage_model") or "").startswith("<")):
                    entry.update(update)
                    line = json.dumps(entry, separators=(",", ":")) + "\n"
                    backfilled += 1
                rewritten.append(line)
            if not dry_run and backfilled:
                atomic_write(launch_history_file, "".join(rewritten))
                _fsync_directory(state_dir)
            return {"scanned": scanned, "backfilled": backfilled, "dry_run": dry_run}

    def backfill_launch_models(resolve, dry_run=True):
        """Correct only missing models, under the history lock, with a backup."""
        import uuid

        from .history_models import EVIDENCE_KINDS, missing_model

        result = {"dry_run": dry_run, "scanned": 0, "candidates": 0,
                  "recoverable": dict.fromkeys(EVIDENCE_KINDS, 0), "still_unknown": 0,
                  "backfilled": 0, "backup_path": None, "unknown_reasons": {}, "samples": []}
        with _file_lock(lock_file):
            try:
                with open(launch_history_file, "rb") as handle:
                    original = handle.read()
            except FileNotFoundError:
                return result
            rewritten = []
            for line in original.splitlines(keepends=True):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    rewritten.append(line)
                    continue
                if not isinstance(entry, dict):
                    rewritten.append(line)
                    continue
                result["scanned"] += 1
                if entry.get("usage") and missing_model(entry.get("usage_model")):
                    result["candidates"] += 1
                    model, kind, reason = resolve(entry)
                    if model:
                        result["recoverable"][kind] += 1
                        entry["usage_model"] = model
                        entry["usage_model_backfilled_reason"] = kind
                        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
                    else:
                        result["still_unknown"] += 1
                        reasons = result["unknown_reasons"]
                        reasons[reason] = reasons.get(reason, 0) + 1
                    if len(result["samples"]) < 20:
                        result["samples"].append({"session_name": entry.get("session_name"),
                                                  "run_id": entry.get("run_id"), "started_at": entry.get("started_at"),
                                                  "model": model, "evidence": kind, "reason": reason})
                rewritten.append(line)
            recovered = sum(result["recoverable"].values())
            if not dry_run and recovered:
                backup = f"{launch_history_file}.models-{uuid.uuid4().hex}.bak"
                atomic_write(backup, original)
                atomic_write(launch_history_file, b"".join(rewritten))
                result["backup_path"] = backup
                result["backfilled"] = recovered
            return result

    def backfill_launch_projects(mapping, reports, dry_run=True):
        """Plan and atomically apply evidence-only attribution under the history lock."""
        import uuid

        from .project_identity import recorded_project

        result = {"dry_run": dry_run, "recovered": 0, "unchanged": 0, "unresolved": 0,
                  "conflicting": 0, "applied": 0, "backup_path": None}
        with _file_lock(lock_file):
            try:
                with open(launch_history_file, "rb") as handle:
                    original = handle.read()
            except FileNotFoundError:
                original = b""
            lines = original.splitlines(keepends=True)
            entries = []
            for line in lines:
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    entry = None
                entries.append(entry if isinstance(entry, dict) else None)
            run_ids = {entry.get("run_id") for entry in entries if entry and isinstance(entry.get("run_id"), str)}
            missing = set(mapping) - run_ids
            if missing:
                raise CdxError(f"Project mapping references unknown exact run ids: {', '.join(sorted(missing))}")
            evidence = {}
            for record in [*reports, *[entry for entry in entries if entry]]:
                run_id = record.get("run_id")
                project = recorded_project(record)
                if isinstance(run_id, str) and project:
                    evidence.setdefault(run_id, set()).add(project)
            for run_id, project in mapping.items():
                evidence.setdefault(run_id, set()).add(project)
            rewritten = []
            for line, entry in zip(lines, entries):
                if entry is not None:
                    run_id = entry.get("run_id")
                    candidates = evidence.get(run_id, set()) if isinstance(run_id, str) else set()
                    known = recorded_project(entry)
                    if len(candidates) > 1:
                        result["conflicting"] += 1
                    elif known:
                        result["unchanged"] += 1
                    elif candidates:
                        result["recovered"] += 1
                        entry.update(project=next(iter(candidates)),
                                     project_source="operator_mapping" if run_id in mapping else "run_report")
                        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
                    else:
                        result["unresolved"] += 1
                rewritten.append(line)
            # A conflicting batch is entirely read-only, including otherwise valid rows.
            if not dry_run and result["recovered"] and not result["conflicting"]:
                backup = f"{launch_history_file}.projects-{uuid.uuid4().hex}.bak"
                atomic_write(backup, original)
                atomic_write(launch_history_file, b"".join(rewritten))
                _fsync_directory(state_dir)
                result.update(backup_path=backup, applied=result["recovered"])
            return result

    def list_launch_history(session_name=None, limit=20):
        with _file_lock(lock_file):
            try:
                with open(launch_history_file, encoding="utf-8") as handle:
                    lines = handle.readlines()
            except FileNotFoundError:
                return []
            entries = []
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if session_name and entry.get("session_name") != session_name:
                    continue
                entries.append(entry)
                if limit and len(entries) >= limit:
                    break
            return entries

    return {
        "list_sessions": list_sessions,
        "get_session": get_session,
        "add_session": add_session,
        "update_session": update_session,
        "remove_session": remove_session,
        "rename_session": rename_session,
        "replace_session": replace_session,
        "read_session_state": read_session_state,
        "write_session_state": write_session_state,
        "update_session_state": update_session_state,
        "append_launch_history": append_launch_history,
        "drop_unvouched_usage": drop_unvouched_usage,
        "backfill_launch_usage": backfill_launch_usage,
        "backfill_launch_models": backfill_launch_models,
        "backfill_launch_projects": backfill_launch_projects,
        "list_launch_history": list_launch_history,
    }
