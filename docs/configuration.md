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
| `WHATSAPP_SEND_FILES` | unset | Folder of [files waiting for a yes](#hand-files-between-your-apps). `/send` refuses what is in it |
| `WHATSAPP_AUTO_DOWNLOAD_MEDIA` | `true` | Saves attachments as they arrive. If `false`, they are fetched when asked for; one that WhatsApp has deleted then has to come from your phone. Files over 64 MB are not fetched |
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
| `WHATSAPP_MEDIA_KEEP_MINUTES` | unset: files are kept | Minutes a saved chat file stays, counted anew when a tool answers with its path. One that `view_media` or `transcribe_audio` had to fetch goes right after, a sent one after the send, and one that `copy_media_to_app` copied once the other app has taken it. One that cannot be deleted is logged as `waiting copy too old` when 17 minutes have passed |

> [!WARNING]
> `WHATSAPP_MEDIA_KEEP_MINUTES` also deletes the chat files already saved, and WhatsApp may no longer have them.

The `WHATSAPP_UPLOAD_*` variables are in [Uploads](uploads.md), which also has you set the bridge's `WHATSAPP_MEDIA_ROOTS` for this server, and `WHATSAPP_HUB_URL` in [Run on macOS](macos.md).

## Hand files between your apps

For the [hand-over tools](tools.md#hand-files-between-your-apps). Nothing changes until you set these.

| Variable | Set it on | What it does |
|---|---|---|
| `WHATSAPP_HANDOVER` | MCP server | Where `copy_media_to_app` may copy to. Unset: no such tool |
| `WHATSAPP_SEND_FILES` | MCP server, bridge, upload server | Folder where files wait for your yes: an absolute path that exists, the same for all three. Unset: nothing can be sent this way |
| `WHATSAPP_SEND_SOCKET` | upload server | Its [second socket](uploads.md#files-from-your-other-apps). Set it together with `WHATSAPP_SEND_FILES`, or neither |
| `WHATSAPP_HANDED_URL` | MCP server | Address in the links of `create_handed_file_link`, ending in `/drop`. Unset: `WHATSAPP_UPLOAD_URL`, so set this if that one ends in `/whatsapp` |
| `TZ` | MCP server | Time zone of the date in the question, such as `Europe/Paris`. Containers are often on UTC |

`WHATSAPP_HANDOVER` is a comma-separated list, one entry for each app: how its links begin, then where this server reaches it.

```env
WHATSAPP_HANDOVER=https://archive.example.com/drop#=http://archive-inside:8000/drop
```

A link that begins any other way is refused before anything is read. The inside address is plain HTTP and is called directly, past any `HTTP_PROXY`, so keep it on a network of your own.

`create_handed_file_link` and `send_handed_file` also need [uploads](uploads.md) set up (`WHATSAPP_UPLOAD_URL` and `WHATSAPP_UPLOAD_TICKETS`).

## Serve over HTTP

```bash
cd whatsapp-mcp-server
WHATSAPP_MCP_TRANSPORT=http uv run main.py    # http://127.0.0.1:8000/mcp
```

You can restart it while clients are connected: over `http` it keeps no sessions. `sse` serves older clients, at `/sse`.

> [!CAUTION]
> Without the [Access check](#check-cloudflare-access) the server has no login. Whoever reaches it can read and send your messages, so set the check, or put a proxy that asks for a login in front of it, before you change `WHATSAPP_MCP_HOST`.

### Check Cloudflare Access

Behind Cloudflare Access, the server can check the login itself. Set all three:

| Variable | What it holds |
|---|---|
| `WHATSAPP_ACCESS_TEAM` | Your team's host name, such as `yourteam.cloudflareaccess.com` |
| `WHATSAPP_ACCESS_AUDIENCE` | The application's Audience (AUD) tag |
| `WHATSAPP_ACCESS_OWNERS_FILE` | A file of the email addresses to let in, one a line. Changes apply at once; empty or missing lets in nobody |

Each request over `http` or `sse` then needs a `Cf-Access-Jwt-Assertion` header that your team signed for this application, unexpired and for one of those addresses. Anything else gets 401, and the log says why. With any of the three present, even blank, the server does not start until all three hold a value. `stdio` ignores them.

The server fetches your team's keys from `https://<team>/cdn-cgi/access/certs`, through `HTTPS_PROXY` if set.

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
