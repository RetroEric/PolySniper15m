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

## Funded setup default, December 19

Use Late Trend alone when no schedule is saved. The December 12–18 ET ledger favors it on Funded net after fees, loss per dollar deployed and realized drawdown. Paper ranks the two differently per dollar deployed, with just 25 Late Trend rounds.

| Mode | Strategy | Closed rounds | Net | Net / deployed | Max realized drawdown |
|---|---|---:|---:|---:|---:|
| Funded | Late Trend | 290 | -$1.51 | -0.41% | $10.45 |
| Funded | Snipe | 501 | -$39.06 | -2.42% | $55.14 |
| Paper | Late Trend | 25 | -$7.54 | -14.31% | $8.75 |
| Paper | Snipe | 254 | -$23.58 | -2.58% | $27.83 |

Use only `polysniper-context-20261219-002205-0500.zip`. Pass each mode's exits, orders and positions to `terminal.trade_context.round_scorecard` and compare `breakdowns.source`. All four groups matched entry costs. Assigning slugs with any exit on December 17–18 to a later subset gives Funded Late Trend +$0.015 over 103 rounds and Snipe -$13.16 over 113. This retrospective check overlaps earlier reviews. Market windows, settings and sizing differ. Exchange activity was not independently reconciled.

For the BTC edge filter, restrict live exits to BTC-15 and inspect `breakdowns.late_trend_edge`. Of 143 Late Trend rounds, 118 lacked a usable estimate, 24 met the threshold and just one fell below it (+$0.0024). That provides little evidence for switching the filter on. Exit labels alone cannot show what holding or exiting differently would have earned. Keep the existing rug protection and leave optional tests off pending paired Paper comparisons on later rounds.

For a browser regression check, use a mock account with intercepted requests. With both agents available and no preset, verify the form submits only Late Trend with rug cash-out on, no tests, and edge, slow reversal and dynamic sizing off in a clean browser. Switch to Snipe and reopen setup. Verify Late Trend returns and consent clears. Repeat with a saved Snipe and Scalping schedule and verify only those strategies are selected.
