"""Conversation CLI parsing and JSON envelope contracts."""

import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.cli import main
from src.commands.conversation import handle_conversation
from src.errors import CdxError
from src.shared_memory import claude_project_name


def test_cli_page_and_resume(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / "example.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes((Path(__file__).parent / "fixtures" / "conversation" / "claude.jsonl").read_bytes())
    session = {"name": "work", "provider": "claude", "authHome": str(tmp_path), "conversation": {"id": "example"}}
    service = {"get_session": lambda name: session if name == "work" else None}
    stdout = io.StringIO()
    options = {"stdout": stdout, "stderr": io.StringIO(), "service": service}
    assert main(["conversation", "work", "--limit=2", "--cwd", str(tmp_path / "another-project"),
                 "--since", "2099-01-01T00:00:00Z", "--json"], options) == 0
    first = json.loads(stdout.getvalue())
    assert first["resolution_method"] == "conversation_id"
    assert first["resolution_scope"] is None
    assert first["ok"] and first["action"] == "conversation"
    assert first["session"] == "work" and len(first["entries"]) == 2
    stdout.seek(0)
    stdout.truncate()
    assert main(["conversation", "work", "--cursor", first["next_cursor"], "--json"], options) == 0
    second = json.loads(stdout.getvalue())
    assert len(second["entries"]) == 3
    assert second["entries"][0]["tool_name"] == "Bash"


@pytest.mark.parametrize("args", [[], ["work"], ["work", "--json", "--limit", "bad"], ["work", "--json", "--limit", "0"], ["work", "--json", "--unknown"], ["missing", "--json"]])
def test_invalid_arguments(args):
    ctx = {"service": {"get_session": lambda name: None if name == "missing" else {"name": name, "provider": "codex"}}, "stdout": io.StringIO()}
    with pytest.raises(CdxError):
        handle_conversation(args, ctx)


def test_unsupported_provider_json():
    stdout = io.StringIO()
    ctx = {"service": {"get_session": lambda name: {"name": name, "provider": "ollama"}}, "out": stdout.write}
    assert handle_conversation(["local", "--json"], ctx) == 0
    page = json.loads(stdout.getvalue())
    assert page["status"] == "unsupported"
    assert page["background_tasks"] == []


def test_cli_claude_terminal_events_and_session_state(tmp_path):
    conversation_id = "11111111-1111-4111-8111-111111111111"
    path = tmp_path / ".claude" / "projects" / "example" / f"{conversation_id}.jsonl"
    path.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "conversation" / "claude-terminal-events.jsonl"
    path.write_bytes(fixture.read_bytes())
    session = {"name": "work", "provider": "claude", "authHome": str(tmp_path), "conversation": {"id": conversation_id}}

    def invoke(*args):
        stdout = io.StringIO()
        options = {"service": {"get_session": lambda name: session}, "stdout": stdout, "stderr": io.StringIO()}
        assert main(["conversation", "work", "--json", *args], options) == 0
        return json.loads(stdout.getvalue())

    full = invoke()
    state = {
        "current_todo": "Review [REDACTED]",
        "permission_mode": "plan",
        "pr_links": [{"url": f"https://github.com/example/project/pull/{number}", "number": number} for number in (123, 124)],
    }
    assert {key: full[key] for key in state} == state
    assert [entry["text"] for entry in full["entries"] if entry["role"] == "user"] == ["Watch the build."]
    assert all(value not in json.dumps(full) for value in ("fake-example", "raw output body", "/tmp/tasks"))
    events = [entry for entry in full["entries"] if "kind" in entry]
    monitor, shell, first_end, completed, killed, last_end, recap = events
    assert [entry["kind"] for entry in events] == ["task_event"] * 2 + ["turn_end", "task_event", "task_event", "turn_end", "recap"]
    assert [(entry["state"], entry["task_kind"], entry["tool_use_id"], entry["description"]) for entry in
            (monitor, shell, completed, killed)] == [
        ("started", "monitor", "toolu_watch", "Watch build logs"),
        ("started", "shell", "toolu_build", "Run the tests"),
        ("completed", "shell", "toolu_build", "Run the tests"),
        ("killed", "monitor", "toolu_watch", "Watch build logs"),
    ]
    assert monitor["timeout_ms"] == 600000
    assert completed["exit_code"] == 0
    assert "exit_code" not in killed
    assert first_end["duration_ms"] == 3000 and first_end["running_tasks"] == {"monitor": 1, "shell": 1}
    assert last_end["duration_ms"] == 1000 and "running_tasks" not in last_end
    assert recap["text"] == "The build passed. [REDACTED]"
    assert [entry["at"] for entry in events] == [f"2026-12-06T10:00:0{second}Z" for second in (1, 1, 3, 4, 5, 6, 7)]
    assert [entry["tool_name"] for entry in full["entries"][1:4]] == ["Monitor", "Bash", "TodoWrite"]

    page = invoke("--limit", "1")
    forward = page["entries"]
    while page["has_more"]:
        page = invoke("--cursor", page["next_cursor"], "--limit", "1")
        forward += page["entries"]
        assert {key: page[key] for key in state} == state
    assert forward == full["entries"]
    page = invoke("--tail", "1")
    backward = page["entries"]
    while page["before_cursor"]:
        page = invoke("--before", page["before_cursor"], "--limit", "1")
        backward = page["entries"] + backward
        assert {key: page[key] for key in state} == state
    assert backward == full["entries"]

    attachment = {"type": "task_status", "taskId": "review", "taskType": "local_agent",
                  "description": "Review the changes", "status": "in_progress", "deltaSummary": "internal detail"}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "attachment", "attachment": attachment}) + "\n")
    assert invoke("--cursor", full["next_cursor"])["current_todo"] == "Review the changes"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "attachment", "attachment": {**attachment, "status": "completed"}}) + "\n")
    page = invoke("--cursor", full["next_cursor"])
    assert page["entries"] == [] and "current_todo" not in page


def test_schema_describes_conversation_terminal_fields():
    stdout = io.StringIO()
    assert main(["schema", "--json"], {"stdout": stdout, "stderr": io.StringIO()}) == 0
    conversation = json.loads(stdout.getvalue())["outputs"]["conversation"]
    assert set(conversation["entries"]["additional_kinds"]) == {"progress", "turn_end", "recap", "task_event"}
    assert conversation["entries"]["additional_kinds"]["progress"]["role"] == "assistant"
    assert all(conversation[key]["optional"] for key in ("current_todo", "permission_mode", "pr_links"))


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_cli_background_tasks_are_a_snapshot(tmp_path, provider):
    conversation_id = "11111111-1111-4111-8111-111111111111"
    if provider == "claude":
        path = tmp_path / ".claude" / "projects" / "example" / f"{conversation_id}.jsonl"
    else:
        path = tmp_path / "sessions" / f"rollout-2026-11-04-{conversation_id}.jsonl"
    path.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "conversation" / f"{provider}-background-tasks.jsonl"
    path.write_bytes(fixture.read_bytes())
    session = {"name": "work", "provider": provider, "authHome": str(tmp_path), "conversation": {"id": conversation_id}}
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session, "base_dir": tmp_path / "cdx"}, "out": output.write}

    def invoke(*args):
        output.seek(0)
        output.truncate()
        assert handle_conversation(["work", "--json", *args], ctx) == 0
        return json.loads(output.getvalue())

    tasks = invoke("--limit", "1")["background_tasks"]
    assert len(list((tmp_path / "cdx" / "state" / "conversation-cache").iterdir())) == 1
    page = invoke("--tail", "1")
    assert page["background_tasks"] == tasks
    assert invoke("--cursor", page["next_cursor"])["background_tasks"] == tasks
    if provider == "claude":
        assert [(task["tool_use_id"], task["kind"], task["state"], task.get("ended_at")) for task in tasks] == [
            ("toolu_monitor", "monitor", "running", None),
            ("toolu_bash", "shell", "completed", "2026-11-04T10:05:00Z"),
            ("toolu_killed", "shell", "stopped", "2026-11-04T10:06:00Z"),
            ("toolu_agent", "subagent", "running", None),
            ("toolu_workflow", "workflow", "stopped", "2026-11-04T10:07:00Z"),
        ]
        assert all(task["started_at"] == "2026-11-04T10:03:00Z" for task in tasks)
        assert tasks[0]["description"] == "Watch the build"
        assert tasks[1]["description"] == "[REDACTED] npm test"
        assert tasks[3]["description"] == "Review the build for intermittent failures."
        notice = ("<task-notification><task-id>a01</task-id><tool-use-id>toolu_agent</tool-use-id>"
                  "<status>failed</status><exit-code>2</exit-code></task-notification>")
        terminal_record = {"type": "user", "timestamp": "2026-11-04T10:08:00Z",
                           "message": {"role": "user", "content": notice}}
    else:
        assert tasks == [{"kind": "shell", "description": "tail -f build.log", "started_at": "2026-11-04T10:05:00Z",
                          "state": "running", "tool_use_id": "call_running"}]
        terminal_record = {"type": "event_msg", "timestamp": "2026-11-04T10:08:00Z",
                           "payload": {"type": "exec_command_end", "call_id": "call_running", "exit_code": 0}}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(terminal_record))
    assert invoke("--cursor", page["next_cursor"])["background_tasks"] == tasks
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    update = invoke("--cursor", page["next_cursor"])
    updated = update["background_tasks"]
    if provider == "claude":
        assert updated[3] == {**tasks[3], "state": "failed", "ended_at": "2026-11-04T10:08:00Z"}
        failed, = update["entries"]
        assert (failed["kind"], failed["state"], failed["task_kind"], failed["exit_code"]) == ("task_event", "failed", "subagent", 2)
    else:
        assert updated == []


@pytest.mark.parametrize("recorded_id", [None, "remote-only"])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("provider", ["codex", "claude", "antigravity"])
def test_local_recency_only_for_implicit_conversations(tmp_path, recorded_id, explicit, provider, monkeypatch):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    local_id = "11111111-1111-4111-8111-111111111111"
    if provider == "codex":
        path = tmp_path / "sessions" / f"rollout-{local_id}.jsonl"
    else:
        path = tmp_path / ".claude" / "projects" / claude_project_name(project) / f"{local_id}.jsonl"
    path.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "conversation" / f"{provider}.jsonl"
    path.write_bytes(fixture.read_bytes())
    if provider == "codex":
        path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(project)}}) + "\n" + path.read_text())
    older = path.with_name(path.name.replace(local_id, "22222222-2222-4222-8222-222222222222"))
    older.write_text('{}\n')
    os.utime(older, (1, 1))
    session = {"name": "work", "provider": provider, "authHome": str(tmp_path)}
    if recorded_id:
        session["conversation"] = {"id": recorded_id, "provenance": "imposed"}
    before = json.dumps(session)
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session}, "out": output.write}
    args = ["work", "--json", *(["--conversation", "missing-explicit"] if explicit else [])]
    assert handle_conversation(args, ctx) == 0
    page = json.loads(output.getvalue())
    assert page["status"] == ("unavailable" if explicit else "ok")
    assert page["resolution_method"] == (None if explicit else "recency")
    assert page["resolution_scope"] == (None if explicit else {"cwd": str(project), "since": None})
    if explicit:
        assert page["reason"] == "transcript_not_found" and page["entries"] == []
    else:
        assert page["entries"][0]["text"] == "Hello café"
    assert json.dumps(session) == before


def test_cli_tail_before_and_follow(tmp_path):
    path = tmp_path / ".claude" / "projects" / "example" / "example.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes((Path(__file__).parent / "fixtures" / "conversation" / "claude.jsonl").read_bytes())
    session = {"name": "work", "provider": "claude", "authHome": str(tmp_path), "conversation": {"id": "example"}}
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session}, "out": output.write}

    def invoke(*args):
        output.seek(0)
        output.truncate()
        assert handle_conversation(["work", "--json", *args], ctx) == 0
        return json.loads(output.getvalue())

    full = invoke()
    tail = invoke("--tail", "2")
    assert tail["entries"] == full["entries"][-2:]
    assert tail["next_cursor"] == full["next_cursor"]
    previous = invoke("--before", tail["before_cursor"], "--limit", "3")
    assert previous["entries"] == full["entries"][:-2]
    assert previous["before_cursor"] is None
    assert invoke("--cursor", tail["next_cursor"])["entries"] == []


@pytest.mark.parametrize("args", [
    ["--tail", "bad"], ["--tail", "0"], ["--tail", "1001"],
    ["--tail", "2", "--cursor", "invalid"], ["--before", "invalid", "--cursor", "invalid"],
])
def test_cli_invalid_tail_combinations(args):
    ctx = {"service": {"get_session": lambda name: {"name": name, "provider": "codex"}}}
    with pytest.raises(CdxError):
        handle_conversation(["work", "--json", *args], ctx)


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
@pytest.mark.parametrize("recorded_id", [None, "missing-local"])
def test_recency_is_scoped_to_project_and_session_start(tmp_path, monkeypatch, provider, recorded_id):
    project = tmp_path / "cts"
    project.mkdir()
    monkeypatch.chdir(project)
    home = tmp_path / "profile"
    since = "2026-11-04T00:39:00Z"
    cutoff = datetime(2026, 11, 4, 0, 39, tzinfo=timezone.utc).timestamp()
    session = {"name": "grif", "provider": provider, "authHome": str(home)}
    if recorded_id:
        session["conversation"] = {"id": recorded_id}
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session}, "out": output.write}

    def write(directory, name, modified):
        if provider == "codex":
            path = home / "sessions" / "2026" / f"rollout-{name}.jsonl"
            metadata = {"type": "session_meta", "payload": {"cwd": str(directory)}}
            message = {"type": "response_item", "payload": {"role": "assistant", "content": name}}
            content = json.dumps(metadata) + "\n" + json.dumps(message) + "\n"
        else:
            path = home / ".claude" / "projects" / claude_project_name(directory) / f"{name}.jsonl"
            content = json.dumps({"type": "assistant", "message": {"content": name}}) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        os.utime(path, (modified, modified))
        return path

    def invoke(*args):
        output.seek(0)
        output.truncate()
        assert handle_conversation(["grif", "--json", *args], ctx) == 0
        return json.loads(output.getvalue())

    write(tmp_path / "example-project", "other-project", cutoff + 100)
    # A trust prompt has not produced a transcript in this project yet.
    page = invoke()
    assert page["status"] == "unavailable"
    assert page["reason"] == "no_conversation_yet"
    assert page["entries"] == [] and page["resolution_method"] is None
    assert page["resolution_scope"] == {"cwd": str(project), "since": None}

    write(project, "previous-session", cutoff - 1)
    page = invoke("--since", since)
    assert page["reason"] == "no_conversation_yet"
    assert page["resolution_scope"] == {"cwd": str(project), "since": since}

    write(project, "this-session", cutoff)
    page = invoke("--since", since)
    assert page["status"] == "ok" and page["resolution_method"] == "recency"
    assert [entry["text"] for entry in page["entries"]] == ["this-session"]
    # The explicit project wins over the process directory, including relative paths.
    page = invoke("--cwd", "../example-project", "--since", since)
    assert page["entries"][0]["text"] == "other-project"
    assert page["resolution_scope"] == {"cwd": str(tmp_path / "example-project"), "since": since}
    assert invoke("--since", since, "--conversation", "absent")["reason"] == "transcript_not_found"


@pytest.mark.parametrize("metadata", [None, {}, [], {"type": "session_meta", "payload": {}},
                                     {"type": "session_meta", "payload": {"cwd": "relative/project"}}])
def test_codex_recency_requires_session_cwd(tmp_path, metadata):
    path = tmp_path / "sessions" / "rollout-missing-cwd.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps(metadata) + "\n")
    session = {"name": "work", "provider": "codex", "authHome": str(tmp_path)}
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session}, "out": output.write}
    assert handle_conversation(["work", "--cwd", str(tmp_path), "--json"], ctx) == 0
    assert json.loads(output.getvalue())["reason"] == "no_conversation_yet"


def test_invalid_since_is_rejected():
    session = {"name": "work", "provider": "claude"}
    ctx = {"service": {"get_session": lambda name: session}}
    with pytest.raises(CdxError, match="ISO timestamp"):
        handle_conversation(["work", "--since", "yesterday", "--json"], ctx)


@pytest.mark.parametrize("selection", [["--pid", "123"], ["--process-identity", "opaque-identity"]])
def test_process_selection_ignores_saved_conversation(monkeypatch, selection):
    from src.commands import conversation

    session = {"name": "work2", "provider": "codex", "authHome": "/profile", "conversation": {"id": "old"}}
    calls = []

    def read(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "unavailable", "resolution_status": "unknown", "conversation_id": None,
                "resolution_method": None, "reason": "no_native_evidence", "entries": []}

    monkeypatch.setattr(conversation, "read_conversation", read)
    output = io.StringIO()
    ctx = {"service": {"get_session": lambda name: session, "base_dir": "/cdx"}, "out": output.write}
    assert handle_conversation(["work2", *selection, "--json"], ctx) == 0
    assert calls[0]["conversation_id"] is None and calls[0]["fallback_to_recency"] is False
    assert calls[0]["remote_endpoint"] == os.path.join("/cdx", "state", "remote", "work2.endpoint.json")
    assert calls[0]["pid"] == (123 if selection[0] == "--pid" else None)
    assert json.loads(output.getvalue())["resolution_status"] == "unknown"


@pytest.mark.parametrize("selection", [["--pid", "bad"], ["--pid", "123", "--process-identity", "opaque"],
                                      ["--pid", "123", "--conversation", "old"], ["--pid", "123", "--cwd", "/repo"]])
def test_process_selection_conflicts(selection):
    ctx = {"service": {"get_session": lambda name: {"name": name, "provider": "codex"}}}
    with pytest.raises(CdxError):
        handle_conversation(["work2", *selection, "--json"], ctx)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc evidence")
def test_native_process_resolution_json(tmp_path):
    identifier = "11111111-1111-4111-8111-111111111111"
    home = tmp_path / "profile"
    path = home / "sessions" / f"rollout-{identifier}.jsonl"
    path.parent.mkdir(parents=True)
    records = [
        {"type": "session_meta", "payload": {"id": identifier, "source": "cli"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "live reply"}},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    executable = tmp_path / "codex"
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    script = "import sys; h=open(sys.argv[1], 'a'); print('ready', flush=True); sys.stdin.readline()"
    with subprocess.Popen([str(executable), "-c", script, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            session = {"name": "work2", "provider": "codex", "authHome": str(home), "conversation": {"id": "old"}}
            output = io.StringIO()
            ctx = {"service": {"get_session": lambda name: session}, "out": output.write}
            assert handle_conversation(["work2", "--pid", str(child.pid), "--tail", "1", "--json"], ctx) == 0
            page = json.loads(output.getvalue())
            assert page["ok"] and page["status"] == "ok"
            assert page["resolution_status"] == "resolved" and page["conversation_id"] == identifier
            assert page["resolution_method"] == "process_open_rollout"
            assert [entry["text"] for entry in page["entries"]] == ["live reply"]
        finally:
            child.terminate()
            child.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc evidence")
def test_remote_controlled_tui_pid_resolves_through_the_app_server(tmp_path):
    """With remote control on, the app-server writes the rollout and the TUI holds none."""
    identifier = "22222222-2222-4222-8222-222222222222"
    home = tmp_path / "profile"
    path = home / "sessions" / f"rollout-{identifier}.jsonl"
    path.parent.mkdir(parents=True)
    records = [
        {"type": "session_meta", "payload": {"id": identifier, "source": "vscode"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "remote reply"}},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    executable = tmp_path / "codex"
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    script = "import sys; h=sys.argv[1:] and open(sys.argv[1], 'a'); print('ready', flush=True); sys.stdin.readline()"
    children = [subprocess.Popen([str(executable), "-c", script, *extra], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True) for extra in ([], [str(path)])]
    try:
        tui, server = children
        assert all(child.stdout.readline().strip() == "ready" for child in children)
        session = {"name": "work2", "provider": "codex", "authHome": str(home)}
        base_dir = tmp_path / "cdx"

        def run():
            output = io.StringIO()
            ctx = {"service": {"get_session": lambda name: session, "base_dir": str(base_dir)}, "out": output.write}
            assert handle_conversation(["work2", "--pid", str(tui.pid), "--tail", "1", "--json"], ctx) == 0
            return json.loads(output.getvalue())

        assert run()["reason"] == "native_conversation_identity_unavailable"
        endpoint = base_dir / "state" / "remote" / "work2.endpoint.json"
        endpoint.parent.mkdir(parents=True)
        endpoint.write_text(json.dumps({"pid": os.getpid(), "tui_pid": tui.pid, "server_pid": server.pid}))
        page = run()
        assert page["status"] == "ok" and page["conversation_id"] == identifier
        assert page["resolution_method"] == "app_server_open_rollout"
        assert [entry["text"] for entry in page["entries"]] == ["remote reply"]
        # A later launch of the same session took the pointer: the TUI is still
        # found through its own launch's endpoint file.
        launch = endpoint.with_name(f"work2@{os.getpid()}.endpoint.json")
        launch.write_text(endpoint.read_text())
        endpoint.write_text(json.dumps({"pid": os.getpid(), "tui_pid": 1, "server_pid": 1}))
        assert run()["conversation_id"] == identifier
    finally:
        for child in children:
            child.terminate()
            child.wait(timeout=5)
