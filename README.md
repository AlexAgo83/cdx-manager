<img src="docs/assets/icon.png" alt="CDX Manager icon" width="64" align="left" />

# CDX Manager

<br clear="left"/>

[![Website](https://img.shields.io/badge/website-cdx.stellarok.com-c8786a)](https://cdx.stellarok.com) [![License](https://img.shields.io/badge/license-MIT-4C8BF5)](LICENSE) ![Version](https://img.shields.io/badge/version-v0.31.7-4C8BF5) ![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)

**When one AI coding account runs out, keep working on the next.** CDX Manager runs all your Codex and Claude accounts from one terminal: it shows the quota left on each, picks the best one, and moves your conversation over.

![cdx status showing quota, blocks and reset times for six accounts](docs/assets/status.png)

Your account hits its limit in the middle of a task? `cdx rescue` finds the stopped conversation and the best account from the same provider, and asks before it moves anything. The new session reads the old conversation, checks the project, then continues.

![cdx rescue moving a stopped conversation from one account to another](docs/assets/rescue.png)

See it step by step on [cdx.stellarok.com](https://cdx.stellarok.com).

## Get started in a minute

Install with npm (Node.js 18+ and Python 3.10+):

```bash
npm install -g cdx-manager
cdx add codex work
cdx add claude personal
cdx status
cdx next
cdx work
```

`cdx next` recommends a session and prints the launch command; `cdx work` opens your isolated `work` profile. CDX also supports Antigravity and local Ollama sessions. Prefer pipx or uv? See [installation and setup](docs/getting-started.md).

![cdx next recommending an available session and explaining why](docs/assets/next.png)

## What you can do

| Need | CDX command | Detail |
| --- | --- | --- |
| See quota and choose an account | `cdx status`, `cdx next` | [Quota-aware routing](docs/features.md#quota-aware-routing) |
| Keep logins and settings separate | `cdx add`, `cdx <name>`, `cdx set` | [Isolated sessions](docs/features.md#isolated-multi-account-sessions) |
| Move a conversation stopped by a limit | `cdx rescue` | [Rescue](docs/features.md#rescue) |
| Continue work in another session | `cdx handoff source target` | [Context handoff](docs/features.md#context-handoff) |
| Start a fresh conversation with a handoff | `cdx restart <name>` | [Restart with a handoff](docs/cli.md#restart-with-a-handoff) |
| Hand off long Claude sessions automatically | `cdx config <name> handoff on` | [Automatic Claude handoff](docs/cli.md#automatic-claude-handoff) |
| Start another session on a busy profile | `cdx <name> --on-busy allow` | [Launch policies](docs/cli.md) |
| Run a prompt from a script | `cdx run --prompt "..." --json` | [Headless automation](docs/features.md#headless-automation) |
| Inspect usage or get an alert | `cdx stats`, `cdx ready` | [Maintenance and notifications](docs/sessions-and-notifications.md) |
| See which agents wait for you | `cdx agents --json` | [Agent state](docs/sessions-and-notifications.md#agent-state) |
| Assign an interactive supervisor | `cdx vision` | [Vision](docs/sessions-and-notifications.md#vision) |
| Run on an SSH worker | `cdx run NAME --remote HOST` | [Remote workers](docs/operations.md#run-codex-or-ollama-on-an-ssh-worker) |
| Read a session's conversation | `cdx conversation NAME --json` | [Conversations](docs/sessions-and-notifications.md#read-an-interactive-conversation) |
| Send files to a session's chat | `cdx send NAME --file PATH "message"` | [Send files](docs/cli.md#send-files-to-a-session) |
| Drive cdx from an MCP client | `cdx mcp serve` | [MCP server](docs/cli.md#mcp-server) |
| Budget, continue or recover runs | `cdx run --budget`, `--continue-run` | [Costs, fix rounds and recovery](docs/features.md#run-costs-and-budgets) |

CDX checks authentication before interactive launches. Handoff keeps the source transcript in place and asks the receiving agent to verify the conversation and workspace before acting. No account switch or prompt submission happens just because you run `cdx next`.

## Documentation

- [Installation and first steps](docs/getting-started.md) — prerequisites, npm/pipx/uv, Windows, configuration.
- [Features and handoff](docs/features.md) — routing, isolated accounts, automation, recovery.
- [Sessions and notifications](docs/sessions-and-notifications.md) — alerts, launch settings, history.
- [Command and JSON reference](docs/cli.md) — commands, selection, usage fields, programmatic contracts.
- [Operations](docs/operations.md) — backup, disk cleanup, Windows notes, troubleshooting, release procedure.
- [Technical overview](docs/technical-overview.md) — isolation, status sources, project and data layout.
- [Tray companion](docs/tray-local-testing.md): where the tray lives and how CDX pairs with it.

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). CDX Manager is [MIT licensed](LICENSE).
