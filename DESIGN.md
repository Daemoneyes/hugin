# DESIGN.md — Hugin: Local-First Electronic Secretary & Multi-Harness Task Dispatcher

> `hugin` is a **standalone, harness-agnostic, local-first electronic secretary and task dispatcher** that shields a developer from 20–30 daily concurrent threads by combining a single SQLite state machine, a pluggable Decision Model (`[decision]`), headless multi-CLI workers (`ovnfs`-isolated), zero-A2A overlap coordination, and a razor-thin localhost HTML UI (docked in Tern Browser Block, browser, or VS Code Webview).

---

## 1. Problem Statement & Target Workload

- **Target daily load**: 20–30 total items/day (5–6 Bug/Jira/Slack notifications, 5–6 1:1 Pings, 4–5 Code Reviews, plus **2–3 weekly / peak 3–4 concurrent Deep Designs**).
- **Target human rhythm**: 60–90 min uninterrupted deep-work blocks + **15-min Decision Inbox / Kanban batch review every ~1–1.5 hours**.
- **Standalone package boundary**: `hugin` has **zero dependency on or knowledge of any external memory system**. It exposes clean on-demand exports (`hugin export --format md|jsonl`) and a readable SQLite schema so any user or external tool can consume archived tickets independently.

---

## 2. System Architecture (4 Orthogonal Layers)

```mermaid
flowchart TB
    Ext["External Triggers<br/>Jira / Slack / GitHub / Ping<br/>(trust: low)"] --> Core
    Human["Human (1h Batch + Focus Blocks)<br/>(trust: high)"] <--> Surface

    subgraph Surfaces["Layer 4: Razor-Thin UI Surfaces (Zero Business Logic)"]
        Surface["Primary (Prototype B): Single-File Localhost HTML + SSE<br/>(Tern Browser Block · Browser · VS Code Webview)<br/>+ Minimal Tern Luau Plugin (P0 cx:notify + 1-click Tab Focus)"]
    end

    subgraph CorePlane["Layer 3: Hugin Core (Single-Process Local Daemon / CLI / MCP)"]
        Core["Board State Machine<br/>Single SQLite (WAL) · Row-Version Safety · Version-Bound Approval"]
        Watchdog["30s Local Process Inspector<br/>PID Alive · --max-time · Evidence-Gated Done · Blocked Dimming"]
        MergeQ["Per-Folder Serial Merge Queue<br/>ovnfs apply --atomic · Reviewed-SHA Lock · Auto Conflict Resolution"]
        Policy["Declarative Card-Type Registry<br/>config/defaults/card_types.toml · prompts/*.md"]
    end

    subgraph Decision["Layer 2: Hybrid Decision Engine"]
        Fast["Fast Path (Deterministic Red-Lines)<br/>Safety · --max-time / Retry Cap (<=3) · Trust Lattice · SHA Drift"]
        DM["Slow Path: Pluggable Decision Model [decision]<br/>Strict JSON Enum · Fail-Closed to P1 · Override Log"]
    end

    subgraph Exec["Layer 1: Pluggable HarnessAdapter + ovnfs Isolation"]
        Router["Router Instance (Any Harness: OMP / OpenCode / Copilot / Claude)<br/>No Execution Tools · Human Briefs & Cross-Task Dispatch"]
        Workers["Isolated Workers (1 Card = 1 Clean Worker; Internal Subagents Opaque)<br/>ephemeral · mergeable · direct"]
    end

    Surface <--> Core
    Core <--> Fast --> DM
    Watchdog --> Core
    MergeQ --> Core
    Core <--> Policy
    Core <--> Router & Workers
```

---

## 3. Core Design Decisions

### 3.1 Pluggable Decision Model (`[decision]`) & Router `scout` Delegation
- **Router + Async Read-Only `scout`**: Router itself never reads large files or executes edits (keeping its context clean at ~15K–30K tokens for 5–6+ concurrent topics, and freely resettable anytime since SQLite is truth). For ambiguous or cross-repo tasks, Router spawns an async, non-blocking read-only `scout` that returns a compressed ≤300-token 4-field brief: `{repos, key_files, overlap_risk, suggested_tier}`, which is attached directly to the card so the Worker skips blind exploration.
- **Fast Path (Deterministic, 0ms, 0 token)**: Enforces absolute invariants that no model may override: irreversible/high-risk action blocking, `--max-time` & retry cap (default 3; **no mandatory `--max-cost` cap**), `user_direct (high)` trust floor, `commit_sha` approval invalidation, and `Blocked > 48h` visual dimming (never auto-deleted).
- **Slow Path (`[decision]` in `hugin.toml`) — Lifecycle Decision Engine (`decision.py`)**:
  - Card creation is driven by the human or chat Orchestrator; the pluggable `[decision]` model (supporting both OpenAI JSON and `single_token` `max_tokens=1` classifiers) handles bounded grey-zone lifecycle decisions behind Fast Path red-lines:
    1. **Post-turn Review Triage** (`should_spawn_review`): `self_review` vs. spawning an independent read-only Review child card (`[review].models` via `--model`).
    2. **Worker Failure Recovery** (`classify_failure`): `retry_same` vs. `escalate_preset` vs. `block_human`.
    3. **Merge Conflict Triage** (`triage_conflict`): `escalate_preset` vs. early `ask_human` (A/B choice).
  - **Fail-closed**: disabled, unreachable, unparseable, or `confidence < confidence_threshold` always falls back to the safe default.

### 3.1b 1-Level Subtask Rules (`parent_id` + `depends_on_ids`) and Review Links

Hugin separates the Hugin DAG from the OMP task boundary: Hugin cards are durable, reviewable, cross-turn work items; OMP internal `task()` subagents are opaque execution detail inside a worker and do not become cards. This keeps the dashboard graph useful without pretending every model-side subagent is a project milestone.

- **Secretary vs. Decomposer/SPIKE**: the Secretary role is a human-facing intake and dispatch function: it preserves the card, applies trust/risk boundaries, and exposes one batch. A Decomposer or SPIKE role does bounded analysis and may propose independent cards, but it does not govern the board or implicitly approve work.
- **Rejected Project Steward role**: Hugin deliberately does not promote a persistent “Project Steward” agent as a second orchestrator. Steward-style authority would create hidden A2A state and competing decisions outside the SQLite card model. Projects are coordinated through explicit cards, dependencies, evidence, and human decisions.
- **Flat review + target-card link**: a Review/Verifier card has `parent_id` set to the audited card's tree root and `review_of` set directly to the audited card. Reviews are not subtasks in the implementation fan-out. This is a flat review relation, not a nested 2-level review tree.
- **Strict 1-Level Cap (No Jira Trees)**: Single-PR steps (*read → edit → test → lint*) stay as milestones inside 1 card. Work cards (`parent_id`, max depth = 1) are created only for independent PRs/repos, genuinely parallel discovery spikes, or staged migrations.
- **Worker-Spawned Children**: When `HUGIN_CARD_ID` is set, `board_create_card` forces `parent_id` to the worker's own card (`origin=agent_derived, trust=medium`), inherits `workspace_dir`, and allows `auto_start` only for isolated `ephemeral` children.
- **Take Over Children**: A Take Over command sets `HUGIN_CARD_ID` and `HUGIN_TAKEOVER=1`. There `board_create_card` defaults an omitted `parent_id` to the taken-over card and applies the human rules (`user_direct/high`, trust red-lines still apply), so `mergeable` children may `auto_start`; the fan-out cap still applies. Worker launches blank `HUGIN_TAKEOVER`. Focusing a still-live worker session does not change its environment, so it stays unattended.
- **Automatic Fan-In Unblocking**: When every prerequisite in `card_dependencies` reaches `done` or `archived`, any `blocked` dependent with an empty `blocked_reason` atomically transitions to `running`.

### 3.2 Headless Model Assignment & Complexity Tiers (`hugin.toml`)
All target harnesses support headless model selection; `HarnessAdapter` maps a card's complexity tier (`t1`–`t4`) to exact CLI flags:

| Harness | Verified Headless Flags | Key Runtime Guardrails |
| --- | --- | --- |
| **OMP (`v19.8.10`)** | `omp -p --preset=<name>` or `--model/--smol/--slow/--plan/--thinking` (configured declaratively via `~/.config/hugin/presets/*.toml`) | `--wait-async` (waits for internal `task` subagents), `--output-schema=<file>` (strict exit 4), `--max-time`, `--session-id`, `--resume`/`--restore`, `--only-mcp=hugin` |
| **OpenCode (`v2.5+`)** | `opencode run --model <provider/model[#variant]> --agent <name>` | `--session <id>`, `--continue`, `--fork`, `--format json` |
| **GitHub Copilot CLI** | `copilot --model <model> -p "<prompt>"` (or ACP server) | Copilot Hooks for exit evidence; ACP session persistence |
| **Claude Code / Codex** | `claude -p --model <m>` / `codex exec --model <m>` | `--resume <id>` / `codex resume` |

### 3.3 Workspace & Isolation (`ovnfs` + Monorepo Friendly)
- **Semantic isolation modes** are declared by cards, not by stale workspace names:
  1. `ephemeral`: disposable/never-merged investigation or review workspace.
  2. `mergeable`: a CoW checkout whose branch is eligible for the serial Merge Queue.
  3. `direct`: host-workspace execution for explicitly chosen interactive or direct flows.
- **Workspace providers** resolve in `workspaces.toml` `fallback_order` (normally `ovnfs`, `git_worktree`, `direct`); provider choice is independent of card isolation semantics. For example, a mergeable card may use an `ovnfs` or `git_worktree` provider, while an unavailable provider never silently changes an isolated agent-derived card.
- **Take Over co-creation loop**: Before, gather bounded context and options onto the card. During, the human focuses the live/ reopened harness session and co-creates with it; `HUGIN_TAKEOVER=1` gives human-created children user-direct/high trust and a default parent of the taken-over card. After, the human returns control with `Unblock` or `Respawn`, and evidence decides whether the card can merge or close.

### 3.4 Concurrent Conflict Resolution via Serial Merge Queue
No heavy point-to-point A2A protocol and no manual path-locking ceremony:
1. **Per-Folder Serial Merge Queue (`merge.py`)**: `mergeable` cards apply changes one at a time via `ovnfs apply --atomic`, enforcing the Reviewed-SHA lock (`reviewed_head_drift`).
2. **Automatic Conflict Resolution**: On conflict, the main folder stays untouched; Hugin runs `ovnfs pull` into the card's own checkout (`resolving_conflict`), resumes its worker, and escalates preset on attempt 2 with a compact Conflict Handoff Brief (or asks the human A/B early if `[decision]` flags a semantic contradiction).
3. **Internal Subagents Stay Opaque**: Subagents spawned *inside* a Worker (e.g., OMP `task()`) are private to that Worker; Hugin never creates cards for them (OMP runs with `--wait-async` so the parent cleanly collects their results).

### 3.5 Primary UI Surface (Prototype B: Localhost Single-File HTML)
- **Zero-build single-file HTML + SSE** served by Hugin Core (`127.0.0.1:<port>` by default; optional LAN IP + token for external browsers).
- **Tern Remote Compatibility**: Inside a Tern Remote Host session (`Settings › Hosts › Remote panes reach localhost on = remote host`), Tern's built-in Browser Block forwards `127.0.0.1` to the remote Mac automatically.
- **Layout & Batch Flow**:
  - **Top**: P0/P1 Decision Inbox strip — indefinite zero-cost wait (hours or days, no forced timeout), every `[Approve]` / `[Reject]` paired with an **optional inline comment box** (`trust=high` constraint injected into the Worker).
  - **Left**: Color-coded priority/swimlane queue (Red P0 → Orange P1 → Blue Deep with collapsible `1/3` subtask progress → Dimmed Blocked).
  - **Right**: Live Card Timeline (AI milestone summaries + interleaved human comments + Diff/test evidence + `Force Done`, `Respawn`, `Take Over`).
- **Zero-Plugin Attention Protocol (Cross-Host Mac → Windows / Any Browser)**:
  - **Idle (0 pending)**: Tab title `Hugin` + calm neutral favicon dot.
  - **Pending P1 Approvals / AI Feedback Requests (Pull-Only, 0 popups)**: Tab title `(N) Hugin` + amber dot — silently batches until your next 2–3h sweep.
  - **P0 Break-Glass Only**: Tab title `🔴 ! Hugin (N)` + red `!` SVG favicon + Browser `Notification` API (plus optional 1-line terminal `OSC 777` fallback over SSH). No Tern Luau plugin required.
- **Independent Review Child Cards & Lifecycle Decision Model** (`decision.py`, `runner.py`): simple changes self-review on the worker card via structured `decisions` and summary. The review relation is flat: `review_of` names the audited card directly and `parent_id` names the audited card's tree root. Review cards do not count toward `max_children_per_parent`.
  - **L0**: no review child; on-demand mode does nothing.
  - **L1**: Dashboard Deep Review or eligible auto triage uses `models[0]`.
  - **L2**: explicit Dashboard 2nd Model Debate uses `models[1]`; it is never automatic and has no unbounded debate loop yet.
  - Review tools are the read-only/verification policy declared by `card_types.toml`; write presets are separate. An optional `check_cmd` turns evidence red on non-zero exit. `Merge & Done` enforces the Reviewed-SHA lock (`reviewed_head_drift`).
- **Pluggable Session Backends**: A worker turn runs behind `SessionBackend` (`start` / `focus` / `stop`): an interactive Tern sidebar session when Tern is reachable, otherwise a headless subprocess. The harness reports each finished turn to a file, so card state comes only from SQLite, MCP evidence, and persisted logs, never from terminal UI.
- **Human Overrides & Respawn Handoff**:
  - Evidence-Gated `Done` restricts **only** AI (`trust=medium`). Humans (`origin=user_direct, trust=high`) can ALWAYS click **`Force Done`** to close any card unconditionally.
  - **`Take Over`** focuses a live Tern session without stopping it. Otherwise it first moves a running card to `Blocked`, stops the worker, and resumes the same session interactively with the card's preset models; no scheduler tick or dependency unlock restarts it, and the human hands it back with `Unblock` or `Respawn`.
  - **`Respawn`** restarts a stuck/crashed/drifted worker with an automatic ≤500-token **Attempt Handoff Brief** (objective exit code + last 30 lines of test stderr + `git diff --stat` + human `trust=high` notes). It **preserves the current `ovnfs` checkout by default** unless the human explicitly checks "force reset" (which archives the failed diff summary before resetting), and supports **upgrading `preset`** on respawn.

- **Card Types** (`card_types.toml`, `card_types.py`): the playbook selects a declarative spec (default preset and isolation, tool allow-list, review hold, auto-review eligibility, Dashboard template). Unknown playbooks are `FEAT`.
- **Polymorphic Card Detail**: `/api/state` exposes the registry as `card_types` and each card's `ui_template` (`spike | orch | code | rca | review`, unknown → `code`). `/api/output/<id>` additionally returns review findings (`[Severity]` headings or `Severity:` fields) for `review` cards and root-cause / evidence sections for `rca` cards; both are parsed from the untrusted report and rendered with the same escaping renderer. The orchestrator task graph draws subtasks only; reviews appear as node badges.
- **UI Contrast Invariant**: semantic colors mark borders, stripes and dots; button and badge text is always `--fg` or `--muted`.
- **Fan-out & Concurrency Caps** (`hugin.toml`): a worker creates at most `max_children_per_parent` children; the scheduler and Dashboard approval start no new worker while `max_concurrent_workers` are active, leaving the rest queued in `running`. Unblock, Respawn, Review child and conflict-resolution turns start immediately and count toward the cap.

### 3.6 MCP Tool Surface (7 Atomic Tools, Role-Scoped)
- **Router**: `board_list`, `board_create_card` *(with optional 1-level `parent_id`, fan-in `depends_on_ids`, semantic `isolation`: `ephemeral|mergeable|direct`, optional `model_override`)*, `board_get_card`, `board_respawn` *(forbidden inside worker context)*.
- **Worker** *(scoped to own card when `HUGIN_CARD_ID` is set — accidental-misuse guardrail, not a hostile-shell sandbox)*: `card_append_note` *(clamped to `medium` trust)*, `card_submit_evidence` *(own card only; structured 6-field `decisions` with sticky `needs_human_ack` hold; mergeable unmerged checkouts and card types with `hold_in_review` stay in `needs_review`)*, `card_request_decision`.
- **3-Layer Context Injection (`runner.py:_build_prompt`)**: (1) parent `trust=HIGH, kind=human` constraints (boilerplate excluded), (2) bounded `medium-trust` 1-hop upstream slice (`summary`, `decisions`, persisted `last_output_path`) for `depends_on_ids`, (3) thin sibling coordinates (`id`, `status`, `title`).

---

## 4. SQLite Schema (`~/.local/share/hugin/hugin.sqlite`, WAL Mode)

Core tables (`src/hugin/schema.py`, single source of truth; `hugin export` renders Markdown/JSONL archives on demand):
- `projects` & `project_sequences`: project-scoped card ID counters.
- `cards`: `id`, `parent_id` *(nullable, max depth 1)*, `review_of` *(nullable, the card a Review card audits)*, `decisions_json`, `decision_ack_required` *(sticky hold)*, `title`, `status` (`awaiting_approval|running|needs_review|merging|resolving_conflict|blocked|done|archived`), `priority` (`P0..P3|DEEP`), `dimmed`, `preset`, `model_override`, `inject_prompt`, `isolation` (`ephemeral|mergeable|direct`), `workspace_dir` *(inherited by children)*, `blocked_reason` *(set on failure/human Block/Reject/Takeover so auto-unlock never restarts them)*, `active_checkout_path`, `active_provider`, `merge_attempt`, `merge_conflicts`, `version`, `created_at`, `updated_at`, `status_changed_at`.
- `card_dependencies`: `(card_id, depends_on_id)` composite-PK table evaluated inside `BEGIN IMMEDIATE` transactions for zero-lost-wakeup fan-in unlocks.
- `merged_paths`: `(base_dir, path)` → `card_id` tracking last merger per path for conflict attribution.
- `worker_runs`: execution ledger (`attempt_id`, `card_id`, `pid`, `preset`, `provider`, `started_at`, `finished_at`, `exit_code`, `outcome`, `output_path`, `stderr_path`).
- `timeline`: append-only interleaved entries (`card_id`, `ts`, `kind`, `actor`, `text`, `trust: high|medium|low`).

---

## 5. Pre-Implementation Spikes & Phased Delivery

### Phase 0.5 — Lightweight Spikes (See `SPIKES.md` for Full Checklist)
Run all 4 lightweight spikes (`1A` UI + Tern Remote, `1B` `ovnfs` + OMP headless/resume, `1C` `[decision]` latency/accuracy, `1D` Tern P0 notification) before writing Phase 1 BDD & Core code.

### Phase 1–3 — BDD → E2E → Implementation → Public Benchmark Proof
1. **Phase 1**: Scaffold `pyproject.toml`, executable BDD + fast E2E suites (`E1–E7`), then implement `src/hugin/` SQLite Core + MCP + `[decision]` client + 30s inspector + overlap detector.
2. **Phase 2**: Implement `adapters/omp.py`, `surfaces/web/` production single-file HTML, and minimal `surfaces/tern/` Luau notification/focus plugin.
3. **Phase 3**: Run `eval/` three-arm paired A/B benchmarks on `CooperBench` + `NP-Bench` / `stale` subsets to verify net positive ROI; add `adapters/acp.py` (Copilot/Claude/Codex) and `adapters/opencode.py`.
