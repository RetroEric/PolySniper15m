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
