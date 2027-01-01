Feature: Card workers live in visible terminal sessions with a headless fallback
  Card state and reports never depend on the terminal UI: SQLite, MCP evidence and persisted logs stay authoritative.

  Scenario: A dispatched worker appears as a Tern session and its turn lands in Needs Review
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    Then a Tern session "hug/fix-race--HUG-1" runs the worker in the card workspace and is kept open
    When the Tern worker finishes its turn with "all tests pass"
    Then card "HUG-1" is "needs_review"
    And the persisted report of "HUG-1" contains "all tests pass"
    And the Tern session "hug/fix-race--HUG-1" is still open

  Scenario: Takeover focuses the live session without stopping the worker
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the human takes over "HUG-1"
    Then the takeover mode is "tern_focused"
    And the Tern session "hug/fix-race--HUG-1" is focused and was never killed
    And card "HUG-1" is "running"
    When the Tern worker finishes its turn with "done after takeover"
    Then card "HUG-1" is "needs_review"

  Scenario: A worker moved to another Tern window stays tracked
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the human moves the Tern worker to another window
    And the human takes over "HUG-1"
    Then the takeover mode is "tern_focused"
    And card "HUG-1" is "running"
    When the human blocks "HUG-1"
    Then the Tern session "hug/fix-race--HUG-1" is closed

  Scenario Outline: Without Tern the same card completes headlessly
    Given Tern is <tern>
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    Then card "HUG-1" is "needs_review"
    And the persisted report of "HUG-1" contains "headless report"
    And no Tern session was created

    Examples:
      | tern        |
      | absent      |
      | disabled    |
      | unreachable |

  Scenario: A session closed before the turn finished never counts as done
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the Tern session "hug/fix-race--HUG-1" is closed by the human
    Then card "HUG-1" is "blocked"

  Scenario: A worker process that exits before finishing a turn fails the card
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the Tern worker process exits with status 0
    Then card "HUG-1" is "blocked"

  Scenario: A turn that ends in a permanent model error fails the card
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the Tern worker turn ends with the error "unknown model gpt-unknown"
    Then card "HUG-1" is "blocked"

  Scenario: Evidence submitted during the turn keeps an unmerged checkout in needs_review
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the worker submits passing evidence for "HUG-1"
    And the Tern worker finishes its turn with "evidence sent"
    Then card "HUG-1" is "needs_review"
    And the persisted report of "HUG-1" contains "evidence sent"

  Scenario: Block closes the session and Unblock resumes it with the human note
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the human blocks "HUG-1"
    Then the Tern session "hug/fix-race--HUG-1" is closed
    And card "HUG-1" is "blocked"
    When the human unblocks "HUG-1" with "schema merged"
    Then the Tern session "hug/fix-race--HUG-1" resumes the harness session with "schema merged"

  Scenario: Takeover of an ended session reopens the harness session
    Given Tern is available
    And a running card "HUG-1"
    When the card "HUG-1" is dispatched
    And the Tern worker finishes its turn with "first pass"
    And the human closes the Tern session "hug/fix-race--HUG-1" after review
    And the human takes over "HUG-1"
    Then the takeover mode is "tern_opened"
    And the Tern session "hug/fix-race--HUG-1" resumes the harness session

  Scenario: Takeover of a headless worker holds the card until the human hands it back
    Given Tern is absent
    And a running card "HUG-1" with a long headless turn
    When the card "HUG-1" is dispatched
    And the human takes over "HUG-1"
    Then the takeover mode is "command_only"
    And the headless worker was stopped
    And card "HUG-1" is "blocked"
    And the scheduler does not dispatch "HUG-1" again

  Scenario: A session named by an earlier release still belongs to its card
    Given Tern is available
    And a running card "HUG-1"
    And a Tern session "hugin-hug-1" left by an earlier release
    When the sessions of "HUG-1" are ended
    Then the Tern session "hugin-hug-1" is closed

  Scenario: Closing a card leaves the session of a card with a longer ID alone
    Given Tern is available
    And a running card "HUG-3"
    And a Tern session "hug/fix-race--HUG-30" left by an earlier release
    When the sessions of "HUG-3" are ended
    Then the Tern session "hug/fix-race--HUG-30" is still open
