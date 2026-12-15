# CDX Manager 0.31.5

Release date: 2026-12-15

## Conversations

- Claude conversation reads now tag terminal progress summaries with `kind: "progress"`.
  Ordinary assistant replies omit `kind`, so clients can distinguish the two. The JSON CLI
  schema documents the new entry kind. (#207)

## Maintenance

- Recorded SHA-256 checksums for the v0.31.4 GitHub tarball and ZIP archives. (`e3c2dd5e`)
