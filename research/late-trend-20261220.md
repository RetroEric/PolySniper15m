# December 20 Late Trend review

The funded form now starts with BTC alone to reduce simultaneous exposure. The profitability hypothesis still needs forward Paper testing. The December 19–20 BTC result turns negative without its two largest wins, and five unresolved BTC positions carry $5.06 of basis. Confirm settlements against the account before using the recent results to select markets.

## Ledger observations

Source is `trades_context/polysniper-context-20261220-221606-0500.zip`, revision `c976677`. The archive includes December 12–20 ET Funded exits. The 1,286 exit legs netted −$45.08 including $67.67 in fees, with $60.03 realized drawdown. Snipe lost $39.06 over 501 closed rounds, manual trades lost $3.65 across ten and Late Trend lost $2.37 across 601. Paper ended December 18 with −$30.93 over 369 legs including $35.96 in fees and $31.63 drawdown. It supplies no independent December 19–20 test.

| Funded Late Trend by exit date ET | Wins / rounds | Net USD | Fees included | Drawdown | Mean return per round on cost |
|---|---:|---:|---:|---:|---:|
| Dec 12–18 BTC | 108 / 143 | +9.95 | 2.66 | 5.28 | −0.51% |
| Dec 12–18 ETH | 108 / 147 | −11.45 | 2.85 | 15.20 | −5.01% |
| Dec 19–20 BTC | 117 / 158 | +1.36 | 0.75 | 1.86 | +1.04% |
| Dec 19–20 ETH | 112 / 153 | −2.23 | 0.70 | 3.76 | −1.16% |

Run `terminal.trade_context.round_scorecard` with each window's exits and the full mode's orders and positions. Read `breakdowns.source_market`. Each closed Late Trend slug has one filled buy. Average each slug's summed net divided by buy gross plus buy fees to weight rounds equally. This does not simulate resizing or fee rounding. Dropping the best two later BTC rounds gives −$0.27. Dropping the worst two later ETH rounds gives +$0.56. This retrospective split follows the earlier review window. Sizing and start times varied.

Of 673 Funded Late Trend buys, 65 had zero fills and six filled partially. Seven expired holdings remain unresolved ($6.5329 basis, including two ETH holdings costing $1.4705). Six report settlement issues. Exclude them from closed results. Exchange activity and rebates were not independently verified.

Of 608 buys with fills, 375 have a pre-submit estimate. None show nonpositive edge or a break-even above limit plus rounded local fee per requested contract. Older estimates are unknown. The preview fee safeguard therefore has **no demonstrated historical savings**. The 23 closed rounds below 1¢ estimated edge all won (+$0.31 total), too few to infer safety or justify tightening that threshold.

## Paired replay

The ZIP lacks continuous executable books. Check the implementation with the separate December 16 recording.

```sh
.venv/bin/python -m research.edge_study replay trades_context/Snipe-review-20261216-031239-ET/2h-full.jsonl.gz \
  --output "$(mktemp -d)/study" --study late-trend-markets --holdout-start 2026-12-17 \
  --market-limit 3 --combined-limit 6 --session-limit 10 --fixed-budget 2 \
  --late-start 390 --rug-exit --slow-exit
```

Only six development rounds scored, with 37.5% decision window coverage and no holdout. Neither policy filled ETH. Both netted −$1.4226 ordinary (three fills) and +$0.3480 stressed (one fill). Simulated balances reconciled. Capture gaps and January 2027 calendar warnings were logged.

For a fresh test, preselect a complete future interval with at least 30 eligible ET dates using both holdout date flags. Keep the above settings fixed. Compare portfolio results with both markets and no trade. Require the existing replay gates under both execution scenarios, including positive net, a positive lower confidence bound on improvement, improvement after removing the best two differences, and no worse drawdown or worst day. Follow with forward Paper validation before considering a funded change.


## Funded setup regression check

Use an isolated browser with all requests intercepted. Seed old ETH and consent cookies and saved $10 and 5% settings. Open setup without a preset, select ETH and finite limits for attempts and duration, then close and reopen. Verify consent clears and the captured mock request after fresh consent contains only BTC-15 and Late Trend, a $2 ceiling, 1%, unlimited attempts and unlimited time (both limits null). Repeat with $1 and 0.5% remembered and confirm both smaller values survive. No request should reach a worker.
