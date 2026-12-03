# Common Engineering & Testing Guidance

- Reproduce the reported failure first on the pinned baseline before forming a final conclusion.
- Prefer minimal, targeted reproduction tests that assert the exact expected behavior from the issue.
- Separate confirmed observations (commands run, file paths, line numbers, exit codes) from hypotheses.
- Never weaken assertions, skip failing tests, or modify trusted verification configuration.
