# CDX Manager 0.29.2

Release date: 2026-12-06

## Fixes

- `cdx conversation` keeps an oversized Codex tool call or output (a long
  command log above the line limit) as a normal dated tool step named from
  its call, instead of an undated, unnamed "[élément trop volumineux ignoré]"
  entry. Every other oversized placeholder now keeps its timestamp too. In the
  HQ chat this had split tool runs and shown a 01/01/1970 date. (acc2f71)
