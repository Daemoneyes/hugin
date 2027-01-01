# Hugin

Hugin is a local-first, harness-agnostic task board and attention firewall for coordinating concurrent coding agents. It keeps durable card state in SQLite, runs isolated workers in clean workspaces, merges changes serially with automatic conflict resolution, and exposes a localhost dashboard and 7-tool MCP surface.

## Quickstart

Requires Python 3.11+ and `uv`.

```bash
uv sync
uv run hugin init-config
uv run hugin serve --workspace .
```

Open `http://127.0.0.1:18765`. The default database is `~/.local/share/hugin/hugin.sqlite`; use `--db` to choose another database.

Card IDs are project-scoped. Start a board for a project with `--project-id alpha --project-prefix ALP`; cards then use `ALP-1`, `ALP-2`, and so on independently of cards in other projects.

## CLI and service commands

```bash
uv run hugin serve --host 127.0.0.1 --port 18765 --workspace .
uv run hugin mcp --db ~/.local/share/hugin/hugin.sqlite
uv run hugin watch --states needs_review,blocked,done,resolving_conflict --once --json
uv run hugin export --out .hugin/export
uv run hugin init-config [--force]
uv run hugin install-omp
uv run hugin bench --suite smoke
uv run hugin service install|status|restart|stop|uninstall
```

To register Hugin with OMP, run `uv run hugin install-omp`. This exposes the 7 Hugin MCP tools, `/hugin` extension, and the `hugin-orchestrator` OMP skill.

## Worker sessions & Isolation

Semantic isolation modes are `ephemeral` (auto-cleaned on Done/Reject), `mergeable` (reviewable and mergeable via Merge Queue), and `direct` (host workspace). Workspace providers resolve in `workspaces.toml` `fallback_order` (`ovnfs`, `git_worktree`, `direct`).

Hugin's Secretary is the human-facing intake and dispatch boundary. A Decomposer/SPIKE may analyze and propose independent cards, but Hugin rejects a persistent Project Steward role because it would duplicate orchestration outside SQLite and add hidden A2A authority. Hugin's durable DAG is distinct from OMP's internal `task()` subagents: Hugin cards represent durable reviewable work, while OMP subagents remain opaque workers inside a card.

When Tern is reachable, each live worker runs as an interactive session named `<project>/<tag>-<slug>--<CARD-ID>` (for example `billing/fix-rbac-cache-ttl--HUG-12`) in Tern's sidebar; sessions named `hugin-<card>` by earlier releases are still recognized. **Take Over** uses a co-creation loop: gather context, focus or reopen the session, and work with the harness; `HUGIN_TAKEOVER=1` makes human-created children attach to the taken-over card by default with user-direct/high-trust semantics. The human returns control with `Unblock` or `Respawn`; card evidence still governs merge or close. Worker-launched shells leave `HUGIN_TAKEOVER` blank. Without Tern, workers run as headless subprocesses. Completion never depends on the terminal: it comes from MCP evidence or the `.turn.json` report written on `session_stop`.

## Card lifecycle

```mermaid
stateDiagram-v2
  [*] --> awaiting_approval
  awaiting_approval --> running: Approve
  running --> needs_review: Turn finishes cleanly
  running --> blocked: Failure / Timeout / Block / card_request_decision
  blocked --> running: Unblock & Resume / Respawn
  needs_review --> running: Send & Resume
  needs_review --> merging: Merge & Done (serial queue)
  merging --> done: apply clean + cleanup checkout
  merging --> resolving_conflict: conflict (ovnfs pull into checkout)
  resolving_conflict --> merging: worker resolves + gates pass
  resolving_conflict --> blocked: incompatible logic or attempts exhausted (A/B decision)
  needs_review --> done: Force Done (skip merge)
```

`Blocked` is the single holding state for dependency waits, human decisions, human blocks, and non-zero worker exits (`last_exit_code != 0`). `Blocked` cards dim after 48h and are never auto-deleted.

## Review child cards & Lifecycle Decision Model

Independent code review runs as a **read-only `ephemeral` Review child card** using explicit `--model` values from `[review].models` in `hugin.toml` (decoupled from write-code presets):

```toml
[review]
check_cmd = ""
mode = "on_demand"                                # "off" | "on_demand" | "auto"
models = ["github-copilot/gpt-6.2-sol-1m"]        # models[0] reviews; models[1] only on "2nd Model Debate"
playbook = "prompts/review.md"
max_debate_rounds = 3
auto_min_diff_lines = 120
auto_min_diff_files = 4

[decision]
enabled = false
base_url = ""
api_key_cmd = ""
model = ""
api_style = "openai"                              # "openai" | "single_token"
timeout_seconds = 5.0
confidence_threshold = 0.65
```

Review cost tiers:

| Tier | Trigger | Model |
|---|---|---|
| L0 | default `mode = "on_demand"`: nothing is spawned | none |
| L1 | Dashboard **Deep Review** (or `mode = "auto"` triage) | `models[0]` |
| L2 | Dashboard **2nd Model Debate** only, never automatic (one pass; no multi-round loop yet) | `models[1]` |

A Review card records the audited card in `review_of` and sits under the root of that card's tree (`parent_id`), so the tree stays one level deep. Review cards do not count toward `max_children_per_parent`.

- **Simple changes** self-review on the worker card via structured `decisions` and summary.
- **Complex or risky changes** (Fast Path: `deep` preset, `decision_ack_required`, or diff >= thresholds; grey zone: `[decision]` model; or Dashboard **Deep Review** button) spawn an independent read-only Review child card (`--no-tools --tools=read,grep,glob`).
- The pluggable `[decision]` model also classifies grey-zone worker failures (`retry_same | escalate_preset | block_human`) and merge conflicts (`escalate_preset | ask_human`), always behind deterministic Fast Path red-lines and failing closed on error or low confidence.

## Card detail views

The card type's `ui_template` selects the Dashboard detail view:

| Template | Card types | View |
|---|---|---|
| `spike` | SPIKE | Verdict and decisions, the full report inline with section chips, and **Take Over** / **Accept & Done** / **Spawn Next Card**; merge and diff controls appear only when there is an unmerged checkout |
| `orch` | ORCH | Task graph of the subtasks with their reviews, a preview of the clicked node, and **Approve All Waiting** (a SPIKE with subtasks gets the same graph) |
| `code` | FEAT, CHORE (and BUG) | Linked review verdicts above **Merge & Done** |
| `rca` | RCA | Root cause and evidence sections of the report, and **Spawn Fix Card (BUG)** |
| `review` | REVIEW, VERIFIER | Verdict banner, findings grouped by severity, and **2nd Model Debate** |

Spawned cards wait in the Decision Inbox and depend on their source card, so their worker receives its result and they start only after it is Done. Verdicts and highlights are read from the report headings that the review and RCA playbooks ask for (`### [High] Title`, `## Root Cause`, `## Evidence`).

## Merge Queue

A `mergeable` card offers **Merge & Done** once in `needs_review`. Merges run serially per folder via `ovnfs apply --atomic`, enforcing the **Reviewed-SHA lock** (`reviewed_head_drift`). On conflict, Hugin pulls the main folder's changes into the card's checkout (`resolving_conflict`), lets the worker resolve them (escalating preset on attempt 2 with a compact Handoff Brief), and escalates to a plain-English A/B decision if unresolved.

## Card types and limits

Each playbook has a card type in `config/defaults/card_types.toml` (override in `~/.config/hugin/`) that sets the default preset and isolation, the worker's tool allow-list, whether passing evidence waits in `needs_review`, auto-review eligibility, and the Dashboard detail view.

`hugin.toml` caps fan-out (`max_children_per_parent = 8` per worker card) and concurrency (`max_concurrent_workers = 4`). Running cards over the concurrency cap stay queued until a slot frees.

## MCP tools (7 atomic tools)

- `board_list` — list active cards
- `board_create_card` — create a card or one-level subtask (`depends_on_ids`, `isolation`, optional `model_override`)
- `board_get_card` — read card state, timeline, evidence, and dependencies
- `board_respawn` — restart a worker with a Handoff Brief (forbidden inside worker context)
- `card_append_note` — append a timeline note (worker notes clamped to `medium` trust)
- `card_submit_evidence` — submit deterministic test/commit evidence and structured `decisions` (scoped to own card)
- `card_request_decision` — pause a card and ask for a human decision

## License

Hugin is released under the [MIT License](LICENSE).
