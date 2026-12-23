# Troubleshooting

| You see | Do this |
|---|---|
| `messages database not found` | Start the bridge once, or point `WHATSAPP_DB_PATH` at your `messages.db` |
| `401 Unauthorized` | Restart the bridge, then your client. If they do not share a folder, give both the same `WHATSAPP_BRIDGE_TOKEN` |
| `403`, host not allowed | Use `localhost` or `127.0.0.1` and the right port in `WHATSAPP_API_URL` |
| A file is refused | Move it to the outbox, or allow its folder in `WHATSAPP_MEDIA_ROOTS` |
| `Client outdated`, or `405` | Run `git pull` and restart the bridge. Scanning again does not help |
| No QR code | Restart the bridge, in a terminal that is large enough |
| "Check your connection" on the phone after scanning | Scan the new code, marked `QR code refreshed` |
| Too many linked devices | Remove one in WhatsApp, under Linked devices |
| No messages yet | Wait: the first sync can take several minutes |
| Numbers instead of names | They are replaced as new messages arrive |
| `Error sending webhook` | Start the bridge with `WEBHOOK_ENABLED=false`, or set `WEBHOOK_URL` |

## Link again

For a chat list that is out of sync, or errors with `mismatching LTHash` or `409 conflict`. Stop the bridge, then:

```bash
cd whatsapp-bridge
cp -a store store.bak
mv store/whatsapp.db store/whatsapp.db.old
go run .
```

Scan the new code. Your messages stay, since they are in `messages.db`. When all is well, delete `store.bak`: it holds a copy of your chats.

## Installing

**Windows:** the bridge needs a C compiler. Install [MSYS2](https://www.msys2.org/) with GCC, then:

```powershell
go env -w CGO_ENABLED=1
$env:WEBHOOK_ENABLED = "false"
go run .
```

**Intel Mac:** one Python package, `cryptography`, may have to be built from source:

```bash
xcode-select --install
brew install rust openssl@3 pkg-config
cd whatsapp-mcp-server
OPENSSL_DIR="$(brew --prefix openssl@3)" uv sync
```
