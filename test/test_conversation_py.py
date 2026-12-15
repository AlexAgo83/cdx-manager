"""Provider fixtures and incremental conversation reader contracts."""

import base64
import hashlib
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from src import conversation
from src.conversation import MAX_BACKGROUND_TASK_BYTES, MAX_CURSOR_NAMES_BYTES, MAX_LINE_BYTES, read_background_tasks, read_conversation
from src.errors import CdxError

FIXTURES = Path(__file__).parent / "fixtures" / "conversation"
CONVERSATION = "11111111-1111-4111-8111-111111111111"


HARNESS_EXPECTED = [
    [], [], [], [], [], [], [], [], [],
    ["Please check the parser."], ["Please inspect this image."], [""], [""],
    ["Please explain '<task-notification>' in this normal sentence."],
    ["The user sent a new message while you were working:\nThis is my example without a closing wrapper."],
    ["Please quote this line:\nThe user sent a new message while you were working:\n\nExample\n\n"
     "This is how Claude Code surfaces messages the user sends mid-turn so you can respond without losing your place. "
     "Address the message above as you continue this turn."],
    ["<task-notification>Example</task-notification> is markup I want explained."],
    ["Keep my actual message."], ["First paragraph.", "Second paragraph."],
    ["<task-notification>First</task-notification> is followed by <task-notification>Second</task-notification>"],
    [], [""], [""],
]


@pytest.mark.parametrize("index, expected", list(enumerate(HARNESS_EXPECTED)), ids=[
    "background-task", "monitor", "stdout", "stderr", "command-blocks", "command-message", "command-args",
    "reminder", "multiple-blocks", "mid-turn-text", "mid-turn-text-image", "mid-turn-image", "normal-image",
    "quoted-tag", "incomplete-wrapper", "quoted-wrapper", "markup-with-prose", "reminder-with-user-text",
    "mid-turn-split-text", "prose-between-tags",
    "mid-turn-empty", "mid-turn-image-single-text", "reminder-with-image",
])
def test_claude_harness_records(tmp_path, index, expected):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text((FIXTURES / "claude-harness.jsonl").read_text().splitlines()[index] + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [e["text"] for e in page["entries"] if e["role"] == "user"] == expected
    assert all(e["at"] == "2026-11-04T10:00:00Z" for e in page["entries"])
    events = [entry for entry in page["entries"] if entry["role"] != "user"]
    assert [(entry["kind"], entry["state"]) for entry in events] == ([("task_event", "completed")] if index == 0 else [])
    assert "ZmFrZS1pbWFnZQ==" not in json.dumps(page)


def test_claude_harness_paging(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes((FIXTURES / "claude-harness.jsonl").read_bytes())
    transcript = ("claude", tmp_path, path)
    whole = read(transcript)["entries"]
    assert [e["text"] for e in whole if e["role"] == "user"] == [text for texts in HARNESS_EXPECTED for text in texts]
    cursor, forward = None, []
    while True:
        page = read(transcript, cursor=cursor, limit=1)
        forward.extend(page["entries"])
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert forward == whole
    assert read(transcript, cursor=cursor)["entries"] == []
    page = read(transcript, tail=1)
    backward = page["entries"]
    while page["before_cursor"]:
        page = read(transcript, before=page["before_cursor"], limit=1)
        backward = page["entries"] + backward
    assert backward == whole


@pytest.fixture(params=["codex", "claude", "antigravity"])
def transcript(request, tmp_path):
    provider = request.param
    if provider == "codex":
        path = tmp_path / "sessions" / "2026" / f"rollout-2026-11-03-{CONVERSATION}.jsonl"
    else:
        path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes((FIXTURES / f"{provider}.jsonl").read_bytes())
    return provider, tmp_path, path


def read(transcript, **kwargs):
    provider, home, _ = transcript
    return read_conversation(provider, str(home), conversation_id=CONVERSATION, **kwargs)


def test_background_tasks_read_at_most_the_scan_budget(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    fixture = (FIXTURES / "claude-background-tasks.jsonl").read_bytes()
    compacted, recent = fixture.splitlines(keepends=True)[1:3]
    with path.open("wb") as handle:
        handle.write(fixture)
        handle.write(b" " * MAX_BACKGROUND_TASK_BYTES + b"\n")
        handle.write(recent)

    with path.open("rb") as handle, patch("src.conversation.open", return_value=handle):
        with patch.object(handle, "read", wraps=handle.read) as read_bytes:
            assert read_background_tasks("claude", tmp_path, CONVERSATION) == []
            assert sum(call.args[0] for call in read_bytes.call_args_list) == MAX_BACKGROUND_TASK_BYTES

    path.write_bytes(fixture + b" " * MAX_LINE_BYTES + b"\n" + compacted + recent)
    with path.open("rb") as handle, patch("src.conversation.open", return_value=handle):
        with patch.object(handle, "read", wraps=handle.read) as read_bytes:
            assert read_background_tasks("claude", tmp_path, CONVERSATION) == []
            assert read_bytes.call_count == 1


@pytest.fixture
def background_cache(tmp_path):
    profile, state_home = tmp_path / "profile", tmp_path / "cdx"
    path = profile / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.touch()
    return ("claude", profile, path), state_home


def _append_transcript(path, *records):
    with path.open("ab") as handle:
        for record in records:
            handle.write(record if isinstance(record, bytes) else json.dumps(record).encode() + b"\n")


def _compare_background_pages(background_cache):
    transcript, state_home = background_cache
    expected = read(transcript, tail=1)
    cached = read(transcript, tail=1, base_dir=state_home)
    assert cached == expected
    return cached


def _cache_file(state_home):
    path, = (state_home / "state" / "conversation-cache").iterdir()
    return path


def _permission_mode(mode):
    return {"type": "permission-mode", "permissionMode": mode}


def _pr_link(number, url_number=None):
    return {"type": "pr-link", "prNumber": number, "prUrl": f"https://github.com/example/project/pull/{url_number or number}"}


def test_background_cache_merges_appends(background_cache):
    (_, _, path), state_home = background_cache
    _, _, _, launch, alias, *_ = (FIXTURES / "claude-background-tasks.jsonl").read_bytes().splitlines(keepends=True)
    todo = {"type": "attachment", "attachment": {"type": "task_status", "status": "in_progress", "description": "Review the build"}}
    _append_transcript(path, launch, alias, todo, _permission_mode("plan"), _pr_link(1))
    started = _compare_background_pages(background_cache)
    assert started["current_todo"] == "Review the build"
    assert {task["state"] for task in started["background_tasks"]} == {"running"}
    cache_file = _cache_file(state_home)
    if os.name != "nt":
        assert stat.S_IMODE(cache_file.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600

    todo["attachment"]["description"] = "Review the docs"
    _append_transcript(path, todo, _permission_mode("default"), _pr_link(2))
    running = _compare_background_pages(background_cache)
    assert running["background_tasks"] == started["background_tasks"]
    assert running["current_todo"] == "Review the docs"
    assert running["permission_mode"] == "default"
    assert [link["number"] for link in running["pr_links"]] == [2, 1]

    notice = "<task-notification><task-id>wf01</task-id><status>completed</status></task-notification>"
    ended_at = "2026-11-04T10:08:00Z"
    end = json.dumps({**_message_record("claude", "user", notice), "timestamp": ended_at}).encode()
    _append_transcript(path, end)
    assert _compare_background_pages(background_cache)["background_tasks"] == running["background_tasks"]
    todo["attachment"]["status"] = "completed"
    _append_transcript(path, b"\n", todo, _pr_link(3, url_number=1))
    ended = _compare_background_pages(background_cache)
    assert ended["background_tasks"][-1] == {**running["background_tasks"][-1], "state": "completed", "ended_at": ended_at}
    assert "current_todo" not in ended
    assert [link["number"] for link in ended["pr_links"]] == [3, 2]
    assert _compare_background_pages(background_cache) == ended


@pytest.mark.parametrize("change", ["shrink", "replace", "corrupt", "compact"])
def test_background_cache_rebuilds(background_cache, change):
    (_, _, path), state_home = background_cache
    launch, compact, *_ = (FIXTURES / "claude-background-tasks.jsonl").read_bytes().splitlines(keepends=True)
    _append_transcript(path, launch, _permission_mode("plan"), _pr_link(1))
    assert _compare_background_pages(background_cache)["background_tasks"]
    if change == "shrink":
        path.write_bytes(b"")
    elif change == "replace":
        # A larger replacement would look like an append without the inode check.
        replacement = path.with_suffix(".new")
        replacement.write_bytes(b"\n" * path.stat().st_size)
        _append_transcript(replacement, _permission_mode("default"))
        replacement.replace(path)
    elif change == "corrupt":
        cache_file = _cache_file(state_home)
        cache_file.write_bytes(cache_file.read_bytes()[:-1])
    else:
        _append_transcript(path, compact)

    with patch.object(conversation, "_scan_background_state", wraps=conversation._scan_background_state) as scan:
        cached = read(background_cache[0], tail=1, base_dir=state_home)
        scans = [call.kwargs for call in scan.call_args_list if call.args[3]]
        assert scans[-1] == {}
        if change == "compact":
            assert scans[0]["offset"] > 0
    assert cached == read(background_cache[0], tail=1)
    assert bool(cached["background_tasks"]) == (change == "corrupt")
    if change == "compact":
        assert cached["permission_mode"] == "plan"
        assert cached["pr_links"][0]["number"] == 1


def test_background_cache_expires_evidence_at_scan_floor(background_cache, monkeypatch):
    (_, _, path), _ = background_cache
    launch = (FIXTURES / "claude-background-tasks.jsonl").read_bytes().splitlines(keepends=True)[0]
    _append_transcript(path, b"\n", launch)
    mode_start = path.stat().st_size
    _append_transcript(path, _permission_mode("plan"))
    link_start = path.stat().st_size
    _append_transcript(path, _pr_link(1))
    monkeypatch.setattr(conversation, "MAX_BACKGROUND_TASK_BYTES", path.stat().st_size)
    assert _compare_background_pages(background_cache)["background_tasks"]
    _append_transcript(path, b"\n")
    assert _compare_background_pages(background_cache)["background_tasks"] == []
    _append_transcript(path, b"\n" * (mode_start - 1))
    page = _compare_background_pages(background_cache)
    assert "permission_mode" not in page
    assert "pr_links" in page
    _append_transcript(path, b"\n" * (link_start - mode_start))
    page = _compare_background_pages(background_cache)
    assert "pr_links" not in page


def test_background_cache_reads_only_appended_bytes(background_cache):
    (_, _, path), state_home = background_cache
    line = json.dumps(_message_record("claude", "assistant", "Synthetic history " * 64)).encode() + b"\n"
    path.write_bytes(line * (15_000_000 // len(line)))
    _append_transcript(path, _permission_mode("plan"))
    cache_path = state_home / "state" / "conversation-cache" / "snapshot.v1"

    def snapshot(handle):
        state = {}
        conversation._cached_background_tasks(handle, os.fstat(handle.fileno()), "claude", state, cache_path, "synthetic")
        return state

    with path.open("rb") as handle, patch.object(handle, "read", wraps=handle.read) as reads:
        assert snapshot(handle) == {"permission_mode": "plan"}
        assert sum(call.args[0] for call in reads.call_args_list) == MAX_BACKGROUND_TASK_BYTES

    _append_transcript(path, line)
    with path.open("rb") as handle, patch.object(handle, "read", wraps=handle.read) as reads:
        assert snapshot(handle) == {"permission_mode": "plan"}
        reads.assert_called_once_with(len(line))
        reads.reset_mock()
        assert snapshot(handle) == {"permission_mode": "plan"}
        reads.assert_not_called()


@pytest.fixture
def codex_error_transcript(tmp_path):
    path = tmp_path / "sessions" / "2026" / f"rollout-2026-12-06-{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes((FIXTURES / "codex-turn-error.jsonl").read_bytes())
    return "codex", tmp_path, path


def test_codex_failed_task_complete_is_a_dated_error(codex_error_transcript):
    for options in ({}, {"tail": 2}):
        error, end = read(codex_error_transcript, **options)["entries"]
        assert error == {
            "role": "error",
            "text": "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                    "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 5:30 PM.",
            "tool_name": None,
            "tool_summary": None,
            "at": "2026-12-06T12:35:35.031Z",
            "id": error["id"],
        }
        assert error["id"]
        assert (end["kind"], end["duration_ms"], end["at"]) == ("turn_end", 1297752, error["at"])
        assert "running_tasks" not in end


@pytest.mark.parametrize("with_duration", [True, False])
def test_codex_normal_task_complete_uses_recorded_duration(codex_error_transcript, with_duration):
    path = codex_error_transcript[2]
    record = json.loads(path.read_bytes())
    del record["payload"]["error"]
    record["payload"]["last_agent_message"] = "Done."
    if not with_duration:
        del record["payload"]["duration_ms"]
    path.write_text(json.dumps(record) + "\n")
    page = read(codex_error_transcript)
    assert [(e["kind"], e["duration_ms"]) for e in page["entries"]] == ([("turn_end", 1297752)] if with_duration else [])
    assert not {"current_todo", "permission_mode", "pr_links"}.intersection(page)


@pytest.mark.parametrize("kind", ["error", "stream_error"])
def test_codex_error_and_completion_are_deduplicated_across_pages(codex_error_transcript, kind):
    path = codex_error_transcript[2]
    completion = path.read_bytes()
    message = json.loads(completion)["payload"]["error"]["message"]
    at = "2026-12-06T12:35:34Z"
    event = {"timestamp": at, "type": "event_msg", "payload": {"type": kind, "message": message}}
    path.write_bytes(json.dumps(event).encode() + b"\n")
    first = read(codex_error_transcript)
    assert [(entry["role"], entry["text"], entry["at"]) for entry in first["entries"]] == [("error", message, at)]

    with path.open("ab") as handle:
        handle.write(completion)
    resumed = read(codex_error_transcript, cursor=first["next_cursor"])
    end, = resumed["entries"]
    assert end["kind"] == "turn_end"
    assert not resumed["has_more"]
    assert read(codex_error_transcript, tail=2)["entries"] == [*first["entries"], end]

    with path.open("ab") as handle:
        handle.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}).encode() + b"\n")
        handle.write(json.dumps({**event, "timestamp": "2026-12-06T12:40:00Z"}).encode() + b"\n")
    recent = read(codex_error_transcript, tail=1)
    later, = recent["entries"]
    assert later["at"] == "2026-12-06T12:40:00Z"
    assert read(codex_error_transcript, before=recent["before_cursor"], limit=2)["entries"] == [*first["entries"], end]
    assert read(codex_error_transcript)["entries"] == [*first["entries"], end, later]


def test_fixture_and_cursor_resume(transcript):
    whole = read(transcript)
    assert whole["status"] == "ok"
    assert [e["role"] for e in whole["entries"]] == ["user", "tool", "tool", "assistant", "assistant"]
    assert whole["entries"][0]["text"] == "Hello café"
    assert whole["entries"][0]["at"] == "2026-11-03T10:00:00Z"
    assert whole["entries"][1]["tool_name"] == whole["entries"][2]["tool_name"]
    assert "private" not in json.dumps(whole)
    entries, cursor = [], None
    for _ in range(5):
        page = read(transcript, cursor=cursor, limit=1)
        entries.extend(page["entries"])
        cursor = page["next_cursor"]
    assert entries == whole["entries"]
    assert read(transcript, cursor=cursor)["entries"] == []
    assert set(entries[0]) == {"role", "text", "tool_name", "tool_summary", "at", "id"}


def test_append_partial_line_and_skip_malformed_records(transcript):
    cursor = read(transcript)["next_cursor"]
    provider, _, path = transcript
    message = {"role": "assistant", "content": "Live response"}
    record = {"type": "response_item", "payload": {"type": "message", **message}} if provider == "codex" else {"type": "assistant", "message": message}
    with path.open("ab") as handle:
        handle.write(b'not json\n[]\n' + json.dumps(record).encode())
    partial = read(transcript, cursor=cursor)
    assert partial["entries"] == []
    assert partial["has_more"]
    with path.open("ab") as handle:
        handle.write(b'\n')
    page = read(transcript, cursor=partial["next_cursor"])
    assert [e["text"] for e in page["entries"]] == ["Live response"]
    assert not page["has_more"]


def test_cursor_rejects_truncation_replacement_and_invalid_input(transcript):
    cursor = read(transcript)["next_cursor"]
    for invalid in ("bad", "W10=", base64.urlsafe_b64encode(b'null').decode()):
        assert read(transcript, cursor=invalid)["status"] == "reset_required"
    _, _, path = transcript
    original = path.read_bytes()
    path.write_bytes(b"")
    assert read(transcript, cursor=cursor)["status"] == "reset_required"
    path.unlink()
    path.write_bytes(original)
    # File replacement is detected even when its contents have the same size.
    # Some filesystems reuse an inode immediately, so replace a still-live file.
    cursor = read(transcript)["next_cursor"]
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(original)
    replacement.replace(path)
    assert read(transcript, cursor=cursor)["status"] == "reset_required"


def test_reader_seeks_instead_of_replaying_history(transcript):
    cursor = read(transcript)["next_cursor"]
    _, _, path = transcript
    opened = []

    real_open = open

    class Wrapper:
        def __enter__(self):
            self.handle = real_open(path, "rb")
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, key):
            return getattr(self.handle, key)

        def readline(self, size):
            opened.append(self.handle.tell())
            return self.handle.readline(size)

    with patch("src.conversation.open", return_value=Wrapper()):
        assert read(transcript, cursor=cursor)["entries"] == []
    assert opened == [path.stat().st_size]


def test_unavailable_and_ollama_fixture(tmp_path):
    for provider in ("codex", "claude", "antigravity"):
        assert read_conversation(provider, str(tmp_path))["status"] == "unavailable"
    for cursor in (None, "unused"):
        page = read_conversation("ollama", str(tmp_path), terminal_transcript=str(FIXTURES / "ollama.log"), cursor=cursor)
        assert page["status"] == "unsupported"
        assert page["entries"] == []
    assert read_conversation("ollama")["status"] == "unsupported"
    assert read_conversation("unknown")["status"] == "unsupported"


def test_exact_conversation_does_not_read_another_file(transcript):
    provider, home, _ = transcript
    assert read_conversation(provider, str(home), conversation_id="missing")["status"] == "unavailable"
    assert read_conversation(provider, str(home))["reason"] == "no_conversation_yet"


@pytest.mark.parametrize("limit", [0, -1, 1001, "2", True])
def test_invalid_limit(limit):
    with pytest.raises(CdxError):
        read_conversation("codex", limit=limit)


def test_redaction(transcript):
    provider, _, path = transcript
    text = 'api_key="fake-value-for-testing" Bearer fake-bearer-value'
    message = {"role": "user", "content": text}
    record = {"type": "response_item", "payload": {"type": "message", **message}} if provider == "codex" else {"type": "user", "message": message}
    path.write_text(json.dumps(record) + "\n")
    page = read(transcript)
    assert "fake-value" not in json.dumps(page)
    assert "fake-bearer" not in json.dumps(page)
    assert "[REDACTED]" in page["entries"][0]["text"]


def test_vault_reference_by_name_is_kept_and_values_are_still_hidden(transcript):
    provider, _, path = transcript
    text = "[secret: SUNO_API] secret: fake-value-for-testing"
    message = {"role": "user", "content": text}
    record = {"type": "response_item", "payload": {"type": "message", **message}} if provider == "codex" else {"type": "user", "message": message}
    path.write_text(json.dumps(record) + "\n")
    entry = read(transcript)["entries"][0]["text"]
    assert entry.startswith("[secret: SUNO_API]")
    assert "fake-value" not in entry


def _message_record(provider, role, text):
    message = {"role": role, "content": text}
    return {"type": "response_item", "payload": message} if provider == "codex" else {"type": role, "message": message}


def _append_oversized_record(path, provider, complete=True):
    field = "payload" if provider == "codex" else "message"
    with path.open("ab") as handle:
        kind = 'response_item' if provider == 'codex' else 'user'
        handle.write((' {"type": "' + kind + '", "' + field + '": {"role": "user", "content": [{"type": "image", "source": "').encode())
        for _ in range(20):
            handle.write(b"x" * (1024 * 1024))
        if complete:
            handle.write(b'"}]}}\n')


def test_oversized_middle_record_and_cursor_before_it(transcript):
    provider, _, path = transcript
    path.write_text(json.dumps(_message_record(provider, "assistant", "Before")) + "\n")
    before = read(transcript, limit=1)
    _append_oversized_record(path, provider)
    with path.open("ab") as handle:
        handle.write((json.dumps(_message_record(provider, "assistant", "After")) + "\n").encode())

    real_open = open
    sizes = []

    class BoundedReader:
        def __enter__(self):
            self.handle = real_open(path, "rb")
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, key):
            return getattr(self.handle, key)

        def readline(self, size=-1):
            assert 0 < size <= MAX_LINE_BYTES + 1
            sizes.append(size)
            return self.handle.readline(size)

        def read(self, size=-1):
            assert 0 < size <= MAX_LINE_BYTES + 1
            return self.handle.read(size)

    with patch("src.conversation.open", return_value=BoundedReader()):
        middle = read(transcript, cursor=before["next_cursor"])
    assert len(sizes) > 20
    assert middle["status"] == "ok"
    assert middle["has_more"]
    skipped = middle["entries"][0]
    assert skipped["role"] == "user"
    assert skipped["text"] == "[élément trop volumineux ignoré]"
    assert len(json.dumps(middle)) < 4096
    assert json.loads(base64.urlsafe_b64decode(middle["next_cursor"]))["offset"] > 20 * 1024 * 1024
    assert read(transcript)["entries"] == before["entries"] + [skipped]
    after = read(transcript, cursor=middle["next_cursor"])
    assert [e["text"] for e in after["entries"]] == ["After"]
    assert not after["has_more"]


def test_oversized_incomplete_final_record_is_retried(transcript):
    provider, _, path = transcript
    cursor = read(transcript)["next_cursor"]
    _append_oversized_record(path, provider, complete=False)
    for _ in range(2):
        page = read(transcript, cursor=cursor)
        assert page["status"] == "ok"
        assert page["entries"] == []
        assert page["has_more"]
        assert page["next_cursor"] == cursor
    with path.open("ab") as handle:
        handle.write(b'"}]}}\n')
    page = read(transcript, cursor=page["next_cursor"])
    assert [e["text"] for e in page["entries"]] == ["[élément trop volumineux ignoré]"]
    assert not page["has_more"]
    assert read(transcript, cursor=page["next_cursor"])["entries"] == []


@pytest.mark.parametrize("prefix,role", [
    (b'{"type":"assistant","message":{"role":"assistant","content":"', "assistant"),
    (b'{"type":"user","message":{"content":"', "user"),
    (b'{"type":"assistant","message":{"content":"role: user ', "assistant"),
    (b'{"type":"assistant","metadata":{"role":"user"},"message":{"content":"', "assistant"),
    (b'{"type":"unknown","message":{"content":"', None),
    (b'{"type":"user","message":{"role":"system","content":"', "tool"),
    (b'{"message":{"role":"user","content":"', None),
    (b'{"type":"api-request-blob","message":{"role":"user","content":"', None),
    (b'{"type":"user","message":"', None),
    (b'{"type":"user","content":"', None),
])
def test_oversized_role_uses_only_structural_metadata(tmp_path, prefix, role):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(prefix + b"x" * MAX_LINE_BYTES + b'"}}\n')
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    if role is None:
        assert page["entries"] == []
    else:
        assert page["entries"][0]["role"] == role


def test_legacy_cursor_names_are_accepted_and_bounded(transcript):
    state = json.loads(base64.urlsafe_b64decode(read(transcript)["next_cursor"]))
    state["names"] = {hashlib.sha256(str(i).encode()).hexdigest(): "tool_" + "x" * 95 for i in range(100)}
    cursor = base64.urlsafe_b64encode(json.dumps(state).encode()).decode()
    page = read(transcript, cursor=cursor)
    assert page["status"] == "ok"
    assert len(page["next_cursor"]) < 4096
    compacted = json.loads(base64.urlsafe_b64decode(page["next_cursor"]))
    assert compacted["v"] == 1
    assert len(json.dumps(compacted["names"], separators=(",", ":")).encode()) <= MAX_CURSOR_NAMES_BYTES
    assert list(compacted["names"].items()) == list(state["names"].items())[-len(compacted["names"]):]
    assert read(transcript, cursor=page["next_cursor"])["status"] == "ok"


def test_cursor_cannot_echo_arbitrary_metadata(transcript):
    state = json.loads(base64.urlsafe_b64decode(read(transcript)["next_cursor"]))
    state["names"] = {"bad": "fake-sensitive-content"}
    cursor = base64.urlsafe_b64encode(json.dumps(state).encode()).decode()
    page = read(transcript, cursor=cursor)
    assert page["status"] == "reset_required"
    assert page["next_cursor"] is None


def test_unreadable_file(transcript):
    with patch("src.conversation.open", side_effect=PermissionError):
        assert read(transcript)["reason"] == "transcript_unreadable"


def test_codex_builtin_tools_and_event_duplicates(tmp_path):
    path = tmp_path / "sessions" / f"rollout-test-{CONVERSATION}.jsonl"
    path.parent.mkdir()
    records = [
        {"type": "response_item", "payload": {"type": "web_search_call", "action": {"query": "private query"}}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "duplicate"}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": "private reasoning"}},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    page = read_conversation("codex", str(tmp_path), conversation_id=CONVERSATION)
    assert len(page["entries"]) == 1
    assert page["entries"][0]["tool_name"] == "web_search"
    assert "private" not in json.dumps(page)


def test_tail_matches_forward_normalization_and_before_blocks(transcript):
    expected = read(transcript)["entries"]
    page = read(transcript, tail=1)
    collected = page["entries"]
    assert collected == expected[-1:]
    while page["before_cursor"]:
        page = read(transcript, before=page["before_cursor"], limit=1)
        assert page["status"] == "ok"
        collected = page["entries"] + collected
    assert collected == expected
    assert read(transcript, tail=1000)["entries"] == expected
    assert read(transcript, tail=1000)["before_cursor"] is None


@pytest.mark.parametrize("fixture_name", [
    "claude-background-tasks", "claude-terminal-events", "codex-background-tasks", "codex-turn-error",
])
def test_reverse_pages_match_full_read_across_block_boundaries(tmp_path, monkeypatch, fixture_name):
    provider = fixture_name.split("-", 1)[0]
    directory = "sessions" if provider == "codex" else ".claude/projects/example"
    filename = f"rollout-2026-12-10-{CONVERSATION}.jsonl" if provider == "codex" else f"{CONVERSATION}.jsonl"
    path = tmp_path / directory / filename
    path.parent.mkdir(parents=True)
    partial = json.dumps(_message_record(provider, "assistant", "Still writing café"), ensure_ascii=False).encode()
    path.write_bytes((FIXTURES / f"{fixture_name}.jsonl").read_bytes() + b"\n" + partial[:-2])
    transcript = (provider, tmp_path, path)

    def pages():
        page = read(transcript, tail=2)
        yield page
        while page["before_cursor"]:
            page = read(transcript, before=page["before_cursor"], limit=1)
            assert page["status"] == "ok"
            yield page

    full = read(transcript)
    expected_pages = list(pages())
    # Split records, UTF-8 bytes and marker strings across reads. Compare
    # complete page objects, including both cursors and session metadata.
    for block_size in (17, 127):
        monkeypatch.setattr("src.conversation.REVERSE_BLOCK_BYTES", block_size)
        actual_pages = list(pages())
        assert actual_pages == expected_pages
        assert [entry for page in reversed(actual_pages) for entry in page["entries"]] == full["entries"]
        for page in actual_pages:
            assert page["background_tasks"] == full["background_tasks"]
            for field in ("current_todo", "permission_mode", "pr_links"):
                assert page.get(field) == full.get(field)


def test_tail_large_transcript_measures_bounded_reads(transcript, record_property):
    provider, _, path = transcript
    record = (json.dumps(_message_record(provider, "assistant", "History " * 120)) + "\n").encode()
    with path.open("wb") as handle:
        for _ in range(3 * MAX_BACKGROUND_TASK_BYTES // len(record)):
            handle.write(record)
        if provider == "claude":
            handle.write(b'{"type":"system","subtype":"turn_duration","durationMs":500}\n')
        handle.write((json.dumps(_message_record(provider, "assistant", "Latest café")) + "\n").encode())
    real_open = open
    measured = {"bytes": 0, "max_read": 0}

    class MeasuredReader:
        def __enter__(self):
            self.handle = real_open(path, "rb")
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size=-1):
            assert 0 <= size <= MAX_LINE_BYTES + 1
            assert self.handle.tell() >= max(0, path.stat().st_size - MAX_BACKGROUND_TASK_BYTES)
            data = self.handle.read(size)
            measured["bytes"] += len(data)
            measured["max_read"] = max(measured["max_read"], size)
            return data

        def readline(self, size=-1):
            raise AssertionError("Initial tail must use reverse block reads")

    with patch("src.conversation.open", return_value=MeasuredReader()):
        page = read(transcript, tail=1)
    record_property("tail_bytes_read", measured["bytes"])
    record_property("transcript_bytes", path.stat().st_size)
    assert measured["bytes"] <= MAX_BACKGROUND_TASK_BYTES + 3 * 64 * 1024
    assert measured["max_read"] <= 64 * 1024
    assert page["background_tasks"] == []
    assert [e["text"] for e in page["entries"]] == ["Latest café"]


def test_backward_pages_cover_large_transcript(transcript):
    provider, _, path = transcript
    path.write_text("".join(json.dumps(_message_record(provider, "assistant", f"Message {i} café")) + "\n"
                            for i in range(6000)))
    page = read(transcript, tail=25)
    entries = page["entries"]
    for _ in range(61):
        if page["before_cursor"] is None:
            break
        page = read(transcript, before=page["before_cursor"])
        entries = page["entries"] + entries
    assert page["before_cursor"] is None
    assert len(entries) == 6000
    assert len({e["id"] for e in entries}) == 6000
    assert [e["text"] for e in entries] == [f"Message {i} café" for i in range(6000)]


def test_tail_next_cursor_and_partial_append(transcript):
    provider, _, path = transcript
    page = read(transcript, tail=2)
    with path.open("ab") as handle:
        handle.write(json.dumps(_message_record(provider, "assistant", "New café")).encode())
    partial = read(transcript, tail=2)
    assert partial["entries"] == page["entries"]
    with path.open("ab") as handle:
        handle.write(b"\n")
    assert [e["text"] for e in read(transcript, cursor=page["next_cursor"])["entries"]] == ["New café"]
    assert [e["text"] for e in read(transcript, cursor=partial["next_cursor"])["entries"]] == ["New café"]
    assert read(transcript, before=page["before_cursor"])["status"] == "ok"


def test_tail_oversized_record_and_incomplete_tail(transcript):
    provider, _, path = transcript
    expected = read(transcript)["entries"]
    _append_oversized_record(path, provider)
    with path.open("ab") as handle:
        handle.write((json.dumps(_message_record(provider, "assistant", "After")) + "\n").encode())
    page = read(transcript, tail=3)
    assert page["entries"][0] == expected[-1]
    assert [e["text"] for e in page["entries"]][1:] == ["[élément trop volumineux ignoré]", "After"]
    previous = read(transcript, before=page["before_cursor"], limit=100)
    assert previous["entries"] == expected[:-1]
    _append_oversized_record(path, provider, complete=False)
    assert read(transcript, tail=3)["entries"] == page["entries"]
    with path.open("ab") as handle:
        handle.write(b'"}]}}\n')
    assert len(read(transcript, cursor=page["next_cursor"])["entries"]) == 1


def test_before_rejects_rewrite_and_wrong_cursor(transcript):
    page = read(transcript, tail=1)
    assert read(transcript, before=page["next_cursor"])["status"] == "reset_required"
    assert read(transcript, before="invalid")["status"] == "reset_required"
    _, _, path = transcript
    original = path.read_bytes()
    path.write_bytes(original.replace(b"Hello", b"Hallo"))
    assert read(transcript, before=page["before_cursor"])["status"] == "reset_required"
    path.write_bytes(b"")
    assert read(transcript, before=page["before_cursor"])["status"] == "reset_required"


@pytest.mark.parametrize("tail", [0, -1, 1001, True, "2"])
def test_invalid_tail(tail):
    with pytest.raises(CdxError):
        read_conversation("codex", tail=tail)


@pytest.mark.parametrize("kwargs", [{"tail": 2}, {"before": "invalid"}])
def test_tail_rejects_forward_cursor_combination(kwargs):
    with pytest.raises(CdxError):
        read_conversation("codex", cursor="invalid", **kwargs)


def test_tail_next_cursor_retains_preceding_tool_names(transcript):
    provider, _, path = transcript
    whole = read(transcript)
    page = read(transcript, tail=1)
    if provider == "codex":
        record = {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-1"}}
    else:
        record = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call-1"}]}}
    # Match the fixture's real call identifier without exposing tool bodies.
    records = [json.loads(line) for line in path.read_text().splitlines()]
    for original in records:
        message = original.get("payload", {}) if provider == "codex" else original.get("message", {})
        if provider == "codex" and message.get("type") == "function_call":
            record["payload"]["call_id"] = message["call_id"]
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if block.get("type") == "tool_use":
                record["message"]["content"][0]["tool_use_id"] = block["id"]
    with path.open("ab") as handle:
        handle.write((json.dumps(record) + "\n").encode())
    followed = read(transcript, cursor=page["next_cursor"])
    assert followed["entries"][0]["tool_name"] == whole["entries"][1]["tool_name"]


def test_before_rejects_invalid_block_index_and_replacement(transcript):
    page = read(transcript, tail=1)
    state = json.loads(base64.urlsafe_b64decode(page["before_cursor"]))
    state["index"] = MAX_LINE_BYTES
    invalid = base64.urlsafe_b64encode(json.dumps(state).encode()).decode()
    assert read(transcript, before=invalid)["status"] == "reset_required"
    _, _, path = transcript
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    assert read(transcript, before=page["before_cursor"])["status"] == "reset_required"


def test_tail_empty_and_non_message_records(transcript):
    _, _, path = transcript
    for body in (b"", b"{}\nnot json\n[]\n", b'{"unfinished":'):
        path.write_bytes(body)
        page = read(transcript, tail=10)
        assert page["entries"] == []
        assert page["before_cursor"] is None
        assert read(transcript, cursor=page["next_cursor"])["entries"] == []


def test_claude_request_blob_incident(transcript):
    provider, _, path = transcript
    if provider == "codex":
        pytest.skip("Claude-compatible transcript format")
    path.write_bytes((FIXTURES / "claude-request-blob.jsonl").read_bytes())
    page = read(transcript)
    assert [(e["role"], e["text"], e["tool_name"]) for e in page["entries"]] == [
        ("user", "Check the conversation reader", None),
        ("tool", "", "Read"),
        ("tool", "", "Read"),
        ("assistant", "The reader is fixed", None),
    ]
    assert all(e["at"] is not None for e in page["entries"])
    cursor, entries = None, []
    while True:
        part = read(transcript, cursor=cursor, limit=1)
        entries.extend(part["entries"])
        cursor = part["next_cursor"]
        if not part["has_more"]:
            break
    assert entries == page["entries"]
    assert read(transcript, cursor=cursor)["entries"] == []


@pytest.mark.parametrize("kind", [
    "api-request-blob", "summary", "queue-operation", "file-history-snapshot",
    "last-prompt", "attachments", "system", "event_msg", "session_meta", "unknown", None,
])
@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("mode", ["forward", "tail", "before"])
def test_only_conversation_record_types_are_read(transcript, kind, oversized, mode):
    provider, _, path = transcript
    message = {"role": "user", "content": "x" * MAX_LINE_BYTES if oversized else "Duplicate"}
    record = {"type": kind, "message": message, "payload": message}
    after = _message_record(provider, "assistant", "After")
    after["timestamp"] = "2026-11-04T10:00:00Z"
    path.write_text(json.dumps(record) + "\n" + json.dumps(after) + "\n")
    if mode == "before":
        with path.open("a") as handle:
            handle.write(json.dumps(_message_record(provider, "assistant", "Latest")) + "\n")
        latest = read(transcript, tail=1)
        page = read(transcript, before=latest["before_cursor"], limit=1000)
        assert page["before_cursor"] is None
        assert read(transcript, cursor=page["next_cursor"])["entries"] == latest["entries"]
    else:
        page = read(transcript, **({"tail": 1000} if mode == "tail" else {"limit": 1}))
        assert read(transcript, cursor=page["next_cursor"])["entries"] == []
    assert [(e["text"], e["at"]) for e in page["entries"]] == [("After", after["timestamp"])]
    assert page["has_more"] == (mode == "before")


def test_claude_queued_messages_typed_mid_turn_are_user_entries(tmp_path):
    # Claude Code stores messages typed while the agent works only as queued_command attachments.
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    at = "2026-11-05T19:55:18Z"
    def queued(prompt, kind="human"):
        return json.dumps({"type": "attachment", "timestamp": at, "attachment": {
            "type": "queued_command", "prompt": prompt, "origin": {"kind": kind}, "humanTurn": True}})
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "ZmFrZS1pbWFnZQ=="}}
    big = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * (MAX_LINE_BYTES + 10)}}
    path.write_text("\n".join([
        queued("ah mais je ne vois plus aucun de mes messages"),
        queued("<task-notification>done</task-notification>", kind="task"),
        queued([{"type": "text", "text": "[Image #5] bloqué sur signaler"}, image]),
        queued([{"type": "text", "text": "[Image #6] capture lourde"}, big]),
        json.dumps({"type": "attachment", "timestamp": at, "attachment": {"type": "hook_success"}}),
        # Print mode (cdx remote control) leaves the origin out of an operator prompt.
        json.dumps({"type": "attachment", "timestamp": at, "attachment": {
            "type": "queued_command", "prompt": "je test le msg queue", "commandMode": "prompt", "hostsOwnTurn": True}}),
        json.dumps({"type": "attachment", "timestamp": at, "attachment": {
            "type": "queued_command", "prompt": "<task-notification>x</task-notification>", "commandMode": "task-notification"}}),
    ]) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [
        ("user", "ah mais je ne vois plus aucun de mes messages"),
        ("user", "[Image #5] bloqué sur signaler"),
        ("user", "[Image #6] capture lourde"),
        ("user", "je test le msg queue"),
    ]
    assert "ZmFrZS1pbWFnZQ==" not in json.dumps(page)
    tail = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION, tail=10)
    assert [e["text"] for e in tail["entries"]] == [e["text"] for e in page["entries"]]


def test_claude_meta_user_records_are_not_operator_messages(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    at = "2026-11-06T08:58:56Z"
    path.write_text("\n".join([
        json.dumps({"type": "user", "isMeta": True, "timestamp": at, "message": {"role": "user",
            "content": "[Image: original 1366x3002, displayed at 1172x2576. Multiply coordinates by 1.17 to map to original image.]"}}),
        json.dumps({"type": "user", "timestamp": at, "message": {"role": "user", "content": "oula"}}),
    ]) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [("user", "oula")]


def test_claude_oversized_tool_result_is_a_tool_entry(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    prefix = b'{"type":"user","message":{"role":"user","content":[{"tool_use_id":"toolu_1","type":"tool_result","content":[{"type":"image","source":{"data":"'
    path.write_bytes(prefix + b"x" * MAX_LINE_BYTES + b'"}}]}]}}\n')
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [("tool", "")]


def test_claude_pasted_content_wrapper_is_removed(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    text = '<pasted_content id="c1cc">\nOn est ok avec ces notifs ?\n/home/u/a.png\n</pasted_content id="c1cc">'
    quoted = 'a literal <pasted_content id="x1"> without its closing tag'
    path.write_text("\n".join(json.dumps({"type": "user", "timestamp": "2026-11-06T11:56:00Z",
        "message": {"role": "user", "content": value}}) for value in (text, quoted)) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [e["text"] for e in page["entries"]] == ["On est ok avec ces notifs ?\n/home/u/a.png", quoted]


def test_claude_channel_wrapper_is_removed(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    text = '<channel source="cdx">\nEt là on est bon ?\n</channel>'
    quoted = 'a literal <channel source="cdx"> mention'
    meta_note = "[Image: original 1200x800, displayed at 600x400]"
    # Claude Code records channel deliveries as isMeta, like its own notes; only the former are kept.
    rows = [(text, True), (quoted, False), (meta_note, True)]
    path.write_text("\n".join(json.dumps({"type": "user", "timestamp": "2026-11-14T00:40:00Z", "isMeta": meta,
        "message": {"role": "user", "content": value}}) for value, meta in rows) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [e["text"] for e in page["entries"]] == ["Et là on est bon ?", quoted]


def test_claude_channel_message_absorbed_mid_turn_is_a_user_entry(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    # The real shape Claude Code wrote on 2026-11-14 for a channel message received mid-turn.
    absorbed = {"type": "attachment", "timestamp": "2026-11-14T02:09:32.944Z", "attachment": {
        "type": "queued_command", "prompt": '<channel source="cdx">\non en fait quoi ? \n</channel>',
        "commandMode": "prompt", "origin": {"kind": "channel", "server": "cdx"}, "isMeta": True}}
    other = {"type": "attachment", "timestamp": "2026-11-14T02:09:33Z", "attachment": {
        "type": "queued_command", "prompt": "from elsewhere", "origin": {"kind": "channel", "server": "other"}}}
    path.write_text("\n".join(json.dumps(row) for row in (absorbed, other)) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [("user", "on en fait quoi ? ")]


def test_codex_injected_context_is_not_a_user_turn(tmp_path):
    path = tmp_path / "sessions" / "2026" / f"rollout-2026-11-03-{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)

    def message(role, *texts):
        kind = "output_text" if role == "assistant" else "input_text"
        return {"type": "response_item", "timestamp": "2026-11-03T10:00:00Z", "payload": {
            "type": "message", "role": role, "content": [{"type": kind, "text": text} for text in texts]}}

    records = [
        {"type": "session_meta", "payload": {"id": CONVERSATION, "source": "cli"}},
        message("developer", "You are Codex.", "<collaboration_mode>Default</collaboration_mode>"),
        message("user", "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>",
                "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>"),
        message("user", "<user_instructions>\nolder layout\n</user_instructions>"),
        message("user", "Fix the build"),
        message("assistant", "Done."),
        message("user", "<turn_aborted>\ninterrupted\n</turn_aborted>"),
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    page = read_conversation("codex", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [("user", "Fix the build"), ("assistant", "Done.")]


def test_antigravity_transcript_holds_tui_and_piloted_turns(tmp_path):
    # Shape of agy 1.5.8's brain/<id>/.system_generated/logs/transcript_full.jsonl.
    logs = tmp_path / ".gemini" / "antigravity-cli" / "brain" / CONVERSATION / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    steps = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-11-13T15:04:23Z",
         "content": "<USER_REQUEST>\nTyped in the TUI\n</USER_REQUEST>\n<ADDITIONAL_METADATA>cwd</ADDITIONAL_METADATA>"},
        {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "not for the reader"},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-13T15:04:24Z",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "secret"}}]},
        {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": "tool output"},
        {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-13T15:04:30Z",
         "content": "Done."},
    ]
    (logs / "transcript_full.jsonl").write_text("".join(json.dumps(step) + "\n" for step in steps))
    page = read_conversation("antigravity", str(tmp_path), conversation_id=CONVERSATION)
    assert page["status"] == "ok"
    assert [(e["role"], e["text"], e["tool_name"]) for e in page["entries"]] == [
        ("user", "Typed in the TUI", None), ("tool", "", "run_command"), ("assistant", "Done.", None)]
    assert "secret" not in json.dumps(page)
    assert read_conversation("antigravity", str(tmp_path), conversation_id="../../etc")["entries"] == []


def test_claude_sent_images_are_reported_as_paths_only(tmp_path):
    """A SendUserFile call lists its images (absolute paths, images only); nothing else gains a field."""
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    record = {"type": "assistant", "timestamp": "2026-11-18T08:00:00Z", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_send", "name": "SendUserFile",
         "input": {"files": ["/tmp/shot.png", "relative.png", "/tmp/notes.md", "/tmp/b.JPG"], "status": "normal"}},
        {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {"command": "ls /tmp/x.png"}}]}}
    path.write_text(json.dumps(record) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    sent, bash = page["entries"]
    assert sent["tool_name"] == "SendUserFile" and sent["files"] == ["/tmp/shot.png", "/tmp/b.JPG"]
    assert bash["tool_name"] == "Bash" and "files" not in bash


def test_status_line_context_reaches_the_conversation_page(tmp_path):
    """Claude's status line input records how full the context is; the page shows it while fresh."""
    from io import StringIO

    from src.claude_status_line import main, record_context

    home = tmp_path / "home"
    home.mkdir()
    raw = json.dumps({"session_id": CONVERSATION, "context_window": {"context_window_size": 200000, "used_percentage": 42.5}})
    assert main(["--cdx-claude-status", str(tmp_path)], stdout=StringIO(), env={"HOME": str(home)}, stdin=StringIO(raw)) == 0
    path = home / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text((FIXTURES / "claude-harness.jsonl").read_text().splitlines()[9] + "\n")
    page = read_conversation("claude", str(home), conversation_id=CONVERSATION)
    assert page["context"]["used_pct"] == 42.5 and page["context"]["size"] == 200000
    # Derived from the current usage when Claude gives no percentage; nothing written without a figure.
    assert record_context(json.dumps({"context_window": {"context_window_size": 1000, "current_usage": {
        "input_tokens": 100, "cache_read_input_tokens": 150, "cache_creation_input_tokens": 0, "output_tokens": 9}}}),
        env={"HOME": str(home)})
    assert read_conversation("claude", str(home), conversation_id=CONVERSATION)["context"]["used_pct"] == 25.0
    assert not record_context("{}", env={"HOME": str(home)})
    assert "context" not in read_conversation("codex", str(home))


def test_oversized_codex_tool_output_stays_a_dated_tool_step(tmp_path):
    # A huge command log (2026-12-06) came back as an undated, unnamed tool entry and split the HQ tool run.
    path = tmp_path / "sessions" / "2026" / f"rollout-2026-11-03-{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    call = {"timestamp": "2026-12-06T12:01:01.000Z", "type": "response_item",
            "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "make"}}
    path.write_text(json.dumps(call) + "\n")
    with path.open("ab") as handle:
        handle.write(b'{"timestamp":"2026-12-06T12:01:44.000Z","type":"response_item","payload":'
                     b'{"type":"custom_tool_call_output","call_id":"c1","output":"')
        for _ in range(20):
            handle.write(b"x" * (1024 * 1024))
        handle.write(b'"}}\n')
    for page in (read(("codex", tmp_path, path)), read(("codex", tmp_path, path), tail=5)):
        assert [(e["role"], e["tool_name"], e["tool_summary"], e["at"]) for e in page["entries"]] == [
            ("tool", "exec", "Call recorded", "2026-12-06T12:01:01.000Z"),
            ("tool", "exec", "Result recorded", "2026-12-06T12:01:44.000Z")]


def test_background_subagent_flag_written_as_a_string_is_a_background_task():
    from src.conversation import _claude_task_launch

    def launch(flag):
        return _claude_task_launch({"type": "tool_use", "id": "toolu_agent", "name": "Agent",
                                    "input": {"description": "Mockup", "prompt": "Build it", "run_in_background": flag}})

    assert launch("true")[:2] == ("toolu_agent", "subagent")
    assert launch(True)[:2] == ("toolu_agent", "subagent")
    assert launch(False) is None and launch("false") is None


def test_claude_thinking_updates_are_assistant_entries(tmp_path):
    # Claude Code prints "updates" thinking in the terminal ("· summary"); the chat must show it too.
    path = tmp_path / ".claude" / "projects" / "example" / f"{CONVERSATION}.jsonl"
    path.parent.mkdir(parents=True)
    at = "2026-12-14T15:09:26Z"
    def record(display, *blocks):
        return json.dumps({"type": "assistant", "timestamp": at, **({"thinkingDisplay": display} if display else {}),
                           "message": {"role": "assistant", "content": list(blocks)}})
    path.write_text("\n".join([
        record("updates", {"type": "thinking", "thinking": "Je corrige le sol.\n\n", "signature": "s"}),
        record("updates", {"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Fait."}),
        record(None, {"type": "thinking", "thinking": "private", "signature": "s"}),
    ]) + "\n")
    page = read_conversation("claude", str(tmp_path), conversation_id=CONVERSATION)
    assert [(e["role"], e["text"]) for e in page["entries"]] == [("assistant", "Je corrige le sol."), ("assistant", "Fait.")]
    progress, reply = page["entries"]
    assert progress["kind"] == "progress"
    assert "kind" not in reply
