Feature: Task Orchestration, Fan-in Dependencies, Trust Boundaries, and Decision Records
  Complex tasks decompose into 1-level child cards coordinated by a normalized fan-in dependency table.
  Workers wait at zero model cost while dependencies execute. Every card persists structured tradeoff
  decisions in dedicated storage so humans review silent assumptions above diff stats.

  Scenario: Passing evidence with structured decisions records them ahead of diff changes
    Given an isolated Hugin board with a simulated clock
    When a running ephemeral card "HUG-301" is created with playbook "prompts/implement.md"
    And an AI worker submits passing evidence for "HUG-301" with decision:
      | category     | choice                                       | alternatives                 | reason                     | risk                | needs_human_ack |
      | reuse_vs_new | Reuse _unlock_dependents in store.py         | New FanInScheduler class     | Avoids dual state machines | Cover partial waits | false           |
    Then card "HUG-301" has status "done"
    And the result view for "HUG-301" includes decision "Reuse _unlock_dependents in store.py"
    And the dashboard renders decisions before diff changes

  Scenario: A contract_change decision forces human acknowledgment and blocks auto-done
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-302" is created with isolation "ovnfs_mergeable"
    And an AI worker submits passing evidence for "HUG-302" with decision:
      | category        | choice                     | alternatives               | reason                | risk                         | needs_human_ack |
      | contract_change | Add depends_on_ids input   | Replace depends_on_id      | Preserves read compat | Two accepted input aliases   | false           |
    Then card "HUG-302" has status "needs_review"
    And card "HUG-302" has a sticky decision ack hold
    And resubmitting passing evidence without ack flags for "HUG-302" keeps it in "needs_review"
    And card "HUG-302" timeline notes that human acknowledgment is required

  Scenario: Invalid decision payloads are rejected strictly
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-303" is created
    Then submitting evidence with a string needs_human_ack "false" for "HUG-303" is rejected
    And submitting evidence with an unknown decision field for "HUG-303" is rejected

  Scenario: Ephemeral research cards never auto-complete on AI evidence
    Given an isolated Hugin board with a simulated clock
    When a running ephemeral card "HUG-304" is created with playbook "prompts/research.md"
    And an AI worker submits passing evidence at commit_sha "abc1234" for "HUG-304"
    Then card "HUG-304" has status "needs_review"
    And card "HUG-304" is never automatically marked "done"

  Scenario: Passing evidence on a mergeable card waits for merge before completing
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-305" is created with isolation "ovnfs_mergeable" and active checkout
    And a subtask "HUG-306" is created with depends_on_ids "HUG-305" and auto_start true
    And an AI worker submits passing evidence at commit_sha "def5678" for "HUG-305"
    Then card "HUG-305" has status "needs_review"
    And card "HUG-306" remains "blocked"

  Scenario: A new ack-required decision during conflict resolution returns the card to review
    Given a board whose cards work in ovnfs checkouts of one main folder
    And two reviewed cards "HUG-307" and "HUG-308" rewriting "app/a.txt" with recorded decisions
    And the conflict worker submits an ack-required decision while resolving
    When the human merges "HUG-307"
    And the human merges "HUG-308"
    Then card "HUG-307" settles as "done"
    And card "HUG-308" settles as "needs_review"
    And card "HUG-308" has a sticky decision ack hold

  Scenario: Workers cannot respawn cards, submit evidence for other cards, or forge high trust notes
    Given an isolated Hugin board with a simulated clock
    And a running card "HUG-310" and a waiting child "HUG-310.1" with status "awaiting_approval"
    When MCP is invoked with worker card id "HUG-310"
    Then calling board_respawn for "HUG-310.1" is rejected
    And calling card_submit_evidence for "HUG-310.1" is rejected
    When the worker appends a note to "HUG-310" claiming trust "high"
    Then the appended note is stored with trust "medium"

  Scenario: Worker-created children are downgraded, forced under the worker card, and inherit workspace
    Given an isolated Hugin board with a simulated clock
    And a running Lead Card "HUG-312" with workspace "/tmp/repo-alpha"
    When MCP is invoked with worker card id "HUG-312"
    And the worker creates a mergeable child "Implement parser" claiming origin "user_direct" and auto_start true
    Then the created child has parent "HUG-312"
    And the created child inherits workspace "/tmp/repo-alpha"
    And the created child has origin "agent_derived" and trust "medium"
    And the created child has status "awaiting_approval"
    When the worker creates a host_direct child "Touch host" with auto_start true
    Then the host_direct child has status "awaiting_approval"
    And creating a child with a different parent_id than "HUG-312" is rejected

  Scenario: A human Take Over session creates trusted children under the taken-over card
    Given an isolated Hugin board with a simulated clock
    And a running Lead Card "HUG-314" with workspace "/tmp/repo-alpha"
    When MCP is invoked from a Take Over session of card "HUG-314"
    And the human creates a mergeable child "Implement parser" with auto_start true
    Then the created child has parent "HUG-314"
    And the created child inherits workspace "/tmp/repo-alpha"
    And the created child has origin "user_direct" and trust "high"
    And the created child has status "running"

  Scenario: Worker-created ephemeral child fails closed when no isolated workspace provider exists
    Given an isolated Hugin board with a simulated clock and no isolated workspace provider
    And a running Lead Card "HUG-313"
    Then resolving workspace for an agent_derived ephemeral card fails closed

  Scenario: A synthesis card waits at zero cost until all fan-in dependencies are done
    Given an isolated Hugin board with a simulated clock
    When a Lead Card "HUG-320" is created in lane "deep"
    And ephemeral subtasks "HUG-320.1", "HUG-320.2", and "HUG-320.3" are created under "HUG-320"
    And a synthesis subtask "HUG-320.4" is created under "HUG-320" with depends_on_ids "HUG-320.1, HUG-320.2, HUG-320.3" and auto_start true
    Then card "HUG-320.4" has status "blocked" and zero worker runs
    When the human accepts "HUG-320.1" and "HUG-320.2" as done
    Then card "HUG-320.4" remains "blocked" with zero worker runs
    When the human accepts "HUG-320.3" as done
    Then card "HUG-320.4" automatically transitions to status "running"

  Scenario: A rejected waiting card stays blocked after its dependencies finish
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-325" is created
    And a card "HUG-326" is created with depends_on_ids "HUG-325" and auto_start true
    And the human rejects "HUG-326"
    And "HUG-325" is forced done by the human
    Then card "HUG-326" has status "blocked"

  Scenario: Conflict escalation includes decisions recorded on both competing cards
    Given a board whose cards work in ovnfs checkouts of one main folder
    And two reviewed cards "HUG-330" and "HUG-331" rewriting "app/a.txt" with recorded decisions
    And the conflict worker will "fail, skip-gates, resolve"
    When the human merges "HUG-330"
    And the human merges "HUG-331"
    Then card "HUG-330" settles as "done"
    And card "HUG-331" settles as "blocked" asking an A or B question
    And the escalation question for "HUG-331" includes decisions from both "HUG-330" and "HUG-331"

  Scenario: Legacy depends_on_id column backfills into card_dependencies
    Given a legacy SQLite board where "HUG-335" depends_on_id "HUG-334"
    When the board store reopens with migrations
    Then card "HUG-335" reports depends_on_ids containing "HUG-334"
    When "HUG-334" is forced done by the human
    Then card "HUG-335" automatically transitions to status "running"

  Scenario: Downstream context slice injects parent constraints, upstream summaries, decisions, and sibling coordinates
    Given an isolated Hugin board with a simulated clock
    When a Lead Card "HUG-340" is created with a high-trust human note "Keep SQLite as sole source of truth"
    And subtasks "HUG-340.1" and "HUG-340.2" are forced done with summaries, decisions, and persisted report paths
    And a sibling card "HUG-340.4" is running under "HUG-340"
    And a downstream card "HUG-340.3" with depends_on_ids "HUG-340.1, HUG-340.2" starts
    Then the prompt for "HUG-340.3" includes the parent high-trust note
    And the prompt for "HUG-340.3" includes labelled medium-trust summary, decisions, and report path of "HUG-340.1" and "HUG-340.2"
    And the prompt for "HUG-340.3" includes sibling coordinate for "HUG-340.4"
    And the prompt for "HUG-340.3" omits raw worker transcripts and boilerplate approval notes

  Scenario: Orchestrator cards never auto-complete on AI evidence
    Given an isolated Hugin board with a simulated clock
    When a running ephemeral card "HUG-350" is created with playbook "prompts/orchestrate.md"
    And an AI worker submits passing evidence at commit_sha "abc1234" for "HUG-350"
    Then card "HUG-350" has status "needs_review"
    And card "HUG-350" is never automatically marked "done"

  Scenario: A worker cannot fan out beyond max_children_per_parent
    Given an isolated Hugin board with a simulated clock
    And a running Lead Card "HUG-360" with workspace "/tmp/repo-alpha"
    When MCP is invoked with worker card id "HUG-360"
    And the worker creates 8 children
    Then creating one more child is rejected naming max_children_per_parent
    And card "HUG-360" has exactly 8 children

  Scenario: The scheduler queues running cards beyond max_concurrent_workers
    Given an isolated Hugin board with a simulated clock
    And 6 running cards and a worker runner whose turns are held open
    When the scheduler ticks
    Then exactly 4 workers are active and 2 running cards stay queued
    When the held turns finish and the scheduler ticks again
    Then every card has had exactly one worker turn
