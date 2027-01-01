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

  Scenario: Fenced blocks keep their language for the dashboard
    Given a card whose worker report has mermaid, python and unlabeled fences
    When the dashboard requests the report of that card
    Then the mermaid fence is a diagram block holding its escaped source
    And the other fences are code blocks labelled with their language

  Scenario: Inline SVG diagrams are sanitized before they reach the dashboard
    Given a card whose worker report has a hostile SVG fence
    When the dashboard requests the report of that card
    Then the SVG drawing survives with its internal references intact
    And the SVG carries no script, event handler, foreign content or external reference
    And the SVG ids cannot collide with dashboard element ids

  Scenario Outline: SVG that cannot be sanitized is shown as source
    Given a card whose worker report has an SVG fence that is <defect>
    When the dashboard requests the report of that card
    Then the report shows the SVG source as inert code

    Examples:
      | defect                |
      | not well formed       |
      | declaring an entity   |
      | not rooted at svg     |

  Scenario: Blockquotes and GitHub callouts are rendered
    Given a card whose worker report has a blockquote and every callout kind
    When the dashboard requests the report of that card
    Then each callout is rendered with its kind and body
    And the plain blockquote stays a blockquote

  Scenario: Pathologically nested quotes do not break the dashboard
    Given a card whose worker report nests quotes thousands of levels deep
    When the dashboard requests the report of that card
    Then the report is rendered

  Scenario: A callout marker is not used as the summary line
    Given a card ready for review with summary "> [!NOTE]\n> All gates pass"
    Then the result summary is "All gates pass"

  Scenario: A git diff stat is exposed as per-file changes
    Given a card ready for review with a git diff stat
    Then the result lists the git changes per file with totals

  Scenario: An ovnfs diff stat is exposed as per-file changes
    Given a card ready for review with an ovnfs diff stat
    Then the result lists the ovnfs changes per file with totals

  Scenario: The diagram library is served locally under a restrictive policy
    When the dashboard page and its diagram library are requested
    Then the page restricts content to the local server
    And the library is served as cacheable JavaScript

  Scenario: The static route serves nothing but its allowlisted files
    When files outside the static allowlist are requested
    Then every such request is not found

  Scenario: A deep review starts as a read-only child of a needs-review card
    Given a card ready for review with summary "Ready for deep review"
    When the dashboard posts a deep review action
    Then the state contains a DEEP child with the deep review preset and prompt

  Scenario: A 2nd Model Debate is refused without a second review model
    Given a card ready for review with summary "Ready for debate"
    When the dashboard posts a 2nd model debate action
    Then the action is refused because of "second model"

  Scenario: Review playbooks have distinct responsibilities
    When the review prompt files are loaded
    Then review.md is the code-review playbook
    And review-guide.md is the pr-review-guide playbook
