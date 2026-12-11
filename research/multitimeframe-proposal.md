# Multi-timeframe Late Trend research proposal

Status: research proposal only. No strategy or risk setting has been changed or activated.

## Existing strategy and scope

Apply the proposed filter only to BTC and ETH 15-minute Late Trend paper entries, after the existing signal, confidence, price, liquidity, risk, and one-attempt checks. Do not apply it to funded mode or the other strategies. Compare each asset separately. Baseline settings must be recorded explicitly for both replay arms; do not silently compare against the replay defaults when those differ from the running paper configuration.

Late Trend currently requires the 30-second reference-price path to have directional efficiency at least 0.55 and point in the same direction as the current price relative to the round threshold. It requires its market-adjusted projected win probability to be strictly above 85% for ten continuous seconds, with no valid-reading gap above three seconds. The offer must be no more than 98 cents and the estimated probability must exceed the offer plus estimated fees. Default entry window is 10:00 to 12:00 elapsed in a 15-minute round, configurable separately for paper and funded. It submits a bounded IOC. Positions normally settle, with independently configured rug and slow-reversal exits. Actual saved settings can differ from defaults.

## Preregistered candidate

For each asset and each of 15-minute, 1-hour, and 4-hour intervals, use the five latest *completed* reference-index candle closes, with their UTC bucket ends no later than the decision time. Require consecutive, nonempty candles, positive finite prices and documented data arrival at or before the decision. At a boundary, the candle is eligible only after its close and actual receipt. Never backfill a candle received later into an earlier decision. Fail closed for missing, stale or incomplete candles. Use exchange reference candles rather than another venue's spot data.

For closes c0 through c4, compute net change N = c4 - c0 and path length P = sum(abs(ci - c[i-1])) for i=1..4. If P is zero or abs(N)/P < 0.50, label RANGE. Otherwise label UP if N > 0 and DOWN if N < 0. These are initial research choices, not calibrated thresholds. The 4-hour calculation needs five completed candles, up to 20 hours of warmup, and all three intervals need independently verified freshness.

At a Late Trend entry decision:

* Allow a baseline UP or DOWN candidate only if all three labels match its side.
* If either higher timeframe disagrees, if the two higher timeframes disagree, if the 15-minute label disagrees, or if any timeframe is RANGE or unavailable, skip the candidate. Continue evaluating later valid observations in the existing entry window without changing the one-attempt rule.
* A later agreement can permit an entry only after all existing baseline conditions, including the full confidence streak, are still met. Do not treat the trend label as a win probability or increase position size.
* Keep baseline exits and sizing unchanged. Filter has no authority over already-open positions.

The strict rule will reduce trading and may discard profitable reversals or opportunities within a range. No evidence yet establishes that it improves net returns.

## Backtest and holdout protocol

Record all market metadata, one-second reference observations with both exchange and receipt timestamps, full order-book updates with source and receipt timestamps, and exact published payouts. Collect enough earlier complete reference candles for each replay decision, including 20 hours of 4-hour warmup, and preserve arrival times. Reference history alone does not reconstruct historical executable book depth, 10-second confidence stability, or venue payouts. The existing checkpoint journal cannot replace the continuous recording.

Replay baseline and candidate separately, in timestamp receipt order, using identical market events, initial paper cash, current selected paper sizing, entry windows, limits and exit configuration. Snapshot the input before either arm and ensure data and payout identity. Filter at candidate submission and revalidate at submission. Never use a full candle before its end, a later data revision, a quote observed after submission, or a final payout before it was published. Replay the current engine's actual decision timing rather than sampling only checkpoints. Check the replay implementation for startup backfills and event ordering before using it as performance evidence.

Execution: cross only displayed unconsumed depth at or within the IOC price limit; simulate partial or zero fill, tick and size increments, and fees using the applicable historical schedule. Run a separately stated adverse scenario using a delayed book and reduced displayed size; if the delayed best offer exceeds the original limit, record no fill rather than filling above the limit. No assumed maker rebate or guaranteed exit liquidity. Include exit fills and fees for whichever optional exit settings are selected. Pending settlements are not wins or losses. Existing paper matching lacks queue priority and is an optimistic approximation; timestamp delays and depth haircuts need sensitivity analysis.

Split chronologically by full trading days into a development period and a locked later holdout, with no round crossing the boundary. Set the rules before opening the holdout, and do not tune on it. Report baseline and candidate by BTC/ETH and by higher-timeframe aligned up, aligned down, mixed, and at least one range, plus near-term alignment. Report entry candidates, skipped candidates, submitted and filled rounds, partial/no-fill rate, settled wins/losses, win rate, gross and net P&L, fees, total capital deployed, return on deployed capital, profit factor, maximum realized equity drawdown, exposure and unresolved positions. Include differences and uncertainty, sample sizes, independent chronological walk-forward periods and sensitivity to latency, execution and plausible fee changes. Do not claim an improvement unless the untouched holdout and execution sensitivities support it; small samples must remain inconclusive.

## Data audit, December 5, 2026

The local Roundline BTC journal contained 75 rounds, 74 with published payouts, and 252 checkpoint rows, across approximately 18.5 hours. Only checkpoints are stored, with two forecast model versions present. They do not contain the continuous reference and order-book history needed to reconstruct the current strategy, its confidence streak or IOC fills. The local older Polymarket recorder contains only about six minutes of observations from the separate global venue and different settlement methodology. No compatible completed Roundline market recording was found in the project or supplied outputs.

The US asset-prices API returned hourly BTC reference candles in a read-only connectivity check, but underlying candles alone cannot establish Polymarket contract returns. The engine currently retains only 1,800 seconds of one-second reference points, and its initial fetch requests 930 seconds, so it cannot compute the proposed higher-timeframe states without a separately designed, time-aware historical candle cache and recording changes. Do not activate the candidate until the replay is implemented, data coverage is sufficient, and the results have been reviewed.
