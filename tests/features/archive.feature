Feature: Card kind, idle auto-archive and history
  Cards carry a derived kind tag, Done cards are archived only after 72h without activity, and finished
  cards stay reachable through the history API.

  Scenario Outline: Kind is derived from the playbook and title
    Given a card titled "<title>" with playbook "<playbook>"
    When the dashboard requests its state
    Then the card has kind "<kind>"

    Examples:
      | playbook             | title                        | kind   |
      | prompts/research.md  | Compare queue designs        | SPIKE  |
      | prompts/implement.md | Add export command           | FEAT   |
      | prompts/implement.md | fix(dashboard): clipped pane | BUG    |
      | prompts/implement.md | Login Bug on reload          | BUG    |
      | prompts/implement.md | Debug prefix handling        | FEAT   |
      | prompts/rca.md       | Fix flaky wake               | RCA    |
      | prompts/review.md    | Review the merge queue       | REVIEW |
      | prompts/draft.md     | Draft release notes          | CHORE  |
      | Only touch the parser | Tidy parser                 | FEAT   |

  Scenario: The state reports when the status last changed
    Given a card titled "Ship it" with playbook "prompts/implement.md"
    When 5 hours pass
    And the card is marked done
    And 1 hours pass
    And a note is added to the card
    And the dashboard requests its state
    Then the status changed 1 hour before the last update

  Scenario: Activity on a Done card restarts its 72h idle window
    Given a card titled "Ship it" with playbook "prompts/implement.md"
    And the card is marked done
    When 71 hours pass
    And a note is added to the card
    And 71 hours pass
    And maintenance runs
    Then the card has status "done"
    When 1 hours pass
    And maintenance runs
    Then the card has status "archived"

  Scenario: Timeline entries that do not touch the card still count as activity
    Given a card titled "Ship it" with playbook "prompts/implement.md"
    And the card is marked done
    When 71 hours pass
    And an overlap event is recorded on the card
    And 71 hours pass
    And maintenance runs
    Then the card has status "done"

  Scenario: History lists finished cards, most recently active first
    Given a board with finished and unfinished cards
    When the history is requested with ""
    Then the history lists "HUG-2, HUG-1, API-1"

  Scenario Outline: History can be filtered
    Given a board with finished and unfinished cards
    When the history is requested with "<query>"
    Then the history lists "<ids>"

    Examples:
      | query                  | ids          |
      | project=api            | API-1        |
      | kind=bug               | HUG-2        |
      | q=EXPORT               | HUG-1        |
      | q=hug-2                | HUG-2        |
      | q=rate+limit           | API-1        |
      | project=default&q=rate |              |
