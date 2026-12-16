# Snipe | December 16, 2026

**Decision** · Keep the $5 first buy and test one smaller add in Paper. The two-hour sample does not establish a repeatable daily return or justify increasing funded exposure.

## Improved prompt used

> Evaluate Snipe on the build running in the two hours ending at the latest export. Reconcile actual BTC and ETH trades by market and count partial exits once. Separate trades opened during the period from earlier entries. With $100 of simulated capital and at most $20 of daily downside, compare the current $5 buy, one $7.50 buy, and a $5 buy with a single add of up to $2.50 to a confirmed winner. Check the alternative of reopening after an exit. Retain the 85¢ target and reversal rules. Include fill delays, depth, fees, overlapping positions and unsettled risk. Implement and test the strongest risk-adjusted candidate in Paper. Keep funded settings and orders untouched.

## Recorded results

The source was polysniper-context-20261216-031239-0500.zip. All 120 diagnostic samples from 1:12:39 to 3:12:39 a.m. ET reported revision 832edf7. Its last commit changed a research comparison. The snapshot cannot attribute these gains to that change. The funded strategy used a $5 budget, a 3¢ spread cap and Hypervisor entry alignment. Its $200 sizing reference was separate from the $5 order budget. Its saved daily limit was $60.

| Funded Snipe | Closed trades | Wins | Losses | Entry costs | Fees included | Realized net |
|---|---:|---:|---:|---:|---:|---:|
| Exited in window | 16 | 15 | 1 | $76.00 | $2.50 | +$10.87 |
| Opened in window | 15 | 14 | 1 | $71.04 | $2.35 | +$10.14 |
| New BTC | 7 | 6 | 1 | $34.58 | $1.15 | +$2.53 |
| New ETH | 8 | 8 | 0 | $36.46 | $1.20 | +$7.61 |

The first row includes a $0.7288 gain on ETH opened at 1:08:09 and closed at 1:12:41. The other 15 positions all closed by cutoff. The 17 sale or settlement records represent 16 positions. The 2:15 BTC DOWN position lost $3.80 across both legs. The largest drop from the running realized peak by individual exit time was $2.49 because an ETH gain intervened between those legs. Paper results were separate, with 15 wins in 16 trades and +$7.47.

Seven of eight new intervals already had a buy on each asset. Fourteen of the 15 new funded positions were DOWN. The 18 buy attempts included one rejection, two zero-fill expirations and one partial fill among the 15 filled buys. Trade quantities and net proceeds were reconciled to exported ledger entries. No exchange-side reconciliation was performed.

**Open risk at the cutoff** · Ten older expired positions across strategies still carried $23.5444 of cost, including $8.0098 on four Snipe positions. The export cannot establish a loss on those holdings. A $20 limit applied to that ledger would leave no room for another buy under the new risk check. Resolve these records before considering any funded increase.

## Paper replay

Each arm started flat with $100. The simulation used BTC and ETH contracts whose 15-minute intervals began within the window. The public capture contains 12,410 book snapshots, 14,402 index updates, 16 market definitions, 14 published payouts and 162 gap events. Reception time determined eligibility. A delayed immediate-or-cancel order required fresh depth at or after arrival and could partially fill or miss. The test applied the [Polymarket US API fee schedule](https://docs.polymarket.us/fees) and credited no unverified rebates.

**Primary comparison** · The common set contains 14 BTC or ETH markets with a published outcome by cutoff. These span seven intervals. The two 3:00 a.m. markets were still open. A drawdown is a decline from the running peak of realized net P&L. It excludes intra-trade price swings.

| Execution | Entry rule | Net | Max realized drawdown | Capital deployed | Adds filled / tried |
|---|---|---:|---:|---:|---:|
| 1 s, full depth | $5 once | +$8.03 | $4.23 | $68.15 | 0 / 0 |
| 1 s, full depth | $7.50 once | +$11.05 | $6.75 | $97.51 | 0 / 0 |
| 1 s, full depth | $5 and one add | +$10.56 | $4.23 | $82.14 | 6 / 11 |
| 3 s, half depth | $5 once | +$4.79 | $3.92 | $53.71 | 0 / 0 |
| 3 s, half depth | $7.50 once | +$6.42 | $6.27 | $76.10 | 0 / 0 |
| 3 s, half depth | $5 and one add | +$6.75 | $3.92 | $65.39 | 5 / 8 |

**Including all realized sales through cutoff** · In the same order, ordinary net was +$8.03, +$11.05 and +$10.56. In the delayed scenario, the totals were +$7.08, +$9.85 and +$9.39. Only the delayed scenario filled the last two markets and closed them before cutoff. Different price paths at arrival can change which orders fill. All six simulations ended with zero open positions, zero working orders and reconciled cash. The paired numbers above exclude both unpublished markets consistently. Live fills and simulated fills differ, so never add a simulated improvement to actual profit.

**Why add before exiting** · Using the recorded funded positions as anchors, 12 of 15 had a possible same-side add before the first sale. Two BTC markets showed strong same-side re-entry signals after the 45-second cooldown following a profitable exit. Their highest later observed held-side bids were 79¢ and 77¢. Neither reached 85¢ again. This timing check only identifies candidates. The independent replays simulated all entries and exits from public quotes.

**Limits** · The sample was chosen after seeing a winning run. No individual market met the project's stringent 95% coverage threshold for fresh decision seconds. Published settlements were incomplete and only one date was available. The 30-date holdout, positive lower bound and forward Paper checks have not passed. A confirmed winner can reverse after an add and lose the additional stake. No result here establishes that $100 can become $200 in a day.

## How to repeat the test

Use a local PolySniper15m checkout containing revision bcdd3ab and its Python environment. Run the following from the repository root, with the extracted folder as the input and a new output directory. December 17 is a partition boundary for this isolated snapshot so that December 16 is scored as development only. It does not change any ongoing study dates.

```sh
.venv/bin/python -m research.edge_study replay /path/to/2h-full.jsonl.gz \
  --study snipe-scale --holdout-start 2026-12-17 --output ./snipe-two-hour-run \
  --fixed-budget 5 --spread 0.03 --market-limit 7.50 --combined-limit 15 \
  --session-limit 20 --no-session-pause
```

The frozen file contains complete public records in the requested time range from the ongoing capture. The original capture was left running. The study report is in verified/report.json under partitions.development. The replay event log contains simulated actions only. The source trade-context ZIP stays separate.

**Forward Paper settings** · Use Paper → Strategy signals → Snipe scale-in test. This option starts off. Keep the runner and separate Paper Hypervisor off for a comparable trial. Select Snipe on BTC and ETH 15m, set a 3¢ maximum spread, and use an isolated $100 Paper account with a $20 daily limit and at least $5 per buy. Lower configured limits still bind. The test uses a $100 reference for alignment sizing, which gives the same initial $5 ceiling as the observed $200 reference on qualifying signals. No existing account settings were changed.

One add is allowed only after at least 15 seconds, with more than 30 seconds remaining, enough best-bid depth to exit the full holding for a net profit, strong index and contract momentum and no prior sale or custom exits. Its budget is half the initial filled cost, at most $2.50. A missed add gets no retry. The combined position follows the usual 85¢ and reversal rules.

The new local Snipe entry check deducts declines from today's realized peak, existing holdings and outstanding buy commitments. It can reduce or block new orders, including funded Snipe orders if that code is installed. Paper scaling is capped at $20 of daily downside and $15 combined exposure. The funded trading path retains one filled buy per asset per round. No deployment, funded order or change to active settings was made as part of this analysis.
