# Run on macOS

Starts the bridge at login, restarts it if it stops, and tells you when WhatsApp disconnects or needs linking again.

Link your phone once with `go run .` first, stop the bridge, then:

```bash
WEBHOOK_ENABLED=false scripts/install-launchd-macos.sh
```

It needs no `sudo`. Run it again after `git pull`, to build the new version.

**Change a setting:** export it and run the installer again. It keeps the settings you gave before.

```bash
export WHATSAPP_BRIDGE_PORT=9090
scripts/install-launchd-macos.sh
```

**See what it is doing:**

```bash
tail -n 100 ~/Library/Logs/whatsapp-mcp/bridge.err.log
launchctl print gui/$(id -u)/com.whatsapp-mcp.bridge
```

**Stop it for now:** the monitor goes first, or it will report the bridge as down.

```bash
launchctl bootout gui/$(id -u)/com.whatsapp-mcp.bridge-monitor
launchctl bootout gui/$(id -u)/com.whatsapp-mcp.bridge
```

**Remove it:** `scripts/uninstall-launchd-macos.sh` leaves your messages and the logs.

Alerts point to `WHATSAPP_HUB_URL`, a page of your own that shows the connection (`http://localhost:8767/ui/whatsapp` by default). With `terminal-notifier` installed, clicking an alert opens it.
