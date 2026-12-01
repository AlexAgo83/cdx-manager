# CDX Manager 0.28.0

Release date: 2026-12-01

## Features

- Add `cdx vision` to assign an interactive supervisor session, keep an ordered
  fallback list, and resolve the live target from its control endpoint and
  current usage, with a reason for every candidate. (#169, 04f570e)
- Add `cdx send --from LABEL`: the sender appears as a `[LABEL]` prefix in Claude
  and Codex sessions and in the Claude channel `from` metadata. (#168, 004cac9)
- Add `cdx restart <name>`: ask a live remote-controlled launch for a handoff,
  stop it only after a non-empty reply, and start a fresh conversation in the
  same terminal, profile and working directory. (#175, 58d35fe)
- Let a running agent raise signals: every `cdx run` exports `CDX_SIGNAL_FILE`,
  `cdx run-signals` reads them and `cdx run-status` reports `signal_count` and
  `last_signal`. (#173, 08b688a)

## Improvements

- Report `quota_fresh` and `quota_reason` in `cdx status --json`, with a
  configurable freshness limit, and add `cdx status --fresh` to re-measure only
  stale readings under a shared lock. (#170, 0c0e4e1)
- Make `cdx select` the single automatic selection: policy, quota freshness and
  per-profile capacity filters, `--exclude`, `--min-available` and
  `--avoid-provider`, a cost-aware availability threshold, and a reason for
  every rejected profile. (#171, 6b1d978)
- Report `last_activity_at`, `stalled` and `stall_reason` for local and SSH
  worker runs, ignoring lock-wait output. (#172, 52eea10)

## Fixes

- Keep the agent signal instruction free of Windows shell syntax, which cmd.exe
  interpreted as a pipe. (#174, b57a05f)
