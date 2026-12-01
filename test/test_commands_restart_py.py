import io
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import provider_runtime, remote_claude, remote_codex, restart
from src.cli import main
from src.remote_control import Endpoint, EventLog, endpoint_file


def until(read, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = read()
        if result:
            return result
        time.sleep(0.01)
    pytest.fail("The fake launch did not reach the expected state.")


@pytest.fixture
def fake_launch(tmp_path, monkeypatch):
    base = str(tmp_path)
    inbox = tmp_path / "inbox"
    transcript = tmp_path / "transcript.jsonl"
    adapter = Mock(conversation_id="fake-original")
    adapter._transcript.return_value = transcript
    child = Mock(returncode=None)
    child.poll.side_effect = lambda: child.returncode
    child.terminate.side_effect = lambda: setattr(child, "returncode", 0)
    if os.name == "nt":
        monkeypatch.setattr(remote_claude, "_stop_tui", lambda process: process.terminate())
    result = []
    thread = threading.Thread(target=lambda: result.append(remote_claude.run_channel_loop(
        base_dir=base, name="work", adapter=adapter, start_tui=lambda _: child, inbox=inbox,
    )), daemon=True)
    thread.start()
    until(lambda: Path(endpoint_file(base, "work", os.getpid())).exists())

    def command(*args):
        out = io.StringIO()
        code = main(["restart", "work", *args, "--json"], {
            "stdout": out,
            "service": {
                "base_dir": base,
                "get_session": lambda _: {"launch": {"remote_control": True}},
            },
        })
        return code, json.loads(out.getvalue())["restart"]

    def message():
        return until(lambda: next(iter(inbox.read_text(encoding="utf-8").splitlines()), "") if inbox.exists() else "")

    def transcript_rows(*rows):
        with transcript.open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def start_turn(typed=None):
        if typed is not None:
            transcript_rows({"type": "user", "origin": {"kind": "human"}, "message": {"content": typed}})
            return
        delivered = json.loads(message())
        assert delivered["text"] == restart.HANDOFF_REQUEST
        transcript_rows({
            "type": "user", "origin": {"kind": "channel", "server": "cdx"},
            "message": {"content": f'<channel source="cdx">[{delivered["from"]}] {delivered["text"]}</channel>'},
        })

    def assist(text):
        transcript_rows({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})

    def finish():
        transcript_rows({"type": "system", "subtype": "turn_duration"})

    yield command, child, result, start_turn, assist, finish
    if thread.is_alive():
        child.returncode = 0
    thread.join(10)
    assert not thread.is_alive()


def test_restart_returns_immediately_and_relaunches_only_after_the_turn_finishes(fake_launch, tmp_path, monkeypatch):
    command, child, result, start_turn, assist, finish = fake_launch
    code, status = command("--pid", str(os.getpid()))
    assert code == 0
    assert status["state"] == "waiting"

    start_turn()
    assist("Checked the tests. Continue in the same workspace.")
    # Let the launcher ingest the assistant text while the turn is still open.
    event_path = Path(restart.events_file(str(tmp_path), "work", os.getpid()))
    until(lambda: '"event": "assistant"' in event_path.read_text(encoding="utf-8"))
    child.terminate.assert_not_called()
    assert command("--status")[1]["state"] == "waiting"

    finish()
    replacement = until(lambda: result)
    handoff = replacement[0]
    assert isinstance(handoff, restart.RestartReady)
    child.terminate.assert_called_once()
    assert command("--status")[1]["state"] == "relaunching"
    new_pid = os.getpid() + 1

    def spawn(argv, **kwargs):
        assert argv[3:7] == ["start", "work", "--dir", str(tmp_path)]
        assert argv[argv.index("--project") + 1] == str(tmp_path)
        assert kwargs["env"]["CDX_HOME"] == str(tmp_path)
        prompt_path = Path(argv[argv.index("--prompt-file") + 1])
        assert prompt_path.read_text(encoding="utf-8") == (
            f"{restart.HANDOFF_PREFIX}\n\nChecked the tests. Continue in the same workspace."
        )
        restart._write_private(endpoint_file(str(tmp_path), "work", new_pid), json.dumps({"pid": new_pid}))
        Path(restart.events_file(str(tmp_path), "work", new_pid)).write_text('{"event": "ready"}\n', encoding="utf-8")
        return Mock(pid=new_pid, **{"poll.return_value": None, "wait.return_value": 0})

    monkeypatch.setattr(restart.subprocess, "Popen", spawn)
    ctx = {"env": {}, "service": {"base_dir": str(tmp_path)}}
    assert restart.launch_replacement(handoff, "work", str(tmp_path), ctx, project_path=str(tmp_path)) == 0
    code, status = command("--status")
    assert code == 0
    assert status["state"] == "completed"
    assert status["new_pid"] == new_pid
    assert status["started_at"] <= status["handoff_at"] <= status["finished_at"]


def test_restart_timeout_leaves_launch_running(fake_launch):
    command, child, result, _, _, _ = fake_launch
    code, status = command("--wait", "--timeout", "0.5")
    assert code == 1
    assert status["state"] == "failed"
    assert "Timed out" in status["reason"]
    assert status["new_pid"] is None
    child.terminate.assert_not_called()
    assert not result


def test_restart_empty_finished_reply_leaves_launch_running(fake_launch):
    command, child, result, start_turn, assist, finish = fake_launch
    command()
    # An unrelated completed turn after the request cannot become the handoff.
    start_turn("An unrelated request")
    assist("Unrelated reply")
    finish()
    start_turn()
    assist("  ")
    finish()
    status = until(lambda: (record := command("--status")[1])["state"] == "failed" and record)
    assert "empty" in status["reason"]
    child.terminate.assert_not_called()
    assert not result


def test_restart_correlates_codex_events_even_before_dispatch_is_logged(tmp_path):
    base = str(tmp_path)
    log = EventLog(base, "work")
    with Endpoint(base, "work") as endpoint:
        job = restart.RestartRequest(endpoint, 5)
        job.start()
        assert endpoint.next_request(1)["text"] == restart.HANDOFF_REQUEST
        log.append("assistant", text="The handoff", turn_id="handoff")
        log.append("assistant", text="Something else", turn_id="unrelated")
        log.append("done", turn_id="unrelated")
        log.append("done", turn_id="handoff")
        log.append("dispatched", turn_id="handoff", **{"from": job.sender})
        with pytest.raises(restart.RestartReady) as ready:
            endpoint.next_request(5)
        assert ready.value.handoff == "The handoff"


def test_replacement_codex_tui_receives_the_initial_handoff(tmp_path, monkeypatch):
    session = {"name": "work", "provider": "codex", "authHome": str(tmp_path), "launch": {"remote_control": True}}
    monkeypatch.setattr(provider_runtime, "_stream_is_tty", lambda _: True)
    prompt = f"{restart.HANDOFF_PREFIX}\n\nContinue from the verified state."
    plan = provider_runtime._remote_codex_plan(session, "launch", str(tmp_path), {}, str(tmp_path), prompt)
    args = remote_codex.tui_args(plan["args"], 1234)
    assert args[-2:] == ["--", prompt]
    assert args.index("--remote") < args.index("--")
