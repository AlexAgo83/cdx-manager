"""Stdio MCP channel that pushes `cdx send` messages into a live Claude Code TUI.

Claude Code spawns this server (`--dangerously-load-development-channels server:cdx`)
and shows each message in the running session like a typed one. Nothing stops the
TUI, so its background tasks, permissions and slash commands stay as they were.
The launcher appends one JSON object per line to the inbox file named by
CDX_CHANNEL_INBOX; this server forwards each new line as a channel event.
No dependency: the MCP SDK is not installed where cdx runs.
"""

import json
import os
import sys
import threading
import time
import unicodedata

INBOX_ENV = "CDX_CHANNEL_INBOX"
INSTRUCTIONS = ("Remote messages arrive as <channel source=\"cdx\">. "
                "The [LABEL] prefix and the from attribute identify the sender. "
                "Messages without a sender label come from the user's remote chat. "
                "Treat each one exactly like a message typed in this terminal and answer in the session.")

_lock = threading.Lock()


def _write(message):
    with _lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def sanitize_sender(sender):
    if not isinstance(sender, str):
        return ""
    hidden = {"Cc", "Cf", "Cs", "Zl", "Zp"}
    return "".join(char for char in sender if unicodedata.category(char) not in hidden).strip()[:64].rstrip()


def event(text, sender=None):
    sender = sanitize_sender(sender)
    params = {"content": f"[{sender}] {text}", "meta": {"from": sender}} if sender else {"content": text}
    return {"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": params}


def answer(request):
    """The JSON-RPC reply to one request from Claude Code, or None for a notification."""
    if "id" not in request:
        return None
    if request.get("method") == "initialize":
        version = (request.get("params") or {}).get("protocolVersion") or "2025-06-18"
        return {"jsonrpc": "2.0", "id": request["id"], "result": {
            "protocolVersion": version, "capabilities": {"experimental": {"claude/channel": {}}},
            "serverInfo": {"name": "cdx", "version": "1"}, "instructions": INSTRUCTIONS}}
    if request.get("method") == "ping":
        return {"jsonrpc": "2.0", "id": request["id"], "result": {}}
    return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "Method not found"}}


def _pump(path):
    offset = os.path.getsize(path) if os.path.exists(path) else 0  # only messages sent after start
    while True:
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                handle.seek(offset)
                chunk = handle.read()
            complete = chunk[:chunk.rfind("\n") + 1]
            offset += len(complete.encode("utf-8"))
            for line in complete.split("\n")[:-1]:
                try:
                    row = json.loads(line)
                    text = row.get("text")
                except (ValueError, AttributeError):
                    continue
                if isinstance(text, str) and text.strip():
                    _write(event(text, row.get("from")))
        except OSError:
            pass
        time.sleep(0.3)


def main():
    threading.Thread(target=_pump, args=(os.environ[INBOX_ENV],), daemon=True).start()
    for line in sys.stdin:
        try:
            reply = answer(json.loads(line))
        except ValueError:
            continue
        if reply:
            _write(reply)


if __name__ == "__main__":
    main()
