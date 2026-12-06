# Expose conversation terminal events

The December 6 operator comparison on the many and claw sessions identified
terminal events and live session metadata missing from the conversation JSON
that HQ consumes. The reader now exposes recorded turn durations, Claude
away summaries, and Claude background task events. Session metadata is
available on the page even when a forward cursor has caught up.

The normalization and provider-shaped fixture record the behavior under
ADR 030. The reader uses the existing background tool-call evidence for a
launch and reports a Monitor timeout when the call specifies one. Task
counts use the task state before the relevant turn end. The reader keeps
legacy entry positions by appending new entries within each source record.
Duration-less Codex completions still contribute no turn-end entry. The
latest todo update clears stale text when it contains no active item.
Claude rewrites session metadata during routine flushes, so the latest
permission mode wins and PR links are deduplicated by URL.

After publication, replay the operator sessions in HQ to verify that the
consumer renders the new kinds and optional fields. Compare task events
and turn-end counts against the native terminal, particularly for monitors
whose timeout is implicit in the provider.
