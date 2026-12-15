"""Incremental, read-only conversation pages from provider JSONL transcripts."""

import base64
import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import PROVIDERS
from .errors import CdxError
from .fs_utils import atomic_write
from .interactive_usage import conversation_transcript, resolve_transcript

MAX_LINE_BYTES = 1024 * 1024
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_BACKGROUND_TASK_BYTES = 8 * 1024 * 1024
MAX_BACKGROUND_CACHE_BYTES = 256 * 1024
MAX_CURSOR_NAMES_BYTES = 2048
REDACTED = "[REDACTED]"


def _redact(text):
    # There is no shared transcript redactor; launch argument redaction only
    # hides prompt argv. Do not read credential stores to discover secrets.
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)", REDACTED, text, flags=re.S)
    # "[secret: NAME]" names a vault entry and carries no value: keep it, so a chat client can match the
    # message it delivered (2026-12-12: it came back as "[[REDACTED]]" and stayed pending).
    text = re.sub(r"(?i)(?<!\[)\b(?:[\w.-]*(?:password|passwd|secret|api[_-]?key|token)|authorization)\b[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)", REDACTED, text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+", REDACTED, text)
    text = re.sub(r"\b(?:sk-[a-zA-Z0-9_-]+|gh[pousr]_[a-zA-Z0-9]+|github_pat_[a-zA-Z0-9_]+|AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|xox[baprs]-[a-zA-Z0-9-]+|AIza[a-zA-Z0-9_-]+)\b", REDACTED, text)
    text = re.sub(r"\beyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b", REDACTED, text)
    text = re.sub(r"https?://(?:hooks\.slack\.com/services|(?:discord(?:app)?\.com)/api/webhooks)/[^\s\"'<>]+", REDACTED, text)
    return re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", text)


def _entry(role, text="", name=None, summary=None, at=None):
    return {"role": role, "text": _redact(text), "tool_name": _redact(name) if name else None,
            "tool_summary": summary, "at": at, "id": None}


_IMAGE = re.compile(r"\.(?:png|jpe?g|webp|gif)$", re.I)


def _sent_files(block):
    """Images a Claude session sent to its user (SendUserFile): absolute paths only, at most 8. A reader such
    as Jarvis HQ shows them in place of the bare tool line; the files themselves are never read here."""
    if block.get("type") != "tool_use" or block.get("name") != "SendUserFile":
        return []
    files = (block.get("input") or {}).get("files") if isinstance(block.get("input"), dict) else None
    if not isinstance(files, list):
        return []
    return [f for f in files if isinstance(f, str) and f.startswith("/") and len(f) < 1024 and _IMAGE.search(f)][:8]


def _tool_name(message, names, result=False):
    identifier = message.get("call_id") or message.get("tool_use_id") or message.get("id")
    key = hashlib.sha256(identifier.encode()).hexdigest() if isinstance(identifier, str) else None
    name = message.get("name") or (names.get(key) if result else None)
    name = _redact(name) if isinstance(name, str) else "tool"
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.:/-]{0,99}", name):
        name = "tool"
    if key and not result:
        if len(names) >= 100:
            names.pop(next(iter(names)))
        names[key] = name
    return name


# Codex injects instructions and turn context as user-role messages; these
# prefixes mirror its contextual-user-message markers.
_CODEX_CONTEXT_PREFIXES = (
    "# AGENTS.md instructions", "<user_instructions>", "<environment_context>", "<skill>",
    "<turn_aborted>", "<subagent_notification>",
)


def _conversation_record(provider, kind):
    # Provider bookkeeping can carry the same text as real conversation records.
    # Claude Code records messages typed while the agent works as queued_command attachments.
    if provider == "antigravity" and kind in AGY_STEPS:
        return True
    return kind == "response_item" if provider == "codex" else kind in ("user", "assistant", "attachment")


def _codex_error_message(payload):
    kind = payload.get("type")
    if kind == "task_complete":
        error = payload.get("error")
    elif kind in ("error", "stream_error"):
        error = payload
    else:
        return None
    message = error.get("message") if isinstance(error, dict) else None
    return message if isinstance(message, str) and message.strip() else None


AGY_STEPS = ("USER_INPUT", "PLANNER_RESPONSE")


def _antigravity_entries(record, stamp):
    """agy's plain transcript (brain/<id>/.system_generated/logs/transcript_full.jsonl):
    one step per line, typed in the TUI or sent through stream-json alike."""
    content = record.get("content") if isinstance(record.get("content"), str) else ""
    if record.get("type") == "USER_INPUT":
        # The prompt is wrapped with agy's own context blocks; keep only the request.
        match = re.search(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", content, re.S)
        return [_entry("user", match.group(1) if match else content, at=stamp)]
    entries = [_entry("assistant", content, at=stamp)] if content.strip() else []
    calls = record.get("tool_calls") if isinstance(record.get("tool_calls"), list) else []
    return entries + [_entry("tool", name=_tool_name(call, {}) if isinstance(call, dict) else "tool",
                             summary="Call recorded", at=stamp) for call in calls]


def _queued_prompt(record):
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    # Print mode (cdx remote control) records an operator prompt without an origin.
    origin = attachment.get("origin")
    # A cdx channel message that arrives mid-turn is absorbed as a queued command too.
    channel = (origin or {}).get("kind") == "channel" and origin.get("server") == "cdx"
    if (origin or {}).get("kind") != "human" and not channel and not (origin is None and attachment.get("commandMode") == "prompt"):
        return None
    return attachment.get("prompt")


_CLAUDE_HARNESS_PATTERN = (
    r"\s*<(?P<tag>task-notification|local-command-stdout|local-command-stderr|command-name|command-message|command-args|system-reminder)>"
    r"(?P<body>(?:(?!</(?P=tag)>).)*)</(?P=tag)>\s*"
)
_CLAUDE_HARNESS = re.compile(rf"(?:{_CLAUDE_HARNESS_PATTERN})+", re.S)
_CLAUDE_HARNESS_BLOCK = re.compile(_CLAUDE_HARNESS_PATTERN, re.S)
# Claude Code wraps long pasted text in matching tags; show only the pasted text.
_CLAUDE_PASTED = re.compile(r'<pasted_content id="([0-9A-Za-z]{1,32})">\n?(.*?)\n?</pasted_content id="\1">', re.S)
# A whole message delivered through cdx's Claude Code channel (claude_channel.py).
_CLAUDE_CHANNEL = re.compile(r'\A\s*<channel source="cdx"[^>]*>\n?(.*?)\n?</channel>\s*\Z', re.S)


def _channel_message(record):
    content = (record.get("message") or {}).get("content")
    text = content if isinstance(content, str) else "".join(
        block.get("text", "") for block in content or [] if isinstance(block, dict) and block.get("type") == "text")
    return bool(_CLAUDE_CHANNEL.match(text))


_CLAUDE_MID_TURN_START = "The user sent a new message while you were working:\n"
_CLAUDE_MID_TURN_END = re.compile(
    r"\n+This is how Claude Code surfaces messages the user sends mid-turn[^\n]*"
    r"Address the message above as you continue this turn\.\s*\Z"
)


def _claude_user_content(content):
    """Remove complete harness wrappers, preserving ordinary prose and images."""
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    if not isinstance(blocks, list):
        return content
    blocks = [dict(block) if isinstance(block, dict) else block for block in blocks]
    texts = [block for block in blocks if isinstance(block, dict)
             and block.get("type") == "text" and isinstance(block.get("text"), str)]
    for block in texts:
        block["text"] = _CLAUDE_PASTED.sub(r"\2", block["text"])
        channel = _CLAUDE_CHANNEL.match(block["text"])
        if channel:
            block["text"] = channel.group(1)
    # Require both anchored boundaries; a quoted sentence alone is user content.
    if texts and texts[0]["text"].startswith(_CLAUDE_MID_TURN_START):
        end = _CLAUDE_MID_TURN_END.search(texts[-1]["text"])
        if end:
            texts[-1]["text"] = texts[-1]["text"][:end.start()]
            texts[0]["text"] = texts[0]["text"][len(_CLAUDE_MID_TURN_START):].strip("\n")
    return [block for block in blocks if not (
        isinstance(block, dict) and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and (not block["text"].strip() or _CLAUDE_HARNESS.fullmatch(block["text"]))
    )]


def _record_stamp(record, key="timestamp"):
    stamp = record.get(key)
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return stamp


def _entries(provider, record, names):
    if not isinstance(record, dict):
        return []
    event = provider == "codex" and record.get("type") == "event_msg"
    if not event and not _conversation_record(provider, record.get("type")):
        return []
    # Claude Code marks its own user-role notes (image size hints, caveats) as isMeta, and
    # also the operator's messages delivered through cdx's channel: keep only those.
    if provider == "claude" and record.get("isMeta") and not _channel_message(record):
        return []
    agy_step = provider == "antigravity" and record.get("type") in AGY_STEPS
    stamp = _record_stamp(record, "created_at" if agy_step else "timestamp")
    if agy_step:
        return _antigravity_entries(record, stamp)
    if provider == "codex":
        message = record.get("payload")
    elif record.get("type") == "attachment":
        prompt = _queued_prompt(record)
        message = {"role": "user", "content": prompt} if isinstance(prompt, (str, list)) else None
    else:
        message = record.get("message")
    if not isinstance(message, dict):
        return []
    if event:
        error = _codex_error_message(message)
        return [_entry("error", error, at=stamp)] if error else []
    kind = message.get("type")
    if isinstance(kind, str) and (kind.endswith("_call") or kind.endswith("_call_output")):
        result = kind.endswith("output")
        tool = message
        if not message.get("name") and kind not in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
            tool = {**message, "name": kind.removesuffix("_output").removesuffix("_call")}
        name = _tool_name(tool, names, result)
        return [_entry("tool", name=name, summary="Result recorded" if result else "Call recorded", at=stamp)]
    role = message.get("role") or record.get("type")
    if role not in ("user", "assistant", "tool"):
        return []
    if role == "tool":
        return [_entry("tool", name=_tool_name(message, names, True), summary="Result recorded", at=stamp)]
    content = message.get("content")
    if provider == "claude" and role == "user":
        content = _claude_user_content(content)
    if isinstance(content, str):
        return [_entry(role, content, at=stamp)]
    if not isinstance(content, list):
        return []
    entries = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
            if provider == "codex" and role == "user" and block["text"].lstrip().startswith(_CODEX_CONTEXT_PREFIXES):
                continue
            entries.append(_entry(role, block["text"], at=stamp))
        elif (kind == "thinking" and provider == "claude" and record.get("thinkingDisplay") == "updates"
              and isinstance(block.get("thinking"), str) and block["thinking"].strip()):
            # Claude Code shows these progress updates in the terminal ("· summary"): the chat shows them too.
            entries.append({**_entry(role, block["thinking"].strip(), at=stamp), "kind": "progress"})
        elif kind in ("tool_use", "tool_result"):
            name = _tool_name(block, names, kind == "tool_result")
            entry = _entry("tool", name=name, summary="Call recorded" if kind == "tool_use" else "Result recorded", at=stamp)
            if provider == "claude" and (files := _sent_files(block)):
                entry["files"] = files
            entries.append(entry)
    if provider == "claude" and role == "user" and not any(e["role"] == "user" for e in entries):
        if any(isinstance(block, dict) and block.get("type") == "image" for block in content):
            entries.append(_entry("user", at=stamp))
    return entries


def _anchor(handle, offset):
    handle.seek(max(0, offset - 128))
    return hashlib.sha256(handle.read(min(offset, 128))).hexdigest()


def _field_start(prefix, field, start=0):
    """Find an object field before any incomplete value in a bounded prefix."""
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"\s*")
    try:
        start = whitespace.match(prefix, start).end()
        if prefix[start] != "{":
            return None
        start += 1
        while True:
            start = whitespace.match(prefix, start).end()
            key, end = decoder.raw_decode(prefix, start)
            if not isinstance(key, str):
                return None
            end = whitespace.match(prefix, end).end()
            if prefix[end] != ":":
                return None
            start = whitespace.match(prefix, end + 1).end()
            if key == field:
                return start
            _, end = decoder.raw_decode(prefix, start)
            end = whitespace.match(prefix, end).end()
            if prefix[end] != ",":
                return None
            start = end + 1
    except (ValueError, IndexError, RecursionError):
        return None


def _prefix_string(prefix, field, start=0):
    at = _field_start(prefix, field, start)
    try:
        value, _ = json.JSONDecoder().raw_decode(prefix, at) if at is not None else (None, 0)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, str) else None


def _oversized_entry(provider, prefix, names=None):
    prefix = prefix.decode("utf-8", errors="replace")
    stamp = _prefix_string(prefix, "timestamp")
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        stamp = None
    kind = _field_start(prefix, "type")
    try:
        value, _ = json.JSONDecoder().raw_decode(prefix, kind) if kind is not None else (None, 0)
    except (ValueError, RecursionError):
        value = None
    if not _conversation_record(provider, value):
        return None
    if value == "attachment":
        # An oversized queued message carries a pasted image; keep its leading text when readable.
        attachment = _field_start(prefix, "attachment")
        if attachment is None or '"queued_command"' not in prefix[attachment:attachment + 200]:
            return None
        text = _field_start(prefix, "text", prefix.find("{", prefix.find('"prompt"', attachment)))
        try:
            text, _ = json.JSONDecoder().raw_decode(prefix, text) if text is not None else ("", 0)
        except (ValueError, RecursionError):
            text = ""
        blocks = _claude_user_content([{"type": "text", "text": text}]) if isinstance(text, str) else []
        return _entry("user", blocks[0]["text"] if blocks else "")
    message = _field_start(prefix, "payload" if provider == "codex" else "message")
    if message is None or prefix[message:message + 1] != "{":
        return None
    payload_kind = _prefix_string(prefix, "type", message) if provider == "codex" else None
    if payload_kind and (payload_kind.endswith("_call") or payload_kind.endswith("_call_output")):
        # A huge Codex tool call or output (a long command log) is still a tool step: keep it in its run.
        tool = {"call_id": _prefix_string(prefix, "call_id", message), "name": _prefix_string(prefix, "name", message)}
        result = payload_kind.endswith("output")
        return _entry("tool", name=_tool_name(tool, names if names is not None else {}, result),
                      summary="Result recorded" if result else "Call recorded", at=stamp)
    role = _field_start(prefix, "role", message)
    if role is None and provider != "codex":
        role = _field_start(prefix, "type")
    try:
        value, _ = json.JSONDecoder().raw_decode(prefix, role) if role is not None else (None, 0)
    except (ValueError, RecursionError):
        value = None
    if provider == "claude" and value == "user":
        # A large tool result (an image read) is tool output, never an operator message.
        content = _field_start(prefix, "content", message)
        if content is not None and '"tool_result"' in prefix[content:content + 300]:
            return _entry("tool", name="tool", summary="Result recorded", at=stamp)
    return _entry(value if value in ("user", "assistant", "tool") else "tool",
                  "[élément trop volumineux ignoré]", at=stamp)


REVERSE_BLOCK_BYTES = 64 * 1024
TAIL_NAME_LOOKBACK_BYTES = 64 * 1024


def _encode_cursor(handle, identity, offset, index, names):
    names = dict(names)
    while len(json.dumps(names, separators=(",", ":")).encode()) > MAX_CURSOR_NAMES_BYTES:
        names.pop(next(iter(names)))
    state = {"v": 1, "file": identity, "offset": offset, "index": index,
             "anchor": _anchor(handle, offset), "names": names}
    return base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode()).decode()


def _reverse_records(handle, end, floor=0, markers=(), *, at_line_start=False):
    """Yield line positions and bounded prefixes, including an incomplete tail."""
    position, line_end, length, prefix = end, end, 0, b""
    while position > floor:
        start = max(floor, position - REVERSE_BLOCK_BYTES)
        handle.seek(start)
        block = handle.read(position - start)
        right = len(block)
        # A marker-free block can only contribute matches through a record
        # spanning its edges. Keep those fragments and skip the interior.
        skip_interior = markers and not any(marker in block for marker in markers)
        first_newline = block.find(b"\n") if skip_interior else -1
        while right:
            newline = block.rfind(b"\n", 0, right)
            left = newline + 1
            part = block[left:right]
            length += len(part)
            prefix = (part + prefix)[:MAX_LINE_BYTES + 1]
            if newline < 0:
                break
            if length:
                yield start + left, line_end, prefix, length
            if skip_interior:
                newline = first_newline
                left = newline + 1
                skip_interior = False
            line_end = start + left
            length, prefix, right = 1, b"\n", newline
        position = start
    if length and (floor == 0 or at_line_start):
        yield floor, line_end, prefix, length


_CLAUDE_TASK_KINDS = {"Bash": "shell", "Monitor": "monitor", "Agent": "subagent", "Task": "subagent", "Workflow": "workflow"}
_CLAUDE_TASK_STATES = {"completed": "completed", "failed": "failed", "killed": "stopped"}
_TASK_NOTIFICATION_FIELD = re.compile(r"<(task-id|tool-use-id|status|summary|exit-code|output|output-file|event)>(.*?)</\1>", re.S)
_TASK_EXIT_CODE = re.compile(r"\bexit(?:ed with)? code (-?[0-9]{1,10})\)?\.?\s*$", re.I)


def _claude_blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _claude_message_blocks(record):
    message = record.get("message")
    return _claude_blocks(message.get("content")) if isinstance(message, dict) else []


def _claude_task_launch(block):
    name, identifier, inputs = block.get("name"), block.get("id"), block.get("input")
    if (block.get("type") == "tool_use" and isinstance(name, str) and name in _CLAUDE_TASK_KINDS
            and isinstance(identifier, str) and identifier and isinstance(inputs, dict)
            # Claude Code writes the Agent tool's flag as the string "true".
            and (name in ("Monitor", "Workflow") or inputs.get("run_in_background") in (True, "true"))):
        return identifier, _CLAUDE_TASK_KINDS[name], inputs
    return None


def _claude_task_notices(record):
    if record.get("type") == "user":
        blocks = _claude_message_blocks(record)
    elif record.get("type") == "attachment":
        attachment = record.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("commandMode") != "task-notification":
            return
        blocks = _claude_blocks(attachment.get("prompt"))
    else:
        return
    for block in blocks:
        body = block.get("text")
        if (block.get("type") != "text" or not isinstance(body, str) or "<task-notification>" not in body
                or not _CLAUDE_HARNESS.fullmatch(body)):
            continue
        for notice in _CLAUDE_HARNESS_BLOCK.finditer(body):
            if notice["tag"] != "task-notification":
                continue
            fields = {}
            for key, value in _TASK_NOTIFICATION_FIELD.findall(notice["body"]):
                if key not in ("output", "output-file", "event"):
                    fields.setdefault(key, value.strip())
            if fields.get("task-id") or fields.get("tool-use-id"):
                yield fields


def _task_description(description, fallback=""):
    description = description if isinstance(description, str) and description.strip() else fallback
    return " ".join(_redact(description).split())[:120] if isinstance(description, str) else ""


def _start_background_task(tasks, identifier, kind, description, fallback, stamp):
    if not isinstance(identifier, str) or not identifier or identifier in tasks:
        return
    tasks[identifier] = {"kind": kind, "description": _task_description(description, fallback), "started_at": stamp,
                         "state": "running", "tool_use_id": identifier}


def _finish_background_task(tasks, identifier, state, stamp):
    if isinstance(identifier, str) and identifier in tasks and tasks[identifier]["state"] == "running":
        tasks[identifier]["state"] = state
        if stamp is not None:
            tasks[identifier]["ended_at"] = stamp


def _claude_background_tasks(record, tasks, aliases, stamp):
    for block in _claude_message_blocks(record):
        if record.get("type") == "assistant" and block.get("type") == "tool_use":
            name, identifier, inputs = block.get("name"), block.get("id"), block.get("input")
            if not isinstance(inputs, dict) or not isinstance(name, str):
                continue
            if name == "TaskStop":
                target = inputs.get("task_id") or inputs.get("shell_id")
                if isinstance(target, str):
                    _finish_background_task(tasks, aliases.get(target, target), "stopped", stamp)
            elif launch := _claude_task_launch(block):
                _start_background_task(tasks, identifier, launch[1], inputs.get("description"),
                                       inputs.get("command") or inputs.get("prompt"), stamp)
                if isinstance(identifier, str) and identifier in tasks and isinstance(inputs.get("name"), str):
                    aliases[inputs["name"]] = identifier
        elif record.get("type") == "user" and block.get("type") == "tool_result":
            identifier, result = block.get("tool_use_id"), record.get("toolUseResult")
            if isinstance(identifier, str) and identifier in tasks and isinstance(result, dict):
                for key in ("backgroundTaskId", "taskId", "agentId"):
                    if isinstance(result.get(key), str):
                        aliases[result[key]] = identifier
    for fields in _claude_task_notices(record):
        identifier = fields.get("tool-use-id") or aliases.get(fields.get("task-id"))
        if identifier in tasks:
            if fields.get("task-id"):
                aliases[fields["task-id"]] = identifier
            if state := _CLAUDE_TASK_STATES.get(fields.get("status")):
                _finish_background_task(tasks, identifier, state, stamp)


_CLAUDE_SESSION_MARKERS = (b'"TodoWrite"', b'"task_status"', b'"permission-mode"', b'"pr-link"')


@dataclass
class _BackgroundState:
    tasks: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    session: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    oldest: int | None = None

    def include(self, start):
        self.oldest = start if self.oldest is None else min(self.oldest, start)

    def update_page(self, page):
        page.update((key, value) for key, value in self.session.items() if value is not None)
        if self.links:
            page["pr_links"] = list(self.links.values())


def _scan_background_state(handle, end, provider, include_session, *, offset=0, previous=None):
    state = _BackgroundState()
    if provider == "claude":
        markers = (b'"compact_boundary"', b'"tool_use"', b'"backgroundTaskId"', b'"taskId"', b'"agentId"', b'<task-notification>')
    elif provider == "codex":
        markers = (b'"compacted"', b'"context_compacted"', b'"exec_command_begin"', b'"exec_command_end"')
    else:
        return state, False
    records = []
    track_tasks = True
    scan_markers = markers + _CLAUDE_SESSION_MARKERS if include_session else markers
    floor = offset if previous is not None else max(0, end - MAX_BACKGROUND_TASK_BYTES)
    complete = floor == end
    for start, record_end, prefix, length in _reverse_records(handle, end, floor, scan_markers, at_line_start=previous is not None):
        if record_end == end:
            complete = prefix.endswith(b"\n")
            if length > len(prefix) and not complete:
                handle.seek(end - 1)
                complete = handle.read(1) == b"\n"
        task_record = track_tasks and any(marker in prefix for marker in markers)
        session_record = include_session and any(marker in prefix for marker in _CLAUDE_SESSION_MARKERS)
        if not task_record and not session_record:
            continue
        if length > MAX_LINE_BYTES:
            head = prefix.decode("utf-8", errors="replace")
            if (_prefix_string(head, "type") == "compacted" and provider == "codex"
                    or provider == "claude" and _prefix_string(head, "type") == "system"
                    and _prefix_string(head, "subtype") == "compact_boundary"):
                if previous is not None:
                    return None, False
                if not include_session:
                    break
                track_tasks = False
            continue
        if not prefix.endswith(b"\n"):
            continue
        try:
            record = json.loads(prefix)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if session_record and _claude_session_record(record, state.session, state.links):
            state.include(start)
        if not task_record:
            continue
        if provider == "claude":
            if kind == "system" and record.get("subtype") == "compact_boundary":
                if previous is not None:
                    return None, False
                if not include_session:
                    break
                track_tasks = False
            if kind in ("assistant", "user", "attachment"):
                records.append((start, record))
        elif kind == "compacted":
            if previous is not None:
                return None, False
            break
        elif kind == "event_msg" and isinstance(payload := record.get("payload"), dict):
            if payload.get("type") == "context_compacted":
                if previous is not None:
                    return None, False
                break
            if payload.get("type") in ("exec_command_begin", "exec_command_end"):
                records.append((start, record))

    if previous is not None:
        state.tasks, state.aliases = previous.tasks, previous.aliases
        if previous.oldest is not None:
            state.include(previous.oldest)
        for key, value in previous.session.items():
            state.session.setdefault(key, value)
        for key, value in previous.links.items():
            state.links.setdefault(key, value)
    tasks, aliases = state.tasks, state.aliases
    for start, record in reversed(records):
        had_tasks = bool(tasks)
        stamp = record.get("timestamp")
        if not isinstance(stamp, str):
            stamp = None
        if provider == "claude":
            _claude_background_tasks(record, tasks, aliases, stamp)
        else:
            payload = record["payload"]
            identifier = payload.get("call_id")
            if not isinstance(identifier, str):
                continue
            if payload["type"] == "exec_command_end":
                tasks.pop(identifier, None)
            else:
                command = payload.get("command")
                if isinstance(command, list):
                    command = " ".join(part for part in command if isinstance(part, str))
                _start_background_task(tasks, identifier, "shell", payload.get("description"), command, stamp)
        if tasks and not had_tasks:
            state.include(start)
    return state, complete


def _background_task_state(handle, end, provider, session_state=None):
    state, _ = _scan_background_state(handle, end, provider, session_state is not None)
    if session_state is not None:
        state.update_page(session_state)
    return state.tasks, state.aliases


def _background_tasks(handle, end, provider, session_state=None):
    tasks, _ = _background_task_state(handle, end, provider, session_state)
    return list(tasks.values())


def _read_background_cache(path):
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_BACKGROUND_CACHE_BYTES + 1)
        digest, _, payload = data.partition(b"\n")
        if len(data) <= MAX_BACKGROUND_CACHE_BYTES and hashlib.sha256(payload).hexdigest().encode() == digest:
            return json.loads(payload)
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _transcript_version(stat):
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _cached_background_tasks(handle, stat, provider, page, cache_path, identity):
    end = stat.st_size
    version = _transcript_version(stat)
    cached = _read_background_cache(cache_path)
    state, complete = None, False
    if cached.get("identity") == identity:
        offset = cached["version"][0]
        previous = _BackgroundState(**cached["state"])
        floor = max(0, end - MAX_BACKGROUND_TASK_BYTES)
        if cached["version"] == version:
            state = previous
        # If any contributing evidence aged out of the scan window, replay
        # that window so stale tasks, aliases and session fields disappear.
        elif offset < end and (not floor or (offset > floor and (previous.oldest is None or previous.oldest > floor))):
            state, complete = _scan_background_state(handle, end, provider, provider == "claude",
                                                     offset=offset, previous=previous)
    if state is None:
        state, complete = _scan_background_state(handle, end, provider, provider == "claude")
    if complete:
        # A partial JSONL record stays outside the cache so the next read
        # retries it from its start. Publish only a stable file snapshot.
        try:
            payload = json.dumps({"identity": identity, "version": version, "state": vars(state)}, separators=(",", ":")).encode()
            data = hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload
            if len(data) <= MAX_BACKGROUND_CACHE_BYTES and _transcript_version(os.fstat(handle.fileno())) == version:
                cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                atomic_write(cache_path, data, mode=0o600)
        except OSError:
            pass
    state.update_page(page)
    return list(state.tasks.values())


def _claude_todo(record):
    if record.get("type") == "attachment":
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "task_status":
            return True, attachment.get("description") if attachment.get("status") in ("in_progress", "running") else None
    elif record.get("type") == "assistant":
        for block in reversed(_claude_message_blocks(record)):
            inputs = block.get("input")
            if block.get("type") == "tool_use" and block.get("name") == "TodoWrite" and isinstance(inputs, dict):
                todos = inputs.get("todos")
                if isinstance(todos, list):
                    return True, next((todo["content"] for todo in todos if isinstance(todo, dict)
                                       and todo.get("status") == "in_progress" and isinstance(todo.get("content"), str)), None)
    return False, None


def _claude_session_record(record, state, links):
    kind = record.get("type")
    if kind == "permission-mode":
        mode = record.get("permissionMode")
        if isinstance(mode, str) and mode.strip() and "permission_mode" not in state:
            state["permission_mode"] = _redact(mode)
            return True
    elif kind == "pr-link":
        url, number = record.get("prUrl"), record.get("prNumber")
        if isinstance(url, str) and re.fullmatch(r"https?://[^/\s]+/\S+", url) and type(number) is int and number > 0:
            # Deduplicate by the original URL without storing it unredacted.
            key = hashlib.sha256(url.encode("utf-8", errors="surrogatepass")).hexdigest()
            if key not in links:
                links[key] = {"url": _redact(url), "number": number}
                return True
    elif "current_todo" not in state:
        seen_todo, todo = _claude_todo(record)
        if seen_todo:
            state["current_todo"] = _redact(todo) if isinstance(todo, str) and todo.strip() else None
            return True
    return False


def _turn_end(duration, stamp):
    if type(duration) is int and duration >= 0:
        return {**_entry("system", at=stamp), "kind": "turn_end", "duration_ms": duration}
    return None


def _claude_tasks_before(handle, start):
    # Look back from the event so pagination and later appends cannot change it.
    position = handle.tell()
    try:
        return _background_task_state(handle, start, "claude")
    finally:
        handle.seek(position)


def _task_event(state, kind, description, identifier, stamp):
    return {**_entry("system", at=stamp), "kind": "task_event", "state": state,
            "task_kind": kind, "description": description,
            "tool_use_id": _redact(identifier) if identifier else None}


def _claude_terminal_entries(handle, start, record, stamp, resolve_tasks):
    kind = record.get("type")
    if kind == "system":
        subtype = record.get("subtype")
        if subtype == "turn_duration" and (entry := _turn_end(record.get("durationMs"), stamp)):
            tasks, _ = _claude_tasks_before(handle, start) if resolve_tasks else ({}, {})
            if running := Counter(task["kind"] for task in tasks.values() if task["state"] == "running"):
                entry["running_tasks"] = dict(running)
            return [entry]
        content = record.get("content")
        if subtype == "away_summary" and isinstance(content, str) and content.strip():
            return [{**_entry("system", content, at=stamp), "kind": "recap"}]
    entries = []
    if kind == "assistant" and not record.get("isMeta"):
        for block in _claude_message_blocks(record):
            if launch := _claude_task_launch(block):
                identifier, task_kind, inputs = launch
                entry = _task_event("started", task_kind, _task_description(inputs.get("description")), identifier, stamp)
                timeout = inputs.get("timeout_ms")
                if task_kind == "monitor" and type(timeout) is int and timeout >= 0:
                    entry["timeout_ms"] = timeout
                entries.append(entry)
    notices = [notice for notice in _claude_task_notices(record) if notice.get("status") in _CLAUDE_TASK_STATES]
    if notices:
        tasks, aliases = _claude_tasks_before(handle, start) if resolve_tasks else ({}, {})
        for notice in notices:
            identifier = notice.get("tool-use-id") or aliases.get(notice.get("task-id"))
            task = tasks.get(identifier, {})
            summary = notice.get("summary", "")
            entry = _task_event(notice["status"], task.get("kind", "unknown"),
                                task.get("description") or _task_description(summary), identifier, stamp)
            exit_code = notice.get("exit-code", "")
            if re.fullmatch(r"-?[0-9]{1,10}", exit_code):
                entry["exit_code"] = int(exit_code)
            elif match := _TASK_EXIT_CODE.search(summary):
                entry["exit_code"] = int(match[1])
            entries.append(entry)
    return entries


def read_background_tasks(provider, auth_home, conversation_id):
    """Read task evidence for an exact conversation without building a page."""
    if provider not in ("claude", "codex") or not isinstance(conversation_id, str) or not conversation_id:
        return []
    path = conversation_transcript(provider, auth_home, conversation_id)
    if path:
        try:
            with open(path, "rb") as handle:
                return _background_tasks(handle, os.fstat(handle.fileno()).st_size, provider)
        except OSError:
            pass
    return []


def _repeats_codex_error(handle, start, payload):
    # Look back from the record itself so forward, resumed and reverse reads agree.
    message = _codex_error_message(payload)
    turn = payload.get("turn_id")
    position = handle.tell()
    try:
        for _, _, prefix, length in _reverse_records(handle, start, max(0, start - MAX_PAGE_BYTES), (b'"event_msg"',)):
            if length > MAX_LINE_BYTES or b'"event_msg"' not in prefix:
                continue
            try:
                record = json.loads(prefix)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict) or record.get("type") != "event_msg":
                continue
            previous = record.get("payload")
            if not isinstance(previous, dict):
                continue
            kind = previous.get("type")
            if kind in ("task_started", "turn_started", "turn_aborted"):
                return False
            previous_turn = previous.get("turn_id")
            same_turn = not (turn and previous_turn and turn != previous_turn)
            if same_turn and message == _codex_error_message(previous):
                return True
            if kind == "task_complete":
                return False
        return False
    finally:
        handle.seek(position)


def _record_entries(handle, start, provider, prefix, length, names, *, resolve_tasks=True):
    if length > MAX_LINE_BYTES:
        entry = _oversized_entry(provider, prefix, names)
        return [entry] if entry is not None else []
    try:
        record = json.loads(prefix)
        entries = _entries(provider, record, names)
    except (ValueError, UnicodeError, RecursionError):
        return []
    if not isinstance(record, dict):
        return entries
    if provider == "codex" and record.get("type") == "event_msg" and isinstance(payload := record.get("payload"), dict):
        if entries and entries[0]["role"] == "error" and _repeats_codex_error(handle, start, payload):
            entries = []
        if payload.get("type") == "task_complete" and (entry := _turn_end(payload.get("duration_ms"), _record_stamp(record))):
            entries.append(entry)
    elif provider == "claude":
        # Append to the line's existing entries so old block indexes stay valid.
        entries.extend(_claude_terminal_entries(handle, start, record, _record_stamp(record), resolve_tasks))
    return entries


class _NameLookups(dict):
    def __init__(self):
        super().__init__()
        self.missing = set()

    def get(self, key, default=None):
        if key not in self:
            self.missing.add(key)
        return super().get(key, default)


def _read_tail(handle, stat, identity, provider, page, count, before):
    end, stop_index = stat.st_size, None
    snapshot = {"size": stat.st_size, "mtime": stat.st_mtime_ns,
                "anchor": _anchor(handle, stat.st_size)}
    if before is not None:
        try:
            if not isinstance(before, str) or len(before) > 4096:
                raise ValueError
            state = json.loads(base64.urlsafe_b64decode(before.encode("ascii")))
            end, stop_index = state["offset"], state["index"]
            snapshot = state["snapshot"]
            size = snapshot["size"]
            if (state["v"] != 2 or state["file"] != identity or state["direction"] != "before"
                    or type(end) is not int or type(stop_index) is not int
                    or type(size) is not int or not 0 <= end <= size <= stat.st_size
                    or not 0 <= stop_index <= MAX_LINE_BYTES
                    or state["anchor"] != _anchor(handle, end)
                    or snapshot["anchor"] != _anchor(handle, size)
                    or (size == stat.st_size and snapshot["mtime"] != stat.st_mtime_ns)):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
            return {**page, "status": "reset_required", "reason": "invalid_or_stale_cursor"}
    # Include the boundary record when a page split its content blocks.
    boundary_end = end
    if stop_index:
        handle.seek(end)
        line = handle.readline(MAX_LINE_BYTES + 1)
        if not line.endswith(b"\n") or len(line) > MAX_LINE_BYTES:
            return {**page, "status": "reset_required", "reason": "invalid_or_stale_cursor"}
        boundary_end = end + len(line)
    selected, remaining, names = [], count, {}
    earliest = (end, stop_index or 0)
    forward_end = (end, stop_index or 0)
    lookback_start = None
    missing_names = set()
    for start, record_end, prefix, length in _reverse_records(handle, boundary_end):
        if not prefix.endswith(b"\n") and length <= MAX_LINE_BYTES:
            # The first reverse record may be an unfinished provider write.
            forward_end = (start, 0)
            continue
        if length > MAX_LINE_BYTES:
            handle.seek(record_end - 1)
            if handle.read(1) != b"\n":
                forward_end = (start, 0)
                continue
        local_names = _NameLookups()
        # The selection pass needs block counts and tool names. Resolve
        # terminal event details only when emitting the selected records.
        entries = _record_entries(handle, start, provider, prefix, length, local_names, resolve_tasks=False)
        if start == end and stop_index and stop_index >= len(entries):
            return {**page, "status": "reset_required", "reason": "invalid_or_stale_cursor"}
        if remaining:
            upper = stop_index if start == end and stop_index is not None else len(entries)
            lower = max(0, upper - remaining)
            if upper > lower:
                selected.append((start, prefix, length, lower, upper))
                missing_names.update(local_names.missing)
                missing_names.difference_update(local_names)
                remaining -= upper - lower
                earliest = (start, lower)
                if len(selected) == 1:
                    forward_end = (start, upper) if upper < len(entries) else (record_end, 0)
            if not remaining:
                lookback_start = start
        else:
            # Recover recent call names before normalizing the selected window.
            for key, name in local_names.items():
                names.setdefault(key, name)
            missing_names.difference_update(local_names)
            budget = MAX_PAGE_BYTES if missing_names else TAIL_NAME_LOOKBACK_BYTES
            if len(names) >= 100 or lookback_start - start >= budget:
                break
    if remaining:
        earliest = (0, 0)
    names = dict(reversed(list(names.items())))
    for start, prefix, length, lower, upper in reversed(selected):
        entries = _record_entries(handle, start, provider, prefix, length, names)
        for index in range(lower, upper):
            entry = entries[index]
            entry["id"] = f"{identity[:16]}:{start}:{index}"
            page["entries"].append(entry)
    offset, index = forward_end
    page["next_cursor"] = _encode_cursor(handle, identity, offset, index, names)
    page["has_more"] = offset < stat.st_size
    offset, index = earliest
    page["before_cursor"] = None
    if offset or index:
        state = {"v": 2, "direction": "before", "file": identity, "offset": offset,
                 "index": index, "anchor": _anchor(handle, offset), "snapshot": snapshot}
        page["before_cursor"] = base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode()).decode()
    return page


def _validate_page_options(limit, tail, cursor, before):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise CdxError("Conversation limit must be an integer between 1 and 1000.")
    if tail is not None and (type(tail) is not int or not 1 <= tail <= 1000):
        raise CdxError("Conversation tail must be an integer between 1 and 1000.")
    if cursor is not None and (tail is not None or before is not None):
        raise CdxError("Conversation --cursor cannot be combined with --tail or --before.")


def read_conversation(provider, auth_home=None, *, conversation_id=None, started_at=None,
                      terminal_transcript=None, cursor=None, limit=100, fallback_to_recency=False,
                      tail=None, before=None, cwd=None, pid=None, process_identity=None,
                      remote_endpoint=None, base_dir=None):
    """Read a conversation page, optionally bound to a live native process.

    Process selection never uses saved session IDs or recency. Keep the returned
    opaque process_identity for later polls to detect PID reuse. Unknown evidence
    returns no entries. See docs/cli.md for platform and snapshot limitations.
    """
    _validate_page_options(limit, tail, cursor, before)
    page = _read_conversation_any(provider, auth_home, conversation_id=conversation_id, started_at=started_at,
                                  terminal_transcript=terminal_transcript, cursor=cursor, limit=limit,
                                  fallback_to_recency=fallback_to_recency, tail=tail, before=before, cwd=cwd, pid=pid,
                                  process_identity=process_identity, remote_endpoint=remote_endpoint, base_dir=base_dir)
    context = _context_use(provider, auth_home)
    return {**page, "context": context} if context and isinstance(page, dict) else page


def _context_use(provider, auth_home):
    """How full the profile's live Claude context is, as its status line last reported it (claude_status_line).

    shortcut: one figure per profile home, the latest refresh; two sessions on one profile share it.
    """
    from datetime import datetime, timezone

    if provider != "claude" or not auth_home:
        return None
    try:
        from pathlib import Path

        # Not this module's bounded open(): a small fixed-size record, read whole.
        record = json.loads(Path(auth_home, ".cdx-context.json").read_text(encoding="utf-8")[:4096])
        at = datetime.fromisoformat(str(record["at"]).replace("Z", "+00:00"))
        used = float(record["used_pct"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not 0 <= used <= 100 or (datetime.now(timezone.utc) - at).total_seconds() > 1800:
        return None
    return {"used_pct": used, "size": record.get("size"), "session_id": record.get("session_id"), "at": record["at"]}


def _read_conversation_any(provider, auth_home=None, *, conversation_id=None, started_at=None,
                           terminal_transcript=None, cursor=None, limit=100, fallback_to_recency=False,
                           tail=None, before=None, cwd=None, pid=None, process_identity=None,
                           remote_endpoint=None, base_dir=None):
    options = dict(conversation_id=conversation_id, started_at=started_at,
                   terminal_transcript=terminal_transcript, cursor=cursor, limit=limit,
                   fallback_to_recency=fallback_to_recency, tail=tail, before=before, cwd=cwd, base_dir=base_dir)
    if pid is None and process_identity is None:
        return _read_conversation_page(provider, auth_home, **options)
    if conversation_id is not None or cwd is not None or started_at is not None or terminal_transcript is not None:
        raise CdxError("Process selection cannot be combined with conversation, cwd, since or terminal transcript selection.")
    from .process_conversation import resolve_process_conversation

    resolution, evidence = resolve_process_conversation(provider, auth_home, pid=pid, process_identity=process_identity,
                                                        remote_endpoint=remote_endpoint)
    page = {"status": "unavailable", "provider": provider, "entries": [], "next_cursor": None,
            "has_more": False, "background_tasks": [], "resolution_scope": None, **resolution}
    if tail is not None or before is not None:
        page["before_cursor"] = None
    # Process pagination remains disabled: an unbound explicit-ID or recency
    # cursor must never cross into this mode.
    if cursor is not None or before is not None:
        return {**page, "status": "reset_required"}
    if evidence is None:
        return page
    selected = _read_conversation_page(provider, auth_home, limit=limit, tail=tail,
                                       _transcript=evidence[1], _file_identity=evidence[2], base_dir=base_dir)
    checked, current = resolve_process_conversation(provider, auth_home, process_identity=resolution["process_identity"],
                                                    remote_endpoint=remote_endpoint)
    if current != evidence or checked != resolution:
        return {**page, **checked, "resolution_status": "unknown", "resolution_method": None,
                "conversation_id": None, "reason": checked["reason"] or "evidence_changed"}
    if selected["status"] != "ok":
        return {**page, "resolution_status": "unknown", "resolution_method": None,
                "conversation_id": None, "reason": selected["reason"]}
    return {**selected, **resolution, "reason": None, "next_cursor": None, "before_cursor": None,
            "has_more": False}


def _read_conversation_page(provider, auth_home=None, *, conversation_id=None, started_at=None,
                      terminal_transcript=None, cursor=None, limit=100, fallback_to_recency=False, tail=None, before=None, cwd=None,
                      _transcript=None, _file_identity=None, base_dir=None):
    """Return a JSON-serializable page; pass next_cursor back unchanged to poll.

    Entries follow file/block order. Cursors bind a byte offset and block index
    to the resolved file; reset_required means discard the old cursor and page
    again from the beginning. Incomplete trailing lines are retried next time.
    tail selects the latest entries; before selects entries preceding an opaque
    backward cursor. Both return before_cursor as well as a forward next_cursor.
    Only implicit session identities may opt into fallback_to_recency.
    Recency is restricted to cwd (the process directory by default), and to
    transcripts modified at or after started_at when supplied.
    Tool bodies and reasoning blocks are never returned. Ollama PTY captures
    cannot reliably distinguish roles and are explicitly unsupported.
    """
    _validate_page_options(limit, tail, cursor, before)
    if started_at is not None:
        try:
            datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError, TypeError):
            raise CdxError("Conversation --since must be an ISO timestamp.") from None
    scope = None if _transcript is not None else {"cwd": os.path.realpath(os.path.expanduser(cwd or os.getcwd())), "since": started_at}
    page = {"status": "ok", "reason": None, "provider": provider, "entries": [], "next_cursor": None, "has_more": False,
            "background_tasks": [], "resolution_method": None, "resolution_scope": None}
    if tail is not None or before is not None:
        page["before_cursor"] = None
    if provider not in PROVIDERS or provider == "ollama":
        return {**page, "status": "unsupported", "reason": "no_structured_transcript_reader"}
    # An explicit conversation must never fall back to an unrelated recent file.
    if _transcript is not None:
        path = _transcript
    elif conversation_id:
        path = conversation_transcript(provider, auth_home, conversation_id)
        if path:
            page["resolution_method"] = "conversation_id"
        elif fallback_to_recency:
            page["resolution_scope"] = scope
            path, page["resolution_method"] = resolve_transcript(provider, auth_home, started_at, cwd=scope["cwd"])
    else:
        page["resolution_scope"] = scope
        path, page["resolution_method"] = resolve_transcript(provider, auth_home, started_at, terminal_transcript=terminal_transcript, cwd=scope["cwd"])
    if not path:
        reason = "no_conversation_yet" if page["resolution_scope"] is not None else "transcript_not_found"
        return {**page, "status": "unavailable", "reason": reason}
    try:
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            if _file_identity is not None and (stat.st_dev, stat.st_ino) != _file_identity:
                return {**page, "status": "unavailable", "reason": "evidence_changed"}
            source = f"{provider}:{os.path.realpath(path)}"
            identity = hashlib.sha256(f"{source}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()
            if base_dir and provider in ("claude", "codex"):
                name = hashlib.sha256(source.encode()).hexdigest()
                cache_path = Path(base_dir, "state", "conversation-cache", f"{name}.v1")
                page["background_tasks"] = _cached_background_tasks(handle, stat, provider, page, cache_path, identity)
            else:
                page["background_tasks"] = _background_tasks(handle, stat.st_size, provider, page if provider == "claude" else None)
            if tail is not None or before is not None:
                return _read_tail(handle, stat, identity, provider, page, tail if tail is not None else limit, before)
            offset, index, names = 0, 0, {}
            if cursor is not None:
                try:
                    if not isinstance(cursor, str) or len(cursor) > 65536:
                        raise ValueError
                    state = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
                    offset, index = state["offset"], state["index"]
                    names = state["names"]
                    if (not isinstance(names, dict) or len(names) > 100
                            or any(not isinstance(k, str) or not re.fullmatch(r"[0-9a-f]{64}", k)
                                   or not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.:/-]{0,99}", v)
                                   or _redact(v) != v for k, v in names.items())):
                        raise ValueError
                    if (state["v"] != 1 or state["file"] != identity
                            or type(offset) is not int or type(index) is not int
                            or not 0 <= offset <= stat.st_size or not 0 <= index <= MAX_LINE_BYTES
                            or state["anchor"] != _anchor(handle, offset)):
                        raise ValueError
                except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
                    return {**page, "status": "reset_required", "reason": "invalid_or_stale_cursor"}
            handle.seek(offset)
            scanned = 0
            while len(page["entries"]) < limit and scanned < MAX_PAGE_BYTES:
                start = handle.tell()
                line = handle.readline(MAX_LINE_BYTES + 1)
                if len(line) > MAX_LINE_BYTES:
                    entry = _oversized_entry(provider, line, names)
                    # Finish this record even beyond the page scan budget. Never
                    # retain its body, and retry from start if its newline is pending.
                    while line and not line.endswith(b"\n"):
                        line = handle.readline(MAX_LINE_BYTES + 1)
                    if not line:
                        break
                    entries = [entry] if entry is not None else []
                else:
                    if not line or not line.endswith(b"\n"):
                        break
                    entries = _record_entries(handle, start, provider, line, len(line), names)
                scanned += handle.tell() - start
                for block_index in range(index, len(entries)):
                    entry = entries[block_index]
                    entry["id"] = f"{identity[:16]}:{start}:{block_index}"
                    page["entries"].append(entry)
                    if len(page["entries"]) == limit:
                        index = block_index + 1
                        break
                else:
                    index = len(entries)
                if index < len(entries):
                    offset = start
                    break
                offset, index = handle.tell(), 0
            page["has_more"] = offset < stat.st_size
            page["next_cursor"] = _encode_cursor(handle, identity, offset, index, names)
            return page
    except OSError:
        return {**page, "status": "unavailable", "reason": "transcript_unreadable", "entries": []}
