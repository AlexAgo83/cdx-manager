"""Bounded JSONL signal artifacts shared by the controller and SSH worker."""

import json
import os
import re
import stat
from pathlib import Path

SIGNAL_ENV = "CDX_SIGNAL_FILE"
SIGNAL_READ_BYTES = 1 << 20
SIGNAL_TEXT_CHARS = 2000
SIGNAL_LEVELS = ("blocked", "warning", "question")
# Plain words only: on Windows the prompt crosses cmd.exe, where | & < > ^ % and quotes are shell syntax
# (the earlier "blocked|warning|question" made cmd run "warning" as a command).
SIGNAL_INSTRUCTION = (
    'For a problem you cannot solve alone (such as a missing tool, a resource busy for a long time, or ambiguous instructions), '
    'append one JSON line to the file named by the CDX_SIGNAL_FILE environment variable, with two keys: level, one of '
    'blocked, warning or question, and text, a short explanation. Then keep working on what you can or end with a blocked result.'
)


def signal_prompt(prompt):
    return f"{SIGNAL_INSTRUCTION}\n\n{prompt}" if prompt else SIGNAL_INSTRUCTION


def prepare_signal_file(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError("Run signal path is not a regular file.") from None
    else:
        os.close(fd)


def normalize_signal(record, secrets=()):
    if not isinstance(record, dict):
        return None
    level, text = record.get("level"), record.get("text")
    if level not in SIGNAL_LEVELS or not isinstance(text, str):
        return None
    if secrets:
        pattern = "|".join(re.escape(secret) for secret in sorted(filter(None, secrets), key=len, reverse=True))
        if pattern:
            text = re.sub(pattern, "[REDACTED]", text)
    return {"level": level, "text": text[:SIGNAL_TEXT_CHARS]}


def read_signals(path, offset=0, *, secrets=(), transported=False):
    if not path or offset >= SIGNAL_READ_BYTES:
        return [], offset
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        with open(path, "rb", buffering=0, opener=lambda name, _: os.open(name, flags)) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return [], offset
            handle.seek(offset)
            data = handle.read(SIGNAL_READ_BYTES - offset)
    except OSError:
        return [], offset
    lines = data.split(b"\n")
    partial = lines.pop()
    offset += len(data)
    if offset < SIGNAL_READ_BYTES:
        offset -= len(partial)  # Leave a partial append for the next poll.
    signals = []
    for line in lines:
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        signal = normalize_signal(record, secrets)
        if signal is not None:
            if transported and isinstance(record.get("first_seen_at"), str):
                signal["first_seen_at"] = record["first_seen_at"]
            signals.append(signal)
    return signals, offset
