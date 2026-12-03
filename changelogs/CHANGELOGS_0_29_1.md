# CDX Manager 0.29.1

Release date: 2026-12-03

## Fixes

- `cdx send vision` (any case) now reaches the live supervisor session: the
  reserved name resolves like `cdx vision` (holder, then ordered fallbacks)
  for messages, `--status`, `--interrupt` and `--file`, and the human and
  `--json` output name the session that received it. A real session named
  `vision` keeps priority. Previously the message failed with a misleading
  remote-control error. (514dd2d)
