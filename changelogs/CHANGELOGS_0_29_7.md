# CDX Manager 0.29.7

Release date: 2026-12-09

## Fixes

- `cdx status` now probes the login of Claude sessions whose auth status is
  still `unknown` (copied or imported sessions). They used to stay `unknown`
  forever, so status readers showed a working session as needing a new login.
  (b18d56a)
