Feature: Execution Safety, Overlap Guard, Respawn Handoff, and Version-Bound Approval

  Scenario: Zero-A2A active_paths overlap detects conflict and pauses second card
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-109" declares active path "src/auth/jwt_claims.go"
    And a running card "HUG-112" declares active path "src/auth/jwt_claims.go"
    Then overlap conflict is detected between "HUG-109" and "HUG-112" on "src/auth/jwt_claims.go"
    When a human resolves overlap on "HUG-109" by pausing "HUG-112"
    Then card "HUG-112" has status "blocked"

  Scenario: Respawn preserves ovnfs by default, upgrades preset, and injects Attempt Handoff Brief
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-109" fails attempt 1 with exit code 2 and stderr "FAIL TestRefreshRace"
    And a human respawns "HUG-109" upgrading preset to "deep" with default ovnfs preservation and note "Lock mutex before clock read"
    Then the respawn handoff brief preserves ovnfs and upgrades preset to "deep"
    And the respawn handoff brief contains "FAIL TestRefreshRace" and "Lock mutex before clock read"

  Scenario: Takeover holds the card so no headless turn restarts behind the human
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-120" has an in-flight headless worker
    And a human takes over card "HUG-120"
    And the scheduler picks up unclaimed running cards
    Then card "HUG-120" has status "blocked"
    And the headless worker of "HUG-120" is stopped after exactly 1 turn

  Scenario: Takeover resumes the session with the card's preset models
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-121" is created with preset "cheap"
    And a human takes over card "HUG-121"
    Then the Tern session of "HUG-121" resumes omp with the "cheap" preset models

  Scenario: Version-bound human approval invalidates on commit_sha head drift
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-109" is approved at commit_sha "abc1234"
    Then verifying approval at commit_sha "abc1234" succeeds
    And verifying approval at commit_sha "def9999" fails due to head drift

  Scenario: A decision request pauses the worker until the human answers
    Given an isolated Hugin board with a simulated clock
    When a worker on running card "HUG-120" asks "Which region?" and exits cleanly
    Then card "HUG-120" has status "blocked"
    And card "HUG-120" still shows question "Which region?" and keeps its checkout
    When a human answers "Use region two" on card "HUG-120"
    Then card "HUG-120" has status "needs_review"
    And the resumed worker on card "HUG-120" received "Use region two"

  Scenario: Custom task instructions survive a playbook selection at approval
    Given an isolated Hugin board with a simulated clock
    When a legacy card "HUG-121" stores "Only touch the parser" as its playbook
    And a human approves card "HUG-121" selecting playbook "prompts/review.md"
    Then card "HUG-121" uses playbook "prompts/review.md" and its description keeps "Only touch the parser"
