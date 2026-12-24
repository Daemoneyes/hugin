# Hugin

Hugin is a local-first, harness-agnostic task board and attention firewall for coordinating concurrent coding agents. It keeps durable card state in SQLite, runs isolated workers in clean workspaces, detects overlapping file changes, and exposes a small localhost dashboard and MCP surface.

## Quickstart

Requires Python 3.11+ and `uv`.

```bash
uv sync
uv run hugin init-config
uv run hugin serve --workspace .
```

Open `http://127.0.0.1:18765`. The default database is `~/.local/share/hugin/hugin.sqlite`; use `--db` to choose another database.

Card IDs are project-scoped. Start a board for a project with `--project-id alpha --project-prefix ALP`; cards
then use `ALP-1`, `ALP-2`, and so on independently of cards in other projects. The Dashboard and MCP
`board_create_card` tool also accept `project_id` and `project_prefix` per card.

## CLI and service commands

```bash
uv run hugin serve --host 127.0.0.1 --port 18765 --workspace .
uv run hugin mcp --db ~/.local/share/hugin/hugin.sqlite
uv run hugin export --out .hugin/export
uv run hugin init-config [--force]
uv run hugin install-omp
uv run hugin bench --suite smoke
uv run hugin service install|status|restart|stop|uninstall
```

To register Hugin with OMP, run `uv run hugin install-omp`. This exposes the Hugin MCP tools,
`/hugin` extension, and the thin `hugin-orchestrator` OMP skill.

## Worker sessions

When Tern is reachable, each live worker runs as an interactive session named `hugin-<card>` in Tern's sidebar. You can switch to it at any time, and it stays open after the turn ends so you can review it. **Take Over** focuses a live session without stopping it; if the session has ended, Hugin moves a running card to `Blocked` and reopens the card's harness session.

Without Tern, the same card runs as a headless subprocess. Take Over then moves it to `Blocked`, stops the worker, and returns a command that resumes its session. `Unblock` or `Respawn` hands a held card back to a worker.

Completion never depends on the terminal: it comes from MCP evidence, or from the report the harness writes when a turn ends. A session that closes or exits before finishing a turn marks the card `failed`.

Set `session_backend = "subprocess"` in `hugin.toml` to always run headlessly. `session_poll_seconds` and `tern_unreachable_grace_seconds` control how Tern sessions are watched.

## MCP tools

- `board_list` — list active cards
- `board_create_card` — create a card or one-level subtask
- `board_get_card` — read card state, timeline, and overlap information
- `board_respawn` — restart a worker with an attempt handoff brief
- `card_append_note` — append a timeline note
- `card_submit_evidence` — submit deterministic test or commit evidence
- `card_request_decision` — pause a card and ask for a human decision
- `card_flag_conflict` — declare touched paths and detect overlapping work

## Architecture invariants

- The core is harness-agnostic; harness integration uses a thin adapter interface.
- SQLite WAL is the sole runtime source of truth, with on-demand Markdown/JSONL export.
- `Blocked` cards are never automatically deleted.
- AI work reaches `done` only with deterministic evidence; humans may force completion.
- Deterministic safety and trust rules remain authoritative over the pluggable decision model.
- Workers coordinate through declared active paths, not point-to-point agent messaging.
- Hugin has no dependency on an external memory system.
- Dashboard and Tern surfaces contain no business logic.

## License

Hugin is released under the [MIT License](LICENSE).
