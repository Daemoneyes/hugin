# Hugin TODO — Post-Council Readiness Plan (Astra `gpt-6-astra-1m` + Opus `claude-opus-5.6-1m`)

> **Council Verdict**: Orthogonal 3-probe + dual-`ovnfs` direction is solid, **NOT yet ready for daily practical dogfooding**. Fix the 5 consensus P0 blockers below first, then dogfood with manual dropdown selection, then collect trustworthy metrics, then add live `[decision]` LLM routing.

---

## P0 — Must-Fix Before Daily Dogfooding (Consensus of Astra + Opus 5.6)

### P0-1. Eliminate Fake `Done` & Fix Dependency Semantics
- [ ] Separate **worker exited 0** from **verified done**: worker completion transitions card to `needs_review` (not `done`); `done` requires either an independent deterministic verifier or explicit human accept/Force Done.
- [ ] Stop `OmpAdapter(live=False)` dry-run from writing fake passing evidence into the real DB; block MCP workers from self-attesting `exit_code=0` directly to `done`.
- [ ] For `ovnfs_mergeable`, do NOT unlock dependent downstream cards until upstream changes are actually landed/merged (or explicitly accepted by human).

### P0-2. Persist Full Artifacts Before Cleanup & Remove Hidden 900s Timeout
- [ ] Persist full `stdout`, `stderr`, and final report/patch to `~/.local/share/hugin/logs/<card_id>/attempt-<N>.{out,err,patch}` BEFORE deleting `ovnfs_ephemeral` checkouts, and render/link them in the Dashboard card detail (stop truncating RCA output to last line 240 chars).
- [ ] Remove the hidden `timeout_seconds=900` default in `OmpAdapter` (align with no `--max-time`).
- [ ] Inject runtime isolation facts from `WorkerRunner` instead of hardcoding "you are in `ovnfs_ephemeral`" inside `prompts/rca.md`.

### P0-3. Harden Execution Security Boundaries & Strict Fail-Closed Routing
- [ ] Fail hard (refuse to start) if `ovnfs_ephemeral` / `ovnfs_mergeable` is requested and `ovnfs` is unavailable or fails — NEVER silently fall back to host `workspace_dir`.
- [ ] Decouple `ephemeral` from `auto` execution authorization: `TrustLevel.LOW` (`external_untrusted`) ALWAYS requires `human` approval even for `ephemeral` (because RCA workers have AWS/`kubectl` credentials).
- [ ] Validate all 3 probes (`complexity`, `playbook`, `mutability`) strictly against known enums + finite `[0, 1]` confidence; missing/unknown probe or invalid combo (e.g., `implement + ephemeral`) MUST fail closed to `human`.
- [ ] Namespace `ovnfs` checkout names by board/workspace hash to prevent cross-DB collisions; enforce Origin/Content-Type check on localhost HTTP POST endpoints and disallow MCP callers from self-asserting `trust=high`.

### P0-4. Real Process Lifecycle & Unified Server Scheduler
- [ ] Insert `worker_runs` row on **start** (with `attempt_id`, `pid`, `started_at`, config hashes) and update on **finish** (with `finished_at`, `exit_code`, `termination_reason`) — serves as both crash-recovery ledger and future metrics source.
- [ ] Replace `subprocess.run` with tracked `subprocess.Popen` process groups: support `Stop`, kill active worker before `Takeover` or `Respawn`, reject late writes from stale `attempt_id`, and transition failed attempts out of `running` (e.g. `failed` / `needs_review`).
- [ ] Reconcile orphaned `running` cards on `hugin serve` startup.
- [ ] Unify dispatch through a server-side scheduler loop so MCP `auto_start`, MCP `respawn`, and dependency unlocks actually spawn workers instead of leaving zombie `running` rows; push SSE updates on DB changes.

### P0-5. Minimal Usable Task Entry
- [ ] Add card `body` / `description` and per-card `workspace_dir` (instead of a single global server workspace) + a Dashboard "New Card" form.
- [ ] Initialize git repository (`git init`) and commit baseline before starting P0 fixes.

---

## P1 — Lightweight Long-Term Metrics (After P0s Produce Trustworthy Data)
- [ ] Extend `worker_runs` (already created in P0-4) with:
  - Config snapshot hashes (`preset_hash`, `prompt_hash`, `routes_hash`) + actual model/usage if reported + `dry_run` flag.
  - Human 1-click quality feedback (`useful` / `partial` / `useless`) and mergeable outcome (`landed` / `discarded`).
  - Raw probe outputs & split `fail_closed_reason` (`security_block` vs `low_confidence` vs `parse_error`).
- [ ] Implement lean `hugin report --since 30d` (Markdown table only; show `n` + median when `n < 20`; rename `override_rate` -> `human_divergence_rate`; skip JSONL monthly snapshots and Respawn matrix for now).

---

## P2 — Defer Until After 1–2 Weeks of Real Dogfooding
- [ ] Live `[decision]` LLM client (`KarpoDecisionClient` / OMP `@smol` JSON classifier) wired into HTTP/MCP card creation (manual dropdown selection during initial dogfooding doubles as labeled training data).
- [ ] 1-click `ovnfs land` / PR helper in Dashboard (use `ovnfs diff` / `ovnfs land` manually first).
- [ ] Background `run_maintenance` scheduler, concurrency/retry caps, and automatic overlap detection.
