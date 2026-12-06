# Show Codex conversation errors

The Codex profile `main` hit its usage limit on 2026-12-06. The rollout stored
the message in `task_complete.error.message` with a null
`last_agent_message`. The conversation reader only accepted Codex
`response_item` records, so HQ received no error entry.

The reader now emits a redacted `role: "error"` entry, dated by the rollout
line, for that payload and for standalone `error` and `stream_error` events
with a message. The entry uses the existing fields and file-position ID.
Normal completion records add no entry.

Treat identical raw messages as the same error within the recent turn. Check
turn boundaries and available turn IDs, and look back at most 8 MiB from the
error record so older cursors, forward polling and reverse pages use the same
rule. This assumes duplicate reports carry identical text. A repeat beyond
the lookback can appear again.

This parser fix is recorded at the normalization code and its regression
tests under ADR 030. The tests use the supplied rollout line verbatim and
cover successful completion, standalone events, cursor resumption, backward
paging and recurrence in a later turn. After publication, confirm HQ renders
the error role when replaying the recorded failure and required CI passes.

Local validation passed with 415 tests and one pre-existing skip across the
conversation reader, command and process suites. Project lint, the wheel build,
the npm package dry run and Logics lint passed. The global Logics audit reports
the existing blockers for `prod_059` and `req_084` documented in `item_171`.
