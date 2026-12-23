# Roadmap

A small, stable bridge between **one** WhatsApp account and MCP clients, on a laptop or a single server of your own.

## In scope

| Area | For example |
|---|---|
| Bridge | Reconnecting, matching phone numbers to WhatsApp IDs, media, the message types whatsmeow supports |
| MCP server | Clear errors, search in every script, contact names, tool descriptions that work well for AI |
| Running it | Logs, health checks, webhooks, documentation |
| Security | Safe defaults, checked file paths, updated dependencies |
| Releases | Reproducible builds, automated versions, tests on every pull request |

## Out of scope

Pull requests for these will likely be closed. A fork or a companion project suits them better.

- Several accounts or users in one process. Run one copy for each account.
- A hosted service or a web interface.
- Plugins or extensions.
- Rewriting or forking whatsmeow.
- Bots, automations and canned replies beyond what a client can do with the tools.
- Making calls, payments, statuses or channels.
- Deployment kits, such as Helm or Terraform. A plain `Dockerfile` is fine.
- Large refactors that change nothing for users, unless discussed first.

## Suggest something larger

[Open an issue](https://github.com/verygoodplugins/whatsapp-mcp/issues/new/choose) with the problem and the smallest change that solves it, and split the work into pull requests that stand on their own.

Fixes are released as they land, and features about once a month. Until 1.0, a minor release may break something; the [changelog](CHANGELOG.md) says so.
