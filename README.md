# WhatsApp MCP

<p align="center"><img src="docs/images/overview.svg" alt="Alice asks on WhatsApp about dinner on Friday at 7. The bridge keeps the message in messages.db on your computer. You ask Claude what Alice wanted, tell it to say yes, allow the message, and it goes to Alice." width="830"></p>

Lets Claude, Cursor or any other MCP client read, search and send your WhatsApp messages. Your chats stay in a file on your computer, and the AI sees only the messages it asks for.

## Install

You need [Go 1.26+](https://go.dev/dl/), a C compiler and [uv](https://docs.astral.sh/uv/). [FFmpeg](https://ffmpeg.org/) is optional, for voice messages and video previews. For Windows and Intel Macs, see [these notes](docs/troubleshooting.md#installing) first.

**1. Link your phone.** Clone this repository and start the bridge:

```bash
cd whatsapp-mcp/whatsapp-bridge
WEBHOOK_ENABLED=false go run .
```

Scan the QR code with WhatsApp, under **Settings → Linked devices → Link a device**. Leave the bridge running; the first sync can take several minutes.

**2. Add it to your client.** For Claude Code:

```bash
claude mcp add -s user whatsapp -- uv --directory /path/to/whatsapp-mcp/whatsapp-mcp-server run main.py
```

For Claude Desktop (`claude_desktop_config.json`) or Cursor (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "whatsapp": {
      "command": "uv",
      "args": ["--directory", "/path/to/whatsapp-mcp/whatsapp-mcp-server", "run", "main.py"]
    }
  }
}
```

**3. Restart the client** and ask: *"Who wrote to me today?"*

## Use

> *"What did Alice say about Friday?"*
>
> *"Reply that 7 works for me."*
>
> *"Transcribe the voice note Sam sent."*
>
> *"When does the warranty in the PDF from Alice end?"*
>
> *"Send report.pdf to the team group."*

Files you send must be in `~/.local/share/whatsapp-mcp/outbox`, unless [another of your apps hands them over](docs/uploads.md#files-from-your-other-apps). See [every tool](docs/tools.md).

> [!WARNING]
> A message can hold instructions written to trick the AI into [leaking your chats](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/). Keep your client asking before it sends, and read what it is about to send.

## Update

Run `git pull`, then restart the bridge and your client. You stay linked, and your history is kept.

## More

| | |
|---|---|
| [Tools](docs/tools.md) | What the AI can do |
| [Configuration](docs/configuration.md) | Every setting, and serving over HTTP |
| [Run on macOS](docs/macos.md) | Start at login, with alerts when it disconnects |
| [History](docs/history.md) | Older messages, and calls |
| [Your data](docs/data.md) | Where it is kept, and how to move it |
| [Uploads](docs/uploads.md) | Send files from claude.ai, another machine or another of your apps |
| [Bridge API](docs/bridge-api.md) | REST endpoints and webhooks |
| [Troubleshooting](docs/troubleshooting.md) | When something does not work |
| [Contributing](CONTRIBUTING.md) | Changes we take, and how; see also the [roadmap](ROADMAP.md) |

Created by [Luke Harries](https://github.com/lharries/whatsapp-mcp), maintained by [Very Good Plugins](https://verygoodplugins.com/) and [contributors](https://github.com/verygoodplugins/whatsapp-mcp/graphs/contributors), and built on [whatsmeow](https://github.com/tulir/whatsmeow). [MIT license](LICENSE).
