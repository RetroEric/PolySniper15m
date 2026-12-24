# A small language model as a Late Trend entry filter

**Keep this experiment in offline replay.** The question is whether SmolLM2 can reject costly BTC and ETH 15-minute entries more effectively than a simple check that the contract price is rising. In the short recording tested here, it changed zero of four decisions.

## How the agent works

1. The existing Late Trend strategy chooses a side and proposes a simulated order. All three trading strategies in this study require the usual timing, confidence, spread and risk checks, enough displayed depth for the whole order and at least 1¢ modeled edge per contract after estimated fees.
2. The study waits for complete data. At the first qualifying opportunity in each round it describes three moves relative to the proposed side. For DOWN, a falling index counts as positive. Each move is positive, neutral or negative, with neutral meaning unchanged.
3. The baseline accepts the opportunity. The simple control requires the selected contract midpoint to have risen. The SmolLM2 agent looks up the model's answer for the three moves, then checks the same moves from the opposite side. Only a Yes for the proposal and a No for the opposite side allow entry. A veto lasts for the round. No strategy can change its side or size in response to the model.
4. The replay simulates immediate-or-cancel execution against later depth, applies the standard exits and records public settlements. Each strategy has its own simulated ledger and can hit its own loss limits. A no-trade comparison earns zero. This code has no worker integration, exchange signer or funded order path.

| Input | Observation available at decision time |
| --- | --- |
| Prior index trend | Change from T−60s to T−30s. Late Trend already checks the most recent 30 seconds. |
| Recent index move | Change from T−10s to T. T is the latest completed index second, one to five seconds old. All 61 closes must be present within the round. |
| Contract move | Current two-sided midpoint versus a midpoint 8 to 12 seconds earlier, using the existing Hypervisor observation. Both exchange and receipt ages for the current book must be within five seconds. |

The [model](https://huggingface.co/HuggingFaceTB/SmolLM2-135M-Instruct) is a compact general-purpose language model. The [Q4_K_M GGUF conversion](https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF) is 105,454,432 bytes. It has no financial fine-tuning in this experiment. The [prompt](mini_llm.py) contains fixed examples and the three direction labels. It never receives prices, free text from captures, account data, credentials or outcomes.

There are only 27 possible inputs. [llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/tools/completion/README.md) produced [the saved answers](smollm_votes.json) with greedy decoding and a one-token grammar. Seven patterns pass the two-sided check. Four patterns get Yes in both directions and nine get No in both directions. **Exactly two patterns differ from the simple rule.** Both have a rising contract and a negative recent index move. The prior index move is either flat or negative. This gives a precise hypothesis to test. The model never estimates a win probability or learns from replay outcomes.

## Fit for the shared Ubuntu droplet

The target from the screenshots is Ubuntu 24.04 x64, two shared AMD vCPUs, 2 GB RAM and 30 GB disk. The snapshot shows roughly 30% memory and 55% disk use. Check actual free resources before running any study beside an active worker.

| Mode | Measured on macOS arm64 with the same short recording |
| --- | --- |
| Saved answers, recommended on the droplet | 1,013-byte table, 65.37 seconds elapsed, about 115 MiB maximum RSS |
| Recompute all 27 answers and replay | 72.83 seconds elapsed, about 287 MiB maximum RSS reported by `/usr/bin/time -l` |
| Recompute answers alone | 8.50 seconds elapsed, one model process at a time, one inference thread, 256-token context, CPU only |

These are local measurements for one recording. Peak RSS measures memory per process. Concurrent processes can use more in total. Ubuntu performance and interference with a running worker are unverified. The saved table avoids a resident model, network inference and model latency at order time. Replay can still occupy a CPU core.

On a shared host, start with a single short batch at low priority, budget 512 MiB for research and leave at least 5 GiB of disk free. These are proposed operating limits. The replay CLI does not enforce a memory cap or rotate reports. Run large captures and multi-day studies on a separate research machine if headroom is tight.

## Run the experiment

From the project root, use the locked Python environment from the [development instructions](../README.md#local-account-data-and-development-checks). Use a private directory outside the checkout with finalized, compressed [edge captures](../README.md#profitability-studies). Choose New York dates before reviewing results. The end date is exclusive. The dates below reproduce the short historical check when given the same recording.

```sh
umask 077
CAPTURES="$HOME/roundline-research/captures"
START_ET=2026-12-16
END_ET=2026-12-17
RUN=$(mktemp -d)
nice -n 10 .venv/bin/python -m research.edge_study replay "$CAPTURES"/*.jsonl.gz \
  --study late-trend-smollm --output "$RUN/study" \
  --holdout-start "$START_ET" --holdout-end "$END_ET" \
  --late-start 510 --spread .03 --fixed-budget 2 \
  --market-limit 3 --combined-limit 6 --session-limit 10
.venv/bin/python -m research.edge_study summarize "$RUN/study"
```

The $2 fixed entry budget, $3 market cap, $6 combined cap and $10 session cap are simulation inputs. No terminal settings change. In `report.json`, inspect `differences_from_contract_rule` in the SmolLM2 results, then `vs_contract_momentum` in comparisons. Differences count model decisions against the simple rule on those same inputs. Realized fills can also diverge through later portfolio constraints. The `momentum_decision` events link the labels, book and reference timestamps, votes and order decision ID in `events.jsonl`.

### Optional local reproduction with real weights

The saved table needs no extra installation. To regenerate it during replay, install a CPU build of llama.cpp with `llama-completion` on PATH. The tested build was 13368, commit `7b923e60a`. The download is public and needs no token.

```sh
REV=09816acd5d99df7be770d85ea30822623dab342c
MODEL_DIR="$HOME/.cache/roundline/models/$REV"
FILE=SmolLM2-135M-Instruct-Q4_K_M.gguf
mkdir -p "$MODEL_DIR"
MODEL="$MODEL_DIR/$FILE"
if [ ! -f "$MODEL" ]; then
  curl -q --fail --location --proto '=https' --max-filesize 105454432 \
    "https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/$REV/$FILE" \
    --output "$MODEL.partial" && mv "$MODEL.partial" "$MODEL"
fi
```

Repeat the replay command with a fresh output directory and add `--smollm-model "$MODEL"`. The study verifies file size and SHA-256 before loading the GGUF. It runs offline with a minimal child environment and a 15-second timeout per pattern. A timeout, bad output, missing binary or disagreement with the pinned policy stops the run. A model change or a new prompt requires a new experiment. The manifest records the revision, model digest, prompt digest and votes.

## What the historical check showed

The December 16 recording covered about 110 minutes, 16 observed markets and four eligible settled rounds. There were 162 logged data gaps. Six of the 192 potential BTC and ETH markets on the requested New York date met the decision-window coverage requirement. Aligned depth coverage was 50%. The model and saved table produced identical reports and event logs. The three trading strategies all accepted all four candidates.

| Execution scenario | Entries filled per strategy | Simulated net per strategy, including fees | SmolLM2 improvement |
| --- | ---: | ---: | ---: |
| 1 second, full displayed depth | 3 | −$1.7084 | $0 |
| 3 seconds, half displayed depth | 2 | +$0.2300 | $0 |

The scenarios use the same opportunities. The difference in fills explains why results can change with latency. Both simulated ledgers for each trading strategy reconciled. The no-trade result was $0. This was an engineering check with insufficient evidence for a return estimate. Input SHA-256 was `d3a21606068cc2c90919fa901c029524a94672c5727343ae5c23c64569aaa798`.

For the next evaluation, freeze the policy and use previously unseen dates. Check the two disagreement patterns first. If they never occur, the model adds nothing to the simple rule on that sample. Require at least 30 scored New York dates, 95% decision-window and depth coverage, complete settlements and reconciled simulated ledgers. In both scenarios require positive net, a positive lower 95% bound on mean daily improvement versus each control, positive improvement after dropping the two best round differences, and no worse maximum drawdown or worst day. A passing result warrants independent forward Paper evaluation. It cannot authorize funded execution.
