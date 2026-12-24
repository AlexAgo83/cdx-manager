"""History output parity and filesystem work across rows sharing transcripts."""

import builtins
import io
import json
import os
from collections import Counter
from pathlib import Path
from uuid import UUID

from src import history_content, interactive_usage
from src.cli import main
from src.session_service import create_session_service
from src.shared_memory import claude_project_name

START = "2026-01-01T10:00:00Z"
END = "2026-01-01T10:02:00Z"
LATE_END = "2026-01-01T10:04:00Z"
MTIME = 1_767_268_800


def write_jsonl(path, records, *, mtime=MTIME):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def write_history(base, rows):
    write_jsonl(base / "state" / "launch_history.jsonl", rows)


def list_history(service, base):
    stdout = io.StringIO()
    assert main(["history", "--interactive", "--limit", "1000", "--json"],
                {"stdout": stdout, "service": service, "env": {"CDX_HOME": str(base)}}) == 0
    return json.loads(stdout.getvalue())


def make_store(base):
    homes = {name: base / name for name in ("work", "personal", "claude", "agy")}
    providers = {"work": "codex", "personal": "codex", "claude": "claude", "agy": "antigravity"}
    sessions = [{"name": name, "provider": providers[name], "authHome": str(home)} for name, home in homes.items()]
    (base / "sessions.json").write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    project = base / "project"
    first, second, broken, denied, absent = [str(UUID(int=n)) for n in range(1, 6)]

    def codex(path, identifier, cwd, stamp, prompt):
        return write_jsonl(path, [
            {"type": "session_meta", "timestamp": stamp, "payload": {"id": identifier, "cwd": str(cwd)}},
            {"type": "response_item", "payload": {"role": "user", "content": prompt}},
        ])

    root = homes["work"] / "sessions"
    transcript = codex(root / f"rollout-first-{first}.jsonl", first, project, START, "The original prompt")
    duplicate = codex(root / "zz" / f"rollout-copy-{first}.jsonl", first, project, START, "A duplicate rollout")
    newest = codex(root / "zzz" / f"rollout-new-{second}.jsonl", second, project, "2026-01-01T10:03:00Z", "The other prompt")
    truncated = root / f"rollout-truncated-{broken}.jsonl"
    truncated.write_text('{"type": "session_meta", "payload": ', encoding="utf-8")
    unreadable = codex(root / f"rollout-unreadable-{denied}.jsonl", denied, project, START, "Unreadable prompt")
    codex(root / "subagents" / f"rollout-child-{absent}.jsonl", absent, project, LATE_END, "A subagent prompt")
    personal = codex(homes["personal"] / "sessions" / f"rollout-own-{first}.jsonl",
                     first, project, START, "A different profile's prompt")

    projects = homes["claude"] / ".claude" / "projects"
    scoped = projects / claude_project_name(project)
    claude_exact = write_jsonl(projects / f"{first}.jsonl", [{"type": "user", "message": {"content": "Claude exact prompt"}}])
    claude_recent = write_jsonl(scoped / f"{first}.jsonl", [{"type": "user", "message": {"content": "Claude project prompt"}}])
    write_jsonl(scoped / "subagents" / f"{second}.jsonl", [{"type": "user", "message": {"content": "A Claude subagent prompt"}}],
                mtime=MTIME + 2)
    write_jsonl(projects / "other" / "unrelated.jsonl", [{"type": "user", "message": {"content": "An unrelated Claude prompt"}}],
                mtime=MTIME + 1)

    def row(marker, name, **fields):
        return {"marker": marker, "session_name": name, "action": "launch", "status": "exited",
                "started_at": START, "ended_at": END, "cwd": str(project), **fields}

    rows = [
        row("unique", "work"),
        row("ambiguous", "work", ended_at=LATE_END),
        row("duplicate", "work", conversation_id=first),
        row("truncated", "work", conversation_id=broken, first_user_prompt="A saved prompt"),
        row("unreadable", "work", conversation_id=denied, first_user_prompt="Another saved prompt"),
        row("missing", "work", conversation_id=str(UUID(int=6))),
        row("personal", "personal", args=["codex", "resume", first]),
        row("claude-recent", "claude"),
        row("claude-exact", "claude", conversation_id=first),
        row("claude-subagent", "claude", conversation_id=second, provider_transcript_match="recency"),
        row("agy", "agy", provider_transcript_path="unavailable.jsonl", first_user_prompt="An Antigravity prompt"),
        row("removed", "deleted", provider="codex", conversation_id=absent),
    ]
    return homes, rows, {
        "unique": transcript, "ambiguous": newest, "duplicate": transcript, "truncated": truncated,
        "unreadable": unreadable, "personal": personal, "claude-recent": claude_recent, "claude-exact": claude_exact,
        "claude-subagent": scoped / "subagents" / f"{second}.jsonl", "duplicate-file": duplicate,
    }


def unreadable_file(monkeypatch, path):
    original_open = builtins.open

    def selective_open(file, *args, **kwargs):
        if file == str(path):
            raise PermissionError(file)
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", selective_open)


def test_history_index_preserves_json_across_profiles(tmp_path, monkeypatch):
    _, rows, paths = make_store(tmp_path)
    write_history(tmp_path, rows)
    service = create_session_service({"base_dir": str(tmp_path)})
    unreadable_file(monkeypatch, paths["unreadable"])

    with monkeypatch.context() as legacy:
        legacy.setattr(history_content, "enrich_history_rows", lambda entries, get_session: [
            history_content.enrich_history(entry, get_session(entry.get("session_name")) or {}) for entry in entries])
        expected = list_history(service, tmp_path)

    actual = list_history(service, tmp_path)
    assert actual == expected
    assert [row["marker"] for row in actual["history"]] == [row["marker"] for row in reversed(rows)]
    by_marker = {row["marker"]: row for row in actual["history"]}
    for marker, path in paths.items():
        if marker != "duplicate-file":
            assert by_marker[marker]["provider_transcript_path"] == str(path)
    assert by_marker["unique"]["conversation_id"] == rows[2]["conversation_id"]
    assert "conversation_id" not in by_marker["ambiguous"]
    assert by_marker["ambiguous"]["provider_transcript_match"] == "recency"
    assert by_marker["truncated"]["first_user_prompt"] == "A saved prompt"
    assert by_marker["unreadable"]["first_user_prompt"] == "Another saved prompt"
    assert "provider_transcript_path" not in by_marker["missing"]
    assert by_marker["personal"]["first_user_prompt"] == "A different profile's prompt"
    assert by_marker["agy"]["first_user_prompt"] == "An Antigravity prompt"


def test_history_keeps_candidate_bounds(tmp_path, monkeypatch):
    _, rows, paths = make_store(tmp_path)
    write_history(tmp_path, [rows[0], rows[2]])
    monkeypatch.setattr(history_content, "MAX_TRANSCRIPT_CANDIDATES", 1)
    monkeypatch.setattr(interactive_usage, "MAX_TRANSCRIPT_CANDIDATES", 1)
    service = create_session_service({"base_dir": str(tmp_path)})

    exact, ambiguous = list_history(service, tmp_path)["history"]
    assert exact["provider_transcript_path"] == str(paths["duplicate"])
    assert "conversation_id" not in ambiguous
    assert "provider_transcript_path" not in ambiguous


def test_history_transcript_io_does_not_scale_with_row_count(tmp_path, monkeypatch):
    homes, rows, paths = make_store(tmp_path)
    service = create_session_service({"base_dir": str(tmp_path)})
    real_open = builtins.open
    real_walk = os.walk
    real_get_session = service["get_session"]
    opens, walks, lookups = Counter(), Counter(), Counter()

    def count_open(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).suffix == ".jsonl" and Path(file).is_relative_to(tmp_path):
            if Path(file).name != "launch_history.jsonl":
                opens[os.fspath(file), mode] += 1
        return real_open(file, mode, *args, **kwargs)

    def count_walk(root, *args, **kwargs):
        walks[os.fspath(root)] += 1
        return real_walk(root, *args, **kwargs)

    def count_lookup(name):
        lookups[name] += 1
        return real_get_session(name)

    monkeypatch.setattr(builtins, "open", count_open)
    monkeypatch.setattr(os, "walk", count_walk)
    monkeypatch.setitem(service, "get_session", count_lookup)

    def count_io(copies):
        opens.clear()
        walks.clear()
        lookups.clear()
        repeated = [{**row, "marker": f"{row['marker']}-{copy}"} for copy in range(copies) for row in rows]
        write_history(tmp_path, repeated)
        assert len(list_history(service, tmp_path)["history"]) == len(repeated)
        return opens.copy(), walks.copy(), lookups.copy()

    single = count_io(1)
    assert count_io(20) == single
    assert walks == Counter({str(homes["work"] / "sessions"): 1, str(homes["personal"] / "sessions"): 1,
                             str(homes["claude"] / ".claude" / "projects"): 1})
    assert lookups == Counter({"work": 1, "personal": 1, "claude": 1, "agy": 1, "deleted": 1})
    assert opens[str(paths["duplicate"]), "r"] == opens[str(paths["duplicate"]), "rb"] == 1
    assert opens[str(paths["duplicate-file"]), "r"] == 1
    assert opens[str(paths["duplicate-file"]), "rb"] == 0
    assert all(count == 1 for count in opens.values())
