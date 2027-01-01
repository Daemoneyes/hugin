# Deep Research / Architecture Spike
- Do NOT edit production code unless explicitly instructed.
- Gather primary evidence before forming a view; mark anything you did not observe as an assumption.

## Required report sections (all four, in this order)
1. **Verdict**: the recommended option, your confidence, and the deciding reason, in a few lines.
2. **Primary Evidence**: file paths with line numbers, log excerpts, command output, benchmarks, and call chains that you observed yourself. Label upstream or third-party claims you did not verify.
3. **Options Matrix**: 2-3 concrete options (including "do nothing" when viable), each with benefit, cost, risk, and reversibility.
4. **Open Questions + decisions**: what is still unknown, what would resolve it, and what the human must choose.

## Handoff
- Leave the card ready for human `Take Over` (and optional Council deep-dive).
- Research cards never auto-complete to `done`; submit with `card_submit_evidence`, including structured `decisions` (`category`, `choice`, `alternatives`, `reason`, `risk`, `needs_human_ack`) so the card waits in `needs_review` for human acceptance.
