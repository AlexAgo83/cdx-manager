# CDX Manager 0.29.5

Release date: 2026-12-07

## Features

- `cdx conversation --json` now carries what the Claude Code terminal shows
  between messages: turn ends with their duration and the background tasks
  still running, the away recap, and background task events (started,
  completed, failed, stopped). Pages also report the current todo item, the
  permission mode and the session's PR links. (a7cfd2b)

## Fixes

- Isolated workspaces now mount, read-only, the installation folders that the
  tools in `~/.local/bin` link to (such as cdx's versioned folder), so those
  tools run inside the sandbox instead of being dangling links. Credential and
  state folders stay unmounted. (4d999fd)
