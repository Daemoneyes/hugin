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
        Overlap["Zero-A2A Overlap Detector<br/>ovnfs/git diff active_paths -> ⚡ Badge + <150-tok Slice Push"]
        Policy["Cross-Repo Workflow Kernels<br/>bugfix.md · review.md · deep_design.md · ping_triage.md"]
    end

    subgraph Decision["Layer 2: Hybrid Decision Engine"]
        Fast["Fast Path (Deterministic Red-Lines)<br/>Safety · --max-time / Retry Cap (<=3) · Trust Lattice · SHA Drift"]
        DM["Slow Path: Pluggable Decision Model [decision]<br/>Strict JSON Enum · Fail-Closed to P1 · Override Log"]
    end

    subgraph Exec["Layer 1: Pluggable HarnessAdapter + ovnfs Isolation"]
        Router["Router Instance (Any Harness: OMP / OpenCode / Copilot / Claude)<br/>No Execution Tools · Human Briefs & Cross-Task Dispatch"]
        Workers["Isolated Workers (1 Card = 1 Clean Worker; Internal Subagents Opaque)<br/>workspace_readonly · ovnfs CoW Checkouts · focus_interactive"]
    end

    Surface <--> Core
    Core <--> Fast --> DM
    Watchdog --> Core
    Overlap --> Core
    Core <--> Policy
    Core <--> Router & Workers
```

---

## 3. Core Design Decisions

### 3.1 Pluggable Decision Model (`[decision]`) & Router `scout` Delegation
- **Router + Async Read-Only `scout`**: Router itself never reads large files or executes edits (keeping its context clean at ~15K–30K tokens for 5–6+ concurrent topics, and freely resettable anytime since SQLite is truth). For ambiguous or cross-repo tasks, Router spawns an async, non-blocking read-only `scout` that returns a compressed ≤300-token 4-field brief: `{repos, key_files, overlap_risk, suggested_tier}`, which is attached directly to the card so the Worker skips blind exploration.
- **Fast Path (Deterministic, 0ms, 0 token)**: Enforces absolute invariants that no model may override: irreversible/high-risk action blocking, `--max-time` & retry cap (default 3; **no mandatory `--max-cost` cap**), `user_direct (high)` trust floor, `commit_sha` approval invalidation, and `Blocked > 48h` visual dimming (never auto-deleted).
- **Slow Path (`[decision]`) — Multi-Probe + Declarative `routes.toml` (No Hardcoded Python Flows)**:
  - Python Core NEVER hardcodes rigid pipelines (e.g., Spike → Code → Review). Core is a thin neutral substrate; all workflow flexibility lives in user-editable config (`~/.config/hugin/routes.toml`, `presets/*.toml`, `prompts/*.md`).
  - `[decision]` runs a set of tiny, parallel classification probes (e.g., `write: readonly|write`, `risk: low|high`, `complexity: trivial|standard|deep`, `mode: quick_draft|rigorous`).
  - Probe outputs match a declarative rule in `routes.toml` that selects: **`preset` + soft `inject_prompt` (Markdown context guiding AI flow, e.g., quick-draft vs rigorous self-dispatched Reviewer) + `isolation` (`workspace_readonly|ovnfs`) + `approval` (`auto|human`)**.
  - **Fail-closed**: any probe parse error or `confidence < threshold` automatically falls back to `approval = human` (waiting indefinitely at 0 cost/0 token).
  - **Full Human Override**: On the Dashboard approval card, the matched `preset`, `inject_prompt`, `isolation`, and `priority` are pre-filled as dropdowns so the human can override any field in 1 click (plus an optional inline Comment). Every override is logged in `decision_overrides`.

### 3.1b 1-Level Subtask Rules (`parent_id` + `depends_on_id`)
- **Strict 1-Level Cap (No Jira Trees)**: Single-PR steps (*read → edit → test → lint*) stay as milestones inside 1 card. Subtasks (`parent_id`, max depth = 1, 2–4 children) are created ONLY for independent PRs/repos, genuinely parallel modules, or staged big migrations.
- **Who Splits & Approval**:
  - Human in a Deep Focus session can split directly.
  - Router (macro external boundaries: ≥2 repos / explicit phases) and Workers (micro scope-creep / prerequisite blocker discovered in code) call `card_propose_split(subtasks[])` → lands in Decision Inbox for 1-click `[Approve & Dispatch]` or `[Reject]` (optional auto-split allowed ONLY for pure read-only research or explicitly configured templates).
- **Automatic Unblocking**: When `card A` reaches `done`, the 30s inspector unlocks any `Blocked` card with `depends_on_id == A`.

### 3.2 Headless Model Assignment & Complexity Tiers (`hugin.toml`)
All target harnesses support headless model selection; `HarnessAdapter` maps a card's complexity tier (`t1`–`t4`) to exact CLI flags:

| Harness | Verified Headless Flags | Key Runtime Guardrails |
| --- | --- | --- |
| **OMP (`v19.8.10`)** | `omp -p --preset=<name>` or `--model/--smol/--slow/--plan/--thinking` (configured declaratively via `~/.config/hugin/presets/*.toml`) | `--wait-async` (waits for internal `task` subagents), `--output-schema=<file>` (strict exit 4), `--max-time`, `--session-id`, `--resume`/`--restore`, `--only-mcp=hugin` |
| **OpenCode (`v2.5+`)** | `opencode run --model <provider/model[#variant]> --agent <name>` | `--session <id>`, `--continue`, `--fork`, `--format json` |
| **GitHub Copilot CLI** | `copilot --model <model> -p "<prompt>"` (or ACP server) | Copilot Hooks for exit evidence; ACP session persistence |
| **Claude Code / Codex** | `claude -p --model <m>` / `codex exec --model <m>` | `--resume <id>` / `codex resume` |

### 3.3 Workspace & Isolation (`ovnfs` + Monorepo Friendly)
- **3 Per-Card Isolation Modes**:
  1. `workspace_readonly` *(Default for Pings, Reviews, Investigations — ~50–60% of cards)*: Runs directly in `~/workspace` root for unrestricted cross-repo search; **0 checkouts, 0 build overhead**.
  2. `ovnfs_checkout` *(Code edits — single or multi-repo)*: Opens a ~1-second zero-copy CoW checkout (`ovnfs new --rev main`) with its own **private `.git` directory**, allowing multiple concurrent Workers on the same base repo to create independent branches and commit freely without locking `.git/index` or copying build caches. Reviewed via `ovnfs diff`, merged back via `ovnfs apply --branch <name>` or `ovnfs land`, auto-purged after landing.
  3. `focus_interactive` *(20–30 turn Deep Architecture — 3-Step Loop)*:
     - **Before session**: background Workers/`scout` gather codebase context, benchmarks, and draft options onto the card.
     - **During session**: clicking **Focus** jumps into the card's bound interactive Harness session (muting all P1, allowing only P0) for uninterrupted 20–30 turn deep design.
     - **After session**: the session writes finalized decisions back to the card and optionally spawns `Fast` child cards for background POC/implementation.

### 3.4 Zero-A2A Overlapping-Area Coordination
No heavy point-to-point A2A protocol and no reliance on AI "remembering" to poll other cards:
1. **Automatic Path Capture**: The 30s local inspector records each active Worker's real touched paths (`ovnfs diff --stat` / `git diff --name-only`) into `cards.active_paths`.
2. **Intersection → Dashboard Badge + Substrate Push**: When two `Running` cards overlap on a directory/module:
   - Both cards immediately display a **`⚡` Overlap Badge** on the Dashboard;
   - Hugin pushes a `<150`-token read-only board slice (other card's goal + touched files) directly into both Workers' context.
3. **1-Click Resolution**: If a Worker detects semantic conflict, it calls `card_flag_conflict(other_card, reason)` → surfaces a P1 coordination prompt with `[Serialize: pause B until A merges]` / `[Continue parallel]`.
4. **Internal Subagents Stay Opaque**: Subagents spawned *inside* a Worker (e.g., OMP `task()`) are private to that Worker; Hugin never creates cards for them (OMP runs with `--wait-async` so the parent cleanly collects their results).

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
- **Post-Turn Review Gate** (`review.py`, off by default): after a clean worker turn the card stays `running` while the repo `check_cmd` and fresh read-only reviewer passes run; a deterministic severity gate sends findings back for at most `review.rounds` fix turns (`cards.review_round`). `Merge & Done` additionally requires the checkout HEAD to still match the evidence `commit_sha`.
- **Pluggable Session Backends**: A worker turn runs behind `SessionBackend` (`start` / `focus` / `stop`): an interactive Tern sidebar session when Tern is reachable, otherwise a headless subprocess. The harness reports each finished turn to a file, so card state comes only from SQLite, MCP evidence, and persisted logs, never from terminal UI.
- **Human Overrides & Respawn Handoff**:
  - Evidence-Gated `Done` restricts **only** AI (`trust=medium`). Humans (`origin=user_direct, trust=high`) can ALWAYS click **`Force Done`** to close any card unconditionally.
  - **`Take Over`** focuses a live Tern session without stopping it. Otherwise it first moves a running card to `Blocked`, stops the worker, and resumes the same session interactively with the card's preset models; no scheduler tick or dependency unlock restarts it, and the human hands it back with `Unblock` or `Respawn`.
  - **`Respawn`** restarts a stuck/crashed/drifted worker with an automatic ≤500-token **Attempt Handoff Brief** (objective exit code + last 30 lines of test stderr + `git diff --stat` + human `trust=high` notes). It **preserves the current `ovnfs` checkout by default** unless the human explicitly checks "force reset" (which archives the failed diff summary before resetting), and supports **upgrading `preset`** on respawn.
  - Global Do-Not-Disturb (`仅 P0 破窗`) lives in the topbar rather than per-card `Focus` buttons.

### 3.6 MCP Tool Surface (8 Atomic Tools, Role-Scoped)
- **Router**: `board_list`, `board_create_card` *(with optional 1-level `parent_id`, fan-in `depends_on_ids`)*, `board_get_card`, `board_respawn` *(forbidden inside worker context)*.
- **Worker** *(scoped to own card when `HUGIN_CARD_ID` is set — accidental-misuse guardrail, not a hostile-shell sandbox)*: `card_append_note` *(clamped to `medium` trust)*, `card_submit_evidence` *(own card only; structured 6-field `decisions` with sticky `needs_human_ack` hold; mergeable unmerged checkouts and ephemeral research stay in `needs_review`)*, `card_request_decision`, `card_flag_conflict`.
- **3-Layer Context Injection (`runner.py:_build_prompt`)**: (1) parent `trust=HIGH, kind=human` constraints (boilerplate excluded), (2) bounded `medium-trust` 1-hop upstream slice (`summary`, `decisions`, persisted `last_output_path`) for `depends_on_ids`, (3) thin sibling coordinates (`id`, `status`, `title`).

---

## 4. SQLite Schema (`~/.local/share/hugin/hugin.sqlite`, WAL Mode)

Core tables (single source of truth; `hugin export` renders Markdown/JSONL archives on demand):
- `cards`: `id`, `parent_id` *(nullable, max depth 1)*, `depends_on_id` *(legacy alias, backfilled)*, `decisions_json`, `decision_ack_required` *(sticky hold)*, `review_round`, `title` (human-readable), `lane` (`deep|fast`), `status` (`awaiting_approval|running|needs_review|merging|resolving_conflict|blocked|failed|done|archived`), `priority` (`P0..P3|DEEP`), `dimmed`, `isolation`, `workspace_dir` *(inherited by children)*, `blocked_reason` *(set on human Block/Reject/Overlap/Takeover so auto-unlock never restarts them)*, `active_checkout_path`, `approved_sha`, `version`, `created_at`, `updated_at`.
- `card_dependencies`: `(card_id, depends_on_id)` composite-PK table with foreign keys, evaluated inside `BEGIN IMMEDIATE` transactions for zero-lost-wakeup fan-in unlocks.
- `card_timeline`: append-only interleaved entries (`card_id`, `author_type: human|agent|system`, `trust: high|medium|low`, `kind: milestone|comment|decision_req|evidence|conflict|override`, `body`, `meta_json`, `created_at`).
- `decision_overrides`: `{id, card_id, input_snapshot_json, model_output_json, human_override_json, created_at}`.

---

## 5. Pre-Implementation Spikes & Phased Delivery

### Phase 0.5 — Lightweight Spikes (See `SPIKES.md` for Full Checklist)
Run all 4 lightweight spikes (`1A` UI + Tern Remote, `1B` `ovnfs` + OMP headless/resume, `1C` `[decision]` latency/accuracy, `1D` Tern P0 notification) before writing Phase 1 BDD & Core code.

### Phase 1–3 — BDD → E2E → Implementation → Public Benchmark Proof
1. **Phase 1**: Scaffold `pyproject.toml`, executable BDD + fast E2E suites (`E1–E7`), then implement `src/hugin/` SQLite Core + MCP + `[decision]` client + 30s inspector + overlap detector.
2. **Phase 2**: Implement `adapters/omp.py`, `surfaces/web/` production single-file HTML, and minimal `surfaces/tern/` Luau notification/focus plugin.
3. **Phase 3**: Run `eval/` three-arm paired A/B benchmarks on `CooperBench` + `NP-Bench` / `stale` subsets to verify net positive ROI; add `adapters/acp.py` (Copilot/Claude/Codex) and `adapters/opencode.py`.
