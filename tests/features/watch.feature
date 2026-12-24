Feature: One-shot SSE card state watching

  Scenario: Pre-existing done cards do not wake a one-shot watcher
    Given a watcher snapshot with card "HUG-300" in "done"
    When the board remains in "done" for card "HUG-300"
    Then no matching transition is emitted

  Scenario: Card and state filters select only matching transitions
    Given a watcher snapshot with card "HUG-301" in "running"
    And card "HUG-302" is in "running"
    When both cards enter "needs_review"
    And the watcher filters card "HUG-301" to state "needs_review"
    Then only card "HUG-301" is emitted
