# Security

## Report a problem

Please report it **privately**, not in an issue: [open a private advisory](https://github.com/verygoodplugins/whatsapp-mcp/security/advisories/new), or write to `security@verygoodplugins.com`.

Say what can happen, which version you use, and how to reproduce it.

| | |
|---|---|
| Within 72 hours | We confirm that we have it. If we don't, please send it again |
| Within 7 days | We tell you how serious we think it is |
| Within about 30 days | We fix high and critical problems; others may take longer |

We agree on a disclosure date with you, request a CVE when it is warranted, and credit you unless you prefer not. Fixes go into the latest release only.

## What counts

We trust the person at the computer, but not every program running on it. Another MCP server, an editor extension or a message that steers the AI must not be able to misuse the bridge.

**In scope:** the bridge and its API, the MCP server, the upload server, release files, and documentation that would lead somebody into an unsafe setup.

**Out of scope:** WhatsApp and [whatsmeow](https://github.com/tulir/whatsmeow) themselves, MCP clients, social engineering, flooding, and attacks that need physical or administrator access, or untrusted code that the user installed.

## Files handed between apps

[Set up](docs/uploads.md#files-from-your-other-apps), another of your apps can give the server a file, and the server can send it after you say yes.

| Believed | Not believed |
|---|---|
| Who handed the file over (`X-Drop-From`), and its name and date, from whoever reaches the second socket with a link's code | Anything the AI says about the file: it cannot set its name or source |
| Names in your own contacts | Names people give themselves, and a group's name |
| Your client's report that you said yes | A link whose beginning is not in `WHATSAPP_HANDOVER` |

Known limits:

- The server cannot tell a person from a client or script that answers the question for them.
- `send_handed_file` may be always allowed: its question shows the file, recipient and message, and nothing goes without Submit, though the server has to trust your client to report that answer.
- The question guards only files handed over this way. `send_message`, `send_file` and `send_audio_message` are guarded only by your client's approval, so never always allow them.
- Keeping the second socket to your own apps is up to your proxy and file permissions.
- `copy_media_to_app` asks nothing and checks how a link begins, not whose account made it. Where several people use an app, a message that steers the AI could make it copy your file into another person's account.
- The question shows a file's name, type, size and source, not what is in it. Nothing is scanned for viruses, and the file goes as it is, with whatever it holds inside.
