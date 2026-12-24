Feature: Merge Queue with automatic conflict resolution

  Background:
    Given a board whose cards work in ovnfs checkouts of one main folder

  Scenario: A clean merge lands in main, completes the card and removes its checkout
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    And card "HUG-2" is auto-started depending on "HUG-1"
    Then card "HUG-2" has status "blocked"
    When the human merges "HUG-1"
    Then card "HUG-1" settles as "done"
    And the main file "app/a.txt" reads "from one"
    And card "HUG-1" has no checkout left
    And card "HUG-2" has status "running"

  Scenario: Auto-start runs a card whose dependency is already done
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    When the human merges "HUG-1"
    Then card "HUG-1" settles as "done"
    When card "HUG-2" is auto-started depending on "HUG-1"
    Then card "HUG-2" has status "running"

  Scenario: The same worker resolves a conflict in its own checkout
    Given two reviewed cards that both rewrote "app/a.txt"
    And the conflict worker will "resolve"
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-2" settles as "done"
    And the main file "app/a.txt" reads "one and two"
    And the conflict worker ran on presets "standard" inside the checkout of "HUG-2"
    And the main folder never held a conflict marker

  Scenario: A failed attempt is retried once on a stronger preset with a handoff brief
    Given two reviewed cards that both rewrote "app/a.txt"
    And the conflict worker will "fail, resolve"
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-2" settles as "done"
    And the conflict worker ran on presets "standard, deep" inside the checkout of "HUG-2"
    And the second conflict prompt briefs both cards with read-only logs and no transcript

  Scenario: Two failed attempts ask the human a plain-English A or B question
    Given two reviewed cards that both rewrote "app/a.txt"
    And the conflict worker will "fail, skip-gates, resolve"
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-2" settles as "blocked"
    And card "HUG-2" asks an A or B question naming "HUG-1" and "app/a.txt" without conflict markers
    And the main file "app/a.txt" reads "from one"
    When the human answers "B" on card "HUG-2"
    Then card "HUG-2" settles as "done"
    And the main file "app/a.txt" reads "one and two"
    And the last conflict prompt carries the answer "B"

  Scenario: A contradiction found on the first attempt goes straight to the human
    Given two reviewed cards that both rewrote "app/a.txt"
    And the conflict worker will "ask"
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-2" settles as "blocked"
    And the conflict worker ran on presets "standard" inside the checkout of "HUG-2"
    And the main file "app/a.txt" reads "from one"

  Scenario: A human hold during resolution stops the merge
    Given two reviewed cards that both rewrote "app/a.txt"
    And the conflict worker will "hold"
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-2" settles as "resolving_conflict"
    When the human blocks "HUG-2" while its conflict worker is busy
    Then card "HUG-2" has status "blocked"
    And the main file "app/a.txt" reads "from one"

  Scenario: Merges into one folder are applied one at a time
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    And a reviewed card "HUG-2" that rewrote "app/b.txt" as "from two"
    And applying a checkout takes a while
    When the human merges "HUG-1"
    And the human merges "HUG-2"
    Then card "HUG-1" settles as "done"
    And card "HUG-2" settles as "done"
    And no two applies overlapped

  Scenario: A broken workspace tool returns the card to review without spending an attempt
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    And applying a checkout fails outright
    When the human merges "HUG-1"
    Then card "HUG-1" settles as "needs_review"
    And the main file "app/a.txt" reads "base"

  Scenario: A card with failing verify gates cannot be merged
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    And card "HUG-1" has failing verifier evidence
    Then merging "HUG-1" is refused
  Scenario: A merge request on an already done card keeps it done
    Given card "HUG-4" is done with stale checkout metadata
    When the merge is called for "HUG-4"
    Then card "HUG-4" has status "done"
    And card "HUG-4" has no checkout left


  Scenario: A server restart hands an interrupted merge back to the human
    Given a reviewed card "HUG-1" that rewrote "app/a.txt" as "from one"
    And card "HUG-1" was interrupted while merging
    When the board restarts
    Then card "HUG-1" has status "needs_review"
