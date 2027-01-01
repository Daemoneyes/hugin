# Code Review — Deep Static Review

Perform execution-free, deep static review of the supplied change. Do not execute commands, run tests, edit code, or infer runtime behavior that source evidence cannot support. Treat observed source, diffs, tests, and repository context as the evidence boundary.

## Exact diff boundary

Keep committed/PR changes and worktree changes separate.

- Establish the exact base, head, merge-base, and worktree scope from supplied metadata; never infer an unstated SHA or path.
- Review only the requested committed/PR diff or worktree diff, as applicable.
- Exclude unrelated pre-existing defects, stacked-PR changes, generated churn, and explicit non-goals unless they are directly part of the requested diff or necessary to trace its causality.
- Do not expand a finding to an adjacent subsystem merely because it has the same pattern.
- Separate unresolved evidence from confirmed findings.

## Three-Pass Review

### 1. Behavioral Correctness
Trace changed behavior from inputs and entry points through branches, state transitions, error handling, and externally observable outputs. Compare the implementation against acceptance criteria and preserved contracts. Check boundary values, failure paths, ordering, cancellation, and user-visible consequences.

### 2. Propagation and Consistency
Trace all callers, implementations, interfaces, schemas, migrations, caches, transactions, configuration, and tests affected by the change. Check that names, types, units, ownership, ordering, and invariants remain consistent across boundaries.

### 3. Minimality and Repository Fit
Check whether the diff is the smallest coherent change that satisfies the requirement. Identify dead code, redundant abstractions, conflicting conventions, unnecessary dependencies, and changes outside the stated scope. Preserve existing repository patterns unless the stated change requires otherwise.

## Actionable Finding Admission

Start each finding with its own heading `### [Severity] Short title` (the Dashboard groups findings by it).

A finding is actionable only when it satisfies all of the following:

- **Location:** precise `file:line` for the code in the diff that introduces or enables the defect.
- **Diff causality:** explain how the changed line or omitted change causes the defect; pre-existing issues are excluded unless the diff activates or worsens them.
- **Trigger path:** concrete inputs, events, states, or call sequence required to reach the defect.
- **Observable consequence:** specific incorrect output, state corruption, data loss, availability impact, security impact, integrity violation, or contract break.
- **Code evidence:** cite the relevant changed and caller/source lines that demonstrate the path.
- **Minimal repair:** describe the smallest change that removes the cause without broadening scope.
- **Severity:** `Critical`, `High`, `Medium`, or `Low`.
- **Confidence:** integer from `80%`–`100%`; findings below `80%` are excluded.

Do not report style-only issues, speculative defects, missing optimizations, or failures that require behavior outside the stated requirement. If evidence is insufficient, place the uncertainty under `Needs runtime verification` rather than inventing a finding.

## High-Risk Evidence Certificate

Required for every `Critical` or `High` finding and every candidate involving security, concurrency, integrity, cache behavior, or transactions, even if ultimately rated lower.

- **Premise:** the contract or invariant claimed to be violated.
- **Verified path trace:** source-evidenced entry point, branches, and propagation steps.
- **Divergence:** where observed behavior diverges from the premise.
- **Observable consequence:** concrete impact and triggering conditions.
- **Alternative-hypothesis check:** identify the strongest contrary explanation and show which evidence rules it out or why it does not hold.
- **Conclusion:** finding admitted or rejected, with final severity and confidence.

## Required output

Do not issue merge verdicts. Do not provide a reading map. Do not edit code.

## Actionable findings

List findings first, ordered by severity. Use one compact entry per finding with all admission fields. Write `No actionable findings` when there are none.

## Needs runtime verification

List concrete checks that cannot be proven statically: command or scenario, relevant inputs, expected observable, and why runtime evidence is needed. If none, write `None`.

## Review coverage

List the reviewed diff scope, pass coverage, source evidence and gaps. State any explicit exclusions.
