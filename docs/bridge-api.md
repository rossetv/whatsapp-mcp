# Bridge API

The bridge listens on `http://127.0.0.1:8080/api`, for your computer only. Every request needs the token:

```bash
curl http://127.0.0.1:8080/api/health \
  -H "Authorization: Bearer $(cat whatsapp-bridge/store/.bridge-token)"
```

| Endpoint | Body | What it does |
|---|---|---|
| `GET /health` | | `200` when connected, `503` when not, and why |
| `GET /connection` | | The connection's state, and the QR code while linking |
| `POST /connection/reconnect` | | Connects again, or makes a new QR code |
| `POST /send` | `recipient`, `message`, `media_path` | Sends a message or file |
| `POST /react` | `recipient`, `message_id`, `emoji`, `from_me`, `sender_jid` | Adds a reaction; an empty `emoji` removes it |
| `POST /mark-read` | `message_ids`, `chat_jid`, `sender_jid` | Marks messages as read |
| `POST /typing` | `recipient`, `is_typing` | Shows or hides "typing…" |
| `POST /download` | `message_id`, `chat_jid` | Saves an attachment and gives its path |
| `POST /preview` | `message_id`, `chat_jid`, `max_dimension` | Gives a picture as a JPEG, its longer side at most `max_dimension` pixels (1 to 2048) |
| `POST /pdf` | `message_id`, `chat_jid`, `page`, `max_dimension` | Gives the pages of a PDF from `page` on, each as text and a JPEG |
| `POST /history` | `chat_jid`, `count` | Asks for [older messages](history.md) |
| `POST /send-handed` | `recipient`, `path`, `file_name`, `caption`, `sha256` | Sends a file that waits in `WHATSAPP_SEND_FILES` |
| `POST /recipient` | `jid` | Says what a recipient is |

`state` is `connected`, `connecting`, `pairing`, `disconnected`, `logged_out`, `outdated` or `error`. Treat the QR code as a password while it lasts.

`/send-handed` takes a full JID, a path inside `WHATSAPP_SEND_FILES`, a plain file name and the file's SHA-256, and is the only way to send from that folder: `/send` refuses it. Read `status` in the answer, not the HTTP code: `sent` (with `message_id`), `not_sent` or `unclear`, which means it may have gone. A send can take 75 seconds. The bridge asks nobody and does not count sends: whoever holds the token is trusted to have asked. An Ogg file with a caption goes as a document.

`/recipient` takes the full JID of a person, by phone number and not `@lid`, or of a group, and answers `success` and `kind` (`person` or `group`), and:

- for a person, `phone_jid` and `on_whatsapp`;
- for a group, `name`, `participants` (you among them), `not_in_contacts`, how many of the others have no full name in your address book (missing when it could not be read), and `people_digest`, a SHA-256 that changes when who is in the group does.

`/download`, and whatever shows a file, asks your phone for one that WhatsApp no longer gives out, and waits up to 45 seconds for it. When that does not bring it back, the `message` says why, and `/download` answers `410`.

`/preview` reads files of up to 32 MB, and shows the first frame of a moving one. The most megapixels it takes:

| Picture | Megapixels |
|---|---|
| JPEG, GIF | 67 |
| PNG, WebP | 33 |
| Progressive JPEG | 26, or 16 with full colour (4:4:4) |
| PNG with 16 bits per colour | 16 |

Rarer kinds, such as a CMYK JPEG, may have fewer. No side may be longer than 65,535 pixels. A refusal says which limit was passed.

`/pdf` reads files of up to 32 MB. It answers `pages`, how many the PDF has, and `shown`, those that fit in one answer (20 pages, 512 KB of pictures and 60,000 characters of text, but always one page): `page`, `text`, `cut` when the text was shortened, and `picture` in base64, or `damaged` for a page that cannot be shown. Ask again from the next `page` for more. Without a `max_dimension` a page's longer side is 1024 pixels, or 1568 where the page has little or no text of its own, such as a scan. Reading the pages may take 30 seconds and 256 MB of memory; a page that needs more is refused. The first PDF after a start takes a few seconds longer.

## Webhooks

The bridge can send each new message to a service of yours:

```bash
WEBHOOK_URL=http://localhost:3000/whatsapp go run .
```

```json
{
  "sender": "15550000001",
  "chatJID": "15550000001@s.whatsapp.net",
  "content": "Dinner on Friday at 7?",
  "isFromMe": false,
  "messageId": "3EB0A1B2C3D4E5F6"
}
```

| When it is | You also get |
|---|---|
| a reply | `quotedMessageId`, `quotedSender`, `quotedContent`, `quotedIsFromMe` |
| a mention | `mentionedJids` |
| a picture | `mediaType`, `mimeType`, `mediaFilename`, and `mediaBase64` up to 10 MB |
| a reaction | `eventType: "reaction"`, `reactionToMessageId`, `reactionEmoji`, `reactionRemoved` |

Other attachments are sent only when they have text, and status updates never are. A message is sent once: if your service is down, it misses it.

Requests to a `WEBHOOK_URL` you set carry the bridge's token as `X-Bridge-Token`. Check it to know that they are real, and keep it secret: it also lets its holder send messages as you.
