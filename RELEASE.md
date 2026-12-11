# PolySniper15m v0.1.0

Initial source release of the PolySniper15m terminal for Polymarket US BTC and ETH 15-minute rounds.

- Start in the synthetic demo or use live-data Paper mode with a simulated $100 account.
- Funded mode supports manual trading and explicitly armed automation, with order limits, position tracking, and settlement reconciliation.
- The terminal includes a Status & Account dashboard, a local diagnostic log, and optional TradingView alerts.

See the [README](README.md) for setup and [quickstart](quickstart.txt) for migration. Existing installations can continue to use their Roundline data directory. Keep your data directory, credentials, and trade and diagnostic exports outside the checkout.

## Maintainer release checks

1. Confirm the intended commit passes the macOS and Ubuntu jobs in GitHub Actions.
2. Review the tracked files and source archive for personal data. Keep exchange credentials and funded account files out of GitHub Actions.
3. Draft the GitHub release for `v0.1.0` from the verified commit on `main`. Use the notes above and GitHub's generated source archives. Review visibility and publishing rights before publishing. This repository has no open-source license grant.
