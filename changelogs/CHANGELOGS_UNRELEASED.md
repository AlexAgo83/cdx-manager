# Unreleased

## Local CLI polling socket

- Added `cdx serve` and `cdx serve --status` for concurrent polling over a
  private Unix socket. `cdx call` uses the socket when available and falls
  back to the CLI in the same process.
- Median latency per call on the Linux mission worker (Python 3.14, installed
  wheel, 50 warm samples per mode, one fixture session, update checks disabled).
  `status --cached --json` took 73.00 ms as a CLI process, 1.91 ms over the
  socket, and 29.83 ms via `cdx call`. `configs --json` took 73.45 ms,
  1.49 ms, and 29.95 ms respectively.
