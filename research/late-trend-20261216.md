# Late Trend entry review, December 16 and 17, 2026

Keep the current entry rules for further Paper testing. A 90¢ minimum order limit looked promising in the requested sample and failed in the next 46 Funded rounds. A high win rate alone gave a misleading signal.

## Evidence

Used the repository's `trades_context/polysniper-context-20261216-175550-0500.zip` and the later `polysniper-context-20261217-161703-0500.zip`. The first exit history was an exact prefix of the second in both modes. Only the suffix counts as later data. This is retrospective, with the later aggregate totals already visible before evaluating the price split.

| Window | Closed rounds | Wins | Net USD | Fees included | Max drawdown | BTC net | ETH net |
|---|---:|---:|---:|---:|---:|---:|---:|
| Funded original | 187 | 140 | -1.52 | 2.51 | 8.83 | +0.34 | -1.86 |
| Funded later | 46 | 35 | +1.39 | 2.50 | 6.58 | +9.39 | -8.00 |
| Paper original | 9 | 7 | -4.20 | 0.09 | 5.42 | -2.13 | -2.08 |
| Paper later | 6 | 6 | +2.56 | 0.17 | 0.00 | +0.22 | +2.34 |

Filter orders and exits to `source == late_trend`. Use `terminal.trade_context.round_scorecard` on each window with the corresponding orders and no open holdings. Each slug had one filled buy matching total exited quantity. Combine legs by slug, order by final exit time, reset drawdown per window. The initial 208 Funded buy attempts included 21 zero fills. All nine Paper buys filled. Ledger figures include manual and external exits attributed to Late Trend. Exchange activity and rebates were not independently reconciled.

The original Funded winners earned $25.63 and losses cost $27.15. Before fees that leaves about +$0.99. Morning entries (buy created before noon Eastern) earned $2.37 versus -$3.89 later in the day. The next sample reversed that split to -$0.74 and +$2.13. All Paper entries were mornings. Settings varied and the 6,645 diagnostic samples had three gaps longer than 90 seconds. Periodic settings cannot reconstruct every decision.

## Price test and sizing

Keep only slugs whose filled buy had an order limit of at least $0.90. This uses the submitted price cap, avoiding selection on realized fill price. It assumes skipped capital stays idle, with no retries or changes to later orders.

- Original Funded retained 44 wins in 47 rounds, +$1.48. Later it retained 10 wins in 11 rounds, -$2.72. One $5.11 loss outweighed $2.39 in gains.
- Original Paper retained 3 rounds, -$5.40. Later it retained 3 rounds, +$0.52.
- Funded capital deployed changed from $171.72 across 187 rounds to $161.08 across 46. Giving each round equal weight by averaging net divided by buy gross plus buy fees, the 90¢ subset went from +0.78% to -4.37%. Original BTC averaged -2.52% despite its positive dollar result. These ratios describe actual fills and do not simulate resized orders or fee rounding.

## Next test

Use the existing `late-trend-edge` replay on fresh captures, fixing the chronological split before inspecting results. Compare the 1¢ edge and full-depth requirement with baseline separately for BTC and ETH at equal budgets under ordinary and stressed execution. Check net after fees, drawdown, skipped entries and sensitivity to the two largest improvements. Require positive holdout net and robust improvement under both scenarios before further consideration. Follow with forward Paper validation.

New exports separate the initial signal from the last pre-submit estimate. The estimate uses the chosen side's confidence minus limit and the larger of rounded entry fee or preview fee per requested contract. It assumes settlement and excludes exit fees. The scorecard's 1¢ bands are descriptive. They omit unfilled opportunities and do not apply the replay's depth requirement. Earlier archives lack these estimates. Never infer them from trade results.

## Existing capture check

The two-hour December 16 capture scored only three rounds per asset, all development data. Ordinary baseline net was -$1.4226 versus -$1.2580 with the edge filter. BTC lost an additional $0.1604 and ETH gained $0.3250. Both stressed runs made $0.3480 on one fill. A changed entry can change subsequent opportunities under shared limits. The replay reported insufficient evidence. Capture gaps and calendar warnings for January 2027 were logged. No January dates were scored.

Reproduce with a new output directory from the project root.

```sh
.venv/bin/python -m research.edge_study replay trades_context/Snipe-review-20261216-031239-ET/2h-full.jsonl.gz \
  --output "$(mktemp -d)/study" --study late-trend-edge --holdout-start 2026-12-17 \
  --market-limit 3 --combined-limit 6 --session-limit 10 --fixed-budget 2 \
  --late-start 390 --rug-exit --slow-exit
```
