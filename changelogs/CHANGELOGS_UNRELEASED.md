# Unreleased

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
