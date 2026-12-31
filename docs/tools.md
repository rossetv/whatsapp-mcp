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
| `view_media` | Shows a picture, shrunk to the size asked for, or a PDF, each page as its text and a picture; with FFmpeg, also the first frame of a video |
| `download_media` | Saves an attachment and gives its path on your computer |
| `transcribe_audio` | Turns a voice note into text; [set it up first](configuration.md#voice-notes) |

Reading never marks anything as read. WhatsApp deletes old attachments from its servers. The bridge then asks your phone for the file, which works while the phone is online and still has it, and can take a minute. Files over 64 MB are not fetched. You can have saved files [deleted after use](configuration.md#mcp-server).

A long PDF comes a few pages at a time, and the AI asks for the next ones. A PDF of over 32 MB, or locked with a password, is not shown.

## Send

| Tool | What it does |
|---|---|
| `send_message` | Sends text, as a reply or with @mentions if you like |
| `send_file` | Sends a picture, video or document of up to 64 MB, with a caption |
| `send_audio_message` | Sends a voice message from AAC, AIFF, AMR, CAF, FLAC, M4A, Matroska, MP3, Ogg, WAV or WMA; FFmpeg converts what is not Ogg |
| `send_reaction` | Adds or removes an emoji reaction |
| `mark_messages_read` | Marks messages as read, which the sender can see |
| `create_upload_link` | Takes one exact file from another machine; there only with [uploads](uploads.md) set up |

For `send_file` and `send_audio_message`, files must be in the outbox, `~/.local/share/whatsapp-mcp/outbox`, or in a folder you allow with [`WHATSAPP_MEDIA_ROOTS`](configuration.md#bridge).

An uploaded file that was sent is not sent again; a second send takes a new upload. If a send times out, the message may still have gone. Look in the chat before you send it again. After such an unclear send of an uploaded file, `send_file` and `send_audio_message` send it again only with `after_asking`, which the AI sets once it has looked and you have said to.

## Hand files between your apps

A file goes from one of your apps to another without passing through the AI, which carries only a one-time link. These tools are there only when [set up](configuration.md#hand-files-between-your-apps).

| Tool | What it does |
|---|---|
| `copy_media_to_app` | Copies the file of a message to another of your apps, by a link from that app. Asks nothing |
| `create_handed_file_link` | Makes a link to which another app can copy a file you want sent. Sends nothing |
| `send_handed_file` | Sends that file to a person or a group, after you say yes |

`copy_media_to_app` takes pictures, videos, sound, documents and stickers, not status updates. A document keeps its name; anything else gets one such as `WhatsApp image 2025-03-03.jpg`. The other app decides what types and sizes it takes. The answer holds the file's `sha256`.

`send_handed_file` needs the `sha256` that the app which copied the file answered with, and refuses without it. A file that does not match is deleted, and you are not asked.

`send_handed_file` asks you in the chat itself. The question is written by this server, not by the AI:

> WhatsApp: Send to ‘Alice’, +15550000001, on WhatsApp the file ‘Boiler warranty.pdf’ (PDF, 1.2 MB, in Archive since 3 March 2025)? Submit sends it. Message: ‘Here it is.’

- A name is shown only if it is in your own contacts; otherwise the number, marked "not in your contacts".
- A group reads like "the group ‘Family’, 12 people, 3 of them not in your contacts", or "all in your contacts".
- Characters you could not see are removed from names and from the message before they are shown and sent. Spare spaces, and all but one of several blank lines, are taken out of the message too.
- A yes counts once, for that file, recipient, message and, in a group, those people. If any of them changed, nothing is sent and you are asked again.
- A no, or closing the question, sends nothing and deletes the waiting file. No answer sends nothing either.
- A client that cannot show the question sends nothing. It needs MCP protocol `2026-07-28` or later, with form elicitation, so a run with nobody there cannot send.

A file waits 15 minutes from when its link is made. An answer counts for 5 minutes, and never in the last 2 minutes of the file's time; your client may close the question sooner. A sent file is deleted and is not sent again; a second send takes a new copy. If it surely did not go, it stays until its time is up, and you can be asked again. After an unclear answer it stays too, but is asked about again only with `after_asking`, and the question then says it may have gone out. One file for each question, of the [types and size uploads take](uploads.md); at most 6 wait at once. A message too long for the whole question to fit in 4,000 characters, where most emoji count as two or more, is refused.

If the answer is `unclear`, the file **may have been sent**. Look in the chat first, and do not send it again without looking. The same holds for an unclear copy: look in the other app.

## What to always allow

In Claude, or any client that can approve a tool once and for all:

| Tools | Always allow? |
|---|---|
| Find, read, `get_message_status` | Yes, if you accept that the AI reads any chat without asking |
| `create_upload_link`, `create_handed_file_link` | Yes: they send nothing |
| `send_handed_file` | Yes: its own question shows the file, recipient and message, and nothing goes without Submit |
| `copy_media_to_app` | Yes, if you are the only user of the apps it copies to; [see why](../SECURITY.md#files-handed-between-apps) |
| `send_message`, `send_file`, `send_audio_message`, `send_reaction`, `mark_messages_read` | **No.** Others see what they do |

The answer to `send_handed_file`'s question comes through your client, so this server has to trust it.

## Check delivery

`get_message_status` tells whether a message you sent is `sent`, `delivered`, `read` or `played`.

- In a group, it is the stage that everybody has reached, with a list of who is where.
- `unknown` means that the group's member list was not recorded, so nobody can say who is missing.
- People who turned off read receipts stay at `delivered`.
- Messages sent before this feature was installed, or while the bridge was off, may never get past `sent`.
