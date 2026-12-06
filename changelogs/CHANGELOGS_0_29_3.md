# CDX Manager 0.29.3

Release date: 2026-12-06

## Fixes

- `cdx conversation` now shows Codex turn errors, such as the usage limit
  ("You've hit your usage limit ... try again at 5:30 PM"), as dated error
  entries. Codex carries them on its turn-completion event, which was
  ignored, so the HQ chat showed nothing while the terminal printed the
  error. (00797e2)
