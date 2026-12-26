#!/usr/bin/env python3
"""Build an invented CDX_HOME and record what cdx really prints on it.

Real cdx rendering, fabricated data: six accounts, one of them (`studio`) out of
quota in the middle of a task, so `cdx rescue` has a conversation to move. No
provider is started: `codex` and `claude` are stand-ins on the recording's PATH.

Usage:
    python3 seed_demo_home.py /tmp/demo                     # create /tmp/demo/.cdx
    CDX_HOME=/tmp/demo/.cdx cdx status --cached
    python3 seed_demo_home.py /tmp/demo --html shots.html   # also draw the README screens (macOS, Linux)

Each <pre id="..."> of the page is one image of docs/assets, captured at 2x.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NOW = datetime.now(timezone.utc).astimezone()
CONVERSATION = "019b5c1e-7a42-7d10-9c3e-5f0b8a1d2e64"

# name, provider, 5h remaining, week remaining, reset_5h, reset_week, launched minutes ago
ROWS = [
    ("client",   "codex",  None, 92, None,        "in 5d 21h", 1500),
    ("review",   "claude", 88,   81, "in 3h 40m", "in 4d 6h",  300),
    ("personal", "claude", 57,   74, "in 1h 25m", "in 3d 2h",  90),
    ("nights",   "codex",  None, 34, None,        "in 2d 9h",  2900),
    ("backup",   "claude", 100,  12, "in 4h 50m", "in 11h 5m", 4000),
    ("studio",   "codex",  None, 0,  None,        "in 1d 4h",  38),
]


def iso(minutes_ago=0):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def build(root: Path):
    root = root.resolve()
    home, project = root / ".cdx", root / "projects" / "harbor"
    (home / "state").mkdir(parents=True, exist_ok=True)
    project.mkdir(parents=True, exist_ok=True)
    sessions = []
    for probed, (name, provider, r5h, rweek, reset5, resetw, launched) in enumerate(ROWS, 1):
        profile = home / "profiles" / name
        auth_home = profile / "claude-home" if provider == "claude" else profile
        auth_home.mkdir(parents=True, exist_ok=True)
        sessions.append({
            "name": name, "provider": provider, "enabled": True,
            "sessionRoot": str(profile), "authHome": str(auth_home),
            "createdAt": iso(86400), "updatedAt": iso(probed), "lastLaunchedAt": iso(launched),
            "launch": {"power": "medium"},
            "auth": {"status": "authenticated", "lastCheckedAt": iso(probed), "lastAuthenticatedAt": iso(probed)},
            "lastStatusAt": iso(probed),
            "lastStatus": {
                "usage_pct": 100 - rweek, "remaining_5h_pct": r5h, "remaining_week_pct": rweek,
                "reset_5h_at": reset5, "reset_week_at": resetw, "reset_at": resetw,
                "updated_at": iso(probed), "source_ref": "demo",
            },
        })
        (home / "state" / f"{name}.json").write_text(
            json.dumps({"provider": provider, "status": "ready", "rehydratedAt": None}), encoding="utf-8")

    # The conversation the limit stopped, as Codex would have written it.
    studio = sessions[-1]
    studio["conversation"] = {"id": CONVERSATION, "provenance": "observed", "recordedAt": iso(5)}
    transcript = home / "profiles" / "studio" / "sessions" / f"rollout-{CONVERSATION}.jsonl"
    transcript.parent.mkdir(exist_ok=True)
    transcript.write_text("".join(json.dumps(record) + "\n" for record in [
        {"type": "session_meta", "timestamp": iso(38), "payload": {"id": CONVERSATION, "cwd": str(project)}},
        {"type": "event_msg", "timestamp": iso(4),
         "payload": {"type": "error", "codex_error_info": "usage_limit_exceeded"}},
    ]), encoding="utf-8")
    (home / "state" / "launch_history.jsonl").write_text(json.dumps({
        "schema_version": 1, "session_name": "studio", "provider": "codex", "launch": {}, "action": "launch",
        "status": "success", "run_id": "demo", "started_at": iso(38), "ended_at": iso(4), "cwd": str(project),
        "conversation_id": CONVERSATION, "provider_transcript_path": str(transcript),
    }) + "\n", encoding="utf-8")
    (home / "sessions.json").write_text(json.dumps({"version": 1, "sessions": sessions}, indent=2), encoding="utf-8")
    return home


def record(root: Path, args, answer=None):
    """What `cdx ARGS` prints in a terminal, colours included."""
    import pty
    import select

    root = root.resolve()
    tools = root / "bin"
    tools.mkdir(exist_ok=True)
    for name in ("codex", "claude"):
        (tools / name).write_text("#!/bin/sh\necho 'Logged in using ChatGPT'\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    env = {"HOME": str(root), "CDX_HOME": str(root / ".cdx"), "PATH": f"{tools}:/usr/bin:/bin",
           "TERM": "xterm-256color", "COLUMNS": "200", "LANG": "C.UTF-8"}
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(root / "projects" / "harbor")
        os.execve(sys.executable, [sys.executable, str(REPO / "bin" / "cdx"), *args], env)
    output, deadline = b"", time.time() + 20
    while time.time() < deadline and b"Launching" not in output:
        if not select.select([terminal], [], [], 0.5)[0]:
            continue
        try:
            chunk = os.read(terminal, 65536)
        except OSError:  # Linux reports the end of the child this way
            break
        if not chunk:
            break
        output += chunk
        if answer and b"[y/N]" in output:
            os.write(terminal, answer)
            answer = None
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        pass
    os.waitpid(pid, 0)
    return output.decode("utf-8", "replace").replace("\r\n", "\n").replace(str(root), "~")


COLOURS = {"1": "#f6ead2;font-weight:700", "2": "#8fa5a8", "31": "#ff9384", "32": "#7fd89a", "33": "#f2cf6b",
           "36": "#74d3e6", "96": "#74d3e6"}


def screen(name, command, text):
    text = re.sub(r"\n[^\n]*Did you know\?[^\n]*", "", text)  # rotating hint
    text = text.split("status row(s).\x1b[0m\n")[-1]          # progress lines
    if name == "list":
        text = text.split("\n\n")[0]
    if name == "rescue":
        text = re.sub(r"\n[^\n]*Launching.*", "", text, flags=re.S)
        text = re.sub(r"([0-9a-f]{8})-[0-9a-f-]{27}", r"\1", text)
    body = re.sub("\x1b\\[([0-9;]+)m(.*?)\x1b\\[0m",
                  lambda m: f'<span style="color:{COLOURS.get(m[1], "inherit")}">{m[2]}</span>', escape(text.rstrip()), flags=re.S)
    return (f'<pre id="{name}"><span style="color:#8fa5a8">$</span> '
            f'<span style="color:#f6ead2;font-weight:700">{command}</span>\n\n{body}</pre>')


def main(argv):
    root = Path(argv[1] if len(argv) > 1 and not argv[1].startswith("-") else "/tmp/cdx-demo").expanduser()
    home = build(root)
    print(f"Seeded {len(ROWS)} sessions in {home}\nTry:  CDX_HOME={home} cdx status --cached")
    if "--html" in argv:
        page = Path(argv[argv.index("--html") + 1])
        page.write_text(
            '<!DOCTYPE html><meta charset="utf-8"><style>body{margin:0;background:#050e12}pre{margin:0;width:max-content;background:#050e12;'
            "color:#d9e4e2;padding:26px 30px;font:15px/1.75 ui-monospace,Menlo,Consolas,monospace}</style>"
            + screen("status", "cdx status", record(root, ["status", "--cached"]))
            + screen("next", "cdx next", record(root, ["next"]))
            + screen("list", "cdx", record(root, []))
            + screen("rescue", "cdx rescue", record(root, ["rescue"], b"y\n")), encoding="utf-8")
        print(f"Drew {page}")


if __name__ == "__main__":
    main(sys.argv)
