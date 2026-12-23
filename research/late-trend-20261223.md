# Funded Late Trend at 08:30, December 23 review

Keep 08:30 elapsed and the current risk limits. Leave the 80–90¢ offer test off by default. Evaluate it in Paper first. A 75% win rate alone would have lost money at the observed average win and loss sizes.

## What the ledger shows

The December 23, 2026 17:49 ET context export (`polysniper-context-20261223-174911-0500.zip`, revision `08eb72f` at export) covers Funded exits from December 12 through 23. The 68.85% rate counts 1,083 profitable exit legs out of 1,573 across all strategies. Those exits netted −$42.57. Late Trend alone won 685 of 888 closed rounds and netted +$0.15 after $10.46 in recorded fees. One other expired BTC position had $0.3069 of basis pending settlement at an 08:00 start. Account activity and rebates were not independently reconciled.

The start refers to elapsed time when scanning can begin. An uninterrupted signal at 08:30 can first qualify at 08:40. The model threshold starts at 80% and falls toward 75% near cutoff. It estimates settlement probability. A realized win here means positive net P&L across every exit of the closed round, including early sales.

| Funded start | Profitable / closed | Net USD | Fees included | Realized drawdown |
|---|---:|---:|---:|---:|
| 06:30 | 406 / 551 | −4.76 | 6.24 | 12.80 |
| 08:00 | 144 / 170 | +0.91 | 1.19 | 2.80 |
| 08:30 | 76 / 92 | −1.30 | 1.93 | 5.90 |

These are the three most common starts. Sizing, markets and dates varied. At 08:30, 77 of 92 rounds came from December 23, with 63 wins and +$0.50 that day. Across all 92 the mean win was $0.2356 and the mean loss was $1.2004. Holding both fixed, break-even was about 83.6% wins, calculated as mean loss magnitude divided by the sum of both magnitudes.

## How the candidate was selected

I compared buy limits and initial confidence in the same export. Requiring 90% initial model confidence would retain 60 wins in 67 rounds and +$0.83. The offer range tests two concerns directly. The cheaper group had a low success rate. In the most expensive group three losses outweighed 37 wins.

| Original buy limit at 08:30 | Profitable / closed | Net USD | Deployed USD | Drawdown USD |
|---|---:|---:|---:|---:|
| Below 80¢ | 9 / 18 | −4.81 | 23.35 | 5.22 |
| 80–90¢ inclusive | 30 / 34 | +6.22 | 85.93 | 2.15 |
| Above 90¢ | 37 / 40 | −2.72 | 92.73 | 3.64 |

The middle group included 16/19 BTC winners (+$3.27) and 14/15 ETH winners (+$2.95). Removing its two largest wins leaves +$4.39. **32 of its 34 rounds were on December 23.** This retrospective selection keeps actual sizes and exits. It cannot predict what a changed bot would have bought later, how the book moved at dispatch, or how much risk capacity would remain. The Paper account had different sizing, Hypervisor stops and repeat entries.

To reproduce, use only `live/` in that one archive. Run `terminal.trade_context.round_scorecard` on the exits, orders and positions and inspect `breakdowns.late_trend_start`. Match on strategy and slug. Of 990 Late Trend buys, 101 had zero fills, 10 filled partially and 879 filled completely. All 888 closed rounds had one positive-fill buy and matching total exit quantity. Validated starts agreed with the original signals wherever both existed. For the price groups, select the 510-second starts and split by the buy order's `limit` before scoring. Sum recorded net once per round, without deducting fees again. Diagnostics had three gaps over 90 seconds. Avoid inferring order settings from neighboring samples.

## Paired replay

The study checks the current offer and original limit on the selected side. It can enter later if an offer moves into range. It leaves the existing confidence streak, spread, fee checks and exits in place. The shared denominator includes eligible, settled markets from either arm. Win rate counts closed trades in each arm. Skipped rounds contribute zero to portfolio net.

The historical check used finalized UTC public market captures from the December 18 recording series. Each New York date started with a fresh $100 simulated ledger. December 19–21 cover full dates. December 22 ends at 18:45 ET to allow time for settlement before UTC rollover. These dates overlap the selection data. The CLI calls this partition a holdout, but the comparison is exploratory.

| December 19–22 simulation | Profitable / closed | Win rate | Net USD | Fees included |
|---|---:|---:|---:|---:|
| Ordinary baseline | 197 / 255 | 77.3% | −8.58 | 7.20 |
| Ordinary 80–90¢ | 167 / 210 | 79.5% | +1.76 | 5.53 |
| Delayed baseline | 118 / 174 | 67.8% | −27.98 | 5.75 |
| Delayed 80–90¢ | 157 / 207 | 75.8% | −9.54 | 5.82 |

**The test fails the profitability and evidence requirements.** The partial December 22 session contributed +$9.24 and +$6.04 to the two filtered results. On the three complete dates alone the filter lost $7.48 ordinary (122/158) and $15.57 delayed (115/156). Daily decision-window coverage ranged from 49.5% to 78.6% and aligned depth coverage from 41.0% to 81.6%, below 95%. Daily loss pauses and different entry times changed which markets traded. In the delayed scenario 124 rounds traded only with the filter and 91 only without it.

The first daily runs included 15 minutes of trailing settlement data. Two December 20 payouts arrived about 14 seconds later than that window. Exactly one of those markets had a simulated fill in the daily runs. The delayed filter bought 2.30 BTC Down contracts for $1.932 plus $0.02 fees. Replaying the final round with a longer window matched its timestamps, size, gross and fee. The published Up payout of 1 confirmed a $1.952 loss. The table includes that loss and no additional trades from the isolated rerun. The original delayed report left this position open. All other daily ledgers reconciled. Every daily comparison reported insufficient evidence.

### Reproduction and forward test

For the daily comparison, include five minutes of prior reference updates, all events within the window and subsequent published settlements until all eligible markets resolve. Use that date and the following date as the two boundaries. For a fresh holdout, use continuous finalized recordings and fix both New York dates before inspecting results. The end date is exclusive.

```sh
.venv/bin/python -m research.edge_study replay "$CAPTURES"/*.jsonl.gz \
  --output "$(mktemp -d)/study" --study late-trend-offer-band \
  --holdout-start "$START_ET" --holdout-end "$END_ET" \
  --market-limit 3 --combined-limit 6 --session-limit 10 --fixed-budget 2 \
  --late-start 510 --spread 0.03 --rug-exit --slow-exit --no-session-pause
```

The scenarios simulate one second of latency with full displayed depth or three seconds with half depth. Both use a $2 fixed budget, estimated fees before rebates and public payouts. These simulations omit Funded balance-dependent sizing, Hypervisor entry caps and private execution conditions. The session pause flag controls the market-chaos calendar. Daily loss limits still apply.

Require at least 30 scored ET dates, 95% window and depth coverage, complete settlement and simulated reconciliation. In both scenarios require 75% profitable closed rounds or better, positive net, positive lower 95% bound on daily improvement, improvement after removing the two best differences and no worse drawdown or worst day. Follow with forward Paper validation before considering a Funded default.
