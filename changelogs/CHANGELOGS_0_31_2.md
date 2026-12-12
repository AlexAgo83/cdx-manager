# CDX Manager 0.31.2

Release date: 2026-12-12

## Conversations

- Conversation reads keep `[secret: NAME]` references instead of redacting them to `[[REDACTED]]`:
  they name a vault entry and carry no value. A chat client could not match the secret message it
  had delivered, which stayed pending with a duplicate bubble. Values after `secret:`, `token=` and
  similar keys are still redacted.
