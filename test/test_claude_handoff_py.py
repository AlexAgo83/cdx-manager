import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import claude_handoff, remote_claude
from src.claude_status_line import HANDOFF_CONTEXT_PATH_ENV, record_context
from src.commands import runs
from src.remote_control import Endpoint

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Automatic handoff requires Unix tmux.")


@pytest.fixture
def handoff(tmp_path):
    return claude_handoff.AutomaticHandoff(tmp_path, "supervisor", "original", 60, str(tmp_path / "launch"))


def activity(handoff, event, **fields):
    payload = {"hook_event_name": event, "session_id": handoff.conversation_id, **fields}
    return claude_handoff._activity_hook(handoff.activity_path, handoff.conversation_id, io.StringIO(json.dumps(payload)))


def idle(handoff):
    activity(handoff, "Notification", notification_type="idle_prompt")


@pytest.mark.parametrize(("session_id", "percent", "expected"), [
    ("original", 59.9, False), ("original", 60, True), ("original", 80, True),
    ("different", 100, False), ("original", None, False),
])
def test_handoff_threshold(handoff, tmp_path, session_id, percent, expected):
    record_context(json.dumps({"session_id": session_id, "context_window": {"used_percentage": percent}}),
                   env={"HOME": str(tmp_path), HANDOFF_CONTEXT_PATH_ENV: str(handoff.context_path)})
    assert handoff.context_reached() is expected
    handoff.threshold = 85
    assert not handoff.context_reached()


def test_handoff_waits_for_turn_file_and_background_task(handoff, tmp_path):
    assert handoff.settings()["permissions"]["allow"] == [f"Edit(/{handoff.staging_path})", f"Read(/{handoff.note_path})"]
    inbox = tmp_path / "inbox"
    log = Mock()
    endpoint = Mock()
    endpoint.pause_requests.return_value = True
    args = {"inbox": inbox, "log": log, "endpoint": endpoint, "transcript_complete": True}
    handoff.context_path.write_text('{"session_id":"original","used_pct":65}', encoding="utf-8")

    assert not handoff.poll(turn=False, **args)  # No positive idle evidence.
    idle(handoff)
    assert not handoff.poll(turn=True, **args)
    handoff.track_tasks(['{"type":"assistant","message":{"content":[{"type":"tool_use","id":"active-tool"}]}}'])
    assert not handoff.poll(turn=False, **args)
    assert not inbox.exists()
    handoff.track_tasks(['{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"active-tool"}]}}'])
    assert not handoff.poll(turn=False, **args)
    message = json.loads(inbox.read_text(encoding="utf-8"))
    assert message["from"] == handoff.sender
    assert str(handoff.staging_path) in message["text"]
    assert "watched missions" in message["text"]

    content = f'<channel source="cdx">[{message["from"]}] {message["text"]}</channel>'
    row = {"type": "user", "origin": {"kind": "channel", "server": "cdx"}, "message": {"content": content}}
    state = {}
    for kind, fields in remote_claude.channel_events([json.dumps(row)], state):
        handoff.observe(kind, fields)
    activity(handoff, "PreToolUse")
    assert not handoff.poll(turn=state["turn"], **args)
    handoff.note_path.write_text("Old note.", encoding="utf-8")
    handoff.observe("done", {})
    assert not handoff.poll(turn=False, **args)  # The tool invalidated the previous idle signal.
    idle(handoff)
    assert not handoff.poll(turn=False, **args)  # A previous handoff does not count.
    handoff.staging_path.write_text("Follow PR #12.", encoding="utf-8")

    handoff.track_tasks(['{"type":"user","toolUseResult":{"backgroundTaskId":"job-1"}}'])
    handoff.track_tasks(['{"type":"system","subtype":"turn_duration","pendingWorkflowCount":1}'])
    idle(handoff)
    assert not handoff.poll(turn=False, **args)
    assert handoff.note_path.read_text(encoding="utf-8") == "Old note."
    notification = {"type": "user", "origin": {"kind": "task-notification"}, "message": {
        "content": "<task-notification><task-id>job-1</task-id><status>completed</status></task-notification>",
    }}
    handoff.track_tasks([json.dumps(notification)])
    assert not handoff.poll(turn=False, **args)
    handoff.track_tasks(['{"type":"system","subtype":"turn_duration"}'])
    assert handoff.poll(turn=False, **args)
    assert handoff.note_path.read_text(encoding="utf-8") == "Follow PR #12."
    assert activity(handoff, "PreToolUse") == 2  # A tool cannot start during the stop.


def test_handoff_preserves_accepted_remote_requests(tmp_path):
    with Endpoint(str(tmp_path), "supervisor") as endpoint:
        assert endpoint._enqueue({"op": "send", "text": "operator question"})["ok"]
        assert not endpoint.pause_requests()
        assert endpoint.next_request(timeout=1)["text"] == "operator question"
        assert endpoint.pause_requests()
        assert not endpoint._enqueue({"op": "send", "text": "try again"})["ok"]


def test_handoff_restarts_with_fresh_command_in_same_pane(handoff, tmp_path, monkeypatch):
    command = [sys.executable, "-m", "src.cli"]
    monkeypatch.setattr(runs, "_cdx_self_command", lambda: (command, str(tmp_path)))
    launch = Mock()
    monkeypatch.setattr(os, "execvpe", launch)
    env = {"TMUX": "socket,1,0", "TMUX_PANE": "%42"}
    ctx = {"env": env, "service": {"base_dir": str(tmp_path)}}
    claude_handoff.launch_replacement(handoff.note_path, "supervisor", str(tmp_path), ctx, project_path=str(tmp_path))
    executable, argv, replacement_env = launch.call_args.args
    assert executable == command[0]
    assert argv[:len(command) + 5] == [*command, "start", "supervisor", "--dir", str(tmp_path), "--prompt"]
    assert str(handoff.note_path) in argv[len(command) + 5]
    assert "--resume" not in argv
    assert argv[-4:] == ["--on-busy", "allow", "--project", str(tmp_path)]
    assert {key: replacement_env[key] for key in env} == env


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required for the pane identity smoke test.")
def test_handoff_preserves_tmux_pane_and_profile(tmp_path):
    base_dir = tmp_path / "cdx"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    provider = bin_dir / "claude"
    provider.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
        import json
        import os
        import re
        import shlex
        import subprocess
        import sys
        import time
        from pathlib import Path

        args = sys.argv[1:]
        if args[:2] == ["auth", "status"]:
            print('{"loggedIn": true, "authMethod": "oauth"}')
            raise SystemExit(0)

        conversation = args[args.index("--session-id") + 1]
        home = Path.home()
        transcript = home / ".claude" / "projects" / "workspace" / f"{conversation}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        settings = json.loads(args[args.index("--settings") + 1])
        workspace = Path.cwd()

        def hook(event, **fields):
            command = settings["hooks"][event][0]["hooks"][0]["command"]
            data = {"session_id": conversation, "hook_event_name": event, **fields}
            subprocess.run(shlex.split(command), input=json.dumps(data), text=True, check=True)

        def rows(*records):
            with transcript.open("a", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record) + "\n")

        config = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())
        inbox = Path(config["mcpServers"]["cdx"]["env"]["CDX_CHANNEL_INBOX"])
        hook("SessionStart")
        with (workspace / "launches.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": conversation, "args": args, "pane": os.environ["TMUX_PANE"],
                                     "launcher_pid": os.getppid()}) + "\n")
        if "--" in args:
            while True:
                time.sleep(0.1)
        status = json.loads((home / ".claude" / "settings.json").read_text())["statusLine"]["command"]
        subprocess.run(shlex.split(status), input=json.dumps({
            "session_id": conversation, "context_window": {"used_percentage": 60},
        }), text=True, check=True)
        rows({"type": "system", "subtype": "turn_duration"})
        hook("Notification", notification_type="idle_prompt")
        while not inbox.is_file():
            time.sleep(0.02)

        message = json.loads(inbox.read_text())
        rows({"type": "user", "origin": {"kind": "channel", "server": "cdx"},
              "message": {"content": f'<channel source="cdx">[{message["from"]}] {message["text"]}</channel>'}})
        hook("PreToolUse")
        note_path = json.loads(re.search(r' to ("[^"]+?")\.', message["text"])[1])
        Path(note_path).write_text("Open PR #42. Watch the test mission.", encoding="utf-8")
        rows({"type": "user", "toolUseResult": {"backgroundTaskId": "running-job"}},
             {"type": "system", "subtype": "turn_duration"})
        hook("Notification", notification_type="idle_prompt")
        (workspace / "task-running").touch()
        while not (workspace / "task-finished").exists():
            time.sleep(0.02)
        rows({"type": "system", "subtype": "task_notification", "task_id": "running-job", "status": "completed"})
        while True:
            time.sleep(0.1)
    '''), encoding="utf-8")
    provider.chmod(0o700)

    package_root = str(Path(claude_handoff.__file__).resolve().parents[1])
    env = {
        "CDX_HOME": str(base_dir), "CDX_DISABLE_UPDATE_CHECK": "1", "PYTHONPATH": package_root,
        "HOME": str(tmp_path), "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"]]),
    }
    cli = [sys.executable, "-m", "src.cli"]
    for args in (["add", "claude", "supervisor"], ["config", "supervisor", "handoff", "on"]):
        result = subprocess.run([*cli, *args], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    socket_name = f"cdx-handoff-{uuid.uuid4().hex[:12]}"
    tmux_command = ["tmux", "-L", socket_name]

    def tmux(*args):
        result = subprocess.run([*tmux_command, *args], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def wait_for(check):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.02)
        pytest.fail(tmux("capture-pane", "-p", "-t", "hq-supervisor"))

    launch_log = tmp_path / "launches.jsonl"

    def both_launches():
        lines = launch_log.read_text(encoding="utf-8").splitlines()
        return lines if len(lines) == 2 else None

    tmux("-f", os.devnull, "new-session", "-d", "-s", "hq-supervisor", "-c", str(tmp_path),
         shlex.join([*cli, "start", "supervisor", "--dir", str(tmp_path)]),
         ";", "set-option", "-t", "hq-supervisor", "@cdx-profile", "supervisor")
    try:
        display = "#{session_name} #{pane_id} #{@cdx-profile}"
        identity = tmux("display-message", "-p", "-t", "hq-supervisor", display)
        assert identity.split()[::2] == ["hq-supervisor", "supervisor"]
        wait_for(lambda: "agent-alert hook?" in tmux("capture-pane", "-p", "-t", "hq-supervisor"))
        tmux("send-keys", "-t", "hq-supervisor", "n", "Enter")
        wait_for((tmp_path / "task-running").exists)
        time.sleep(0.5)
        note = base_dir / "state" / "handoff" / "supervisor.md"
        assert not note.exists()

        (tmp_path / "task-finished").touch()
        launches = wait_for(both_launches)
        first, second = map(json.loads, launches)
        assert second["id"] != first["id"]
        assert second["launcher_pid"] == first["launcher_pid"]
        assert second["pane"] == first["pane"] == identity.split()[1]
        assert identity == tmux("display-message", "-p", "-t", "hq-supervisor", display)
        assert str(note) in second["args"][-1]
        assert "--resume" not in second["args"]
        assert note.read_text(encoding="utf-8") == "Open PR #42. Watch the test mission."
    finally:
        subprocess.run([*tmux_command, "kill-server"], env=env, capture_output=True)
