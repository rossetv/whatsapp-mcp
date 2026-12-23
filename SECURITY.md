# Security

## Report a problem

Please report it **privately**, not in an issue: [open a private advisory](https://github.com/verygoodplugins/whatsapp-mcp/security/advisories/new), or write to `security@verygoodplugins.com`.

Say what can happen, which version you use, and how to reproduce it.

| | |
|---|---|
| Within 72 hours | We confirm that we have it. If we don't, please send it again |
| Within 7 days | We tell you how serious we think it is |
| Within about 30 days | We fix high and critical problems; others may take longer |

We agree on a disclosure date with you, request a CVE when it is warranted, and credit you unless you prefer not. Fixes go into the latest release only.

## What counts

We trust the person at the computer, but not every program running on it. Another MCP server, an editor extension or a message that steers the AI must not be able to misuse the bridge.

**In scope:** the bridge and its API, the MCP server, the upload server, release files, and documentation that would lead somebody into an unsafe setup.

**Out of scope:** WhatsApp and [whatsmeow](https://github.com/tulir/whatsmeow) themselves, MCP clients, social engineering, flooding, and attacks that need physical or administrator access, or untrusted code that the user installed.
