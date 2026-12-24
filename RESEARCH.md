# RESEARCH.md — Deep Research: Multi-Agent Coding Orchestrators & Papers (2025.12–2026.12)

> Scope: Strictly open-source projects, industry engineering blogs, and peer-reviewed/arXiv papers from the last 6–12 months (Dec 2025 – Dec 2026). Older frameworks (AutoGen/CrewAI/early LangGraph) are intentionally excluded.

---

## 1. Open-Source Projects Landscape (2025.12–2026.12)

| Project | Time / Status | Core Architecture | Similarities with `hugin` | Key Differences & Gaps `hugin` Fixes |
| --- | --- | --- | --- | --- |
| **OpenAI Symphony** (`openai/symphony`) & **oh-my-symphony** (`cskwork/oh-my-symphony`) | 2026-02 / 2026-05 (Active, SPEC.md) | Language-agnostic spec turning an issue board (Linear/CLI Kanban) into isolated `git worktree` autonomous runs; fork adds multi-CLI (Codex, Claude, Gemini, OpenCode, Pi, ACP) | Board as control plane; 1 ticket = 1 isolated worktree; multi-harness headless execution | No pluggable **Decision Model (`[decision]`)** for smart if-else triage/priority/dimming; no 4-level **Trust Lattice** against Jira/Slack prompt injection; no attention-fatigue tiering (P0/P1/P2) or `Blocked` visual decay |
| **DeepSeek `dsh-superagent-prototype`** (`deepseek-ai/dsh-superagent-prototype`) | 2026-10 (Research prototype) | Resident lightweight **Router** (no Bash) + parallel isolated **Workers**; Two-level event filter (Fast Path + LLM Slow Path); **Thread Subscription** direct delivery; **Inline & Spill + Chain of Recall**; external **Watchdog**; `<100` word replies | Almost 1:1 with `hugin`'s Router/Worker split, Watchdog, speculative execution, and "minimum human attention" ethos | **No shared human-editable Kanban board** as durable state of record; tied to DeepSeek Harness; lacks multi-harness headless adapter and `Blocked` lifecycle management |
| **Agetor** (`alamops/agetor`) | 2026-05 (Active OSS) | Local-first Kanban for running Claude Code, Codex, Copilot, OpenCode, Gemini CLI in parallel, each in its own `git worktree` | Multi-harness local-first Kanban + worktree isolation | Focuses on **parallel launching & viewing**, not an **electronic secretary / smart if-else dispatcher**; lacks `[decision]` triage, Evidence-Gated `done`, Version-Bound approval, and overlap coordination |
| **Vibe Kanban** (`BloopAI/vibe-kanban`) | 2025-12 → **Sunsetting 2026-04** | Web Kanban UI wrapping Claude Code / Codex / coding agents | Early validation of Kanban + coding agents | **Critical lesson from its sunsetting**: a thin UI wrapper that merely spawns agents from cards without durable state-machine invariants, verification gates, smart triage, and deep host/memory integration gets rapidly commoditized |
| **Gas Town & Gas City** (`gastownhall/gastown`, `gascity`) | 2025-12 / 2026-02 (Active OSS) | Persistent multi-agent workspace manager & orchestration-builder SDK; breaks work into tasks, runs parallel agents, gates steps on review | Review-gated multi-agent progression; multi-CLI support | Heavyweight custom "software factory" runtime & opinionated org abstractions vs. `hugin`'s **ultra-thin personal secretary + pluggable `HarnessAdapter` + thin Tern/HTML surfaces** |
| **Kandev** (`kdlbs/kandev`) & **Emdash / Claude Squad** | 2026-02 – 2026-12 | Self-hostable multi-provider AI Kanban / tmux worktree managers | Local-first, multi-agent worktrees, PR review flow | Still expects the human to manually triage, prompt, and watch sessions; lacks pluggable **`[decision]`** automation, overlap benchmarks, and **progressive L1/L2/L3 intervention** |
| **Perplexity for Engineering** (Closed/Commercial, Dec 2026) | 2026-12 (Shipped) | Model-agnostic harness (`Code Mode`) + Persistent **Teammates** + Shared Projects + Heterogeneous **Actor-Critic** (Gemini 4 Carbon writes + Claude Opus 5.5 reviews → #1 on Coding Agent Index 60.2) | Validates heterogeneous write/review Critic pairing and persistent cross-session work | Closed vendor ecosystem; `hugin` brings the same heterogeneous Actor-Critic + complexity-based preset routing to **any local headless CLI** you already own |

---

## 2. Academic & Industry Research Synthesis (2026.06–2026.12)

### A. Coordination Substrate & State Machines
1. **The Agent Board: Kanban for Machines** (Corvic AI Research, `arXiv:2611.04100`, Nov 2026)
   - **Core idea**: Semi-semantic tasks (tiny exact routing fields + free-form prose body), **Blocking as a first-class primitive** (zero-cost waiting), **Tasks as Continuations** (resume from card note, not full chat history), **Human Escalation Kernel** (write for someone who has NOT read the conversation), and **WaitBench** (9 scenario families S1–S9 holding the model fixed while varying the harness).
   - **Observed failure mode we explicitly fix**: Across 16 live delegations, **all 3 worker failures were silently marked `done`** because exit status/evidence was not checked. Also warns about concurrent `replace-in-full` lost updates and un-detected prose deadlocks.
   - **A2A insight**: Wire protocols (A2A/MCP) solve *transport (path)*; a durable board solves *obligation & waiting (place)*. They are orthogonal and complementary.

2. **Loop Engineering: Version-Bound, Evidence-Gated Coordination** (MewDesign, `arXiv:2611.18571`, Jul/Nov 2026)
   - **Core idea**: Non-chatting asynchronous loops over shared repository state. Two non-negotiable invariants for production:
     - **Version-Bound Authorization**: Human approval binds to exact `commit_sha` / `plan_rev`; new commits fail-closed and invalidate stale approval/CI.
     - **Evidence-Gated Completion**: Never trust self-attested "done"; require source-independent verification (test exit codes, runtime/CI artifacts).

3. **Getting a Grip: Operating Human–Agent Software Teams Through Governed Messages** (`arXiv:2611.00689`, Nov 2026)
   - **Core finding**: *"Instructed structure does not act"* — coordination rules written only in system prompts break down under multi-agent concurrency. Substrate-enforced intake and governance rules measurably cut coordination failures.

### B. Human Attention, Fatigue & Intervention Boundaries
4. **Why Agentic Coding Feels More Draining Than Manual Coding** (Bryan Bonnet, Google Research, Dec 3, 2026)
   - **Core finding**: Asynchronous agent completions act as **unchosen interruptions**, creating *attention residue* and pushing norepinephrine past the inverted-U peak into scattered hyper-arousal. 90%-correct outputs trigger a **slot-machine near-miss loop**.
   - **Prescriptions adopted in `hugin`**: Mute completion pings; batch reviews on *human* cadence (~1–1.5h windows); cap retries at **2–3 attempts** before `Kill & Respawn` or human escalation; rely on deterministic verification before human diff review.

5. **ParallelPilot: Supporting Coordination and Monitoring in Parallel AI Coding** (MSR & Columbia, `arXiv:2609.33113`, Sep 2026)
   - **Core finding**: PILOT framework (Plan, Isolate, Log, Observe, Triage) over existing CLIs increased ticket throughput by **+63%** and lowered context switching ($N=16$), **but did NOT improve perceived control or redirection confidence** (*Abstraction Tension*).
   - **Prescription adopted in `hugin`**: High-level Kanban MUST pair with **zero-friction drill-down to evidence** (diff/test logs) and a clean L3 escape hatch into the live session / worktree.

6. **From Delegation to Action Approval** (NCSU/OU, `arXiv:2611.10058`, Nov 2026, $N=203$)
   - **Core finding**: **61%** of developers who carefully review code still rubber-stamp shell/action permission prompts due to approval fatigue. Developers grant more autonomy when agents are **bounded, observable, and reversible**.
   - **Prescription adopted in `hugin`**: Isolate workers in throwaway `git worktree` / sandboxes to eliminate low-value permission spam; reserve human pings strictly for intent alignment and irreversible gates.

### C. Parallel Conflict & Multi-Agent Coding Benchmarks (2026)
7. **NP-Bench (Nerveplane)** (`arXiv:2610.07261`, Oct 2026) — Environment-grounded **three-arm benchmark** (*no coordination* vs. *reactive overlap detection* vs. *proactive planning*) verifying true merged integration.
8. **stale — *Passes Alone, Fails Together*** (`arXiv:2609.25396`, Sep 2026) — Benchmarks **semantic coordination** where parallel patches pass tests alone in isolated checkouts but fail when merged.
9. **CooperBench** (`github.com/cooperbench/CooperBench`, 2026) & **AsynCodeBench** (`arXiv:2609.32662`, Sep 2026) — Open-source conflict-cooperation and dependency-checked asynchronous SWE benchmarks.

---

## 3. Summary: Where `hugin` Sits Relative to the Field

`hugin` is **not** "another Kanban UI wrapper around Claude Code" (the Vibe Kanban trap) and **not** a heavyweight autonomous software factory (Gas Town). It occupies a distinct, underserved sweet spot:

1. **Electronic Secretary + Smart Dispatcher**: Pluggable **`[decision]` model** (any fast OpenAI-compatible or System-1 classifier) + deterministic Fast Path red-lines automate 80% of daily triage, priority scoring, speculative execution, and `Blocked` visual dimming.
2. **Harness-Agnostic Headless Core + Zero-A2A Overlap Coordination**: Any CLI with headless/ACP + `--model` + MCP plugs in via a ~100-line `HarnessAdapter`; overlapping work areas are coordinated via `ovnfs diff` path intersection + `<150`-token board-slice push + Dashboard `⚡` badges instead of heavy A2A protocols.
3. **Cognitive-Load-First UX**: Built around 90-min deep-work blocks + 1-hour batch Decision Inbox windows, strict P0/P1/P2 tiering, unconditional human `Force Done`, and progressive L1/L2/L3 intervention.
4. **BDD + Real Benchmark Verification**: Fast deterministic E2E regression (`tests/e2e/`) paired with public three-arm A/B benchmarks (`CooperBench` / `NP-Bench` / `stale`) to prove net positive ROI.
