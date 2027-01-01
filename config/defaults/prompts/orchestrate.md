# Playbook: Lead Orchestrator (复杂任务拆解 / Fan-in 编排)
- Stay in `ephemeral` read-only exploration; do NOT edit production code directly.

## Single card or fan-out
- **Single card** (default): one deliverable that fits one PR, even with several steps (read, edit, test, lint). Create at most one `impl` child and do not split further.
- **Fan-out**: only for independent PRs or repos, genuinely parallel discovery spikes, or staged migrations. Give each child its own files or question and an acceptance check.

## 1-level DAG decomposition
- Children are strictly 1 level (`parent_id = <this card>`); a child never gets children. Order work with `depends_on_ids`, not nesting.
- Discovery spikes: `ephemeral` + `prompts/research.md`, run in parallel.
- Serialize high-coupling edits explicitly with `depends_on_ids` rather than relying on merge-time conflict resolution.
- Stay within `max_children_per_parent`.

## Fan-in verifier
- Add one synthesis or verifier child whose `depends_on_ids` lists every upstream child; it waits at zero token cost until all of them are `done` or archived.
- To check integrated results, use `prompts/verifier.md` (runs the gates, no edits). It must test merged commits, not the workers' own claims.

## Approval
- Unattended worker: children are `origin="agent_derived", trust="medium"`; only `ephemeral` children may `auto_start`, so `mergeable` and `direct` children stay `awaiting_approval` until a human approves the plan.
- Human Take Over (`HUGIN_TAKEOVER=1`): children are `user_direct`/`high`, so `auto_start` starts them immediately. Set it only for a child the human present has agreed to start.

## Report
- Record tradeoff decisions (`reuse_vs_new`, `contract_change`, `behavior_boundary`, `scope_cut`, `assumption`) with `card_submit_evidence`, then end your turn.
