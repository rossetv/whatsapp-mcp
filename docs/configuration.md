# Configuration

Everything works without settings. Neither program reads a `.env` file, so set the variables where each one starts:

```bash
# The bridge: in the shell
WHATSAPP_BRIDGE_PORT=9090 go run .
```

```jsonc
// The MCP server: in your client's config, beside "command" and "args"
"env": { "WHATSAPP_API_URL": "http://localhost:9090/api" }
```

## Bridge

| Variable | Default | What it does |
|---|---|---|
| `WHATSAPP_BRIDGE_PORT` | `8080` | Port of the [bridge API](bridge-api.md) |
| `WHATSAPP_BRIDGE_TOKEN` | made at first start | The API's password, of 16 characters or more. The MCP server needs the same one |
| `WHATSAPP_MEDIA_ROOTS` | `~/.local/share/whatsapp-mcp/outbox` | Folders that files may be sent from: absolute paths, separated by `:` (`;` on Windows) |
| `WHATSAPP_AUTO_DOWNLOAD_MEDIA` | `true` | Saves attachments as they arrive. If `false`, they are fetched when asked for, which fails once WhatsApp has deleted them |
| `WHATSAPP_DEVICE_NAME` | `whatsmeow` | Name under Linked devices. Takes effect the next time you link |
| `WEBHOOK_ENABLED` | `true` | Sends each new message to `WEBHOOK_URL` |
| `WEBHOOK_URL` | `http://localhost:8769/whatsapp/webhook` | Where [webhooks](bridge-api.md#webhooks) go |
| `FORWARD_SELF` | `true` | Sends your own messages to the webhook too |

`go run . --full-history-pair` asks for [your full history](history.md) when you link.

## MCP server

| Variable | Default | What it does |
|---|---|---|
| `WHATSAPP_API_URL` | `http://localhost:8080/api` | Where the bridge is |
| `WHATSAPP_BRIDGE_TOKEN` | `.bridge-token`, beside `whatsapp.db` | The bridge's password |
| `WHATSAPP_DB_PATH` | `whatsapp-bridge/store/messages.db` | Your messages |
| `WHATSMEOW_DB_PATH` | `whatsapp-bridge/store/whatsapp.db` | Your contacts |
| `WHATSAPP_MCP_TRANSPORT` | `stdio` | `stdio`, `http` or `sse` |
| `WHATSAPP_MCP_HOST` | `127.0.0.1` | Address for `http` and `sse` |
| `WHATSAPP_MCP_PORT` | `8000` | Port for `http` and `sse` |
| `WHATSAPP_PARENT_WATCHDOG_S` | `30` | How often, in seconds, `stdio` checks that the client is still there |

The `WHATSAPP_UPLOAD_*` variables are in [Uploads](uploads.md), and `WHATSAPP_HUB_URL` in [Run on macOS](macos.md).

## Serve over HTTP

```bash
cd whatsapp-mcp-server
WHATSAPP_MCP_TRANSPORT=http uv run main.py    # http://127.0.0.1:8000/mcp
```

You can restart it while clients are connected: over `http` it keeps no sessions. `sse` serves older clients, at `/sse`.

> [!CAUTION]
> The server has no login. Whoever reaches it can read and send your messages, so put a proxy that asks for a login in front of it before you change `WHATSAPP_MCP_HOST`.

## Voice notes

`transcribe_audio` works in one of two ways. Set the variables on the MCP server.

**On your computer**, with FFmpeg and [whisper.cpp](https://github.com/ggml-org/whisper.cpp) (`whisper-cli` on your `PATH`):

```env
WHISPER_MODEL=/path/to/ggml-large-v3-turbo.bin
WHISPER_LANGUAGE=auto
```

**With an OpenAI-compatible service**, which receives the audio:

```env
WHATSAPP_TRANSCRIPTION_PROVIDER=openai_compatible
WHATSAPP_TRANSCRIPTION_URL=http://127.0.0.1:8178/v1/audio/transcriptions
WHATSAPP_TRANSCRIPTION_MODEL=parakeet
```

The URL is the full endpoint. `WHATSAPP_TRANSCRIPTION_API_KEY` and `WHATSAPP_TRANSCRIPTION_LANGUAGE` are optional. The service has to accept WhatsApp's Ogg Opus files.

A transcript is stored with its message, marked `[transcript …]`, so it is made only once.
