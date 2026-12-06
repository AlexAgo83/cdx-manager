# CDX Manager 0.29.4

Release date: 2026-12-06

## Features

- `cdx conversation --json` pages and `cdx agents --json` rows now carry
  `background_tasks`: the background shells, monitors, subagents and
  workflows of a Claude session (and running Codex commands), with kind,
  description, start, state and end. A front end can tell a session that
  waits on a background task from an idle one. (38e3946)
