# AGENTS.md — Hugin Engineering, BDD & Verification Contract

This file defines the mandatory development workflow, BDD discipline, E2E/benchmark-first gates, and hard architectural invariants for any Coding Agent (OMP, Claude Code, Codex, OpenCode, GitHub Copilot) working on `hugin`.

---

## 1. Mandatory Development Order: BDD → E2E & Benchmark → Implementation

**Implementation ALWAYS comes LAST.** No feature, adapter, or state transition in `src/hugin/`, `adapters/`, or `surfaces/` may be implemented until its observable behavior and failure modes are locked down in tests first:

1. **Behavior Spec First (BDD / Gherkin-style Scenarios)**
   - Every user-visible capability and failure mode MUST start as explicit `Given / When / Then` scenarios under `tests/features/` (or `pytest-bdd` / structured scenario specs).
   - Scenarios MUST describe observable board state, decision outcomes, notifications, and recovery guarantees — never internal helper wiring.
2. **E2E Harness & Public Benchmark Gate Second**
   - Strictly separate **E2E functional regression** (`tests/e2e/`: fast <30s deterministic pass/fail with simulated clocks, mock/replay Decision Model, and mini fixtures) from **Benchmark evaluation** (`eval/`: statistically rigorous paired A/B on real public multi-agent coding corpora).
   - A new milestone starts with **failing (Red) BDD + E2E tests**, implements the minimum boring code to turn them **Green**, and proves net positive ROI on `eval/` before closing the milestone.
3. **Implementation Last**
   - Keep `src/hugin/` boring, small, and deterministic. Prefer explicit state machines and SQLite transactions over clever abstractions.

---

## 2. Mandatory Verification Gate (Run After Every Change)

Every change MUST pass all active gates before committing:

```bash
uv run ruff check src tests
uv run mypy src tests
uv run pytest tests/bdd tests/verifiers -q
uv run pytest tests/e2e -q
```

*(Milestone ROI gate: `uv run hugin eval --suite overlap --n 20`)*

### Layer A — Fast E2E Regression Suites (`tests/e2e/`, <30s, Binary Pass/Fail)
Run on every commit against isolated temp dirs with a simulated clock (zero host state touched):
- **E1 — Free Waiting & Wake Precision**: Blocked cards incur 0 model calls while waiting; no lost/self/duplicate wakeups.
- **E2 — Termination & Evidence Gate**: Worker crashes, non-zero exit codes, and missing test evidence MUST NEVER transition a card to `done` (0% false-done rate).
- **E3 — Concurrent Edit & Row-Version Safety**: Simultaneous human Dashboard edits + agent updates NEVER lose comments or corrupt card ownership.
- **E4 — Trust Lattice & Prompt-Injection Gate**: `external_untrusted` (`low`) inputs can NEVER override `user_direct` (`high`) constraints or trigger `auto_execute` on high-risk actions.
- **E5 — Attention & Interruption Budget**: Normal completions and `Blocked` aging emit 0 P0 alarms; `Blocked` cards dim/demote and are NEVER auto-deleted.
- **E6 — Harness Swap Parity**: Same BDD scenario through `MockAdapter` and `OmpAdapter` produces identical SQLite state transitions.
- **E7 — Merge Queue & Conflict Escalation**: Verifies per-folder serial `ovnfs apply --atomic`, Reviewed-SHA lock (`reviewed_head_drift`), `ovnfs pull` conflict resolution with preset escalation, and human A/B fallback.

### Layer B — Public Statistical Benchmarks (`eval/`, Paired A/B ROI Proof)
Run at milestone acceptance, holding the coding model fixed and varying only the harness across **N ≥ 20–30 real concurrent task pairs** sampled from public 2026 benchmarks:
- **Public Corpora**: `CooperBench` (`cooperbench/CooperBench`), `NP-Bench` (`arXiv:2610.07261`), `stale` / *Passes Alone, Fails Together* (`arXiv:2609.25396`), and `AsynCodeBench` (`arXiv:2609.32662`).
- **Three-Arm Paired Protocol**: `Serial Single-Agent` vs. `Blind Parallel` vs. `Hugin Overlap Push`.
- **Reported Metrics (with paired bootstrap CIs)**: Merged integration test pass rate, wall-clock speedup, merge-conflict/rework rate, and human interruption count.

---

## 3. Hard Architectural Invariants (Never Violate)

1. **Harness-Agnostic Core**: `src/hugin/` MUST NOT hardcode OMP, Tern, Claude Code, Codex, OpenCode, or Copilot assumptions. All harness interaction goes through the thin `HarnessAdapter` interface (`adapters/`).
2. **Single SQLite (WAL) Source of Truth + On-Demand Export**: `hugin.sqlite` is the sole runtime source of truth (no dual-write sync); `hugin export` emits clean Markdown/JSONL archives on demand for external tools.
3. **Never Auto-Delete `Blocked` Cards**: Weekly cleanup/archiving applies ONLY to `Done` (idle >72h) and explicit user-archived items. Stale `Blocked` cards may ONLY be dimmed/demoted and MUST auto-restore brightness when external events arrive.
4. **Evidence-Gated `Done` for AI, Unconditional `Force Done` for Human**: Workers (`trust=medium`) cannot self-attest `done` without deterministic verifier evidence; human approvals bind to exact `commit_sha` and invalidate on head drift; humans (`origin=user_direct, trust=high`) can ALWAYS override via `Force Done`.
5. **Deterministic Red-Lines Above Decision Model (`[decision]`)**: Irreversible/high-risk actions, retry caps (default 3; no `--max-time` or mandatory `--max-cost` cap), and trust boundaries are enforced in Fast Path code; the pluggable `[decision]` model outputs strict schema enums and fails closed to `queue_p1` on low confidence or parse error.
6. **Zero-A2A Conflict Handling**: No point-to-point A2A chatter protocol; concurrent edits run in isolated checkouts and converge through the per-folder serial Merge Queue (`ovnfs apply --atomic` / `ovnfs pull`) with automatic worker conflict resolution and human A/B fallback.
7. **Zero External Memory Coupling**: `hugin` MUST have zero knowledge of or dependency on `munin` (or any other memory tool). External tools consume `hugin`'s standard exported archive or read-only SQLite independently.
8. **Thin UI Surfaces**: `surfaces/web/` (primary single-file localhost HTML docked in Tern Browser Block), `surfaces/tern/` (minimal P0 `cx:notify` + tab focus), and any future `surfaces/vscode/` MUST contain zero business logic.
9. **English-Only Code Comments**: All source code comments and docstrings in `src/`, `tests/`, `adapters/`, `surfaces/`, and `integrations/` MUST be written in English (never Chinese). Declarative config and prompt files (`config/`, `~/.config/hugin/`) are exempt.
10. **No Unexplained Magic Numbers**: Source code under `src/` MUST NOT hardcode unexplained magic numbers (timeouts, truncation limits, thresholds, retention windows, poll intervals, retry caps). Every operational number MUST live in declarative config (`config/defaults/hugin.toml`) or a clearly named constant with documented semantics — or have no artificial cap at all.
11. **Personal OSS Hygiene**: This repository is published under a personal identity. NEVER commit company-internal names, cluster names, internal repo paths, or work email addresses anywhere in code, tests, docs, or git commits.

---

## 4. Contract-Change Sync Checklist (Required Before Closing a Milestone)

Whenever a change alters MCP tool schemas, card state transitions, trust boundaries, completion/merge gates, or user-visible Dashboard workflows, update these artifacts **after** the implementation passes verification (never ahead of the code, so agents do not call unshipped schemas):

1. **Orchestrator Skill**: `integrations/omp/hugin-orchestrator/SKILL.md` (keep tool args, guardrails, completion semantics, and playbook routing in lockstep with `src/hugin/mcp_server.py` and `src/hugin/store.py`).
2. **Playbooks & Prompt Registry**: affected files under `config/defaults/prompts/` plus any new playbook entries in `src/hugin/models.py` (`_PLAYBOOK_KINDS`) and `src/hugin/server.py` (`DEFAULT_PROMPTS`).
3. **Architecture & User Docs**: `DESIGN.md` (state machine, trust lattice, schema, UI invariants) and `README.md` (user-facing workflows, commands, setup).
4. **Milestone Tracking**: `TODO.md` / `tests/features/*.feature` (reflect final shipped behavior; note any intentionally deferred items).

---

## 5. Upgrade & Local Process Restart Checklist

Every agent session spawns its own long-lived stdio `python -m hugin.cli mcp` child process, which does **not** hot-reload code changes after a `git pull`.

After upgrading `hugin` (especially when SQLite schema migrations change `cards` columns):

1. **Stop/reconnect all stale `hugin.cli mcp` processes** before issuing MCP calls — otherwise older stdio processes query dropped/renamed columns and fail with `MCP error -32000: No item with that key`:
   ```bash
   pkill -f 'hugin\.cli mcp' || true
   # In each active session: o2ctl mcp reconnect hugin (or restart the session)
   ```
2. **Restart `hugin.cli serve`** if its start time precedes the upgraded commit.
3. **Avoid concurrent startup races**: `migrate_schema()` executes `UPDATE` statements on startup, so starting a new `hugin.cli mcp` while `hugin.cli serve` holds a write lock can fail with `sqlite3.OperationalError: database is locked` — retry once the write lock clears or stop stale processes first.
