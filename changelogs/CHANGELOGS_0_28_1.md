# CDX Manager 0.28.1

Release date: 2026-12-01

## Fixes

- Session retros no longer pin the session's own provider: a retro is automatic
  work and now runs on the account that automatic selection picks (priority and
  policy, any provider). (#177, a1c82a5)
- `cdx retro` reads reports in every provider's output format, so a retro that
  ran on Codex shows its text instead of a file path. (#177, a1c82a5)
