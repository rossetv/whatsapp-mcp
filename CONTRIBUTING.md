# Contributing

Small, focused fixes get merged fastest. For anything larger, or any new feature, [open an issue](https://github.com/verygoodplugins/whatsapp-mcp/issues/new/choose) first and check the [roadmap](ROADMAP.md).

## Set up

You need what the [README](README.md#install) lists, and [golangci-lint](https://golangci-lint.run/).

```bash
cd whatsapp-bridge
go run .                  # scan the QR code

cd ../whatsapp-mcp-server # in a second terminal
uv sync --extra dev
uv run main.py
```

## Check your change

```bash
cd whatsapp-bridge
go test ./... && golangci-lint run

cd ../whatsapp-mcp-server
uv run pytest && uv run ruff check . && uv run ruff format .
```

## Open a pull request

- One concern each, and about 300 lines at most.
- Add tests for what you change, and update the docs in the same pull request.
- Discuss first: new tools, settings or dependencies, and changes to the `messages.db` schema, the webhook payload, authentication or network defaults.

Maintainers merge once the checks are green and one review approves.

## Commits

Titles follow [Conventional Commits](https://www.conventionalcommits.org/), since they set the next version:

| Title | Release |
|---|---|
| `fix: …` | patch |
| `feat: …` | minor |
| `feat!: …`, or `BREAKING CHANGE:` in the body | major |
| `docs:`, `chore:`, `ci:`, `refactor:`, `test:`, `perf:` | none |

`CHANGELOG.md` and the version numbers are generated, so leave them alone.

Found a security problem? [Report it privately](SECURITY.md). Working with an AI agent? Point it at [AGENTS.md](AGENTS.md).
