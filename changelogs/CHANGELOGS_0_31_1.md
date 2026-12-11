# CDX Manager 0.31.1

Release date: 2026-12-11

## Remote runs

- Remote runs now tolerate two minutes without an SSH answer (`ServerAliveInterval=15`,
  `ServerAliveCountMax=8`); probes still fail after about 10 s. The previous 10 s limit ended
  long agent runs on a busy or briefly unreachable worker with `remote_unavailable` (exit 255):
  four missions lost after 25 to 35 minutes on 2026-12-11, twelve runs in a week.
