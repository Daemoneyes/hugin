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

  Scenario: Version-bound human approval invalidates on commit_sha head drift
    Given an isolated Hugin board with a simulated clock
    When a running card "HUG-109" is approved at commit_sha "abc1234"
    Then verifying approval at commit_sha "abc1234" succeeds
    And verifying approval at commit_sha "def9999" fails due to head drift
