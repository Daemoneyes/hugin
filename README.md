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

## Card lifecycle

```mermaid
stateDiagram-v2
  [*] --> awaiting_approval
  awaiting_approval --> running: Approve (create isolated checkout)
  running --> needs_review: Turn finishes + gates pass
  running --> running: Review gate fix round
  running --> blocked: Block / card_request_decision
  blocked --> running: Unblock & Resume
  needs_review --> running: Send & Resume
  needs_review --> merging: Merge & Done (serial queue)
  merging --> done: apply clean + cleanup checkout
  merging --> resolving_conflict: conflict (ovnfs pull into checkout)
  resolving_conflict --> merging: worker resolves + gates pass
  resolving_conflict --> blocked: incompatible logic or attempts exhausted (A/B decision)
  needs_review --> done: Force Done (skip merge)
```

Every `needs_review` / `failed` reply bar runs **Send & Resume** against the card's original session rather than leaving an inert note. `Blocked` cards are never auto-deleted.

## Review gate

Hugin owns review **orchestration and configuration**, not domain-specific checklists. Review rules are prompt files configured in `hugin.toml`. Nothing runs automatically by default.

```toml
[review]                            # keep this table last in hugin.toml
check_cmd = ""                      # shell command run in the checkout after a worker turn
tier1_skill = ""                    # prompt summarizing the change on the card timeline
tier2_mode = "on_demand"            # "off" | "on_demand" (Deep Review button) | "auto"
tier2_preset = "deep"               # preset for review passes
tier2_lenses = []                   # extra review prompts run in parallel with prompts/review.md
rounds = 2                          # automatic fix turns before the card goes to the human
must_fix = ["critical", "high"]     # severities that fail the gate
```

The gate runs after a clean worker turn on any card that is not ephemeral research. The card stays `running` meanwhile, and the whole turn plus gate is bounded by `worker_timeout_seconds`.

1. `check_cmd` runs first; a non-zero exit fails the gate and skips the reviewers.
2. In `auto` mode each review prompt runs in a fresh session limited to `read`/`grep`/`glob` (no shell, edits or board tools) over the card's patch.
3. The severity gate is deterministic: pre-existing findings are excluded, findings without proof are downgraded to `low`, and any finding in `must_fix` fails it.
4. A failed gate sends the findings back to the worker's session, up to `rounds` times. Human `Unblock` / `Send & Resume` / `Respawn` restores the budget.
5. When the rounds are spent the card reaches `needs_review` with the findings on its timeline. A failing `check_cmd` also turns the evidence red, so `Merge & Done` is refused; reviewer findings are advice the human may overrule. Unusable reviewer output is reported, never looped on.

## Merge Queue

A card isolated as `ovnfs_mergeable` offers **Merge & Done** once it is in `Needs Review`. Merges run one at a time per repository with `ovnfs apply --atomic`; when the merge is clean and the card's gates passed, the card becomes `done` and its checkout is removed. **Done without merging** leaves the checkout unapplied.

**Reviewed-SHA lock:** `Merge & Done` is refused when the checkout HEAD no longer matches the `commit_sha` in the evidence, both on click and again when the queued merge starts. For a checkout of a plain folder, one of the git repositories holding the changes must still be at that commit. Evidence without a commit SHA is not locked.

On a conflict the main folder is left untouched. Hugin pulls the folder's newer files into the card's own checkout (`resolving_conflict`) and the same worker resolves them and reruns the gates before the card is queued again. A second attempt runs on the next model preset (`preset_escalation` in `hugin.toml`) with a compact Conflict Handoff Brief: conflicted files, `stderr_tail`, both cards' structured summaries, a `trust=medium` boundary note, and read-only log file pointers for both cards (full transcripts are never inlined). If that also fails, or the two changes contradict each other, the card is blocked with a plain A-or-B question; answering it resumes the merge.

Cards can declare multiple prerequisites via `depends_on_ids` (stored in `card_dependencies`, with legacy `depends_on_id` backfilled automatically). A card with any unfinished dependency stays `blocked` at zero model cost and transitions to `running` atomically once every prerequisite is `done` or `archived`. Mergeable cards with an unmerged isolated checkout and ephemeral `prompts/research.md` cards stay in `needs_review` on passing evidence; `done` on a mergeable card means merged or explicitly accepted by a human.

Workers submitting evidence may include structured `decisions` (6 fields: `category`, `choice`, `alternatives`, `reason`, `risk`, boolean `needs_human_ack`), persisted in `cards.decisions_json` and rendered ahead of `diff_stat` in the Dashboard. `contract_change` decisions always enforce a sticky human acknowledgment hold (`Ack & Merge` / `Ack & Done`), including during merge-conflict resolution. Conflict escalation A/B prompts include recorded decisions from both competing cards.

## MCP tools

- `board_list` — list active cards
- `board_create_card` — create a card or one-level subtask (with fan-in `depends_on_ids`; worker-originated calls are forced under `HUGIN_CARD_ID` as `agent_derived`/`medium`, inherit parent `workspace_dir`, and auto-start only isolated `ovnfs_ephemeral` children)
- `board_get_card` — read card state, timeline, and overlap information
- `board_respawn` — restart a worker with an attempt handoff brief (forbidden inside worker context)
- `card_append_note` — append a timeline note (worker notes are clamped to `medium` trust)
- `card_submit_evidence` — submit deterministic test/commit evidence and optional structured `decisions` (scoped to own card when `HUGIN_CARD_ID` is set)
- `card_request_decision` — pause a card and ask for a human decision
- `card_flag_conflict` — declare touched paths and detect overlapping work

## Architecture invariants

- The core is harness-agnostic; harness integration uses a thin adapter interface.
- SQLite WAL is the sole runtime source of truth, with on-demand Markdown/JSONL export.
- `Blocked` cards are never automatically deleted.
- AI work reaches `done` only with deterministic evidence; humans may force completion. A queued merge reaches `done` only after it is applied to the main folder.
- Deterministic safety and trust rules remain authoritative over the pluggable decision model.
- Workers coordinate through declared active paths, not point-to-point agent messaging.
- Hugin has no dependency on an external memory system.
- Dashboard and Tern surfaces contain no business logic.

## License

Hugin is released under the [MIT License](LICENSE).
