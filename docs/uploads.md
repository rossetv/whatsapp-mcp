# Uploads

Claude on claude.ai, or on another machine, cannot put a file in your outbox. With uploads set up, it gets a link that works once.

<p align="center"><img src="images/uploads.svg" alt="Claude gets a link that works once, uploads chart.png through your proxy to the upload server, and the bridge sends it to Alice. A link used twice is refused, and a file that changed is not sent." width="830"></p>

You need this only if you [serve over HTTP](configuration.md#serve-over-http). It takes JPEG, PNG, PDF, MP4, MOV, OGG (Opus), DOCX, XLSX, PPTX, TXT and CSV files of up to 32 MB.

## Set it up

**1. Make two folders:** one for tickets, and one for files. Use the files folder for nothing else, never the outbox: what is in it gets deleted.

**2. Set the variables:**

| Variable | Set it on | Example |
|---|---|---|
| `WHATSAPP_UPLOAD_URL` | MCP server | `https://whatsapp.example.com/drop` |
| `WHATSAPP_UPLOAD_TICKETS` | MCP server, upload server | `/tickets` |
| `WHATSAPP_UPLOAD_FILES` | upload server | `/uploads` |
| `WHATSAPP_UPLOAD_SOCKET` | upload server | `/sock/upload.sock` |
| `WHATSAPP_MEDIA_ROOTS` | bridge | add `/uploads`, at the same path |

**3. Start the upload server:**

```bash
cd whatsapp-mcp-server
uv run upload_server.py
```

**4. Point your HTTPS proxy** at the socket, for `POST /drop` and nothing else. Do not let it log the `X-Upload-Token` header.

## Keep it safe

> [!CAUTION]
> Anybody on the internet can reach the upload server, so run it in a container of its own, with no network and no access to `store/`.

- Mount the tickets folder read-only for the upload server, and the files folder read-only for the bridge.
- Keep both folders in memory if you can (`tmpfs`, `noexec`).
- The type check catches mislabelled files. It is not a virus scan.
- When Claude asks to send a file, you see its name and not its content. Approve only a file you asked for.
