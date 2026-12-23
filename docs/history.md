# History

When you link, your phone sends about the last three months. You can ask for more, but the phone decides how much it gives, and what you deleted there is gone.

## Older messages in one chat

```bash
curl -X POST http://127.0.0.1:8080/api/history \
  -H "Authorization: Bearer $(cat whatsapp-bridge/store/.bridge-token)" \
  -H "Content-Type: application/json" \
  -d '{"chat_jid": "15550000001@s.whatsapp.net", "count": 50}'
```

This asks for the 50 messages before the oldest one you have, and up to 500 at a time. They arrive within seconds; run it again to go further back. The chat needs at least one message already.

## Everything

The full history can only be asked for while linking, so you link again. Stop the bridge first.

```bash
cd whatsapp-bridge
mv store/whatsapp.db store/whatsapp.db.bak
go run . --full-history-pair
```

Scan the QR code and wait for `History sync complete`, which can take 10 to 30 minutes. The messages you already have stay.

## Calls

Incoming calls are recorded in the `calls` table of `messages.db`, while the bridge runs:

```bash
sqlite3 whatsapp-bridge/store/messages.db \
  "SELECT timestamp, from_jid, call_type, result, duration_sec FROM calls ORDER BY timestamp DESC LIMIT 10"
```

`result` is `in_progress`, `answered`, `ended`, `missed` or `rejected`. WhatsApp does not tell linked devices about calls you make, and a one-to-one video call is recorded as `voice`.
