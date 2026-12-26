# Uploads

Claude on claude.ai, or on another machine, cannot put a file in your outbox. With uploads set up, it gets a link for one exact file, by its size and SHA-256. The link takes that file once, in an upload that starts within 5 minutes.

<p align="center"><img src="images/uploads.svg" alt="Claude works out the size and SHA-256 of chart.png, gets a link for that exact file, uploads it through your proxy to the upload server, and the bridge sends it to Alice. The upload server refuses a link used twice, and any other file." width="830"></p>

You need this only if you [serve over HTTP](configuration.md#serve-over-http). It takes JPEG, PNG, PDF, MP4, MOV, OGG (Opus), DOCX, XLSX, PPTX, TXT and CSV files of up to 32 MB.

A try that stores nothing leaves the link usable, up to 5 tries. A busy server or a full disk answers `503` with `Retry-After` and is not counted. At most 4 uploads run at once.

## Set it up

**1. Make two folders:** one for tickets, and one for files. Use the files folder for nothing else, never the outbox: what is in it gets deleted.

**2. Set the variables:**

| Variable | Set it on | Example |
|---|---|---|
| `WHATSAPP_UPLOAD_URL` | MCP server | `https://whatsapp.example.com/drop`; it may end in `/whatsapp` if your proxy passes that on to `/drop` |
| `WHATSAPP_UPLOAD_TICKETS` | MCP server, upload server | `/tickets` |
| `WHATSAPP_UPLOAD_FILES` | upload server | `/uploads` |
| `WHATSAPP_UPLOAD_SOCKET` | upload server | `/sock/upload.sock` |
| `WHATSAPP_MEDIA_ROOTS` | bridge, MCP server | add `/uploads`, at the same path |

**3. Start the upload server:**

```bash
cd whatsapp-mcp-server
uv run upload_server.py
```

**4. Point your HTTPS proxy** at the socket, for `POST /drop` and nothing else. Do not let it log the `X-Upload-Token` header.

A file that arrived is deleted about 2 seconds after it is sent, at the latest 15 minutes after it arrived, and whenever the upload server starts.

The MCP server logs each link it makes, and the upload server each upload on a live link, with no token, file name or file hash:

```
2025-03-03T10:00:00+00:00 upload link=1a2b3c4d5e6f kind=public bytes=48213 outcome=stored
```

Either one logs `waiting copy too old` for a file still there after 17 minutes, unless it is a handed-over file that is being sent.

## Keep it safe

> [!CAUTION]
> Anybody on the internet can reach the upload server, so run it in a container of its own, with no network and no access to `store/`.

- Mount the tickets folder read-only for the upload server, and the files folder read-only for the bridge and the MCP server.
- Keep both folders in memory if you can (`tmpfs`, `noexec`).
- The type check catches mislabelled files. It is not a virus scan.
- When Claude asks to send a file, you see its name and not its content. Approve only a file you asked for.

## Files from your other apps

The upload server can also take a file that another of your apps hands over, to be [sent after you say yes](tools.md#hand-files-between-your-apps). It does so on a second socket, under a second kind of link. A link from `create_upload_link` does not work there, and a link from `create_handed_file_link` does not work on the public socket.

On top of the setup above:

1. Make a third folder, apart from the files folder and not in `WHATSAPP_MEDIA_ROOTS`. Set `WHATSAPP_SEND_FILES` to it for the MCP server, the bridge and the upload server, at the same path, read-only for all but the upload server.
2. Set `WHATSAPP_SEND_SOCKET` for the upload server, such as `/send-sock/send.sock`.
3. Put a proxy of your own on that socket, for `POST /drop` and nothing else. Only your own apps may reach it, never the internet.

> [!CAUTION]
> The second socket has no login and believes what `X-Drop-From` says. The proxy in front of it must remove every `X-Drop-*` header a caller sends, then set `X-Drop-From` itself, to the app it knows the caller to be. Have your public proxy remove `X-Drop-*` too.

An app sends `Host`, `Content-Length`, the file as the body, and:

| Header | Value |
|---|---|
| `X-Upload-Token` | The code after `#` in the link |
| `X-Drop-Name` | The file's name, percent-encoded UTF-8, at most 255 bytes decoded |
| `X-Drop-Since` | Optional: when the file came into that app, as `2025-03-03T10:00:00Z` |
| `X-Drop-From` | Set by your proxy: `icloud`, `whatsapp`, `archive` or `budget` |
| `X-Drop-Place` | Optional, from `icloud` only: `mail`, `drive` or `messages` |

To send a file of one chat to somebody else, add this server's own link and inside address to [`WHATSAPP_HANDOVER`](configuration.md#hand-files-between-your-apps).

`201` means taken. `415` means the file's kind or content is not taken, and `413` that it is too large. A refusal is `{"error": "…"}`, and a `503` adds a `message`; a link that is unknown, used or without a known `X-Drop-From` gets one and the same `404`. The file has to be in within 15 minutes of the link being made. Waiting files are deleted within seconds of being sent or turned down, when their time is up, and when the MCP server or the upload server starts, so run one of each. Six of them can take 192 MB.
