Feature: Result / Review card
  The human reviews one structured result per card: a summary line, gate metadata, and the worker's Markdown
  report rendered as safe HTML.

  Scenario: Worker report Markdown is rendered without letting it inject markup
    Given a card whose worker report mixes Markdown with hostile HTML and links
    When the dashboard requests the report of that card
    Then the rendered report has a heading, a list, a table, a code block and a safe link
    And the rendered report contains no script element, event handler or script URL
    And the raw report text is returned unchanged

  Scenario: The summary line skips Markdown headings and rules
    Given a card ready for review with summary "## Report\n\n---\n\n**All** `gates` pass\nmore detail"
    Then the result summary is "All gates pass"

  Scenario: A summary with no prose falls back to empty
    Given a card ready for review with summary "# Report\n***"
    Then the result summary is ""

  Scenario: A failed attempt is not shown with the previous passing gates
    Given a card ready for review with summary "first turn passed"
    When the next attempt of that card fails with exit code 2 and stderr "boom"
    Then the result shows a failure with exit code 2 and summary "boom"
    And the result shows no commit or test command

  Scenario: A card without any worker result has no result card
    Given a card that has not run yet
    Then the card has no result

  Scenario: Card brief and timeline Markdown are safe and structured
    Given a card with a hostile Markdown brief and timeline
    When the dashboard requests its state
    Then the description has safe rendered Markdown
    And the timeline entry has a table, code block and safe link
    And no description or timeline HTML contains scripts or event handlers

  Scenario: A long card brief has a collapsible full view
    Given a card with a long Markdown brief
    When the dashboard requests its state
    Then the state marks the brief as collapseable
