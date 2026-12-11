# CDX Manager 0.31.0

Release date: 2026-12-11

## Local polling server

- Add `cdx serve` for concurrent local polling over an owner-only Unix socket,
  `cdx serve --status` for availability checks, and `cdx call` for CLI fallback.
  From the installed wheel on a Linux worker with one fixture session,
  median per-call time for a persistent Python client versus a fresh CLI
  process was 1.88 ms versus 81.57 ms for `configs --json` and 2.35 ms versus
  82.16 ms for `status --cached --json` (31 interleaved calls per command and
  mode). Starting a fresh `cdx call` process took 83.32 ms and 85.24 ms,
  respectively.

## Incremental conversation reads

- Cache Claude and Codex conversation snapshots under `CDX_HOME/state` with
  private, atomic writes. Follow-up reads scan appended records, and rebuild
  when the transcript shrinks, is replaced, is compacted, or its cached
  evidence leaves the 8 MiB scan window.
  On a synthetic 15 MB Claude transcript with two foreground tool calls per
  text message and no compaction, median wall-clock time for
  `cdx conversation work --tail 30 --json` went from 0.144 s to 0.141 s on
  the first call and from 0.141 s to 0.101 s on the second call after appending
  one 909-byte record. Each median is from seven runs on a Linux worker and
  includes CLI startup.
