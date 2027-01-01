# Hugin TODO — Current Roadmap

## Completed Baseline
- [x] Wave 4 documentation sync: Secretary vs. Decomposer/SPIKE vs. rejected Project Steward, `CardTypeSpec`/`card_types.toml`, flat `review_of` reviews with L0/L1/L2 cost tiers, Take Over co-creation, and the Hugin DAG vs. OMP subagent boundary.
- [x] Durable SQLite WAL state machine (`schema.py` + `store.py` + `export.py`), 1-level subtasks, fan-in `card_dependencies`, `worker_runs` crash-recovery ledger.
- [x] Semantic workspace isolation (`ephemeral | mergeable | direct`) via `ovnfs` / `git_worktree` / `direct`.
- [x] Pluggable `SessionBackend` (`TernSessionBackend` + `SubprocessBackend`) with `.turn.json` completion reporting and `Take Over` / `Respawn` handoffs.
- [x] Per-folder serial `MergeQueue` with `ovnfs apply --atomic`, Reviewed-SHA lock, `ovnfs pull` conflict resolution, preset escalation, and human A/B escalation.
- [x] Unified read-only Review child cards using explicit `--model` values from `[review].models` (`github-copilot/gpt-6.2-sol-1m`, reserving 2nd model + `max_debate_rounds = 3`).
- [x] Lifecycle decision engine (`decision.py`) supporting OpenAI JSON and `single_token` (`max_tokens=1`) decision models behind Fast Path red-lines (`should_spawn_review`, `classify_failure`, `triage_conflict`).

## Next
- [ ] Multi-model adversarial review debate loop (up to `[review].max_debate_rounds`, escalating to human after 3 failed rounds).
- [ ] Lean `hugin report --since 30d` metrics summary over `worker_runs`.
- [ ] Public three-arm paired A/B benchmark harness (`eval/`) on `CooperBench` / `NP-Bench` / `stale`.
