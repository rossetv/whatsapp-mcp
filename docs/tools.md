# Tools

You ask in your own words, and the AI picks the tool.

## Find people and chats

| Tool | What it does |
|---|---|
| `search_contacts` | Finds contacts by name or number |
| `get_contact` | Gives the name behind a number or WhatsApp ID |
| `list_chats` | Lists chats, newest first, with the last message and whether it is unread |
| `get_chat` | Shows one chat |
| `get_direct_chat_by_contact` | Finds your direct chat with a number |
| `get_contact_chats` | Lists every chat a contact is in |

A chat you mark as unread on your phone still shows as read here.

## Read

| Tool | What it does |
|---|---|
| `list_messages` | Finds messages by text, chat, sender or date, up to 500 at a time |
| `get_message_context` | Shows the messages around one message |
| `get_last_interaction` | Shows the last message with a contact |
| `view_media` | Shows a picture, shrunk to the size asked for; with FFmpeg, also the first frame of a video |
| `download_media` | Saves an attachment and gives its path on your computer |
| `transcribe_audio` | Turns a voice note into text; [set it up first](configuration.md#voice-notes) |

Reading never marks anything as read. WhatsApp deletes old attachments from its servers, so download the ones you need.

## Send

| Tool | What it does |
|---|---|
| `send_message` | Sends text, as a reply or with @mentions if you like |
| `send_file` | Sends a picture, video or document of up to 64 MB, with a caption |
| `send_audio_message` | Sends a voice message; FFmpeg converts it if needed |
| `send_reaction` | Adds or removes an emoji reaction |
| `mark_messages_read` | Marks messages as read, which the sender can see |
| `create_upload_link` | Takes a file from another machine; there only with [uploads](uploads.md) set up |

Files must be in the outbox, `~/.local/share/whatsapp-mcp/outbox`, or in a folder you allow with [`WHATSAPP_MEDIA_ROOTS`](configuration.md#bridge).

If a send times out, the message may still have gone. Look in the chat before you send it again.

## Check delivery

`get_message_status` tells whether a message you sent is `sent`, `delivered`, `read` or `played`.

- In a group, it is the stage that everybody has reached, with a list of who is where.
- `unknown` means that the group's member list was not recorded, so nobody can say who is missing.
- People who turned off read receipts stay at `delivered`.
- Messages sent before this feature was installed, or while the bridge was off, may never get past `sent`.
