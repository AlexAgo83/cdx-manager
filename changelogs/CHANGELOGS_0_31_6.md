# CDX Manager 0.31.6

Release date: 2026-12-24

## History

- `cdx history` reuses transcript lookups across rows in the same request,
  reducing repeated filesystem reads while preserving the displayed history. (#209)

## Maintenance

- Recorded SHA-256 checksums for the v0.31.5 GitHub tarball and ZIP archives.
  (`265997389adfaa81c3513e276589230b13d7a42c`)
