Feature: Card detail layout
  The card detail stays fully readable in a split pane: nothing is cut off at the right edge, and long
  commands, paths and URLs wrap inside the column instead of widening it.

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
