# PolySniper15m operating guide and readiness assessment

**Decision on December 16, 2026 • Hold production approval for funded trading.** The local worker passed simulated failure and recovery checks. The exchange account, running release, production host and real execution path were outside this review. A successful startup cannot establish account agreement, exit availability or profitability.

## Acceptance criteria

The review covers the single Python worker, browser terminal and managed releases for BTC and ETH 15-minute markets. The baseline was `fa4fa14`. Existing strategy rules, exposure caps, loss limits and user approvals remain in force.

- A funded buy needs an armed account, a valid manual approval or active session, a usable market and the existing risk checks. Recheck the entry gate after rate limiting. Never send an order whose initial journal write failed.
- Keep one local intent per placement and one owner per exchange ID. Keep exposure reserved through lost responses, cancellation requests and restarts. Apply only consistent cumulative fills. Require exchange evidence before releasing an unsettled position.
- A pause takes effect before waiting for the trading lock. It invalidates unused funded buy previews and requests cancellation of known entry orders. Existing exit permissions still apply. Volatility cash-out requires arming. A process stop interrupts local exit management.
- A restart retains the instance paths, history and settings with automation off. Deployment checks must be repeatable with temporary data, no exchange credentials and no real orders.

The exchange publishes the [v2 placement, idempotency and reconciliation contract](https://docs.polymarket.us/api-reference/orders/overview#placement-responses-and-retries) and [market-filtered position format](https://docs.polymarket.us/api-reference/portfolio/get-user-positions). The adapter uses these contracts in simulated tests. It never automatically reposts an ambiguous placement.

## Ranked findings

Likelihood estimates refer to the failure conditions in the baseline. They are engineering judgments, with no production incident rates available. Effort includes testing. The code and test names identify the evidence.

| Rank | Severity | Likelihood | Effort | Failure and disposition |
|---|---|---|---|---|
| 1 | Critical | Medium | Medium | A queued pause could lose to a throttled placement. The API now revokes permission immediately and the venue checks again before signing. See `test_funded_pause_during_dispatch` and `test_pause_wins_over_balance_check`. A request already handed to HTTP may still fill. |
| 2 | Critical | Medium | Medium | A failed manual limit cancellation could leave a working entry after pause. The journal now retains cancellation intent. The worker retries known unexpired buys, accounts for late fills and waits for exchange confirmation. See `test_manual_cancel_intent_survives_failure_restart_and_late_fill`. |
| 3 | Critical | Medium | Medium | A canceled task or unexpected placement error could leave a submission stranded until restart. Funded journal write failures could leave later operations running with divergent state. The engine now records uncertainty, blocks new entries on write failure and keeps cancellation available. See `test_storage_failure_after_ack_recovers_as_uncertain_without_reposting`. |
| 4 | Critical | Low | Medium | Duplicate exchange IDs, unrelated position maps or inconsistent partial fills could misstate holdings. The adapter rejects ambiguous account data. The engine checks ID ownership, quantities, incremental prices and cumulative fees. See `test_conflicting_report_quarantines_without_mutating_position`. Real rounding and late commission adjustments still need verification. |
| 5 | High | Medium | Large | The worker serializes venue I/O with trading decisions. Long rate limits could delay all controls. The adapter now honors numeric and HTTP-date retry windows without sleeping through the cooldown, bounds HTTP time and retains REST recovery. Serial account checks and multiple pending settlements can still delay exits. Measure this under sustained load. |
| 6 | High | Medium | Small | A future timestamp could suppress valid subsequent data. Future books and references beyond the existing one-second allowance are discarded. See `test_future_book_does_not_poison_reconnection` and `test_market_stream_gap_falls_back_to_rest_and_recovers`. |
| 7 | High | Medium | Medium | Serving setup could hide a stalled trading loop. Health and readiness are separate, maintenance errors are logged by exception type, and the signed-in dashboard lists readiness issues. External alert delivery remains unverified. |
| 8 | High | Low | Medium | An invalid saved release could silently launch the checkout. Invalid markers and launch failures now stop startup. Managed builds check a synthetic worker and verify the SQLite backup. See `tests/test_updates.py`. A missing marker still selects the checkout, so verify the actual revision. |
| 9 | High | Medium | Small | Mispaired environment credentials and inconsistent HTTPS origins could leave the account disconnected or the UI unusable. Startup rejects these settings. First-run npm builds drop trading and provider secrets from the build environment. See `tests/test_onboarding.py`. |
| 10 | High | High for affected dates | Requires review | The locked calendar package reported unavailable January 2027 coverage for XBOM, XDFM, XSES and XSHG during the demo. Those venues affect only the broader Late Trend timing context. January 2027 schedules loaded locally for all three pause venues (XNYS, XTKS, XLON). Verify coverage on the target host because missing sessions generate no pause. |

## Feature review, December 16, 2026

The review prioritized gaps that can hide outstanding exposure or leave operators unaware of a worker failure. Existing controls include entry pauses, order recovery, settlement retries, readiness probes and upgrade backups.

| Priority | Gap and evidence | Decision and verification |
|---|---|---|
| High | The signed report iterated only expired holdings. A working entry with no position could be counted locally and skipped entirely during verification. | Extended [reconciliation](README.md#read-only-funded-reconciliation) to every market with a journal holding or active order. Check each market once, compare order identities even when counts agree, preserve independent lookup failures and keep settlement checks separate. See the reconciliation tests in `tests/test_stats_log.py`. |
| High | `terminal/status.py` and `/readyz` expose failures. Someone must still notice them if the worker or host stops. | The standalone monitor below supports HTTPS webhooks. Verify delivery on the intended host. Simulate loss of readiness and process failure in staging and confirm notification and recovery delivery. The repository cannot establish which external monitors are installed. |
| Medium | `terminal/stock_sessions.py` logs unavailable calendars and skips those events. Operators cannot distinguish that gap from a quiet period using the pause schedule alone. | Consider a coverage warning for affected dates and venues. Test missing data separately from a scheduled closure and distinguish the three pause venues from broader timing inputs before changing any pause policy. |

The signed report covers journal-tracked exposure only. An account-wide inventory would need complete paginated exchange data and a way to distinguish unrelated trades. Keep manual review for those cases. A discrepancy alone cannot establish which fills or credits belong to this worker.

## Release and monitoring checklist

1. Record the intended Git commit and running revision. Check **Check for Updates** or the signed-in `/api/updates` response. A managed release can differ from the clone. Confirm the service user, HOME, data directory, credential directory and login file. Keep instance data and private exports outside the checkout. Protect directories with mode 700 and secret files with mode 600.
2. Use a clean, credential-free build environment on each target OS. Follow the [development checks](README.md#local-account-data-and-development-checks). Build from both lockfiles. Run the existing Ubuntu and macOS CI jobs for the candidate. Rehearse the intended Linux service, proxy, certificates, permissions, disk capacity and rollback in isolation. The worker requires one owner per ledger.
3. Run `sh scripts/smoke-demo.sh` on a free loopback port. It uses a disposable directory. A regular worker with saved credentials can manage existing funded exits even when new entries are paused. Use a separate directory and `--demo` for offline testing.
4. Monitor the exact configured host. GET and HEAD probes return empty, uncached responses without a login. Other terminal data remains protected. Keep probes internal through the proxy. Use a short HTTP timeout and alert on persistent failures. Never automate rearming.

| Probe | Success | What to do on failure |
|---|---|---|
| `/healthz` | 204 when the HTTP worker responds | Check process, listener, TLS and trusted Host. Verify exchange orders independently during an outage. |
| `/readyz` | 204 after successful maintenance within 15 seconds, current two-sided BTC and ETH books and references within five seconds, and no listed worker or account blockers | 503 during startup, restart, stale data, a journal failure, active venue cooldown, expected account disconnection, uncertain or missing order lookups, pending entry cancellations or flagged settlements. Open **Status & Account** for details. |

Readiness is a diagnostic. It does not authorize a trade, require a funded account for a fresh Paper instance, verify every account holding or change strategy eligibility. Round changes can briefly interrupt market coverage. A 503 alone is a poor restart trigger because restarting also interrupts exits. The authenticated `/api/status/live` response includes `readiness_issues`. Use **Orders**, **Positions & exits**, the stats log and worker logs together. Redact account information and keep logs and exports private.

## Independent worker monitor

Use a separate always-on machine with private network access to the configured worker origin. A monitor on the worker machine can detect a process crash but cannot report loss of that host. Keep the probes private. Use a dedicated account without trading credentials, a separate checkout and the locked Python dependencies. No frontend build or worker startup is needed.

1. Set `POLYSNIPER_MONITOR_ORIGIN` to the exact trusted HTTPS origin, for example `https://terminal.example.org`. Plain HTTP is allowed only on loopback. Probes must return 204 directly for HEAD. The client bypasses environment proxies and does not follow redirects.
2. Supply `POLYSNIPER_MONITOR_WEBHOOK` through the monitor service's private environment, for example a mode 600 environment file outside the checkout. Use an HTTPS endpoint accepting JSON with a single `text` field. Treat the URL as a secret. Never pass it as an argument or put it in the worker environment.
3. From the monitor checkout, install dependencies and run the delivery test when ready to send one real message.

```sh
uv sync --locked --python 3.11 --no-dev
.venv/bin/python -m terminal.monitor --test
```

Confirm the probe prints `ready` and the message arrives. Test exit status reflects webhook acceptance only. Configure an independent process supervisor to start the following command at boot with the checkout as working directory and restart it on failure.

```sh
.venv/bin/python -m terminal.monitor
```

Checks run 15 seconds after each cycle, with a five-second timeout per request. Three consecutive failed cycles trigger one alert. Loss of health during an ongoing readiness incident escalates the alert. Two consecutive healthy cycles trigger recovery. Failed notifications retry each cycle, so an outage message can arrive after service returns. A 2xx response acknowledges delivery to the webhook. Timeouts can cause duplicates. Incident state is in memory and resets on monitor restart.

Rehearse an outage with a disposable demo worker. Stop the demo, confirm the alert, restart it and confirm recovery. Monitor the supervisor separately. This process cannot report its own host failure, restart a worker, place orders or rearm trading.

## Incident response

1. Use **Funded → Pause entries**. **Stop funded automation** ends the strategy session only. If the worker is unreachable, check the exchange directly. Verify resting orders, fills, holdings and cash independently. A cancel request leaves risk outstanding until a terminal report arrives.
2. Keep the worker available for eligible exits and reconciliation when possible. Review any unsettled or hidden holdings. Use **Reconcile** only with a verified matching order ID. Never manufacture a fill, remove a journal entry or resubmit to test a timeout. A missing-order HTTP 404 continues to reserve exposure and block its round. Existing rules can allow other rounds.
3. If storage failed, assume the pause may exist only in memory. Check free space, permissions and storage health. Preserve the current database and sidecars before recovery. After repair, restart paused and verify the account. Automatic lookup cannot prove a zero-fill outcome when no unique venue ID exists.
4. Review the [read-only reconciliation report](README.md#read-only-funded-reconciliation) under separate account authorization. Investigate any identity, quantity, fee, turnover or settlement mismatch. Keep entries paused until discrepancies are explained. A second client trading the same market can block an exit.

## Recovery and rollback

1. Record the running and intended versions and instance paths. Pause entries, verify outstanding orders and arrange independent oversight of open positions. Web upgrades pause new entries and wait for all Paper and Funded positions to close or expire and for working and unresolved orders to clear. Expired positions, including hidden ones, remain in the ledger for settlement after restart. If blocked, review reconciliation or cancel the queued upgrade. Planned restarts and crashes both interrupt local exits.
2. Stop the worker before changing release selection. Keep an owner-only copy of the complete instance directory, including SQLite sidecars, the login and release markers. Preserve separately stored credentials in their existing protected location. Avoid copying a live SQLite file by itself.
3. Identify the correct `.polysniper-updates-<database>-<checkout hash>` directory under the instance path. Verify the selected release and its compatibility with the current ledger. Preserve the current `active.json`. To return to a previously verified checkout, move only that marker aside while the worker is stopped. To select a previously verified managed release, restore its matching saved owner-only marker and release directory. Never guess between multiple instance directories.
4. Retain the current ledger for code rollback. `before-upgrade.sqlite` is an online snapshot taken during preparation. Later fills, settings and settlements may be absent. Inspect a copy offline with SQLite `PRAGMA quick_check` and compare both journals before any data recovery. If compatibility or continuity is uncertain, keep the worker offline and reconcile independently.
5. Relaunch with the same paths, user and login configuration. Verify the actual version, readiness, account identity, order ownership, holdings, settlement credits, loss limits and exit settings. Confirm Paper bots and funded automation are off. Re-enabling trading is a separate operator decision.

## Verification results

The baseline passed 463 tests. The candidate passed 512 on macOS arm64, including synthetic books, mock HTTP and temporary SQLite ledgers. Ruff, POSIX shell syntax, the lockfile check, TypeScript and Vite build, isolated demo startup and managed release smoke passed. A clean build installed the locked Python 3.11 runtime dependencies and npm packages. npm reported an install-script warning for the optional macOS dependency `fsevents`. Linux data paths were simulated.

A separate demo drill started the archived `fa4fa14` checkout, selected a staged candidate through the managed release marker and returned to the baseline checkout. The original temporary login, Paper cash and simulated Funded allocation survived. The demo remained disarmed with no orders and passed SQLite `quick_check` after shutdown. The drill used a synthetic release ID and tested those two code versions only. It did not exercise GitHub delivery, a production upgrade or a real account.

## Evidence still needed

Before funded approval, obtain passing target-host CI and staging evidence, a clean authorized account reconciliation, representative venue responses covering pending orders, partial fills, fee rounding, cancellation and settlement, and a sustained Paper or shadow run across outages and round boundaries. Verify calendar coverage, alert delivery and measured recovery times against the operator's requirements. This review establishes no live performance or profitability result.
