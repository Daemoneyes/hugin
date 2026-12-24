# SPIKES.md — Pre-Implementation Lightweight Spikes (Phase 0.5)

> Goal: Validate every high-risk technical assumption and hands-on UI feel with tiny, throwaway prototypes under `spikes/` **before** starting Phase 1 BDD & Core implementation.

---

## Spike 1A — Prototype B Interactive UI + Windows Tern Remote Penetration *(Start Here)*
- **Target path**: `spikes/01_ui_proto/server.py` (zero-dependency Python stdlib HTTP + SSE + inline single-file HTML).
- **What to build**:
  - Top **Decision Inbox** strip: `[Approve & Dispatch]` / `[Reject]` + **pre-filled override dropdowns (`preset`, `inject_prompt` template, `isolation`)** + **inline optional comment input** (no timeout pressure).
  - Left **color-coded queue**: Red P0 → Orange P1 → Blue Deep (collapsible `1/3` subtask progress) → Dimmed Blocked.
  - Right **Card Timeline**: simulated SSE AI milestone pushes + explicit "AI Requests Feedback" callout + live human comment box + Diff/test evidence block + `⚡` Overlap badge (`[Pause B until A merges]` / `[Continue parallel]`) + `Force Done` / `Respawn` / `Take Over` / `Focus` buttons.
- **Pass / Fail criteria**:
  1. Opens cleanly at `http://127.0.0.1:8765` inside **Windows Tern Remote Browser Block** (verifying `127.0.0.1` forwarding to remote Mac) with stable SSE updates.
  2. Visual density, color scanning, inline commenting, and approve-with-comment flow feel effortless to the user.

---

## Spike 1B — `ovnfs` Concurrent Branches + OMP Headless Preset + Tern Tab Takeover
- **Target path**: `spikes/02_exec_proto/run_spike.sh`
- **What to test**:
  1. **`ovnfs` single-repo concurrent branches**: Run two `ovnfs new --rev main` checkouts on the same base repo, create two different branches, commit in both, verify `ovnfs diff` and `ovnfs apply --branch` with zero `.git` lock conflicts.
  2. **`ovnfs` macOS NFSv3 I/O & nested workspace**: Run `ovnfs bench` (30s) and test `ovnfs new` on a directory containing nested git repos (`~/workspace`-style) to verify nested `.git` behavior.
  3. **OMP headless & takeover**: Run `omp -p --preset=<name> --wait-async --output-schema=<file> --max-time=5m --session-id=<uuid>`, verify structured exit and then open it in Tern via `tern new tab -- omp --resume <uuid>` and confirm visibility in `⌘B` sidebar.
- **Pass / Fail criteria**:
  - Concurrent branch isolation works cleanly; `ovnfs` build/test I/O overhead is acceptable; OMP respects preset + schema + `--wait-async` and resumes smoothly in Tern.

---

## Spike 1C — Pluggable `[decision]` Model Latency & Accuracy Probe
- **Target path**: `spikes/03_decision_proto/probe.py`
- **What to test**:
  - Send 15–20 realistic fixture events (low-risk single-repo bug, cross-repo refactor, Slack noise, urgent prod 5xx, 1:1 factual Ping, stale Blocked card, ambiguous scope-creep split) to your configured `[decision]` endpoint.
  - Measure p50/p95 latency, JSON schema validity rate, `AUTO_DISPATCH` vs `REQUIRE_APPROVAL` accuracy, and confidence distribution.
- **Pass / Fail criteria**:
  - Latency fits online routing budget; 0 unguarded invalid outputs (fail-closed to `require_approval` / `queue_p1`); clear confidence threshold calibrated.

---

## Spike 1D — Minimal Tern Luau Plugin (P0 Notification + Focus Jump)
- **Target path**: `spikes/04_tern_plugin/`
- **What to test**:
  - ~30-line Luau plugin calling `cx:notify(opts)` on a simulated P0 event and handling `notification_action` to focus/bring forward the Hugin Browser Block or target Worker Tab.
- **Pass / Fail criteria**:
  - P0 notification surfaces reliably on your desktop (including remote Mac → Windows Tern client), and clicking it brings the right pane forward.
