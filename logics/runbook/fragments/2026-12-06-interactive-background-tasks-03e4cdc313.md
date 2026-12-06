# Expose interactive background tasks

HQ can combine the existing turn state with `background_tasks` from
`cdx agents --json` or `cdx conversation --json` to show when a session has
background work after its turn ends. Conversation pages report a snapshot
independent of their entry cursor. Agents use the hook's native conversation
ID when known, with the saved profile ID as a legacy fallback.

The scanner reads up to 8 MiB from the end of one transcript, stopping at
the latest compaction marker. Launches outside that window are out of scope.
Claude terminal notifications are matched by the tool-use ID. TaskStop uses
the task ID linked by a structured tool result or a notification, a named
launch, or the tool-use ID itself. Codex contributes only exec starts without
a matching end. Codex providers that omit these execution events cannot
contribute background evidence through this reader.

The scan boundary and identity selection affect what the product can assert,
so ADR 030 reasoning is recorded here. Fixtures cover launches, notifications,
stops, redaction, compaction, the scan budget, incremental polling, and hook ID
precedence. After publication, confirm that HQ interprets running tasks together
with the hook state on live Claude and Codex sessions.
