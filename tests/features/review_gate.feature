Feature: Review child-card triage, check command, and reviewed-SHA lock
  Simple changes stay self-reviewed on the worker card; complex or risky changes spawn an independent
  read-only Review child card using an explicit --model override, and only the reviewed commit can merge.

  Scenario: On-demand review mode does not spawn a review child automatically
    Given the default review settings
    When the worker finishes its turn
    Then the card needs review with 0 review child cards

  Scenario: Auto mode fast-path spawns a review child with explicit model override on deep preset
    Given automatic review mode with model "github-copilot/gpt-6.2-sol-1m"
    When a "deep" preset worker finishes its turn with a diff
    Then the card needs review with 1 review child cards
    And the review child uses model "github-copilot/gpt-6.2-sol-1m" and isolation "ephemeral"

  Scenario: Decision model approves self-review for a simple change in grey zone
    Given automatic review mode with model "github-copilot/gpt-6.2-sol-1m"
    And the decision model chooses "self_review" with confidence 0.95
    When a "cheap" preset worker finishes its turn with a small diff
    Then the card needs review with 0 review child cards

  Scenario: Decision model fails closed to independent review on low confidence
    Given automatic review mode with model "github-copilot/gpt-6.2-sol-1m"
    And the decision model chooses "self_review" with confidence 0.40
    When a "cheap" preset worker finishes its turn with a small diff
    Then the card needs review with 1 review child cards

  Scenario: A failing check command turns evidence red and blocks merging
    Given the check command "echo boom; exit 3"
    When the worker finishes its turn
    Then the card needs review with 0 review child cards
    And the check report says "exited 3"
    And merging is refused because of "failing verify gates"

  Scenario: Blocking a card ends its running check
    Given the check command "touch ../check-started; sleep 60"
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
