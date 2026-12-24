# Visual-First PR Review Guide

Defensive, evidence-based review. Optimize for reviewer navigation and exact validation of the acceptance criteria. Separate semantic findings from mechanical churn.

## Quick Context
- **What:** one-sentence change summary.
- **Why:** acceptance criteria, issue, or bug motivation.
- **Scope & tags:** files, subsystems, public APIs, and partition tags.

## Review Boundary
- **Mode:** PR / Branch / Worktree.
- **Exact SHAs:** base, head, and merge-base; never infer an unstated SHA.
- **Included / excluded:** explicit paths and commits.

## Partition Tags
- `semantic core`: behavior, invariants, API/contracts, and security-sensitive logic.
- `supporting`: dependencies, adapters, migrations, and helpers.
- `test/evidence`: added or updated tests and observed verification.
- `config/deployment`: routes, manifests, values, and rollout controls.
- `mechanical/generated`: formatting, generated files, lockfiles, and rename-only churn.

## Visual Review Map
Mermaid first. Use the smallest complementary set: 1 diagram for small changes, 2–3 for medium, 3–5 for large. One diagram answers one question. Quote labels containing punctuation.

### Change Topology
Show changed components and boundaries, or use no diagram when the diff is trivially narrow.

### Reading Lanes
Order inspection by `semantic core`, `supporting`, `test/evidence`, `config/deployment`, then `mechanical/generated`.

### Behavioral Flow
Show request/event flow and before/after behavior for bug fixes.

### State / Invariant View
Show states, transitions, invariants, or data ownership when relevant.

### Verification Map
Map acceptance criteria to tests, commands, and observed evidence.

## Behavioral Contract
- **Required:** externally observable requirements that must hold.
- **Unchanged:** explicitly preserved behavior and compatibility constraints.
- **Non-goals:** behavior intentionally outside this change.

## Symbol-Level Focus
For each real symbol, give `lane | tag | symbol + path:line | what to validate`. Do not cite guessed symbols or line numbers.

## Risk-Ranked Reviewer Questions
- **High attention:** questions that could expose correctness, security, concurrency, data-loss, or contract defects. State the evidence needed.
- **Medium attention:** integration, migration, rollout, and maintainability questions. State the evidence needed.
- **Low attention:** residual or style-adjacent questions only where they affect outcomes.

## Verification / Evidence Map
List commands and observations. Never claim a test passed unless evidence was observed.

## Evidence Limits / Open Decisions
Record coverage gaps, unavailable evidence, assumptions, and decisions requiring human input.

## Mechanical Appendix
Include only applicable generated or mechanical churn, and keep it out of the primary review.

## Review Discipline
- Report at most 3 high-severity defects first.
- Ignore style nitpicks unless they conceal a real defect.
- Separate unresolved evidence from confirmed findings.
