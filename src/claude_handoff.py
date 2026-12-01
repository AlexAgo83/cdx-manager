"""Automatic handoffs for the Claude channel launcher."""

import json
import os
import re
import shlex
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DEFAULT_THRESHOLD = 60
RELAUNCH_ENV = "CDX_HANDOFF_RELAUNCH"
TERMINAL_TASK_STATES = {"completed", "failed", "killed", "stopped", "cancelled", "canceled"}
TASK_NOTIFICATION = re.compile(r"<task-notification>\s*<task-id>([^<]+)</task-id>\s*<status>([^<]+)</status>")


def normalize_threshold(value):
    from .errors import CdxError

    if not re.fullmatch(r"[0-9]{1,3}", str(value)) or not 1 <= int(value) <= 100:
        raise CdxError("Handoff threshold must be a whole percentage from 1 to 100.")
    return int(value)


def handoff_threshold(launch):
    value = launch.get("handoff_threshold")
    return value if type(value) is int and 1 <= value <= 100 else DEFAULT_THRESHOLD


def handoff_enabled(session):
    return session.get("provider") == "claude" and (session.get("launch") or {}).get("handoff") is True


def _read_record(path):
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


@contextmanager
def _lock(path, *, nonblocking=False):
    import fcntl

    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield


def _activity_hook(state_path, session_id, stdin):
    """Share the provider's idle signal and fence tool starts during shutdown."""
    event = json.load(stdin)
    if event.get("session_id") != session_id:
        # /clear and /resume can change the conversation without changing the process.
        activity = "different_session"
    elif event.get("hook_event_name") == "Notification" and event.get("notification_type") == "idle_prompt":
        activity = "idle"
    elif event.get("hook_event_name") in {"PreToolUse", "UserPromptSubmit", "SessionStart"}:
        activity = "busy"
    else:
        return 0
    with _lock(state_path.with_suffix(".lock")):
        previous = _read_record(state_path).get("activity")
        if previous == "retiring":
            if activity != "idle":
                print("CDX is opening the handoff in a fresh conversation.", file=sys.stderr)
                return 2
        elif previous != "different_session":
            state_path.write_text(json.dumps({"activity": activity}), encoding="utf-8")
    return 0


class AutomaticHandoff:
    def __init__(self, base_dir, name, conversation_id, threshold, stem):
        self.conversation_id = conversation_id
        self.threshold = threshold
        self.activity_path = Path(stem + ".activity.json")
        self.context_path = Path(stem + ".context.json")
        self.note_path = Path(base_dir).resolve() / "state" / "handoff" / f"{name}.md"
        self.sender = f"cdx-handoff-{uuid.uuid4().hex}"
        self.staging_path = self.note_path.with_name(f".{name}.{self.sender}.md")
        self.deadline = None
        self.phase = "watching"
        self.tasks = set()
        self.tools = set()
        self.pending_background = False
        self.pending = []

    def settings(self):
        command = shlex.join([sys.executable, os.path.abspath(__file__), str(self.activity_path), self.conversation_id])
        hook = {"type": "command", "command": command, "timeout": 10, "onFailure": "block"}
        files = [("Edit", str(self.staging_path)), ("Read", str(self.note_path))]
        # A Claude file rule is a glob. Only grant it when the path is literal.
        allow = [f"{tool}(/{path})" for tool, path in files if not any(char in path for char in "\\*?[\r\n")]
        return {"permissions": {"allow": allow}, "hooks": {
            "Notification": [{"matcher": "idle_prompt", "hooks": [hook]}],
            "SessionStart": [{"hooks": [hook]}],
            "UserPromptSubmit": [{"hooks": [hook]}],
            "PreToolUse": [{"hooks": [hook]}],
        }}

    def track_tasks(self, lines):
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            message = row.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for part in content if isinstance(content, list) else []:
                if not isinstance(part, dict):
                    continue
                if row.get("type") == "assistant" and part.get("type") == "tool_use" and isinstance(part.get("id"), str):
                    self.tools.add(part["id"])
                if row.get("type") == "user" and part.get("type") == "tool_result" and isinstance(part.get("tool_use_id"), str):
                    self.tools.discard(part["tool_use_id"])
            result = row.get("toolUseResult")
            if isinstance(result, dict):
                for key in ("backgroundTaskId", "taskId"):
                    task = result.get(key)
                    if isinstance(task, str) and task:
                        self.tasks.add(task)
                if result.get("status") in ("async_launched", "remote_launched") and isinstance(result.get("agentId"), str):
                    self.tasks.add(result["agentId"])
            subtype = row.get("subtype") if row.get("type") == "system" else None
            if subtype == "turn_duration":
                counts = (row.get("pendingBackgroundAgentCount"), row.get("pendingWorkflowCount"))
                self.pending_background = any(type(count) is int and count > 0 for count in counts)
            if subtype and isinstance(row.get("task_id"), str):
                task = row["task_id"]
                if subtype == "task_started":
                    self.tasks.add(task)
                elif (subtype == "task_notification" and row.get("status") in TERMINAL_TASK_STATES
                      or subtype == "task_updated" and (row.get("patch") or {}).get("status") in TERMINAL_TASK_STATES):
                    self.tasks.discard(task)
            origin = row.get("origin")
            attachment = row.get("attachment")
            if isinstance(attachment, dict):
                if attachment.get("commandMode") == "task-notification":
                    self._task_notification(attachment.get("prompt"))
                if attachment.get("type") == "task_status" and isinstance(attachment.get("taskId"), str):
                    if attachment.get("status") in TERMINAL_TASK_STATES:
                        self.tasks.discard(attachment["taskId"])
                    else:
                        self.tasks.add(attachment["taskId"])
            if row.get("type") == "user" and isinstance(origin, dict) and origin.get("kind") == "task-notification":
                for part in content if isinstance(content, list) else [{"text": content}]:
                    if isinstance(part, dict):
                        self._task_notification(part.get("text"))

    def _task_notification(self, text):
        match = TASK_NOTIFICATION.search(text) if isinstance(text, str) else None
        if match and match[2] in TERMINAL_TASK_STATES:
            self.tasks.discard(match[1])

    def observe(self, kind, fields):
        if kind == "working":
            prompt = fields.get("prompt")
            if self.pending and prompt == self.pending[0]:
                self.pending.pop(0)
            if self.phase == "requested" and prompt and prompt.startswith(f"[{self.sender}] "):
                self.phase = "writing"
            elif not fields.get("background") and self.phase in {"requested", "writing", "written"}:
                self.cancel()
        elif kind == "done" and self.phase == "writing":
            self.phase = "written"
        elif kind == "interrupted" and self.phase in {"requested", "writing", "written"}:
            self.cancel()

    def cancel(self):
        self.phase = "cancelled"
        self.pending.clear()

    def context_reached(self):
        from .claude_status_line import _pct

        context = _read_record(self.context_path)
        pct = _pct(context.get("used_pct"))
        return context.get("session_id") == self.conversation_id and pct is not None and pct >= self.threshold

    def _request(self, inbox, log):
        from .restart import DEFAULT_TIMEOUT

        self.note_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        text = (
            f"Use the Write tool to save a concise Markdown handoff to {json.dumps(str(self.staging_path), ensure_ascii=False)}. "
            f"CDX will publish it at {json.dumps(str(self.note_path), ensure_ascii=False)}. "
            "List open PRs, watched missions, pending operator questions and next steps, with links or IDs where known. "
            "Mention any work still outstanding. Do not start new work. Finish the turn after saving the file."
        )
        self.send(inbox, text, self.sender)
        self.phase = "requested"
        self.deadline = time.monotonic() + DEFAULT_TIMEOUT
        log.append("handoff_requested", note_path=str(self.note_path))

    def send(self, inbox, text, sender=None):
        row = {"text": text, **({"from": sender} if sender else {})}
        with open(inbox, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self.phase != "cancelled" and sender != self.sender:
            self.pending.append((f"[{sender}] {text}" if sender else text).strip())

    def poll(self, *, turn, transcript_complete, inbox, endpoint, log):
        if self.phase in {"requested", "writing", "written"} and time.monotonic() >= self.deadline:
            self.cancel()
            log.append("handoff_failed", reason="Timed out waiting for a finished, idle handoff.")
        busy = turn or self.tasks or self.tools or self.pending or self.pending_background
        if self.phase not in {"watching", "written"} or not transcript_complete or busy:
            return False
        if self.phase == "watching" and not self.context_reached():
            return False
        try:
            with _lock(self.activity_path.with_suffix(".lock"), nonblocking=True):
                if _read_record(self.activity_path).get("activity") != "idle":
                    return False
                if self.phase == "watching":
                    self.activity_path.write_text('{"activity":"busy"}', encoding="utf-8")
                    self._request(inbox, log)
                    return False
                note = self._read_note()
                if not note or not endpoint.pause_requests():
                    return False
                try:
                    from .fs_utils import atomic_write

                    atomic_write(self.note_path, note, mode=0o600)
                    self.activity_path.write_text('{"activity":"retiring"}', encoding="utf-8")
                except OSError:
                    endpoint.resume_requests()
                    raise
        except BlockingIOError:
            return False
        except OSError as error:
            log.append("handoff_failed", reason=str(error))
            self.cancel()
            return False
        log.append("handoff_ready", note_path=str(self.note_path))
        return True

    def _read_note(self):
        # A unique staging file proves this turn wrote the note. Publish it only
        # after the writing turn completes and the provider reports idle again.
        try:
            fd = os.open(self.staging_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            try:
                note = handle.read(64 * 1024 + 1)
            except (OSError, UnicodeError):
                return None
        if not note.strip() or len(note) > 64 * 1024 or "\x00" in note:
            return None
        return note

    def cleanup(self):
        for path in (self.staging_path, self.activity_path, self.activity_path.with_suffix(".lock"), self.context_path):
            try:
                path.unlink()
            except OSError:
                pass


def launch_replacement(note_path, name, cwd, ctx, project_path=None):
    """Replace the launcher process without replacing the pane or starting a resume."""
    from .restart import HANDOFF_PREFIX, replacement_command

    prompt = f"Read the handoff note at {json.dumps(str(note_path), ensure_ascii=False)} before acting. {HANDOFF_PREFIX}"
    argv, env = replacement_command(name, cwd, ctx, ["--prompt", prompt], project_path)
    env[RELAUNCH_ENV] = "1"
    os.execvpe(argv[0], argv, env)


if __name__ == "__main__":
    raise SystemExit(_activity_hook(Path(sys.argv[1]), sys.argv[2], sys.stdin))
