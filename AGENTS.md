# Project portability requirements

Target macOS and Unix/Linux systems, including Ubuntu and Arch Linux, for all future changes.

- Keep startup scripts POSIX sh compatible and use portable Python standard-library APIs where possible.
- Do not introduce Apple Keychain, desktop keyring, launchd, Homebrew, or macOS-only runtime requirements.
- Keep credentials in the existing environment or owner-only credential-file flow. Never log secrets or put them in process arguments.
- Preserve the macOS data-directory default for existing installations; use XDG paths on Linux and retain explicit path overrides.
- Keep dependency lockfiles portable; recreate virtual environments and node_modules on each target OS.
- Preserve login, HTTPS, ledger locking, reconciliation, and funded-trading safeguards. Do not start or arm live trading as a portability test.
- Keep changes scoped to the requested work; add no features or modules unless needed.
- Keep upgrades separate from instance data. Reuse the existing login, credential, and data paths on restart. Use transactional ledger migrations that preserve existing records and settings, and verify migration behavior with pre-upgrade data.
- Validate with the Python tests, Ruff, frontend build, and isolated demo startup. Distinguish simulated Linux path checks from execution on a real Linux host.
- Exclude Backup-* directories from searches, checks, packaging, and deployment. They are pre-change snapshots, not active source.

# Default Engineering Workflow

For every substantive task, follow this workflow automatically.
Scale the depth of each stage to the complexity and risk of
the task.

## Interpret

Investigate the project and understand the intended outcome.
Refine vague requests into precise, actionable, project-specific
requirements with measurable acceptance criteria.

## Evaluate

Challenge assumptions, investigate root causes, identify
overlooked requirements, and consider alternative solutions.
Exercise independent judgment and avoid unnecessary complexity.

## Plan

Develop a prioritized, proportionate implementation plan.
Account for dependencies, risks, compatibility, and verification.

## Implement

Execute the plan autonomously within the authorized scope.
Follow project conventions, preserve unrelated functionality,
and update relevant tests and documentation.

## Verify

Run appropriate checks and validate the actual behavior.
Review the changes critically, resolve discovered issues,
and repeat verification where necessary.

## Complete

Continue until the requested outcome is achieved or a genuine
blocker is encountered.

Report changes, verification results, assumptions, and
remaining risks concisely.

## General Principles

- Treat brief requests as high-level objectives when appropriate.
- Improve the task specification before implementing it.
- Preserve the user's intent and explicit constraints.
- Investigate before asking questions.
- Challenge poor ideas constructively.
- Prefer the simplest solution that fully satisfies the objective.
- Avoid speculative features and unrelated changes.
- Never fabricate results or successful checks.
- Respect the distinction between advice and authorization
  to implement.
- Obtain authorization for consequential actions outside
  the requested scope.
