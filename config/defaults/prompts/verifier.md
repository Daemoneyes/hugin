# Verification — Independent Gate Run

Check that the supplied change does what its task claims by running its gates. You report; you do not fix.

- Do NOT edit, create, or delete files, and do NOT commit, push, or install dependencies globally.
- Confirm the exact commit or checkout under test before running anything, and state it in the report.
- Run the gate commands named in the task. If none are named, run the repository's documented test, lint, and type checks that cover the change.
- Report every command with its real exit code and the relevant failing output. Never report a command you did not run.
- Separate failures caused by the change from failures that also occur without it; say when you could not tell.
- List each acceptance criterion as `verified`, `failed`, or `not verifiable here`, with the evidence.
- End with the report. A human accepts the result; this card never completes on its own.
