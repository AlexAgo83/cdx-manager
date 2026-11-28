# CDX Manager 0.27.22

Release date: 2026-11-29

## Improvements

- Add an opt-in NVIDIA GPU passthrough to isolated runs, so a headless browser
  inside the sandbox can use WebGL on a WSL2 host GPU (d3d12 through /dev/dxg
  and the WSL libraries, NVIDIA adapter selected when an integrated GPU is also
  present). Off by default; no other host path or device is exposed, and
  isolation is unchanged when the option is off. Includes a probe that reports
  the WebGL renderer seen from inside the sandbox. (#165, ecf8f0fe)
- Strengthen remote messaging validation for `cdx send` and track the remaining
  live checks per platform. (#164, abf4fdd)

## Maintenance

- Record the GitHub release archive checksums for v0.27.21. (99f4109)
