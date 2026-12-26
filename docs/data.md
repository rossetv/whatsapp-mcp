# Your data

Everything is in `whatsapp-bridge/store/`:

| | |
|---|---|
| `messages.db` | Your chats and messages |
| `whatsapp.db` | The link to your phone, and your contacts |
| `<chat>/` | Pictures, voice notes and documents, [kept unless you set a time](configuration.md#mcp-server) |
| `.bridge-token` | The password of the bridge's API |

> [!IMPORTANT]
> None of it is encrypted, and `whatsapp.db` is enough to act as you on WhatsApp. Keep the folder out of iCloud Drive, Dropbox, Google Drive and OneDrive, and use an encrypted disk.

## Move it

The bridge keeps `store/` in the folder it is started from, so you move the folder and start the bridge there.

**1. Stop the bridge and every client that uses it.** Moving a database in use can break it. On macOS, [stop the login jobs](macos.md) too.

**2. Build the bridge and move the folder:**

```bash
repo="/path/to/whatsapp-mcp"
new="$HOME/.local/share/whatsapp-mcp/runtime"

cd "$repo/whatsapp-bridge" && go build -o whatsapp-bridge .
mkdir -p "$new" && chmod 700 "$new"
[ -e "$new/store" ] && echo "Stop: there is a store here already" || mv store "$new/store"
```

**3. Tell your client,** with full paths:

```json
"env": {
  "WHATSAPP_DB_PATH": "/full/path/to/runtime/store/messages.db",
  "WHATSMEOW_DB_PATH": "/full/path/to/runtime/store/whatsapp.db"
}
```

**4. Start the bridge from the new folder:**

```bash
cd "$new" && "$repo/whatsapp-bridge/whatsapp-bridge"
```

Or, on macOS, at login: `WHATSAPP_BRIDGE_DIR="$new" "$repo/scripts/install-launchd-macos.sh"`.

If it shows a QR code, stop: it is not finding your data. Check the paths before you scan.
