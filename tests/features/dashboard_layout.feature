Feature: Card detail layout
  The card detail stays fully readable in a split pane: nothing is cut off at the right edge, and long
  commands, paths and URLs wrap inside the column instead of widening it.

  Scenario: The dashboard switches among Focus, Board, and History views
    Given a board with cards in every lifecycle column
    When the dashboard is shown in a 1280 by 800 window
    When the user switches to Board
    Then five vertical kanban columns are rendered
    And clicking a Board card switches to Focus and selects that card
    When the user switches to History and Archive
    Then the archive ledger is shown

  Scenario: History filters cards through the archive API
    Given an archive containing cards for multiple kinds and projects
    When the dashboard is shown in a 1280 by 800 window
    When the user searches and filters the History and Archive view
    Then the archive API receives kind, project, and q filters

  Scenario Outline: The multi-view dashboard fits common viewport widths
    Given a board with cards in every lifecycle column
    When the dashboard is shown in a <width> by 800 window
    Then neither the page nor the active view scrolls horizontally

    Examples:
      | width |
      | 1280  |
      | 900   |

  Scenario Outline: Long content wraps inside the card detail
    Given a selected card with long commands, URLs, paths and a long brief
    When the dashboard is shown in a <width> by 800 window
    Then neither the page nor the card detail scrolls horizontally
    And no control or text is cut off at the right edge
    And the card actions form a horizontal row below the title and metadata

    Examples:
      | width |
      | 1280  |
      | 900   |

  Scenario Outline: Deep Review appears only for needs-review cards
    Given a selected card with status <status>
    When the dashboard is shown in a 1280 by 800 window
    Then Deep Review button visibility is <visibility>

    Examples:
      | status        | visibility |
      | needs_review  | present    |
      | done          | absent     |

  Scenario Outline: The slide-over drawer fits at common and wide viewport widths
    Given a selected card with a markdown report
    When the dashboard is shown in a <width> by 800 window
    And the document drawer is opened
    Then the drawer is 68vw wide with a 1180px maximum
    And neither the page nor the drawer scrolls horizontally

    Examples:
      | width |
      | 1280  |
      | 900   |

  Scenario: The state API exposes the card type registry
    Given a served board with cards of every card type
    When the state API is read
    Then it lists every card type with its dashboard template

  Scenario: Every card type renders its own detail template
    Given a served board with cards of every card type
    When each card is selected in a real browser
    Then the spike card shows its verdict and inline report with section chips and three exits
    And the spike card hides merge and diff controls
    And the spike card with subtasks shows the task graph and Approve All Waiting
    And the orchestrator card shows the task graph with review badges
    And the implementation card shows the linked review verdicts above Merge & Done
    And the RCA card highlights root cause and evidence and offers a fix card
    And an RCA card never shows the merge banner
    And the review card shows a verdict banner, findings grouped by severity and the 2nd model debate

  Scenario: The task graph selects a child and approves all waiting children
    Given a served board with cards of every card type
    When a graph node is clicked and then Approve All Waiting
    Then the clicked child is previewed
    And every waiting child of that card is approved

  Scenario: Follow-up cards are spawned from spike and RCA cards
    Given a served board with cards of every card type
    When a next card is spawned from the spike and a fix card from the RCA
    Then both new cards wait for approval and depend on their source card

  Scenario Outline: Buttons and badges stay readable in the <theme> theme
    Given a served board with cards of every card type
    When every card is inspected in the <theme> theme
    Then no button or badge text falls below the readable contrast ratio

    Examples:
      | theme    |
      | midnight |
      | daylight |
