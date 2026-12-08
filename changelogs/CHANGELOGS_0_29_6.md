# CDX Manager 0.29.6

Release date: 2026-12-08

## Fixes

- `cdx conversation --json` now lists background subagents in
  `background_tasks`. Claude Code records the Agent tool's `run_in_background`
  flag as the string `"true"`, which cdx ignored, so a session whose subagent
  was still working looked idle. (4a36680)
