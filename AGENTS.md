# AGENTS.md

Guidance for AI coding agents (Claude Code, Cursor, Codex, etc.) and for human contributors using them in this repository.

This file is the single source of truth for "how to contribute here". `CLAUDE.md` exists for tooling that looks for that filename and points to this file.

## Repository

- **Repo:** [`rossetv/whatsapp-mcp`](https://github.com/rossetv/whatsapp-mcp)
- **Remotes:** the repo above is the remote `fork`. Pushes, PRs, issues and `gh` commands (`--repo`) target it. `origin` ([`verygoodplugins/whatsapp-mcp`](https://github.com/verygoodplugins/whatsapp-mcp)) and `lharries/whatsapp-mcp` are upstream: never push or open a pull request there.
- **Default branch:** `main`. All PRs target `main`.
- **Releases:** automated via [release-please](https://github.com/googleapis/release-please) — do **not** hand-edit `CHANGELOG.md` or version numbers.

## Architecture (read first)

Two components, one repo:

```
whatsapp-mcp/
├── whatsapp-bridge/        # Go bridge — talks to WhatsApp Web via whatsmeow
│   ├── main.go             # REST API + event loop
│   ├── send_handed.go      # /api/send-handed and /api/recipient
│   ├── pdf.go              # /api/pdf: PDFium in a WebAssembly sandbox with no files
│   ├── webhook.go          # Outgoing webhook for incoming messages
│   └── store/              # SQLite (whatsapp.db, messages.db) + media — gitignored
├── whatsapp-mcp-server/    # Python MCP server — exposes tools to AI clients
│   ├── main.py             # Tool definitions (mcp 2.x, MCPServer)
│   ├── access.py           # Checks the Cloudflare Access pass of HTTP requests
│   ├── whatsapp.py         # DB queries + bridge HTTP client
│   ├── uploads.py          # One-time upload tickets, accepted file types
│   ├── handover.py         # Copies a file to another app by its one-time link
│   ├── handed.py           # Asks the person, then sends a file another app handed over
│   ├── upload_server.py    # Receives uploads; internet-facing, runs apart, never imports the rest
│   └── audio.py            # FFmpeg helpers
└── .github/                # CI, release, security workflows
```

Data flow: AI client → MCP server (Python) → reads SQLite directly **or** calls bridge REST (`http://localhost:8080/api/*` by default; configurable via `WHATSAPP_API_URL` and `WHATSAPP_BRIDGE_PORT`) → bridge (Go) → WhatsApp Web.

Two SQLite databases:

- `whatsapp.db` — owned by whatsmeow (sessions, contacts, LID map). Treat as opaque.
- `messages.db` — owned by the bridge (chats, messages). Schema is ours.

## Scope rules

Before writing code, check [`ROADMAP.md`](./ROADMAP.md). Anything in "out of scope" should be turned into a polite "won't ship" reply, not a PR.

If unsure whether something is in scope, **open an issue first**. Do not open a PR larger than ~300 LOC without prior discussion.

## PR rules

1. **One concern per PR.** A PR titled "feat: X and also fix Y and refactor Z" gets sent back. Split it.
2. **Conventional commits in the title.** `feat:`, `fix:`, `chore:`, `docs:`, `ci:`, `refactor:`, `test:`, `perf:`. Use `!` (`feat!:`) or `BREAKING CHANGE:` in the body for breaking changes.
3. **Reference an issue** for any `feat:` PR (`Closes #N`). Bug fixes don't strictly require an issue but are easier to review with one.
4. **Update docs in the same PR.** `README.md` and `docs/`, `CLAUDE.md`/`AGENTS.md`, or inline tool descriptions if you changed user-visible behavior.
5. **Tests.** Add or update tests for any code you touch in `whatsapp-mcp-server/`. The Go bridge has fewer tests today; matching the existing bar is fine, but don't *remove* coverage.
6. **No drive-by formatting.** Don't reformat files you didn't otherwise change. Keep diffs reviewable.
7. **No new top-level dependencies** without justification in the PR description.
8. **Security-sensitive changes** (auth, file paths, network bind, command exec) get extra scrutiny — call them out in the PR body.

## Local commands

```bash
# Go bridge
cd whatsapp-bridge
go run .                    # dev
go build -o whatsapp-bridge && ./whatsapp-bridge   # release-ish
golangci-lint run           # lint
go test ./...               # tests (sparse today)

# Python MCP server
cd whatsapp-mcp-server
uv sync --extra dev
uv run main.py              # dev
uv run pytest -v            # tests
uv run ruff check .         # lint
uv run ruff format .        # format
```

## PR review and CI

For PR creation, hosted review, CI, and merge readiness, use the installed `babysit` skill (`~/.autovault/skills/babysit/SKILL.md`) as the canonical procedure.

## Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `WHATSAPP_DB_PATH` | `../whatsapp-bridge/store/messages.db` | SQLite path used by the MCP server |
| `WHATSMEOW_DB_PATH` | `../whatsapp-bridge/store/whatsapp.db` | whatsmeow SQLite (LID ↔ phone resolution via `whatsmeow_lid_map`) |
| `WHATSAPP_API_URL` | `http://localhost:8080/api` | Bridge REST endpoint |
| `WHATSAPP_BRIDGE_PORT` | `8080` | Port the bridge binds to |
| `WHATSAPP_BRIDGE_TOKEN` | generated next to `WHATSMEOW_DB_PATH` as `.bridge-token` | Bearer token required for bridge REST calls |
| `WHATSAPP_HUB_URL` | `http://localhost:8767/ui/whatsapp` | AutoHub status/pairing page opened by macOS bridge notifications |
| `WHATSAPP_MEDIA_ROOTS` | `~/.local/share/whatsapp-mcp/outbox` | Path-list of directories allowed for outbound media files |
| `WHATSAPP_UPLOAD_URL` | unset (no `create_upload_link`) | MCP server: public `https://<host>/drop` (or `/whatsapp`) address of `upload_server.py` |
| `WHATSAPP_HANDED_URL` | `WHATSAPP_UPLOAD_URL` | MCP server: address in `create_handed_file_link` links, `https://<host>/drop` alone |
| `WHATSAPP_MEDIA_KEEP_MINUTES` | unset (chat files kept) | MCP server: delete saved chat files after use, and at this age |
| `WHATSAPP_UPLOAD_TICKETS` | unset | MCP server and upload server: folder for one-time tickets |
| `WHATSAPP_UPLOAD_FILES` | unset | Upload server: folder for received files; must be in `WHATSAPP_MEDIA_ROOTS` at the same path. Used for nothing else (never the outbox): uploads are deleted 15 minutes after they arrive; on a mount of its own everything else in it too, elsewhere only entries named like uploads (64 hex digits) |
| `WHATSAPP_UPLOAD_SOCKET` | unset | Upload server: unix socket to listen on, a file ending in `.sock` |
| `WHATSAPP_HANDOVER` | unset (no `copy_media_to_app`) | MCP server: comma-separated `https://<host>/drop#=http://<inside>/drop` entries |
| `WHATSAPP_SEND_FILES` | unset | MCP server, bridge, upload server: absolute folder of files waiting for a yes, never a media root |
| `WHATSAPP_SEND_SOCKET` | unset | Upload server: second socket, for other apps only; set together with `WHATSAPP_SEND_FILES` |
| `TZ` | the system's | MCP server: time zone of the date in the `send_handed_file` question |
| `WHATSAPP_DEVICE_NAME` | `whatsmeow` (whatsmeow default) | Linked-device label shown in WhatsApp > Linked Devices. Applied at pair time only (`store.DeviceProps.Os`); re-pair to change |
| `WHATSAPP_MCP_TRANSPORT` | `stdio` | MCP transport to serve clients: `stdio`, `http`, or `sse` |
| `WHATSAPP_MCP_HOST` | `127.0.0.1` | Bind address for the `http`/`sse` transports |
| `WHATSAPP_MCP_PORT` | `8000` | Port for the `http`/`sse` transports |
| `WHATSAPP_ACCESS_TEAM`, `WHATSAPP_ACCESS_AUDIENCE`, `WHATSAPP_ACCESS_OWNERS_FILE` | unset (no check) | MCP server, `http`/`sse`: require a Cloudflare Access pass for an owner; all three or none, and a blank one stops the server |
| `WEBHOOK_URL` | `http://localhost:8769/whatsapp/webhook` | Outgoing webhook for incoming messages (empty falls back to this default) |
| `WEBHOOK_ENABLED` | `true` | Set to `false` to disable outbound webhooks entirely |
| `WHATSAPP_AUTO_DOWNLOAD_MEDIA` | `true` | Automatically download incoming media, including webhook image bytes. `false` keeps webhook metadata/text without `mediaBase64` and leaves downloads to `/api/download` (`download_media`); a file WhatsApp has deleted by then is asked of the phone, and that can fail. Status messages are stored but never auto-downloaded or forwarded |
| `FORWARD_SELF` | `true` | Whether self-sent messages are forwarded (`getEnvBool` default; set `FORWARD_SELF=false` to disable) |
| `WHATSAPP_PARENT_WATCHDOG_S` | `30` | Stdio parent-liveness poll interval (seconds). Exits when the original parent is gone (POSIX reparent). Soft stdin EOF alone does not exit. |
| `WHISPER_MODEL` | unset | Required model-file path for default whisper.cpp transcription |
| `WHISPER_LANGUAGE` | `auto` | Language for whisper.cpp transcription |
| `WHATSAPP_TRANSCRIPTION_PROVIDER` | `whisper_cpp` | `whisper_cpp` or `openai_compatible`; transcription is opt-in via the tool |
| `WHATSAPP_TRANSCRIPTION_URL` | unset | Required full HTTP(S) endpoint for `openai_compatible`; audio is uploaded here, use loopback to keep it local |
| `WHATSAPP_TRANSCRIPTION_MODEL` | unset | Required model ID for the HTTP provider (e.g. `parakeet`) |
| `WHATSAPP_TRANSCRIPTION_LANGUAGE` | `auto` | HTTP provider language; `auto` omits the language field |
| `WHATSAPP_TRANSCRIPTION_API_KEY` | unset | Optional bearer token for the HTTP provider |

When adding a new env var: document it here, in `docs/configuration.md` (or the page of the feature it belongs to), and in `.env.example`.

## Gotchas (read before editing)

1. **JIDs.** WhatsApp identifies users as `1234567890@s.whatsapp.net` (DM), `123456@g.us` (group), and `<random>@lid` (link-ID, anonymous). The bridge maintains a phone↔LID map in `whatsapp.db.whatsmeow_lid_map`. Many "user is missing" / "messages don't show" bugs trace back to JID-form mismatches. Always think about both forms.
2. **Media files** live under `store/{chat_jid}/` with timestamp + message-ID filenames. Don't hand-construct these paths in client code; use the bridge's `/api/download` endpoint.
3. **Audio.** WhatsApp voice messages must be Opus `.ogg`. The MCP server's `send_audio_message` tool auto-converts via FFmpeg if installed.
4. **History sync** is controlled by the *primary* device (the phone). The bridge can request more at pair time (see the `--full-history-pair` flag) or for a single chat at runtime (`POST /api/history`, see `history_ondemand.go`), but the phone has the final word.
5. **`messages.db` is the source of truth for the MCP server.** Don't make the MCP server dependent on the bridge being up for *read* operations. The server opens it read-only via `_connect_messages_db()` and raises `FileNotFoundError` if it is missing rather than letting `sqlite3.connect` create an empty one; keep new read paths on that helper.
6. **Outgoing calls are not visible to linked devices.** Don't promise features that depend on them.
7. **Never report a send that may have gone as failed**, or an agent sends it twice. Post to `/api/send` only through `_post_send` in `whatsapp.py`, and to `/api/send-handed` only through `_post` in `handed.py`. The send tools run off the event loop; `send_file` and `send_audio_message` also one at a time.
8. **Intel macOS dependency builds.** Patched `cryptography` is required even when Intel Mac wheels are unavailable. Source builds need Rust, OpenSSL, pkg-config, and Xcode Command Line Tools (see `docs/troubleshooting.md`); do not restore the old `<49` pin to avoid installing build tools.
9. **A tool that asks the person** is registered with `server.tool()`, not `_tool()`, and returns `InputRequiredResult` (`mcp_types`). The library seals `request_state` but neither stops a replayed yes nor refuses a client that cannot ask: `handed.py` does both.
10. **The library logs why a tool failed.** `main.py` filters that out, since it can hold names, numbers and paths; keep them out of anything else you log.

## Where to make changes

| You want to… | Touch this file |
|---|---|
| Add or modify an MCP tool | `whatsapp-mcp-server/main.py` |
| Change hand-over between apps | `whatsapp-mcp-server/handover.py`, `handed.py`, `whatsapp-bridge/send_handed.go` |
| Change DB queries / data conversion | `whatsapp-mcp-server/whatsapp.py` |
| Change bridge REST API or event handling | `whatsapp-bridge/main.go` |
| Change webhook payload | `whatsapp-bridge/webhook.go` |
| Change CI behavior | `.github/workflows/*.yml` |
| Change release behavior | `release-please-config.json`, `.release-please-manifest.json` |

## Persona for AI agents working in this repo

- **Be terse.** Don't restate the question.
- **Be decisive.** Pick the smallest change that fixes the problem.
- **Bias to action** for low-risk improvements (lint, tests, error messages, comments that explain *why*).
- **Ask** before architectural changes, dependency additions, or anything in `ROADMAP.md`'s "out of scope".
- **Cite files with `path:line`** when discussing code.
- **Never** edit `CHANGELOG.md`, version constants in `pyproject.toml`/`go.mod`, or `.release-please-manifest.json` directly.

## Reporting bugs / requesting features

- Bugs: use the **Bug report** issue template. Include bridge + MCP server versions, OS, exact reproduction.
- Features: use the **Feature request** template. State the problem, not the solution. Confirm it fits `ROADMAP.md`.

See [`CONTRIBUTING.md`](./CONTRIBUTING.md) for the human-facing contribution guide.
