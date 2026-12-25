# CDX Manager 0.31.7

Release date: 2026-12-25

## Claude runs

- Claude quota refusals report `usage_limit_reached` in JSON and retain Claude's
  message, including any reset time. Budgeted runs with `--failover` can switch
  to an eligible account once exhaustion is confirmed. Measured zero-token
  usage costs $0 even without an observed model. (#213)

## Remote control

- `cdx send` uses the current session name from `CDX_SESSION_NAME` as its
  sender label when the variable is non-blank and `--from` is omitted. (#211)

## Maintenance

- Recorded SHA-256 checksums for the v0.31.6 GitHub tarball and ZIP archives.
  (`41b29e27067a6d76ade03d4019cff6f55f124bab`)
