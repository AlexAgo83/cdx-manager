# CDX Manager 0.29.0

Release date: 2026-12-02

## Features

- Automatic Claude handoff: `cdx config <name> handoff on` lets a long Claude
  session hand itself off. At the context threshold (60% by default, set with
  `cdx config <name> handoff-threshold`), CDX asks the idle session for a
  handoff note, waits for it, and starts a fresh conversation in the same tmux
  pane, profile and working directory, pointed at the note. (#179, 7bb9594)
- `cdx send --file PATH` attaches files to a message sent to a live session.
  Regular files up to 20 MB are copied to the directory set by
  `cdx config send-uploads` or `CDX_SEND_UPLOAD_DIR`; their stored paths are
  appended to the message and returned in `--json`. (#180, 5a03fb9)
