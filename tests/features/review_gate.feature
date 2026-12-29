Feature: Post-turn review gate and reviewed-SHA lock
  A card that changes code can be checked and reviewed before the human sees it, and only the reviewed
  commit can be merged.

  Scenario: Nothing runs until the gate is configured
    Given the default review settings
    When the worker finishes its turn
    Then the card needs review after 1 worker turns and 0 review passes

  Scenario: A clean review passes
    Given automatic review with no findings
    When the worker finishes its turn
    Then the card needs review after 1 worker turns and 1 review passes
    And the gate report says "Review gate passed"

  Scenario: A blocking finding is sent back to the worker
    Given automatic review that reports a "high" finding once
    When the worker finishes its turn
    Then the card needs review after 2 worker turns and 2 review passes
    And the fix turn was asked about "cache key drops the tenant"
    And the card used 1 fix rounds

  Scenario: The fix loop is bounded
    Given automatic review that always reports a "critical" finding with 2 rounds
    When the worker finishes its turn
    Then the card needs review after 3 worker turns and 3 review passes
    And the gate report says "Review gate FAILED"
    And the card used 2 fix rounds

  Scenario: Pre-existing and unproven findings do not block
    Given automatic review that reports only pre-existing and unproven findings
    When the worker finishes its turn
    Then the card needs review after 1 worker turns and 1 review passes
    And the gate report says "1 advisory, 1 pre-existing excluded"

  Scenario: Unusable reviewer output is left to the human
    Given automatic review that answers without findings json
    When the worker finishes its turn
    Then the card needs review after 1 worker turns and 1 review passes
    And the gate report says "No usable reviewer output"

  Scenario: Every lens reviews the change and the summary is recorded
    Given automatic review with one extra lens and a summary skill
    When the worker finishes its turn
    Then the card needs review after 1 worker turns and 3 review passes
    And the gate report says "Summary:"

  Scenario: Evidence submitted during the turn is still gated
    Given automatic review that reports a "high" finding once
    And the worker submits evidence during each turn
    When the worker finishes its turn
    Then the card needs review after 2 worker turns and 2 review passes

  Scenario: A failing check command is retried and then blocks merging
    Given the check command "echo boom; exit 3" with 1 rounds
    When the worker finishes its turn
    Then the card needs review after 2 worker turns and 0 review passes
    And the gate report says "exited 3"
    And merging is refused because of "failing verify gates"

  Scenario: A check command passes once the worker fixes the checkout
    Given the check command "test -f turn-2" with 2 rounds
    When the worker finishes its turn
    Then the card needs review after 2 worker turns and 0 review passes
    And merging succeeds

  Scenario: Blocking a card ends its running check
    Given the check command "touch ../check-started; sleep 60" with 0 rounds
    When the human blocks the card while the check runs
    Then the card stays blocked and the run ends

  Scenario Outline: Only the reviewed commit can be merged
    Given a reviewed card whose checkout is <layout>
    When the checkout gets another commit
    Then merging is refused because of "HEAD moved since evidence was recorded"

    Examples:
      | layout                        |
      | a git repository              |
      | a folder holding a repository |

  Scenario: An unmoved checkout merges
    Given a reviewed card whose checkout is a folder holding a repository
    Then merging succeeds

  Scenario: A commit added while the card waits in the queue is not merged
    Given a reviewed card whose checkout is a git repository
    And another card ahead of it in the merge queue
    When the checkout gets another commit while it waits
    Then the card returns to review because HEAD moved
