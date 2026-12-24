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
