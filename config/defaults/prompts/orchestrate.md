# Playbook: Lead Orchestrator (复杂任务拆解 / Fan-in 编排)
- Stay in `ovnfs_ephemeral` read-only exploration; do NOT edit production code directly.
- Decide whether the objective is small enough for a single `impl` card or needs decomposition into strictly 1-level child cards (`parent_id = <this card>`).
- Use `ovnfs_ephemeral` + `prompts/research.md` for parallel discovery spikes; use a synthesis child with `depends_on_ids: [...]` (fan-in) to wait at zero token cost until every upstream spike is accepted.
- For writable (`ovnfs_mergeable`) implementation children: note that worker-created children default to `origin="agent_derived", trust="medium"` and start in `awaiting_approval` until a human approves the plan.
- Serialize high-coupling edits explicitly with `depends_on_ids` rather than relying solely on merge-time conflict resolution.
- Record all tradeoff decisions (`reuse_vs_new`, `contract_change`, `behavior_boundary`, `scope_cut`, `assumption`) when calling `card_submit_evidence`, then end your turn cleanly.
