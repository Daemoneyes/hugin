Feature: Board Lifecycle, Subtasks, Evidence Gate, and Blocked Aging

  Scenario: Card IDs use independent sequences for each project
    Given an isolated Hugin board with a simulated clock
    When project "alpha" with prefix "ALP" creates card "Fix alpha"
    And project "alpha" with prefix "ALP" creates card "Test alpha"
    And project "beta" with prefix "BET" creates card "Fix beta"
    Then project "alpha" has card "ALP-1"
    And project "alpha" has card "ALP-2"
    And project "beta" has card "BET-1"

  Scenario: 1-level subtask dependency auto-unlocks and 2-level nesting is rejected
    Given an isolated Hugin board with a simulated clock
    When a parent card "HUG-200" is created in lane "deep"
    And a subtask "HUG-200.1" is created under "HUG-200"
    And a subtask "HUG-200.2" is created under "HUG-200" depending on "HUG-200.1"
    Then creating a 2-level nested subtask under "HUG-200.1" is rejected
    And card "HUG-200.2" has status "blocked"
    When card "HUG-200.1" receives passing verifier evidence and closes
    Then card "HUG-200.2" automatically transitions to status "running"

  Scenario: Evidence-gated Done blocks AI self-attestation but allows human Force Done
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-109" is created
    And an AI worker submits failing evidence with exit code 1 for "HUG-109"
    Then card "HUG-109" must NOT have status "done"
    When a human triggers Force Done on "HUG-109" with note "Verified manually"
    Then card "HUG-109" has status "done"
    And card "HUG-109" timeline contains an audit entry for "Force Done"

  Scenario: Re-submitting identical commit evidence warns without rejecting verification
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-UNCHANGED-BDD" is created
    And an AI worker submits passing evidence at commit_sha "abc123" for "HUG-UNCHANGED-BDD"
    And an AI worker submits passing evidence at commit_sha "abc123" for "HUG-UNCHANGED-BDD"
    Then card "HUG-UNCHANGED-BDD" timeline contains an audit entry for "Unchanged commit_sha re-submitted (abc123)"

  Scenario: Stale Blocked cards dim after 48h, are never auto-deleted, and auto-brighten on wake
    Given an isolated Hugin board with a simulated clock
    When a blocked card "HUG-088" is created
    And a done card "HUG-050" is created
    And the simulated clock advances by 72 hours
    And weekly maintenance runs
    Then card "HUG-050" is archived
    And card "HUG-088" still exists with status "blocked" and dimmed true
    When an external wake event arrives for "HUG-088"
    Then card "HUG-088" has status "running" and dimmed false
