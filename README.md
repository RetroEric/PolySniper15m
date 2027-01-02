# PolySniper15m

PolySniper15m is a browser-based trading terminal for the Polymarket US BTC and ETH 15-minute Up/Down rounds. It includes a $100 paper account, funded automation, and a TradingView alert inbox. Late Trend (Beta) and Snipe are available in both modes. Scalping and Range Scalping are Paper only. It runs on macOS, Ubuntu, Arch Linux, and Windows x64.

PolySniper15m was formerly called Roundline. Existing installations use the same data directories, login, saved settings, environment variables, and relay configuration.

See the [operating guide and readiness assessment](OPERATIONS.md) for release checks, monitoring, incident recovery and rollback. A successful demo verifies the local worker. Funded execution still needs independent verification.

## Standalone Windows app

On Windows x64, extract the `PolySniper15m-Windows-x64` CI artifact and double-click `PolySniper15m.exe`. The executable bundles Python and the built frontend. It opens the terminal in your default browser and serves it on a local IPv4 loopback port. Start by creating a PIN or password. Keep the console running while using the terminal and press **Ctrl+C** there to stop the worker.

Double-click starts the offline demo with synthetic quotes and fills. For public market data and optional account connection, start `.\PolySniper15m.exe --live` from PowerShell. Funded automation still requires the existing explicit arming controls. Each mode has its own profile under `%LOCALAPPDATA%\Roundline` (`Desktop Demo` and `Desktop`). An explicit `--data-dir` should point to a private directory on a local NTFS volume, where first-time setup can create an atomic hard link for the login record. Windows protects the saved login and exchange key files with current-user DPAPI. Set up the login and re-enter account credentials when moving from another OS or Windows user profile. Keep the existing Windows profile directory when replacing the executable.

To build from source on Windows x64, install PowerShell 7.4+, Node.js 24, and uv. From the repository root, run:

```powershell
pwsh -File scripts/build-windows.ps1
uv run --locked --python 3.11 python scripts/smoke-desktop.py "$PWD/build/windows/output/PolySniper15m.exe"
```

The build writes `build/windows/output/PolySniper15m.exe`. The Windows CI job publishes the executable after its isolated smoke test passes. The executable is unsigned. Windows upgrades are done by stopping the app and replacing the executable. To reset a forgotten login, stop the worker and run the executable with `--set-login` and the same profile options you normally use.

## Start on macOS or Linux

Install Node.js 22.12+ or 24+, npm, and uv. Clone the repository or extract a release source archive, then run this from the project directory:

```sh
./run.sh
```

On a fresh install, the browser opens setup. Choose and confirm a 4-digit PIN for local access or a password of 12 to 256 characters. Browser setup requires no username. PolySniper15m stores a salted scrypt hash in `login.json` in the data directory. The next screen guides you through connecting Polymarket US, with an option to skip and use Paper. Existing operator logins continue to work. The browser session expires after 12 hours or when the worker restarts. Use `--set-login` and restart to replace your login. Funded automation runs in the worker and can be stopped from the Funded panel.

In **Settings → Restart worker**, confirm the restart to reload PolySniper15m. The browser waits for the worker and returns to sign-in. Restarting pauses the Paper bots and ends funded automation.

Open the project's `index.html` or visit [PolySniper15m](http://127.0.0.1:8787). The file opens the running local terminal. The first launch installs the pinned dependencies and builds the frontend. Set `--port` to use another free loopback port and open that port directly. The trading worker runs in this terminal process and continues when the browser closes. Keep the host awake and the process running while using local exit rules.

For the offline walkthrough, run `./run.sh --demo` and open [Demo](http://127.0.0.1:8786). Demo quotes and fills are synthetic and use their own database. The live-data paper account uses public Polymarket US data and starts at $100. State defaults to `~/Library/Application Support/Roundline` on macOS and `${XDG_DATA_HOME:-~/.local/share}/roundline` on Linux (XDG paths must be absolute). Use `--data-dir /absolute/path` consistently for login setup and startup to override it.

### Independent worker notifications

Run the [standalone monitor](OPERATIONS.md#independent-worker-monitor) on another always-on host to receive outage and recovery messages through an HTTPS webhook. It needs no trading credentials. It is opt-in and runs independently of the browser and worker.

### Web upgrades

Run PolySniper15m from a Git clone with `origin` set to the PolySniper15m GitHub repository. The server account needs write access to the clone's Git directory and the instance data directory, network access to GitHub, and `git`, `uv`, and `npm` on its PATH. The public HTTPS clone can fetch updates without a GitHub login. If your origin uses SSH, configure a key or agent for the server account. For a source-archive installation, launch a clone with the same `--data-dir` and credential settings to enable web upgrades.

The regular worker checks GitHub's `main` branch at startup and every 24 hours. Failed checks or downloads retry after 15 minutes. Demo skips automatic network checks. Use **Check for Updates** to check immediately. The worker downloads newer source into the clone's Git object store and pins the commit under `refs/polysniper/updates/`. This leaves the checkout and trading unchanged. You can skip that revision or request a reminder in 24 hours. Manual checks remain available.

**Start Upgrade** queues the downloaded revision and pauses new Paper and Funded entries. Existing orders can still fill. The worker continues processing exits, orders and settlements until both ledgers have no active or unresolved orders and no unexpired positions. Expired trades, including hidden ones, remain in the ledger for settlement after restart. The worker checks again before restart. There is no timeout that bypasses these checks.

**Back to trades** leaves the upgrade queued, even if you close the browser. **Upgrade progress** shows counts for each mode. If order reconciliation stalls, review the affected trades. **Cancel upgrade** removes the temporary entry pause while waiting. Once everything clears, preparation and restart proceed automatically. Sign back in and review the ledger before resuming automation.

The updater builds and tests the selected revision in a private directory under the instance's data directory. It takes a SQLite backup as `before-upgrade.sqlite` in that release directory and starts the new version with the same data directory, credential settings, and server arguments. The original checkout, login, credentials, settings, and trade ledger stay in place. The browser returns to sign-in after restart. Paper bots and funded automation start paused. Future launches through the same clone and data directory use the installed release.

If the build or backup fails, the current worker keeps running and reports the error in **Check for Updates**. The new release is recorded after the worker starts listening and completes a maintenance cycle. A damaged active release marker or an unlaunchable saved release stops startup. Keep the original Git clone and instance data directory available and follow the [recovery procedure](OPERATIONS.md#recovery-and-rollback).

### Linux installation and migration

Use Python 3.11 or newer, uv, Node.js 22.12+ or 24+, npm, CA certificates, and the system time-zone database. `run.sh` uses POSIX sh and uv's locked Python 3.11 environment. On Ubuntu, install the base tools with `sudo apt install ca-certificates tzdata curl python3 python3-venv`; on Arch, use `sudo pacman -S --needed ca-certificates tzdata curl python nodejs npm`. Install a compatible Node.js/npm and uv if not already available. Check `node --version`, `npm --version`, and `uv --version` before continuing.

Copy the source plus `uv.lock` and `package-lock.json` to the Linux host. Do not reuse macOS `.venv` or `node_modules`; these contain platform-specific binaries. Keep local data and backup directories outside the checkout. In a fresh checkout:

```sh
uv sync --locked --python 3.11
npm ci
npm run build
./run.sh
```

When updating source, run `uv sync --locked --python 3.11` and `npm ci && npm run build` before restarting. The launcher builds automatically if either `dist/index.html` or `dist/status.html` is missing. Existing Linux deployments using a custom `--data-dir` must keep that argument. To migrate state, stop the old worker, copy the complete data directory to the new host, preserve owner-only permissions, and use its path with `--data-dir`. Run only one worker against a ledger. Account connection does not arm funded automation.

For headless operation, supply **both** `ROUNDLINE_KEY_ID` and `ROUNDLINE_SECRET_KEY` in the worker environment, or connect through browser setup, which saves the key and reconnects at startup. For keys saved separately in Settings, pass `--key-id YOUR_KEY_ID` to connect automatically. Environment credentials take precedence and must match the requested key ID. Settings cannot replace environment-managed credentials. A `.env` file is not loaded automatically. For systemd, an administrator can provide a mode-600 `EnvironmentFile`; never put the secret in command arguments or the unit file. Keep the service's user, HOME, credential directory, and data directory consistent across restarts.

### Start on Linux at boot

The [systemd unit](scripts/polysniper15m.service) calls `run.sh` at boot and retries if the worker fails. Funded automation starts disarmed and Paper bots start paused.

For a one-vCPU host, run one worker per ledger and build the frontend before startup. Each open terminal stream generates a snapshot every second. Start with one tab and check CPU, memory, readiness and maintenance age under representative Paper load before relying on the host for Funded execution. The first startup after upgrading builds SQLite indexes for recent alerts and pending Late Trend settlements, which can take extra time and disk space on large ledgers.

On an existing deployment, first run `systemctl is-enabled polysniper15m.service` (or `roundline.service` for an installation using that name). Reuse the existing unit if present. Enable a disabled unit with `sudo systemctl enable <unit>` to start it at the next boot. Check `systemctl status <unit>` for the current process state.

For a new service, adapt the template's user, `HOME`, `PATH`, checkout, data directory, and optional environment file to the host. Give the service user access to the checkout and instance data, install uv on its `PATH`, and build the frontend and set the login before starting the service. For an existing instance, carry over its credential configuration and any startup arguments, including proxy settings. Stop any foreground worker using the same ledger before the service starts.

Install the adapted unit as `/etc/systemd/system/polysniper15m.service` and verify it on the host:

```sh
sudo systemd-analyze verify /etc/systemd/system/polysniper15m.service
sudo systemctl daemon-reload
sudo systemctl enable polysniper15m.service
systemctl is-enabled polysniper15m.service
```

After boot, check `systemctl is-active polysniper15m.service` and `journalctl -b -u polysniper15m.service`. On the default loopback port, `curl -i http://127.0.0.1:8787/healthz` should return HTTP 204. For remote browser access through a reverse proxy, keep the worker on loopback and use the HTTPS configuration below. Foreground startup also works on systems without systemd.

### Status & Account

Open **Status & Account** from either terminal mode. Use **Paper** or **Funded** on the dashboard to switch views. Returning to the terminal keeps that mode. Each view uses its own orders, positions, activity log and recorded exits. The market feeds and worker heartbeat are shared.

- **Paper** shows simulated equity, cash, available cash after buy reservations, bot activity and open exposure. Equity includes the estimated proceeds of selling open positions. If a position lacks an executable quote or awaits settlement, equity is unavailable. The chart uses the latest recorded Paper equity in each five-minute interval from up to seven days of local diagnostics. Missing values leave gaps. A funded connection is optional.
- **Funded** shows exchange balance and buying power, funded automation and app-managed exposure. Balance history starts when an account connects. The original `/status` link opens Funded. Use `/status?mode=paper` for Paper.

**Earnings** starts at 24 hours. Choose 1h, 4h, 12h, 24h, 3d or 7d to update the summary, breakdown and both charts. A partial range starts at the earliest available journal time. The page refreshes history every five minutes and when it detects a new exit.

- **Realized P&L** sums exits and settlements after recorded fees. Open positions, changes to Paper cash and terminal display resets do not change these results. **Max drawdown** measures the largest decline from a prior peak in cumulative realized P&L within the range, starting at zero.
- **Avg per hour** and **Avg per day** divide net earnings by elapsed journal hours or 24-hour periods, including idle time. Each average needs at least one full unit of coverage. **Last hour** and **Last 24h** are separate rolling totals, independent of the selected range. A dash means the figure is unavailable.
- **Win rate** counts profitable exits divided by all recorded exits, including flat exits. Each partial sale counts separately. With no exits the rate is unavailable. The terminal blotter can show a different rate after a reset or over a different period.
- Switch **Trend** to **Hourly** or **Daily** to see the actual totals by Eastern clock hour or calendar date. An asterisk marks a partial interval. The two repeated hours at the end of daylight saving time have different zone labels.

Use **Positions** to jump to open holdings. Mint indicates a gain and pink indicates a loss, based on the current mark minus the remaining cost basis. UP and DOWN identify the contract side. Break-even, missing marks and pending settlements stay neutral. The displayed change is an estimate. Execution prices and fees can change the final result. Unfilled orders appear in **Journal → Orders**.

Expired positions show why settlement is pending in **Positions & exits** and **Status & Account**. Paper and Funded both retry automatically. Use **Settings → Retry expired positions** to queue another settlement check in the selected mode, including for hidden positions. A round can be waiting on a final order state, a published payout, or funded account verification. In Funded mode, the account activity must match the journal's position and trade totals and verify the settlement amount before PolySniper15m closes the journal position.

Set `COINGECKO_DEMO_API_KEY` or `COINGECKO_PRO_API_KEY` in the PolySniper15m worker environment to display the Fear & Greed index on **Status & Account**. The index is informational and has no effect on entries. Set `CRYPTOPANIC_AUTH_TOKEN` and, when needed, `CRYPTOPANIC_API_PLAN` (`developer` by default, `growth`, or `enterprise`) to enable headlines. Headlines refresh every five minutes when the configured plan allows it. The published NYSE core calendar in this build covers 2026–2028. The Federal Reserve Bank holiday calendar covers 2026–2030.

### Manual desk

Open **Manual desk** beside the chart, choose UP or DOWN, then click **Buy $2 / $5 / $10** or **Sell ≈$2 / $5 / $10**. Market orders use the current book with the existing one-tick buy and two-tick sell price buffers; they cancel any unfilled remainder. A buy preset is a maximum budget including the local fee allowance. Sell presets estimate gross proceeds at the current bid (or your limit), round contracts down to the market step, and cap quantity at the manual holding. Fees, slippage, and partial fills affect actual proceeds.

Select **Limit** and enter a price in cents to place a resting order. Limits expire two seconds before the round closes. Cancel an order in the desk or the journal. Orders and positions retain the `manual_desk` source so their results can be distinguished from strategy trades. The shared ledger still allows only one position and one working order per market round in each mode: close a strategy holding before entering manually in that round. The desk sells only manual-desk holdings; other holdings retain their existing position controls.

**Auto cashout** watches the held side's executable bid at **80, 85, 90, 95, or 99¢** and submits an exit at the target or better. **Rug guard** triggers at a bid of **20¢ or lower**, using the existing two-tick sell buffer. It is a local trigger, not a guaranteed 20¢ execution price. Thin liquidity can leave a partial or unfilled exit. Exit rules attach to the next buy; use **Apply rules to manual holding** to change an existing position. Manual holdings use these selected rules rather than the strategy-wide automatic 99¢, volatility, or KNN exits. The worker must stay running; exit rules persist across restarts. A triggered exit first requests cancellation of a working limit and waits for confirmation before selling.

**Jarvis · Paper study** appears above the BTC 15m chart. During the first six minutes it watches the more likely side according to the existing Late Trend model (equal weights on the index volatility forecast and book midpoint). A candidate requires both rolling BTC index changes (15 and 40 minutes) to point the same way as that side, a fresh two-sided book with spread at most 2¢, enough at the best ask for one contract or the market minimum if larger, and at least 1¢ estimated net edge per contract. Missing lookbacks show … and block candidates. Allow about 25 minutes after startup to build 40 minutes of history with the usual initial backfill.

Net edge subtracts the ask and estimated entry fee from modeled win probability. Net room is the remaining payout per contract if the side wins after those costs. Both assume holding to settlement and no slippage. These are local research rules inspired by the saved Jarvis display. Its scoring formulas were unavailable. Agreement never overrides a failed price or liquidity check. The panel cannot place orders or change strategy eligibility. The opening window and model have no demonstrated advantage here.

The **Funded preset** sets the same 95¢ limit, 99¢ cashout and 20¢ rug guard in Funded without granting consent or submitting an order.

**Paper test preset · buy limit 95¢ → cashout 99¢** switches to Paper and sets a 95¢ buy limit, 99¢ cashout, and 20¢ rug guard. It does not submit an order: select the outcome and click a buy amount. The paper matcher conservatively requires a later offer below a resting buy limit before assuming a maker fill; touching 95¢ alone does not establish a queue fill. This exercises execution behavior, not profitability. Live-data Paper still needs market data; `--demo` uses synthetic quotes.

Funded orders require the existing account connection and funded-entry arming, plus **Enable one-click real-money orders for this desk**. The checkbox resets on reload or account-mode changes. The desk disables buy presets above either the per-buy ceiling or the smallest remaining risk budget. Each click obtains a short-lived preview and consumes its approval token once; the UI disables repeat submissions while awaiting a result and never automatically retries an order request. Login, CSRF, fresh-book validation, balance checks, per-buy and exposure limits, daily-loss limits, and unresolved-order reconciliation remain in force. No funded order is sent by selecting the Paper preset.

### Download a Codex research snapshot

Sign in on the cloud instance and choose **Journal > Codex context ZIP · Both modes** beside Export CSV. The same download is available at `/api/trade-context.zip` on that instance. No extra service, credentials or remote upload is needed. Download separately from each instance. Store the ZIP outside the checkout and review it before sharing because it contains private financial history.

Open `README.md` in the ZIP for a summary and a suggested read-only review prompt. It asks Codex to count closed rounds separately from exit legs, flag missing evidence and propose a test only when the data supports a change. Attach the ZIP to Codex or give Codex its local path. Each download is a complete snapshot. Avoid adding overlapping exports together.

- `stats.json` separates Paper and Funded results by strategy, market, side, exit reason, closing date and estimated entry hour in New York. Net P&L includes fees. Partial exits are separate observations, and realized drawdown excludes open positions.
- `round_scorecard` groups partial exits by strategy and round. Open rounds and unverified rebate credits are excluded from its return figures. Return on deployed capital uses closed rounds whose exit quantity matches the recorded entry quantity.
- Under `round_scorecard.breakdowns`, `late_trend_start` groups results by the validated start in elapsed mm:ss, falling back to the original signal. `late_trend_offer_band` groups results by the 80–90¢ test setting. A round with several filled buys counts once if the quantities reconcile, each buy has positive gross cost and distinct creation time, and all buys agree on that setting. Missing or conflicting settings stay `unknown` independently. The edge breakdown still requires one matched buy. Compare net and drawdown alongside round win rate. The headline win rate counts exit legs across strategies.
- New Paper Late Trend buys record `late_trend_hypervisor` as `full`, `cap_only` or `off`. The matching round breakdown uses the policy at entry. It cannot tell whether the main Hypervisor switch later changed. Older orders, Funded entries and conflicting settings are `unknown`.
- `late_trend_percent` groups closed rounds by the configured buy percentage recorded on filled entries, before size reductions. A 4% setting can result in a much smaller trade. Older entries, fixed-dollar simulations, unmatched quantities and conflicting percentages stay `unknown`. Avoid inferring the exact setting from a nearby diagnostic sample.
- The `late_trend_risk_cap` breakdown separates closed rounds by the 10% risk cap setting. It counts a buy with the switch on even if the original budget was already below the cap. Missing or conflicting settings are `unknown`. For capped buys, `late_trend_risk` records the smallest remaining risk budget, cap, budget before the cap and final budget after any recovery sizing.
- Late Trend buys record the last successfully checked exchange quote time in `late_trend_estimate.book_time`. Late Trend exits record the holding's rug and slow-reversal switches. Both 99¢ and rug cash-outs record the last qualifying book timestamp (`trigger_book_time`) and displayed quantity at or above the limit (`cash_out_depth`), after subtracting depth already used in Paper. Compare with `filled` to check execution. Missing fields in older records are unknown.
- Each round scorecard reports average winning and losing net dollars separately. Losses are signed. Flat rounds contribute to neither mean. Compare `nonflat_win_pct` with `break_even_win_pct` at the observed payoffs. If `loss_to_win_ratio` is 7, one average loss consumes seven average wins and break-even is 87.5%. Both measures need at least one winner and one loser. Changing size, fees or exits can change that threshold.
- `late_trend_buy_limit` groups closed rounds by the original buy limit, even if a fill was cheaper. The groups are below 80¢, 80–85¢, above 85¢ through 90¢, and above 90¢. Missing or invalid limits, multiple filled buys and unmatched quantities stay `unknown`. These groups describe recorded trades. A different filter can change both the time and price of the first qualifying offer.
- `round_scorecard.breakdowns.snipe_entry_regime` counts each closed Snipe round once under the two-minute reference regime of the earliest created buy with a fill. Later buys never supply missing context. Unmatched cost or quantity, missing or tied initial timestamps, an initial recorded non-entry stage, and missing or unrecognized regimes produce `unknown`. Compare coverage before interpreting groups.
- `paper/` and `live/` contain all retained exits, cumulative order records and outstanding positions as NDJSON. Dashboard win-rate and daily display resets do not truncate these histories.
- In order records, `submitted_at` marks the start of local submission. New Funded records include `journaled_at` after the intent is saved. When present, `send_by` is the local deadline for sending the order. If `journaled_at` reaches or exceeds `send_by`, the deadline had already passed before the venue call. Older records can lack these timestamps. Use `dispatch_block` to identify confirmed local blocks.
- `diagnostics.ndjson` covers up to seven days of worker and feed health, limits, strategy settings and schedules. New samples include the known installed revision and percentiles of the last 2,048 journal saves. The export also summarizes funded decision-to-submit latency, submit-to-acknowledgement latency and decision-time quote age from retained orders with valid timestamps.
- Account identifiers, credentials, exchange order IDs, free-form logs and the database are excluded. Price history and detailed decision logs remain separate downloads.

### Diagnostic stats log

The worker saves a diagnostic snapshot about once per minute in the local ledger, retaining seven days. It records worker and feed ages, book availability, strategy and automation state, and Paper and Funded position, order, trade, and P&L summaries. It does not contain credentials or individual order details. Sampling starts when this version of the worker starts; gaps indicate periods without a saved sample, not necessarily downtime. A failed sample is reported in the worker log and retried on the next interval.

After signing in, open [the last 24 hours of diagnostic stats](http://127.0.0.1:8787/api/stats-log) in the browser and save the JSON for development or debugging. Use `?hours=1` through `?hours=168` to select a window. The log contains financial summaries and market identifiers, so review it before sharing. Demo uses its separate database and port.

## Local account data and development checks

Keep your `--data-dir`, `ROUNDLINE_CREDENTIAL_DIR`, TLS keys, environment files, and account or research exports outside the Git checkout. This includes login hashes, API keys, ledger sidecars and lock files, webhook secrets, recorded market data, and diagnostic exports. Review `git status --short` and `git diff --cached --stat` before committing. Ignore rules cover common paths and extensions. For any custom filenames, use a directory outside the checkout.

To run the same checks as GitHub Actions:

```sh
uv sync --locked --python 3.11
npm ci
npm run build
uv run --locked --python 3.11 pytest -q
uv run --locked --python 3.11 ruff check terminal relay research tests
sh scripts/smoke-demo.sh
```

For a UI regression check, open the isolated demo in Paper mode and use a synthetic holding. Check **Positions** at phone and desktop widths. The signed amount and row accent should change together as the mark crosses cost basis, even if the contract side stays the same. Tab to **Half** and verify that price ticks preserve keyboard focus. Switch markets and use **Open market** to return to the holding.

The smoke test starts the synthetic demo on loopback port 18786 with a temporary data directory, checks liveness, feed and maintenance readiness, setup and login protection, then stops it. Pass a different free port to the script if needed.

## Access from another device

LAN access is off by default. Complete setup locally with a password before enabling LAN access. LAN requires HTTPS and a password. Anyone who signs in can operate the trading terminal, including funded controls, so use a unique strong password and only connect trusted devices on a trusted network.

1. Find the host's LAN address with `ip -4 address` on Linux or `ipconfig getifaddr en0` on macOS. Choose a private IPv4 address assigned to the active network interface. Replace `192.168.1.42` below with that address.
2. Create a self-signed certificate and private key outside the project. Keep the key private. Repeat this step if the IP changes:

   ```sh
   mkdir -p "$HOME/.roundline-tls"
   chmod 700 "$HOME/.roundline-tls"
   openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 365 \
     -keyout "$HOME/.roundline-tls/lan-key.pem" -out "$HOME/.roundline-tls/lan-cert.pem" \
     -subj '/CN=PolySniper15m LAN' -addext 'subjectAltName=IP:192.168.1.42'
   chmod 600 "$HOME/.roundline-tls/lan-key.pem"
   ```

3. Stop the existing worker, then start it with the address and certificate. Stopping or restarting ends funded automation and pauses paper bots; active positions and their exit requirements still need attention.

   ```sh
   ./run.sh --lan 192.168.1.42 --tls-cert "$HOME/.roundline-tls/lan-cert.pem" --tls-key "$HOME/.roundline-tls/lan-key.pem"
   ```

4. On a device on the same network open the exact URL printed at startup, for example `https://192.168.1.42:8787`, and sign in. This mode binds only the selected LAN address, so the loopback URL is unavailable. A self-signed certificate produces a browser warning. Verify the certificate fingerprint through a trusted channel before accepting it; a warning accepted without verification can hide an impersonator. Some managed devices refuse self-signed certificates. The host firewall must allow incoming connections to the Python server, and guest Wi-Fi isolation may prevent connections. Use `--port` if needed.

To disable LAN access, stop the process with Control-C and start `./run.sh` normally. Remove any router forwarding configured below. Network addresses may change; reserve the host's address in the router if you need a stable URL.

### Access from outside your network

Do not forward the LAN self-signed port directly to the internet. A safer approach is a private VPN. If you choose router port forwarding, use a public DNS name and a publicly trusted HTTPS reverse proxy, and keep the PolySniper15m worker bound to loopback. This exposes a real-money trading control surface to internet login attempts; the login has a basic delay but no two-factor authentication or account lockout.

For example, install Caddy on the host and point `terminal.example.com` to your home's public IP. Reserve the host's LAN IP in the router, then forward external TCP ports 80 and 443 to that host on the same ports. Permit Caddy through the host firewall. Your ISP must provide a reachable public IP; carrier-grade NAT, double NAT, or blocked ports can prevent this. Start PolySniper15m with:

```sh
ROUNDLINE_TRUSTED_HOST=terminal.example.com ROUNDLINE_TRUSTED_ORIGIN=https://terminal.example.com ./run.sh
```

Use this Caddyfile, replacing the domain, and start Caddy with `caddy run --config /path/to/Caddyfile`:

```caddyfile
terminal.example.com {
    reverse_proxy 127.0.0.1:8787
}
```

Caddy must be able to obtain and renew its certificate; its default proxy preserves the public Host header needed by PolySniper15m. Open `https://terminal.example.com` from a device on cellular data to test from outside. Router interfaces differ, so consult your router's port-forwarding instructions. If the public IP changes, update DNS or use dynamic DNS. To turn this off, remove both forwarding rules, stop Caddy and PolySniper15m, and restart PolySniper15m normally. Do not use this setup without a valid HTTPS certificate.

## Trade workflow

1. Choose **BTC 15m** or **ETH 15m** to see its official price to beat and order book. Enable a Paper bot or configure a funded automation session to enter trades.
2. In **Positions & exits**, choose **Half** or **Cash-out** to review an immediate sale, or **Limit** to review a resting sale. The review shows estimated fills, fees, quantity, and the minimum price. Confirm to submit. **Orders** shows working orders, partial fills, and cancellations. **Blotter** shows filled exits and settlements.
3. To update an open position, set its stop price, take-profit price, trailing gap, or time before close in **Positions & exits**. Empty fields disable their rule. A trigger sends a bounded IOC sell for the remaining position. If a local limit is working, the bot requests its cancellation and waits for its final state before submitting the exit.

Existing holdings in retired 5-minute and hourly rounds remain in **Positions & exits** until sold or settled. Working entry limits from retired markets or strategies, including manual buy limits, are canceled when PolySniper15m can verify the order.

PolySniper15m attempts to cash out managed Paper and Funded positions at a fresh bid of **99¢ or higher**. Late Trend also arms a cash-out at **95¢**. It waits while the reference is favorable by more than $150 for BTC or $6 for ETH versus the price to beat and its last 10-second move favors the held side. The reference must be no more than five seconds old. If momentum weakens before 99¢, or the round has ten seconds left, the bot sells at the available market bid using an immediate-or-cancel order with a limit up to two ticks below the bid. A failed sale remains triggered for retry at a fresh bid. Other configured exits remain active. The 99¢ sale uses a **99¢ minimum before fees**, rounded up to the market tick. [Polymarket US order types](https://docs.polymarket.us/api-reference/orders/overview#time-in-force)

After a partial Late Trend cash-out, both modes can retry the remaining holding as soon as one second after local submission. The previous order must have expired or been canceled, and a newer book must show a qualifying bid. Paper excludes depth already consumed. Funded checks the account and open orders again before each attempt. A zero fill keeps the usual five-second delay. Another bid or fill is never guaranteed.

### Volatility cash-out

In **Paper → Positions & exits → Paper volatility cash-out**, check **Enable paper volatility cash-out** and save. The supervisor covers existing and future PolySniper15m-managed BTC and ETH positions in the 15-minute markets and any remaining 5-minute holdings. Paper settings save across worker restarts. Paper and Funded start off independently.

These are starting values for paper testing. Set each value in the volatility cash-out panel.

| Setting | Default | What it measures |
| --- | --- | --- |
| Short window | 10 seconds | Realized volatility from completed one-second BTC or ETH reference closes |
| Baseline window | 120 seconds | Realized volatility over the preceding window, ending where the short window starts |
| Spike multiplier | 3× | Short-window volatility divided by baseline volatility |
| Adverse move | 8 basis points (0.08%) | Minimum price drop for Up or rise for Down over the short window |
| Confirmations | 2 | Consecutive completed observations that meet both thresholds |

Volatility is the root mean square of one-second log returns. The short window requires consecutive closes. The baseline requires at least 80% of its one-second returns and nonzero variance. Each confirmation also requires that its latest one-second move be adverse by at least the move threshold divided by the short-window length. Repeat polls of the same candle do not add confirmations. Confirmations begin after monitoring starts and after the position opens. Reference data must be less than five seconds old when the order is sent.

The 99¢ cash-out, configured full exits, and Late Trend rug cash-out keep priority. The volatility exit takes precedence over a slow-reversal exit when both can act. A working order for the round blocks a new volatility order. The supervisor requests the entire remaining position in the market's size increments when there is fresh bid depth at the sell limit of at least the market minimum. The IOC limit is at most two ticks below the displayed bid used to draft the sale, subject to the market tick. Paper uses available bid levels and the existing fee and depth accounting. After a partial fill, any retry needs a new executable book and a qualifying signal. Funded orders with uncertain outcomes must reconcile before another exit can use the same holdings.

In **Funded → Positions & exits**, enabling the supervisor requires a verified account, armed funded entries, and explicit confirmation. It uses the signed holdings and working-order checks on every attempt. Pausing entries blocks this supervisor. The funded setting resets to off on worker restart. The positions panel shows monitoring, triggered, blocked, or awaiting reconciliation. **Orders** records the spike ratio, adverse move, confirmations, bid, requested and filled quantity, and final order state. **Activity** records triggers, blocks, and reconciliation outcomes, and the **Blotter** shows realized P&L after fees.

### Daily and rolling loss limits

Select **Paper** or **Funded**, then open **Settings → Connections & limits**. Enter a positive **Daily ceiling** and choose **Save limits**. Each mode defaults to $10 and saves its own settings across restarts. The limit applies to manual and automated buys in that mode. The worker blocks new buys when the current Eastern-time day's realized P&L plus losses on open positions reaches the limit. Exits stay available.

Leave **Optional daily cap** blank to keep the fixed dollar limit. Deposits and withdrawals can change the Late Trend buy size in this mode. They never count as trade P&L or reset the loss history.

With a percentage enabled, the smaller of the dollar ceiling and the percentage limit applies, rounded down to cents.

- The worker uses the lowest Paper cash or Funded USD buying power observed while enabled that Eastern day. This is a conservative spending measure. [Polymarket US reports buying power separately from the cash balance](https://docs.polymarket.us/api-reference/account/get-account-balances). A trade, reservation or withdrawal can lower buying power. The worker does not infer transfers from balance changes.
- A lower reading also caps the balance used for Late Trend percentage sizing. Deposits, released funds, profits, restarts and display resets cannot increase that reference until the next ET day. A zero reading can block buys for the rest of the day. Keep the dollar ceiling in place to limit any next-day increase.
- Funded needs a current-day balance after restart or midnight. Until then, new buys are blocked. The worker checks buying power before sizing automated entries and rechecks the latest local limits before signing. Changes at the venue can take time to appear. Use **Refresh funded balance** after a transfer.
- Example with $100, a $10 ceiling and a 3% daily cap. The limit starts at $3. If buying power drops to $60, it falls to $1.80. With $1 already lost from the day's realized peak, at most $0.80 remains before open costs and reservations. A deposit back to $100 leaves that $0.80 unchanged for the day. With the percentage enabled, reaching the full limit in realized drawdown also stops Funded automation.

For API clients, `POST /api/daily-loss-limit` takes `mode`, `amount` (dollars) and optionally `percent` (0.01 through 100). Omit `percent` to preserve it or send `null` to disable it. In the selected mode's stats, `daily_loss_ceiling` is the saved dollar ceiling and `daily_loss_limit` is the effective limit. A configured `daily_loss_percent` with a missing `daily_loss_base` means the worker is waiting for buying power.

The **daily risk remaining** calculation also accounts for what a new buy could cost. The worker subtracts the decline from today’s highest realized net P&L (starting at zero), the cost of all open positions, and the unfilled portion of pending buys including a fee reserve. For example, a $10 limit with $3 of drawdown and $6.53 in open and reserved costs leaves $0.47. A buy must fit in full after sizing and contract rounding. The display rounds down to cents. Other limits can reduce the permitted size further. Resetting displayed P&L leaves the calculation intact. At midnight ET, realized drawdown resets. Open costs and pending buys still count.

Daily and rolling drawdowns use exit time. If reconciliation adds an earlier settlement, the worker recalculates the peak with that settlement in its original place. Exits with the same timestamp keep their journal order. The blotter and display resets still follow the order in which the worker recorded the exits.

**Rolling 24h limit** and **Rolling 72h limit** are separate optional dollar amounts. Both start off. Set either or both in the same form and choose **Save limits**. Clear a field to disable that window. Settings shows both drawdowns even when the limits are off. Strategy signals and Settings identify the smallest remaining budget across the daily and enabled rolling limits.

- Each rolling window measures the current decline from the highest cumulative realized P&L after fees in the last 24 or 72 elapsed hours, starting at zero. The worker uses exit timestamps, including partial exits and settlements, and excludes exits exactly at the cutoff. Only recorded history counts. The calculation includes prior exits immediately when enabled and survives midnight ET, restarts and display resets.
- Every budget reserves the same open costs and pending buys once. For example, with $8 of daily risk left, a $6 rolling cap, $3.50 of rolling drawdown and $1 already open, a new buy can cost at most $1.50 including fees. These are account-wide limits across markets and strategies within the selected mode.
- When realized drawdown reaches an enabled rolling limit, Funded automation stops and requires a new session after risk becomes available. Open or pending costs alone can temporarily block buys without ending the session. Paper can resume automatically as exits age out or risk is released. Existing exit rules continue to apply. These limits can skip profitable trades and cannot establish an edge.
- The same API accepts optional `rolling_24h` and `rolling_72h` amounts in dollars. Omitted fields retain their values. Send `null` to clear one. Stats expose each window's `drawdown`, `limit` and `remaining` under `rolling_risk`. Use `risk_remaining` and `risk_window` for the tightest budget. `daily_risk_remaining` still describes only the daily budget.

The worker checks the proposed cost again before signing a funded buy. If a working limit buy exceeds any risk budget, per-buy ceiling, exposure cap or funded allocation, Paper cancels the remainder before matching and Funded requests cancellation during maintenance. Filled costs count toward the original order’s per-buy ceiling. Funded reservations remain until reconciliation confirms the outcome. A fill can arrive during cancellation, so the limit cannot guarantee a maximum loss.

In **Paper**, choose **Edit paper equity** next to the blotter tabs. Enter a dollar amount and choose **Save equity**. PolySniper15m adjusts paper cash using current open-position marks and records the change in Activity. Trade P&L continues to come from fills and settlements.

The paper bot switches start paused. Scalping and Range Scalping use up to $3 per paper order. Each strategy is limited to one attempt per round unless the Paper hypervisor allows a follow-up entry. Scalping combines five- and fifteen-second reference momentum with three recent order book midpoints. Range Scalping watches for a contract-price bounce while the reference price chops around the round threshold. These are experimental signals. The $1,000 and $100,000 milestones track progress from the account start. The app sizes trades from its risk limits.

Set **Maximum spread** in **Paper → Strategy signals** to allow a bid–ask spread of 1¢ to 5¢ per contract. New Paper accounts start at 3¢. Changes save independently of the strategy switches and persist across restarts.

Expand **Snipe tests** or **Late Trend rules** in the same panel to review Paper options. The summaries list enabled settings even when collapsed. Expanding or collapsing a group leaves the trading settings unchanged.

Paper Scalping requires the estimated net gain at the target to cover a loss at one tick below the hard stop, including estimated sell fees on both outcomes. Losses can exceed that estimate. A working Scalping bid is canceled if five-second index momentum turns against the trade. The simulator waits for a fresh five-second reading before filling the bid.

- Scalping bids **85–97¢** when the reference price moves in the same direction over 5 and 15 seconds and recent contract midpoints confirm the move. Each maker-only limit expires after at most 12 seconds. The bot checks displayed bid liquidity, the Paper spread limit and at least 60 seconds before round close. An entry must offer at least 1¢ of estimated net upside per contract under conservative fee assumptions.
- Scalping targets **98¢** for entries through 95¢ and **99¢** for entries from 96¢ up. Its timed exit can trigger 25 seconds before close.
- Range Scalping places an eight-second maker bid at **25–45¢** when the reference price has crossed the round threshold within a choppy 30-second window and the chosen contract has bounced from near its recent low. It needs more than 90 seconds before round close. It targets one tick below the prior 30-second contract midpoint median, capped at **55¢**, and requires at least **8¢** of gross upside. It attempts to exit after 45 seconds in the position or 40 seconds before round close, whichever comes first.
- Scalping and Range Scalping use the profit target as the minimum sell price for a take-profit IOC. A regular stop is 5¢ below the entry limit and requires at least eight seconds after the first observed fill and at least three seconds of adverse bid quotes. A further 4¢ drop below the stop can trigger immediately.

### Loss recovery sizing

**Paper → Strategy signals → Loss recovery sizing** is off by default. The Paper choice persists. Funded requires a separate selection under **Set up funded automation → Experimental features** each session. This option applies to all selected bots. Manual orders keep their usual sizes.

- The first buy uses half the eligible budget, rounded down to cents. A $3 cap starts at $1.50. Each realized loss increases the amount to recover. The next eligible buy aims to earn the base trade’s modeled profit plus the outstanding amount, up to the normal cap. The calculation uses the buy limit, contract increments, estimated fees and the strategy’s target price (99¢ for Late Trend). It leaves exit rules unchanged.
- For example, losses of 5¢ and 9¢ raise the deficit to 14¢. A net gain of 6¢ leaves 8¢. Another 8¢ clears it and the next entry returns to half budget. A larger gain creates no credit against future losses.
- Paper and Funded track each strategy and market separately. Only positions opened with this option count. Partial sales and settlement are combined into one net result after fees, even if recovery has since been switched off. Rejected and unfilled orders contribute nothing. The balance survives midnight, display resets and restarts. Turning the option back on resumes that balance.
- The bot waits for previous recovery orders in that strategy and market to reconcile and the holding to close. It allows one filled entry per round, with no scale-in or re-entry. Snipe’s separate daily recovery, runner and scale-in options cannot be combined with this setting.
- **Strategy signals** shows the outstanding amount for the selected market. **Orders** shows the budget, cap, deficit at entry and estimated gain for a full fill at the target. **Download trade context** includes the plan under `loss_recovery`.

A losing streak can reach the cap on the first loss. Confidence sizing, off-hours, Hypervisor allowances, market minimums, liquidity, buying power, exposure and daily limits can reduce or block the next order. A win may cover only part of a loss. Recovery is not guaranteed and larger entries can increase losses.

### Snipe

Enable **Snipe** in **Paper → Strategy signals**, or select it in **Funded → Set up funded automation** when starting a funded session. Snipe starts paused and supports BTC and ETH 15-minute rounds.

In **Funded → Set up funded automation → Experimental features**, select a strategy to see its tests. Late Trend alone preselects momentum and the 80–90¢ offer test each time you open setup. Other tests start off. The session summary shows active choices. Paper settings remain independent. Funded tests can submit real orders once armed. No improvement in returns has been established.

- Choose at most one of recovery sizing, runner and scale-in. The trend and after-fee filters can accompany any of them. Recovery uses only that account’s same-asset Snipe results. Runner caps the initial buy at $5. Scale-in permits one add in the original session within the combined buy budget. Each attempt counts toward the session limit. All account, exposure, spread and daily limits still apply.
- Late Trend offers a momentum test, an 80–90¢ offer test and a partial hedge. Runner and hedge exit rules stay attached to the original position.
- Funded KNN uses separate observation history and only evaluates positions opened by the current session while it remains active. It needs 12 matching settled rounds before it can signal.

- Snipe checks for entry from **20 seconds after the round opens** until the final 10 seconds. A fresh bid–ask midpoint of **65% or higher** on either side qualifies immediately for price, liquidity and risk checks. Paper and Funded require a positive price to beat for new Snipe buys because reversal protection depends on it. Routine quote checks stay out of Activity.
- **Range check for every Paper and Funded Snipe buy**, including adds and retries. Snipe needs 121 consecutive one-second index closes ending no more than five seconds ago. The two minutes can span the round open. Missing, invalid or future-dated data delays entry. When absolute net movement is at most 25% of total absolute movement, the market is ranging. UP requires the price to beat below the mean by more than one population standard deviation. DOWN requires it above the mean by more than that amount. A flat index exactly at the target blocks both sides. Trends and transitions skip the distance test. A later quote can qualify in the same round. The check never prevents an exit.
  - The window and distance are heuristics. The rule can skip winners or delay a buy into a worse price. New order exports include the last successful range check under `snipe_range` with the window end, regime, efficiency, mean, deviation and price to beat. Older exports lack those fields.
- Snipe buys with an immediate-or-cancel order capped at the current offer and targets **85¢**. A qualifying offer must leave at least **5¢ of estimated profit per contract after fees** at that target. An entry near 65¢ has about 20¢ of upside before fees. Standard Paper uses up to $3 and Funded uses the session budget. Both modes can try one more entry on a fresh signal in the same open round after a canceled or expired order with zero fills. Funded rechecks the quote after any request throttling, immediately before signing. A cheaper offer still needs a qualifying midpoint, spread and minimum executable depth. A locally blocked attempt counts toward the session limit. New trade-context exports use `dispatch_block` to identify missed deadlines, rate limits, Snipe quote failures and other local checks.
- Snipe reduces its budget to fit the smallest remaining risk budget and skips a reduced order below one contract. **Snipe risk budget remaining** appears separately when the scale-in test imposes a tighter cap. Funded Snipe rechecks that cap before signing and counts the pending buy once.
- **Snipe recovery sizing** is optional in both modes. It starts off. With a $3 ceiling it starts at $1.50. It tracks each asset’s decline from its highest realized Snipe P&L since midnight New York time, starting at zero. This includes earlier Snipe trades that day and partial exits after fees. A gain reduces the deficit. Unrelated strategies and the display reset have no effect.
  - The next entry aims to earn the half-budget target profit plus the deficit at 85¢. The calculation allows for rounded fees and contract steps. Sizing stops at the normal budget, including any lower risk allowance. A capped win may cover only part of a loss. A losing streak can increase drawdown. Cash, exposure and daily checks still apply.
  - New entries use a bid stop 5¢ below the quoted ask, rounded up to the tick. The estimated net target gain must be at least 1.5 times the modeled loss on a sale two ticks below that stop. This would break even at 40% wins **only** for uniform outcomes at exactly that ratio. Actual sizes vary. Gaps, partial fills, reversals and missed stops can cause much larger losses, up to the entire position cost.
  - The stop stays with the position when the test is switched off. Runner and scale-in tests are mutually exclusive with recovery. The Paper Hypervisor may further limit entry but cannot add to or reopen a recovery trade. Paper order exports include the sizing inputs and modeled results under `snipe_recovery`.
- **Snipe after-fee filter** starts off under **Paper → Strategy signals**. It checks every BTC and ETH Snipe buy, including adds. The remaining offers at or below the limit must cover the full order. The estimated settlement value must exceed the average purchase price plus rounded entry fees by at least 1¢ per contract. Funded Snipe uses the higher of the local fee estimate and the venue preview fee. Snipe can retry the check on a later quote. The Paper switch persists across restarts.
  - The estimate gives equal weight to the book midpoint and the Late Trend index model, which uses distance to the target, time left and recent volatility. A missing target, stale index or insufficient price history blocks entry. The model can be wrong. The chance of winning at settlement differs from the chance of reaching the 85¢ target. The existing 5¢ net target check still applies. Filtered Paper buys include the probability, fee-inclusive break-even and difference under `snipe_edge` in the trade export.
- **Snipe trend filter** is off by default. Enable it under **Paper → Strategy signals** to require a 30-second index trend in the trade direction for BTC and ETH buys, including adds. The filter requires 31 consecutive in-round one-second closes, the latest at most five seconds old and strictly on the chosen side of the price to beat. Absolute net movement must be at least 55% of total absolute movement, with flat windows rejected. This can delay or skip winners as well as losers. The filter leaves sizing and exits unchanged.
  - To isolate the effect, leave runner and scale-in off and replay the same period with `--study snipe-chop`. Compare net after fees and maximum drawdown against baseline across all scored rounds. Paper orders in the trade-context export carry `snipe_trend` for new Snipe buys. Older orders lack this field.
- **Snipe scale-in test** starts off. In **Paper → Strategy signals**, enable it and Snipe to try up to $5 initially and one additional buy in the same direction per asset and round. The add is capped at half the first fill's cost including fees, up to $2.50. The 85¢ target and reversal exits apply to the combined position. A missed add cannot retry. Any sale, closed position or custom exit rules block adding. Funded automation permits the add only when scale-in is explicitly selected.
  - Both buys require aligned Hypervisor prices, at most 3¢ spread and more than 30 seconds left. After 15 seconds in the position, the best bid must cover the full holding at a profit after fees. Adding requires an index lead of at least 3 basis points, index movement of at least 0.1 basis points per second in the same direction and a rising held-side contract price.
  - The test caps daily Snipe risk at $20 and respects lower configured limits. The two assets share Paper's $15 exposure limit. The sizing reference defaults to $100 for this test. A smaller Paper reference still applies. Enabling the separate Paper Hypervisor also applies its own sizing and stop. Leave it off to match the scale-in replay. The runner and scale-in tests are mutually exclusive.
- **Snipe runner test** is off by default and applies to new positions in the selected mode. It raises the Paper Snipe ceiling to $5 within the configured limits. On the first sale at the standard 85¢ target, if the Hypervisor entry check accepts the direction and there is enough bid depth, Snipe tries to sell enough to recover the full entry cost after fees. Only when actual net proceeds cover that cost does it move the remaining target to 99¢. A shortfall keeps the ordinary target. A prior sale, custom exit settings or too little size for a separate remainder skips the test. Reversals and other risk exits remain active. The remaining contracts can settle at zero.
- A brief dip leaves the strategy holding. Snipe uses a **35¢ minimum** for a confirmed reversal after 10 consecutive one-second index readings on the losing side of the price to beat and a held-side midpoint below 50¢. A fast reversal uses a **50¢ minimum** after three losing readings, a 10¢ drop in the held bid from average entry, and a 10-second adverse index move of at least 5 basis points and five times the prior median one-second move.
- By default in Paper and always in Funded, either reversal targets half, rounded down to the quantity step. If two valid lots are impossible, the bot attempts a full exit. Partial fills count toward the same half. After a partial fill on a full reversal exit, Snipe can retry the remaining tradable quantity when the reversal still qualifies, even if only one valid lot remains. After completing the trim, Snipe can sell the remainder at its own estimated breakeven (remaining basis plus estimated sale fee). The first sale’s loss stays realized.
- If the held bid falls another 3¢ from the first fill or reaches 35¢ sooner, a fresh fast or ten-reading adverse index confirmation triggers a sale of the remainder with a 35¢ limit. A flat bid does not trigger this exit. Below 35¢ this rule cannot sell.
- Funded reversals and continued-decline sells recheck the signal, bid depth, size and original dispatch deadline immediately before signing. If the signal expires during account checks or the worker confirms a local deadline block, it can evaluate a fresh sale after the old deadline and at least one second after drafting. It verifies the account again. Exchange cooldowns, uncertain outcomes and sent orders keep their usual safeguards. A new evaluation does not guarantee a fill.
- Sell limits round up to the market tick. The bot can retry a partial fill when the remaining size, signal, and bid depth still qualify. Any position still open at the end of its round goes through settlement. Independently enabled risk controls and position exit rules can also close a Snipe position.

### Late Trend (Beta)

Late Trend skips any buy whose proposed cost including fees exceeds the smallest remaining risk budget. Paper and Funded each enforce their own limit. This check also applies during Paper replay, so replay results can differ from earlier versions.

**Late Trend loss pause** is an optional test in **Paper → Strategy signals → Late Trend rules** and **Funded → Experimental features**. It starts off. Paper saves the choice and each Funded session starts fresh. The worker checks the selected account's history even if the loss predates activation. BTC and ETH are independent.

Before a Late Trend buy, the worker looks for a closed Late Trend position on that asset with negative total P&L after fees. It sums all exit legs and ignores open holdings. If the final exit timestamp falls between the previous 15-minute interval's start and now, the worker skips the buy. For example, a BTC loss at 10:14 blocks further BTC buys through 10:29:59. A loss recorded at 10:15 counts through 10:44:59. A delayed result can only block buys once known. Sells and other strategies continue.

**Late Trend 10% risk cap** is an optional per-buy sizing test. Enable it in **Paper → Strategy signals → Late Trend rules**. Paper remembers the setting. Funded starts with it off in each new session under **Experimental features**. With $100 in buying power and $10 of daily risk left, a 4% Late Trend size starts at $4. This switch limits that buy to $1 including fees. If the daily limit is $3 and none has been used, the switch limits the buy to $0.30. Other sizing rules can reduce it further.

- Each BTC or ETH buy can use at most 10% of the smallest remaining risk budget, rounded down to cents. With $6.57 remaining, the next buy can reserve up to $0.65 including fees. Drawdown, open positions and working buys across strategies all reduce the amount available.
- The cap applies after confidence, off-hours and Hypervisor sizing and before loss recovery. If another rule sets a lower budget, that budget applies. Orders below the market minimum are skipped. Funded rechecks the cap before signing without counting the pending buy twice. The cap applies to each buy separately, including Paper follow-ups. Several buys can use more than 10% in total.
- **Strategy signals** shows the current cap. **Orders** shows the budget and cap at entry. Smaller trades can reduce gains and losses. A smaller order can also qualify when the original size would have been skipped. The 10% fraction is experimental.

In **Paper → Strategy signals**, save the **Late Trend size** and enable **Late Trend**. New Paper accounts start at **5% of available paper cash** after working buy reservations. In **Funded → Set up funded automation**, select **Late Trend** to set a percentage of freshly checked USD buying power for that session. The session's dollar maximum, the app's per-buy and exposure caps, and the daily loss limit apply in their respective modes. When buying power or exposure headroom falls below the sized order's cost including the fee reserve, the strategy skips the entry and can retry while the signal still qualifies.

- For **15-minute rounds**, set **Late Trend start** in Paper Strategy signals or during funded setup. Manual timing defaults to **08:00 elapsed** and accepts **00:00 through 11:49**. Select **Auto-adjust start** to use **06:30 elapsed** by default and learn starts from **05:00 to 11:00**, in 30-second steps. Paper and Funded remember their own settings. The entry window closes at **3:00 remaining**. With the default start and uninterrupted confirmation, the earliest entry is **08:10 elapsed**.
- Auto picks one start per BTC or ETH round using momentum, volatility, distance to the price to beat, and equity-market session timing. It learns from simulated entries at observed quotes with estimated fees and exchange settlement outcomes. These simulations use the baseline forecast and confirmation streak regardless of the Paper and Funded momentum switches. A new installation starts collecting observations as rounds run. Auto uses **06:30** when the current inputs or comparable settled rounds are insufficient, or when the alternatives show insufficient improvement over the default.
- The same side needs an aligned index trend and an estimated win chance **above the threshold at each sample for 10 continuous seconds**. The threshold is **80%** with **5:00 or more** remaining and falls linearly to **77.5% at 4:00** and **75% at the 3:00 cutoff**. A break in trend alignment, a reading at or below its threshold, or a gap of more than three seconds between valid readings restarts the count. An offer of **98¢ or less** can qualify when the estimate also exceeds the offer plus estimated fees. PolySniper15m rechecks the current threshold, trend, quote freshness, and offer plus estimated fees at submission. Funded requires positive estimated settlement edge using the greater of the rounded local entry fee and the venue preview fee, even with the optional BTC 1¢ filter off. This estimate excludes exit costs and cannot guarantee a profit.
- When several new one-second index closes arrive together, the worker checks each in time order against the book and threshold at receipt. A brief break in trend, confidence or required momentum restarts confirmation at receipt. The batch cannot add extra seconds to the streak. A future-dated index close interrupts confirmation.
- Paper rechecks the signal, streak, spread, executable depth and applicable fee and edge checks after saving the order, just before matching. Funded repeats those checks after waiting for the venue rate limit, immediately before signing. Both keep the original buy limit. When displayed depth covers only part of the order, the estimate uses the higher cost per contract from the full order and the visible partial size, including cent-rounded local fees. Actual fills can differ.
- Funded uses the latest received buying power and, when enabled, the current confidence to recalculate the session budget. If the order no longer fits or its deadline passes, the worker rejects it locally before signing. Higher buying power never increases the approved size. After a confirmed zero-fill cancellation or expiry, the one permitted Late Trend retry needs a newer exchange quote than the one checked at dispatch.
- Late Trend buys Up when the fresh 30-second index regime is upward and the index is above the round threshold. It buys Down when the regime is downward and the index is below the threshold. It uses a price-limited immediate-or-cancel buy at the current offer. [Polymarket US order types](https://docs.polymarket.us/api-reference/orders/overview#time-in-force)
- Paper and funded Late Trend positions use the automatic 99¢ cash-out and distance exception described above. Execution depends on an available bid and is not guaranteed.
- Positions still open at the close use the published payout. A losing contract can settle at zero.
- **Rug cash-out** applies to new Late Trend positions. It starts on for new Paper accounts and Funded setup. You can turn it off in either mode. It needs three consecutive index readings on the losing side of the threshold, an adverse 10-second move of at least 0.05% of the threshold and five times the prior median one-second move, and a fresh held-side bid at least 10¢ below entry. The position keeps its setting and any confirmed trigger across restarts.
- A rug cash-out requests the remaining tradable holding with an IOC limit up to two ticks below the best available bid at drafting. Paper excludes previously consumed depth. Both modes recheck for an executable bid at or above that limit before matching or signing. The exchange quote and its local observation must each be less than five seconds old. A retry requires a newer exchange update and no unresolved order for that holding. Funded verifies holdings and open orders again. Waiting for new depth can delay an exit.
- Paper honors Late Trend exit deadlines after saving the order. If a deadline passes during that write, the order is canceled without a fill.

The optional **Late Trend slow-reversal exit** starts on for new Paper accounts and Funded setup. Each mode controls it separately for new BTC/ETH 15-minute Late Trend positions. The position retains the setting after the funded session stops or the worker restarts. After ten consecutive one-second reference readings strictly on the losing side, it can sell the full remaining position in market size increments when a fresh bid is at least 10¢ below entry and sufficient unconsumed depth is available at 20¢ or higher. The bounded IOC retries only the unfilled part of its original target while conditions still hold. Funded orders must reconcile before any retry or other exit for that position. The full rug cash-out takes priority.

Before signing a funded slow-reversal exit, the worker rechecks the signal, remaining quantity and bid depth. It must send before the latest reference reading is two seconds old and before the book or its observation is five seconds old. New data cannot extend a journaled deadline. If the signal expires locally, the worker can evaluate a fresh sale after the old deadline and at least one second after drafting. Each new attempt requires another account check.

The worker checks unexpired Funded positions before looking up expired settlements. If the exchange confirms a slow-reversal sale expired or was canceled with contracts still unsold, the worker can make one early retry on a newer qualifying book at least one second after submission. A second miss returns to the usual five-second delay. A working or uncertain sale blocks resubmission. The 20¢ floor and full remaining depth requirement still apply. A faster sale can lock in a loss before a rebound.

Adjust **Late Trend dynamic sizing** under **Paper → Strategy signals** on BTC 15m or ETH 15m. For eligible entries, the budget starts near 50% just above the current confidence threshold and increases linearly to 100% at 95%. With 4:00 remaining and 90% confidence, a $10 base budget becomes $8.57 before contract rounding. The base budget reflects the balance percentage and per-buy ceiling. A size below the market minimum is skipped. The Paper Hypervisor can allow follow-up entries within its round budget. Paper orders record the entry confidence and both budgets. Dynamic sizing starts on for new Paper accounts and Funded setup.

#### BTC 15m entry check

Select **Paper → BTC 15m**. Under **Strategy signals**, the entry check shows the estimated win chance, current offer, break-even chance including simulated taker fees, and fillable size at that price. The index estimate uses distance from the official price to beat, time left, and the highest available volatility measured over 15 seconds, one minute, and five minutes. With Paper momentum enabled, the BTC forecast weights the quote midpoint at 75% and the projection at 25%. Turning momentum off gives each 50% weight. The model is experimental.

Enable **Require at least 1¢ of estimated edge** to apply the check to BTC 15m paper Late Trend. It requires a fresh forecast, at least 1¢ of expected value per contract after entry fees, and enough unconsumed depth to fill the full paper size at the strategy limit. The filter is off by default. The card and journal run while the paper bot is paused.

The **Decisions** tab shows the latest six rounds. The worker saves its first evaluation within five seconds after each checkpoint at **9:00**, **7:00**, **5:00**, and **3:05** remaining. It marks missed checkpoints and attaches official payouts as they arrive, including for rounds with no orders. **Export decision log** downloads the journal with up to eight levels per side for each saved book.

Paper fills consume visible depth at or inside the price bound. A resting paper order fills at its limit only after later depth moves through its price. The model omits queue priority and rebates. An expired holding stays pending until the exchange publishes the exact market payout. BTC and ETH reference candles are published by Polymarket US and use the relevant CF Benchmarks index. REST books are cached at the gateway. The terminal checks snapshot age, and automated entries also require a recent venue book update. Trade prints are available with the authenticated market stream. [Reference prices](https://docs.polymarket.us/api-reference/asset-prices/overview) · [Market streaming](https://docs.polymarket.us/api-reference/websocket/markets) · [Fee schedule](https://docs.polymarket.us/fees)

## Connect a funded account

Create an API key in your approved **Polymarket US** account. In browser setup or **Settings**, enter the **Key ID** and **Secret Key** for the same API key, then choose **Verify and save key**. After a signed balance check, PolySniper15m saves both values in `UserData.json` beside `login.json`, or in `ROUNDLINE_CREDENTIAL_DIR` if set. The file contains plaintext credentials and is protected by owner-only Unix permissions (mode 600). [Polymarket US authentication](https://docs.polymarket.us/api-reference/authentication)

Keys saved from browser setup reconnect at worker startup so PolySniper15m can resume monitoring app-managed holdings and configured exits. Funded automation starts off. For a disconnected account, sign in and open **Settings**. PolySniper15m fills in the saved Key ID. Leave the Secret Key field blank and choose **Connect with saved key** if the account is disconnected. If you previously saved a secret in a `.key` file, enter its Key ID and connect once to save the pair in `UserData.json`. Use `./run.sh --key-id YOUR_KEY_ID` to connect at startup and restore monitoring of app-managed holdings and configured exits.

In **Settings → Connections & limits**, set the Funded per-buy ceiling up to $50 including fees. The account ceiling defaults to $10. The automation form starts at $2 or less. Funded aggregate exposure is capped at the larger of $15 or the saved per-buy ceiling, so a single larger order can fit when enough headroom is available. The funded allocation (default $100), exchange buying power, and daily loss limit still apply. A funded session can use up to its armed budget, bounded by the current per-buy ceiling. Funds and settlement remain at Polymarket US.

The Funded blotter displays the connected USD balance. The worker refreshes the balance and buying power every five minutes while connected, even with automation off or the browser closed. The terminal and status history share the signed read. A failed refresh leaves the last reading in place. A newer private-stream or order check takes precedence over an older response. **Settings → Refresh funded balance** remains available. If the exchange response supplies only buying power, the blotter labels that amount accordingly. A local daily P&L display reset preserves the blotter and the full-day loss calculation.

Use PolySniper15m for the rounds it manages. It compares the exchange position and working orders against its journal before sending a funded order. Trading the same round through another client can prevent an exit until the account is reconciled. **Pause entries** requests cancellation of app-managed entry orders and leaves enabled exits active. If a submission loses its exchange ID, PolySniper15m searches signed open orders and trade activity in that market, then checks a unique candidate against the exchange order record. Uncertain orders stay visible at the top of **Orders**, where **Reconcile** also accepts a matching exchange order ID. If the result remains uncertain, the order retains its existing risk reservation. [Order idempotency](https://docs.polymarket.us/api-reference/orders/overview#idempotency-and-ambiguous-retries)

## Unattended funded entries

Funded automation offers **Late Trend (Beta)** and **Snipe**. The worker still reconciles earlier Scalping and Range Scalping orders, requests cancellation of outstanding entry limits and manages exits on remaining holdings. If a saved schedule contains a retired strategy, review and save or clear the schedule before using setup. The worker leaves the original preset intact until you save.

Without a saved schedule, Funded setup opens with **Late Trend only**, **BTC and ETH 15m**, **unlimited order attempts** and **unlimited session time**. The initial maximum per buy is the lowest of $8, your configured ceiling and any smaller remembered amount. Late Trend starts at 4% of buying power or a lower remembered percentage. Reopening setup clears consent. Review both markets before authorizing real-money entries.

Fresh Late Trend setup uses 08:00 elapsed, a 3¢ spread limit, confidence-based sizing, rug cash-out, slow reversal, momentum, the 80–90¢ offer test and the Hypervisor entry cap. The BTC edge filter, auto-adjusted timing and partial hedge start off. Saved timing, spread and remembered sizing and exit choices take precedence. Other strategy combinations start with BTC only, a $2 maximum per buy or lower saved or account limit, a 2¢ spread unless saved, and the Hypervisor cap off. A saved schedule selects its own strategies.

In the [December comparison](research/late-trend-20261216.md#funded-setup-default-december-19), Late Trend lost less per dollar deployed than Snipe in Funded. Both lost money overall. The default does not establish profitability.

1. In **Funded**, arm funded entries and choose **Set up funded automation** in **Strategy signals**.
2. Select the markets and strategies, per-buy budget, order attempts, session duration, and maximum spread. Confirm the authorization and choose **Start funded automation**.
3. Watch **Activity** for decisions, **Orders** for automated submissions and fills, and **Blotter** for settled results. Switch to **Funded** and choose **Stop funded automation** to stop the strategy session. **Pause entries** stops new automated entries.

While running, choose **Edit funded settings**, review the current values, authorize the changes and select **Apply funded changes**. Trading continues under the existing settings until the worker accepts the update. Late Trend updates require an explicit automatic or manual timing choice. Manual timing also requires a start time. Order attempts and session minutes are totals from the original start. A new limit must exceed attempts already used or time already elapsed. **Funded schedule** opens the same editor during trading and leaves the next-session preset alone. Changes apply to future entries. KNN changes also affect open trades tagged for KNN in this session. Working orders can block an update until resolved. If another tab updates or stops the session, reopen the editor to review the current state.

Once armed, the worker can submit funded orders with the browser closed. Keep the host awake and the worker running. A worker restart disarms the session. The configured order count includes submitted orders, including unfilled orders. A confirmed zero-fill immediate order can get one fresh attempt in the same round. An acknowledged order whose lookup returns HTTP 404 keeps its exposure reserved and blocks that round while the worker retries the lookup. Other rounds can qualify within the current limits.

**Maximum spread** applies to every automated entry in the funded session. It accepts 1¢ to 5¢. With **BTC 15m** and **Late Trend** selected, the optional **Require at least 1¢ of estimated after-fee edge** check starts off. It compares the current win estimate with the approved price limit plus entry fees and requires displayed depth for the proposed order. PolySniper15m rechecks the spread and applicable edge conditions after the venue preview. **Orders** shows the spread limit and the estimated edge on submissions that used the check. The fee estimate uses the greater of PolySniper15m's standard taker fee estimate before rebates and any fee shown in the venue preview. [Polymarket US fee schedule](https://docs.polymarket.us/fees)

If the private stream updates buying power during a signed balance request, the worker keeps the stream update. Conflicting buying power blocks arming or skips the current entry check without using an order attempt. An active session can check again on a later scan.

Immediately before signing, the worker rechecks funded buys against current local limits and the latest received buying power. A pending buy counts once against allocation and exposure, including for Snipe scale-ins. Automated entries must still pass the enabled filters and Hypervisor cap. An automated order rejected at this stage counts as an attempt. A local rejection releases its reservation. An uncertain exchange outcome keeps it reserved.

The **Hold** column and CSV field show app-observed seconds from the first recorded buy fill for new positions. Actual exchange fill times can precede the observed timestamps.

The session stops at its duration or order limit, at the daily loss threshold or a configured rolling drawdown limit, if funded entries are paused, or when a funded submission becomes uncertain. Stopping the session requests cancellation of eligible working automated entries. Already enabled exits remain active when the session stops, subject to the normal feed and reconciliation requirements. The funded session indicator remains visible while viewing Paper.

## TradingView alert inbox

The chart uses TradingView Lightweight Charts. To enable alert delivery, run the optional relay on an internet-reachable host you administer, directly behind Caddy on HTTPS port 443. The supplied Caddyfile expects the original TradingView IP as its immediate peer. Configure a hostname, a random path component for inbound delivery, and a separate random token of at least 32 characters for the worker to read and acknowledge the queue. Start the relay backend on loopback only.

```sh
# On the relay host, from this checkout
export ROUNDLINE_RELAY_DOMAIN='signals.example.com'
export ROUNDLINE_WEBHOOK_PATH='your-random-path-component'
export ROUNDLINE_RELAY_TOKEN='your-separate-queue-token'
export ROUNDLINE_RELAY_DB='/path/to/private/relay.sqlite'
uv run --locked --python 3.11 uvicorn relay.app:app --host 127.0.0.1 --port 8788 --no-access-log
# In another shell with the same domain and inbound path settings
caddy run --config relay/Caddyfile
```

In TradingView, enable two-factor authentication and set the alert webhook to `https://signals.example.com/tradingview/your-random-path-component`. Give each rule its own ID prefix. Set the chosen asset, interval, and direction in the message. `{{timenow}}` expands to the trigger time and makes the ID unique per alert trigger.

```json
{
  "id": "btc-15-up-{{timenow}}",
  "asset": "BTC",
  "minutes": 15,
  "side": "UP",
  "timestamp": "{{timenow}}",
  "label": "BTC upside signal"
}
```

On the host, start the terminal with `ROUNDLINE_RELAY_URL=https://signals.example.com` and the matching `ROUNDLINE_RELAY_TOKEN` in the service environment. The app pulls the queue, persists each alert locally, and acknowledges delivery. View received signals in **Trade journal → Alerts**. The relay never handles an exchange credential or an order. [TradingView webhook requirements](https://www.tradingview.com/support/solutions/43000529348-how-to-configure-webhook-alerts/) · [TradingView alert placeholders](https://www.tradingview.com/support/solutions/43000531021-how-to-use-a-variable-value-in-alert/)

### Track MREA from TradingView

Without a relay, copy the JSON message from a triggered TradingView alert and use **Alerts → Import MREA signal**. Imports are saved in the current browser for review. For a resistance cross, compare Price with the MREA Resistance Boundary and change `event` to `RESISTANCE_CROSS`.

```json
{"source":"MREA","event":"SUPPORT_CROSS","ticker":"{{ticker}}","interval":"{{interval}}","timestamp":"{{timenow}}"}
```

1. Use the updated relay and add [MREA for PolySniper15m](tradingview/mrea-roundline.pine) to a standard BTC or ETH chart on **15m**. Its trend and range timeframes default to the original script's **3D** and **60m**. Choose one TradingView chart per asset.
2. In the indicator settings, enable **PolySniper15m → Send confirmed trend updates**. Create an alert on **MREA PS15 → Any alert() function call** and use the relay webhook URL above. The Pine script supplies the JSON at each confirmed chart-bar close. [TradingView Pine alerts](https://www.tradingview.com/pine-script-docs/concepts/alerts/)
3. Open the matching asset and round length in PolySniper15m. The chart displays the latest MREA macro trend, regime, efficiency ratio, source and update time. A reading is marked stale after two chart bars.

The **30s Index Regime** uses the Pine script's efficiency-ratio formula and regime cutoffs on PolySniper15m's 30-second reference window. Range Scalping uses that local reading alongside its contract-book setup. TradingView's higher-timeframe readings are displayed as context and run independently of entry authorization.

### Track the Tradevisor V2 recreation

With the relay configured above, update the relay and terminal together, add `tradingview/tradevisor_v2.pine` to a standard BTC or ETH 15m chart, and enable **PolySniper15m → Send confirmed indicator updates**. Create a TradingView alert for **Any alert() function call** using the relay webhook. Disable the script's signal and exit alerts for this alert so its messages contain only PolySniper15m updates. Each chart close sends the six confirmed timeframe votes, scores, and relative volume. Missing votes remain unavailable and updates are marked stale after two chart intervals. The terminal displays the counts and scores as context; they do not change entry decisions or position sizing. This script is an independent recreation, not the original closed-source indicator. Chart data and settings determine its readings.

## Trade hypervisor

Open **Strategy signals → Trade hypervisor** on a BTC or ETH market. The panel shows the initial UP and DOWN allowance as a percentage of the strategy budget, the signed index distance from the round target, index velocity in basis points per second, and UP contract midpoint velocity in cents per second. Positive readings favor UP. Hour Q1 starts at :00, Q2 at :15, Q3 at :30 and Q4 at :45 Eastern time. The round's countdown is tracked separately.

**Paper.** New Paper accounts start with the Hypervisor enabled and a $1,000 sizing reference. The starting cash is still $100 and all bots start paused. The switch covers all enabled strategies on both 15-minute markets. It persists across restarts. Disabling it turns off hypervisor sizing and stops. Other configured exits still apply. It allows one scale-in after 15 seconds with a profitable bid and strengthening prices. One same-side re-entry can qualify 45 seconds after a full strategy exit. A manual close prevents automatic re-entry. Each attempt still needs the original strategy signal. The first entry fixes the maximum round spend, including fees on all purchases.

**Late Trend entry cap only** is an optional Paper test, off by default. With the Hypervisor on, this keeps its entry checks and sizing cap for new Late Trend rounds. The bot makes at most one buy attempt per round, even with a partial or zero fill. It skips scale-ins, re-entries and the Hypervisor stop. The 99¢ cash-out and other configured exits still apply. A position can lose its entire cost. Changing this preference leaves existing rounds alone, including after a restart. It has no effect while the Hypervisor is off. Paper sizing and execution can still differ from Funded.

**Funded.** In the session arming dialog, review **Apply the hypervisor entry cap to this funded session**. The cap applies only to automated buys in that session and is rechecked before submission. The order limit, existing round-attempt rule, account reconciliation and exit rules still apply. Late Trend alone starts with the cap enabled and no reference balance. You can enter a sizing reference before confirming.

**Hypervisor Leveraged Account.** Enter an optional USD reference balance to size managed trades using backup capital. The Hypervisor applies its sizing fraction to that balance, then caps the result by the strategy's remaining round budget and daily loss headroom. Late Trend skips entries when cash or exposure headroom falls short. Other managed strategies cap the size by that headroom. The reference does not add buying power. Paper saves the setting in its ledger. For Funded, enter the balance after selecting the Hypervisor cap in the arming dialog. Leave the field blank to use default sizing.

**Initial policy.** The base allowance is 50% for entry and 25% for a follow-up. Full allowance requires at least 3 favorable basis points from target, favorable index velocity of at least 0.10 bp/s and positive side-adjusted midpoint velocity. Weak alignment halves the initial allowance and blocks follow-ups. The policy blocks adverse alignment, spreads above 5¢, stale data, the first 15 seconds and final 30 seconds of a round. Both the exchange book time and its observation must be within five seconds. Velocity compares completed index closes ten seconds apart and contract midpoints eight to twelve seconds apart.

Q1 and Q4 apply a 0.75 multiplier. Outside the NYSE core session, including weekends and holidays, the multiplier is 0.75. Within ten minutes of the open or close it is 0.50, including scheduled early closes. The same reduced multiplier applies outside the local calendar's 2026 through 2028 coverage. These are research defaults awaiting historical calibration. [NYSE holidays and trading hours](https://www.nyse.com/trade/hours-calendars)

A managed Paper position triggers a stop when the executable bid falls 10¢ below average entry, tightened to 6¢ during the open and close windows or the final minute of the contract. It can also exit if the index is at least 2 bp across the target against the holding and both velocity readings are adverse. Stops sell against available bid depth and can fill partially. Orders retain their sizing inputs and stop reasons in the ledger.

**Price history.** The worker samples each active BTC and ETH market about every five seconds while running, including when strategies are paused. **Download price history** exports the local ledger's `/api/hypervisor-prices.ndjson` as one observation per line. Rows include the market and target, decision time, reference and book timestamps, up to eight bid and ask levels, session, hour quadrant, velocities, data gaps and a demo flag. Missing samples during a feed or worker outage stay missing. The separately timestamped `outcome_up` is a retrospective settlement label. Use only information available at the simulated decision time. Price history grows with recording time and is retained in the ledger. The existing `--record` option captures individual feed updates for higher-resolution execution studies.

## Checks and replay

```sh
npm run build
uv run --locked --python 3.11 pytest -q
./run.sh --record "$PWD/market-session.ndjson"
./run.sh --replay "$PWD/market-session.ndjson"
./run.sh --replay "$PWD/market-session.ndjson" --replay-baseline
./run.sh --replay "$PWD/market-session.ndjson" --replay-strategy late_trend
./run.sh --replay "$PWD/market-session.ndjson" --compare-late-trend
```

Recording is opt-in and writes market metadata, quotes, reference candles, and published payouts as JSONL. Historical replay and comparison commands retain the original baseline of 1% sizing, 10:00 elapsed and 2¢ spread with momentum and Hypervisor off, unless a study explicitly sets other values. Replay runs the original set of strategies by default and prints fills, net results, and strategy decisions from a temporary paper ledger. Use `--replay-strategy late_trend` to test Late Trend by itself. Use `--replay-baseline` on the same recording to compare the prior paper Scalping rules. A brief recording is an execution check. Assessing an edge requires more data and out-of-sample results.

Run `uv run --locked --python 3.11 pytest -q -s -k volatility_paired_synthetic_replay` for the paired volatility execution check. Both arms use the same simulated entries and fees. A historical comparison needs aligned one-second reference closes, timestamped executable bid depth, matched entries, and round settlements.

The Late Trend comparison starts both BTC 15m arms at $100 and uses the same completed recording, entry window, sizing, fees, and paper matching rules. Net P&L per eligible round uses a shared denominator of settled rounds that passed the trend, confidence, and quote checks. The report also shows fill rate per submitted order, realized drawdown, open positions, and forecast scores at each checkpoint. The paired Brier scores compare the model with the contemporaneous book midpoint on the same binary settlements.

Use `./run.sh --replay /path/to/recording.jsonl --compare-late-trend-sizing BTC-15` to compare fixed and dynamic sizing on the same recording. Use `ETH-15` for Ether. Both arms run with the optional edge filter off. Compare net P&L, drawdown, dollars spent on entries, and P&L per dollar spent on the shared set of settled, eligible rounds.

A production signed balance check, external TradingView delivery, and a funded order each require the corresponding account or relay setup. Mock transport and paper fills verify app behavior without sending a funded order.

### Paper KNN take profit

In **Paper → Positions & exits → KNN take profit**, enable the exit and save the minimum expected sale advantage per contract. The default is 1¢, and the rule starts off. Settings persist across restarts. The rule applies to existing and future Paper BTC and ETH positions. Turning it off pauses new observations and exits. Already collected observations can still receive settlement labels. The existing `./run.sh --paper-knn-margin 0.01` flag enables the rule at startup and takes its margin in dollars per contract. Add `--record /path/to/rounds.ndjson` to retain the full venue stream for paired replay.

The rule compares Polymarket US reference closes with the round’s USD price to beat. It checks the final one-second publication of each of six consecutive completed UTC minutes. The absolute gap must shrink twice within the round. Features include the signed gap and two-minute closing speed divided by the root mean square of the five minute-to-minute changes, the fraction of round time left, and the net executable sale price. Neighbors must match asset, duration, held direction and side of the target. Sale price differences are scaled in ten-cent units. The model uses the nearest observation from each of 12 distinct previously settled rounds within a Euclidean distance of 1.5. These settings are engineering defaults without performance calibration.

At the first qualifying observation per held side per minute, the simulator walks remaining bid depth for the entire position and deducts taker fees. The label is net sale proceeds per contract less the official held-side payout. An exit requires a positive gain over the remaining fee-inclusive cost basis and a mean neighbor label above the configured margin. Existing exits have priority. Examples and settlement labels persist in the paper worker’s SQLite database.

Run `.venv/bin/python -m research.compare_knn_exit RECORDING --cutoff UNIX_SECONDS --strategy late_trend --margin 0.01` to compare paper arms. It accepts terminal venue recordings and ETH-15 study tick captures. Use a round boundary as the cutoff. Training labels must have arrived before that cutoff. Test results include settled rounds starting at or after it. Drawdown uses realized trade P&L. Upside forgone sums positive differences between the held-side payout and actual net KNN proceeds on early exits.

### Late Trend edge study

**Late Trend 80–90¢ offer test** is available under **Paper → Strategy signals** and **Funded → Set up funded automation → Experimental features**. It starts off in Paper, which saves its own setting. Funded preselects it for Late Trend alone. For BTC and ETH 15m, both the best offer on the selected side and the buy limit must be within 80–90¢ inclusive. A lower offer can indicate weakening market confidence. Higher prices leave little room for profit. The [December review](research/late-trend-20261223.md) is exploratory.

An out-of-range offer during scanning can qualify later. The existing ten-second confidence rule, timing model, fees, sizing, risk limits and exits remain in effect. Funded rechecks the range after preview and immediately before signing. A buy limit caps the price paid. A cheaper fill below 80¢ is still possible after dispatch. [Polymarket US order types](https://docs.polymarket.us/learn/trading/basics/order-types)

**Late Trend momentum test** requires the ten-second index move to confirm the existing trend throughout the confidence streak. For BTC, the forecast uses 75% order-book midpoint and 25% index-based probability. The after-fee entry check still applies.

**Late Trend partial hedge** applies to new Late Trend positions in the selected mode. It can sell up to half the holding once when the reference index is on the losing side of the target, the index and order-book midpoint are both moving against the position, and the executable bid is at least 10¢ below the average entry. It requires fresh data and enough unspent bid depth to meet the market minimum. The sell limit is within two ticks of the bid and at least 20¢. The remaining holding follows the usual exit and settlement rules. New Paper accounts and Late Trend-only Funded setup start with momentum on and partial hedge off.

The standalone research CLI uses public data and a temporary, simulated paper ledger. It captures Polymarket US BTC/ETH 15-minute contract depth, official index samples and published payouts, plus Coinbase BTC/USD and ETH/USD ticker updates. It also accepts existing terminal JSONL venue recordings and legacy ETH-15 funded-audit market tick captures.

```sh
.venv/bin/python -m research.edge_study capture --output ./captures/edge --seconds 3600
.venv/bin/python -m research.edge_study replay ./captures/edge/*.jsonl \
  --output ./edge-run-01 --holdout-start YYYY-MM-DD \
  --market-limit 1 --combined-limit 2 --session-limit 3
.venv/bin/python -m research.edge_study summarize ./edge-run-01
.venv/bin/python -m research.edge_study summarize ./edge-run-01 --ollama
```

The example limits are simulation inputs in USD. Capture files rotate by UTC date. Capture across round boundaries and allow time for payouts to arrive. Use captures spanning separate New York session dates and choose the holdout date before inspecting holdout results. The replay groups rounds by start date and runs development and holdout in separate ledgers.

The baseline uses the original replay settings and $100 starting cash per window. The experiment compares exposure and session-loss caps, a 3¢ maximum spread with twice the desired displayed size, a 30-second Coinbase return of at least 2 basis points in the entry direction, all three together, and no trade. Two execution scenarios use one second and full displayed size, or three seconds and half displayed size. Both require a fresh depth update at or after simulated arrival and support partial immediate-or-cancel fills, fees, and regular Late Trend exits. This study's Late Trend orders are IOC. Historical spot prices and historical queue position are unavailable from the legacy files.

The full `report.json` lists coverage, realized P&L, paired comparisons, missed evidence gates, and simulated ledger reconciliation. Net per round uses the common set of eligible rounds with published payouts. `events.jsonl` ties skips, order outcomes, fills and exits to decision IDs. The sample is insufficient until the stated coverage and 30-date gates pass. A qualified result is a candidate for independent review. The CLI cannot establish independent sample selection or reconcile a live account.

Ollama is optional. The default local model is `qwen3.5:4b`, with another installed model selectable after `--ollama`. It receives a compact calculation summary and event excerpts after replay. The deterministic output remains available if the model times out or its response fails schema or evidence validation.

Add `--compare-exits` to the edge-study replay command to compare default exits, unconditional qualifying 99¢ cash-out, and a $0.01 KNN take-profit. Each execution scenario mirrors baseline paper entry fills. The holdout exit_comparison reports net P&L differences, realized drawdown, filled exits, early-sale proceeds less settlement value, unmatched sells, and capture coverage. Training uses labels received before midnight New York time on the cutoff date. The 30-date gate measures coverage only.

### Profitability studies

```sh
.venv/bin/python -m research.edge_study capture --output ./captures/profitability \
  --seconds 86400 --gzip --no-spot --min-free-gib 5

.venv/bin/python -m research.edge_study replay ./captures/profitability/*.jsonl.gz \
  --study snipe --output ./reports/snipe-01 --holdout-start YYYY-MM-DD \
  --holdout-end YYYY-MM-DD --fixed-budget 3 --market-limit 3 --combined-limit 6 --session-limit 10
```

- [`late-trend-markets`](research/late-trend-20261220.md) compares BTC plus ETH with BTC alone using separate Paper ledgers. Both use the same fixed budget and risk limits. Skipped ETH rounds stay in the portfolio comparison.
- [`late-trend-smollm`](research/mini-llm.md) tests a SmolLM2-135M entry veto against the same fee-checked Late Trend strategy, a rising contract midpoint rule and no trade. Replay uses 27 precomputed model answers. Add `--smollm-model /path/to/SmolLM2-135M-Instruct-Q4_K_M.gguf` to reproduce them locally with llama.cpp. This study has no connection to order execution on the worker.
- `snipe` mirrors baseline fills into two exit variants. The first removes the 85¢ target and keeps the other exits, including 99¢ cash-out. The second holds every position to official settlement. The audit counts rounds where the held bid crossed below each reversal floor and displayed size at that floor disappeared.
- `snipe-reversal` compares the ordinary half exit with the full reversal exit on identical entry fills. Both use delayed sell execution against recorded depth. Review the short fills, net results and drawdown under both scenarios. Mirroring entries isolates the exits and does not model changes to later buying capacity. Full reversal exits are available only in this replay. Paper and Funded retain their usual exit rules.
- `snipe-scale` compares one entry, a 50% larger single entry, and one optional add to a profitable position. All use the same alignment gate and ordinary Snipe exits. Use `--study snipe-scale --fixed-budget 5 --spread 0.03 --market-limit 7.50 --combined-limit 15 --session-limit 20` for a $100 simulation. The base budget is capped at $5. The trade context records each test buy's `snipe_stage` and `snipe_budget`. The replay reports add attempts, fills and cost on the common set of settled eligible markets. An add counts toward filled orders but does not create a separate round result.
- `snipe-recovery` compares ordinary Snipe, a half-budget control with the stop and reward check (`fixed_stop`), and capped recovery sizing with those same rules (`recovery`). Use `--fixed-budget 3` to match the normal $3 Paper ceiling. Each arm submits its own orders. Compare recovery to the fixed control on net after fees, drawdown and net per dollar deployed under both delays.
- `snipe-runner` compares the ordinary 85¢ exit with the Paper runner at the same `--fixed-budget`. Both start with $100 and use the Snipe risk budget. Each arm sizes its own orders because holding a remainder can affect later entries. To test a $5 ceiling and $20 daily limit, use `--study snipe-runner --fixed-budget 5 --spread 0.03 --market-limit 5 --combined-limit 10 --session-limit 20`. Use one New York date per run to test a fresh $100 each day.
- `snipe-edge` compares ordinary Snipe to the Paper after-fee filter (`fee_edge`) and no trade. Each strategy submits its own orders at the same budget and risk limits. Depth at the decision can disappear before arrival. Compare net after fees, fills, capital deployed and maximum realized drawdown under both delays. Use the shared set of scored rounds to count missed winners and avoided losses.
- `snipe-range` compares the previous quote-based baseline with the two-minute range check. The arms can enter at different times. Include pre-open index history in the capture and check coverage, fills, net after fees and drawdown under both execution scenarios. Other Snipe studies use the current range check for all arms.
- `snipe-chop` compares baseline entry with the same entry gated by a 30-second index trend. The filter needs every one-second close in the current round, the latest close no more than five seconds old, a directional efficiency ratio of at least 0.55, and the latest index on the chosen side of the price to beat. Both arms use the same sizing, risk limits, and exits.
- `snipe-hypervisor` adds the Paper Hypervisor stop while mirroring the same entries. The study keeps sizing, reinvestment, and re-entry outside this stop comparison.
- `late-trend-offer-band` compares the 80–90¢ offer test with baseline on the same recorded markets. Each arm can enter independently. The report includes wins and win percentage for closed rounds. The candidate must win at least 75% of closed rounds in each execution scenario in addition to passing the profitability and coverage checks below.
- `late-trend-hypervisor` compares full Paper management with entry cap only on independent ledgers. Both use a $100 Hypervisor reference, momentum confirmation and the 80–90¢ offer test. Use `--study late-trend-hypervisor --fixed-budget 2 --late-start 480 --spread 0.03 --rug-exit --slow-exit` with the replay command above. Stops, additional buys and cash tied up in positions can change later trades. Compare net, drawdown and worst day across all scored markets, including skips.
- `late-trend-risk-cap` compares the usual fixed budget, a smaller ceiling of 10% of the initial daily limit (`fixed_cap`) and 10% of remaining daily risk (`risk_cap`). All three use independent Paper ledgers, the $100 Hypervisor reference with entry cap only, momentum and the 80–90¢ offer test. Use `--study late-trend-risk-cap --fixed-budget 2 --late-start 480 --spread 0.03 --rug-exit --slow-exit --market-limit 3 --combined-limit 6 --session-limit 10`. The shrinking cap must pass the checks below against both controls. See `comparisons.risk_cap.vs_fixed_cap` in each scenario. This replay uses Paper fills and omits the Funded account checks and early slow-reversal retry.
- `late-trend-loss-pause` uses the same replay flags as `late-trend-risk-cap` with the study name changed. Compare `baseline` and `loss_pause` on fresh recordings with consecutive rounds of the same asset. Check net after fees, maximum realized drawdown and closed rounds under both ordinary and stressed fills. A skipped winner can outweigh avoided losses.
- `late-trend-price-size` repeats those three portfolios with an 80–85¢ entry range as well. Use the same flags as `late-trend-risk-cap`, changing only the study name. With those flags, `baseline` and `narrow` start at $2, `fixed_cap` and `narrow_fixed_cap` have a $1 ceiling, and `risk_cap` and `narrow_risk_cap` can use up to 10% of remaining daily risk. All six retain the other entry and exit checks. The narrower range is replay only. It can enter later or skip the round. Compare net per eligible round including skips, dollars deployed, drawdown and loss-to-win ratio. A combined rule must also beat the simpler alternatives in its `vs_*` comparisons under both delays.
- `late-trend-edge` compares the existing 1¢ fee-adjusted edge and full displayed size check with baseline entries at the same fixed budget. The research implementation runs separately on BTC and ETH and reports Brier scores for both the forecast and decision-time midpoint on a common pool of paired observations.
- `schedule` compares the default Eastern-time Late Trend and Snipe schedule with each strategy independently and with no trade. Run this study after evaluating the individual strategies.

Record the budget, spread, Late Trend start and exit toggles before examining the holdout. Replay uses Paper execution rules and one- or three-second simulated latency. Use `--holdout-end` as the exclusive New York date and continue capture afterward until all evaluated rounds have published payouts. Gzip files are published on UTC date rollover or graceful stop. Each report fingerprints its source, settings and input files. Use fresh output directories and keep raw captures and reports outside version control.

The new comparisons require at least 30 scored date buckets and 95% window and aligned-depth coverage. They require complete settlement and simulated reconciliation, positive net before rebates, a positive lower 95% bound on paired daily improvement, improvement after dropping the two strongest rounds, and no deterioration in drawdown or worst day in either execution scenario. A passing holdout still requires a forward Paper or shadow run and operator review before any funded trial.

### Automatic funded reconciliation

After expiry, the connected worker retries pending holdings every two minutes once a public payout is available and local orders have resolved. If the signed settlement is missing or turnover differs, the worker checks signed market executions, current holdings and open orders. The account must be flat in that market with no working orders. The worker matches each filled app order by exchange ID, direction, quantity, gross and fees. Each settlement or trade history lookup reads at most five pages. Malformed pages, repeated cursors or a missing end marker leave the holding pending for retry.

- Extra purchases on the same side with no sales can share a verified settlement. Only the app quantity receives credit.
- Outside sales after the app’s fills appear as **External sale** at the combined execution price, including fees in P&L. A partial sale requires a verified settlement for the remainder. The worker records the outside execution IDs on the final blotter row and saves the result together with the updated position and cash. External sales count on the reconciliation date.
- Mixed outside buys and sells, ambiguous timing, incomplete evidence and conflicting records stay pending. Review **Positions & exits** and the signed report below. A flat account alone cannot prove how a position closed.

This recovery path reads exchange data only. It does not import unrelated holdings, adjust unexpired positions, submit orders or resume automation.

### Read-only funded reconciliation

```sh
.venv/bin/python -m research.reconcile /path/to/terminal.sqlite --summary
.venv/bin/python -m research.reconcile /path/to/terminal.sqlite --verify-account
```

The default report reads the local journal only. Run with `--verify-account` as the instance owner to compare it with signed exchange responses using the existing saved credentials. Neither mode changes the ledger or sends orders.

- `current_markets` covers unexpired holdings and markets with active orders, including unfilled entries and unresolved submissions. A market with an expired holding appears only under `pending`.
- Signed checks compare net quantity, the set of open order IDs, and individual active or filled orders against recorded state, quantity, fees and gross amount. The report shows counts without exposing order IDs. For expired holdings it also checks trade activity, turnover and settlement credits. `flat_after_expiry` means the exchange reports zero contracts. Check the settlement outcome separately.
- Add `--summary` to see aggregate quantity, open-order and individual order checks across both groups. Settlement and trade activity counts cover pending holdings only. Posted USD taker rebates are account-wide for the journal period.

The report cannot discover unrelated markets absent from both groups. Exchange reads happen after the journal snapshot, so a fill or cancellation during the check can cause a temporary difference. Repeat the check when activity settles and investigate persistent mismatches or unverified results before resuming entries.


## Daily strategy schedule

In Paper, open **Daily schedule & off-hours**, check **Daily entry schedule (ET)** and save. Then enable the individual bots. In Funded, open **Funded schedule** beside the entry controls. Enable the schedule and choose **Save for funded setup**. The saved times and matching strategies appear in the next automation setup for review. Changes inside setup apply only to that session. The default times give Late Trend the 8:15 AM to 4:30 PM window and Snipe the 4:30 PM to 8:15 AM window, in New York local time.

In Paper, set two to four distinct start times. In Funded, set one start each for Late Trend and Snipe. Each strategy owns the window from its start until the next start, including overnight. Blank times exclude a strategy. A paused bot leaves its window idle. Turning off the daily entry schedule lets each enabled strategy scan throughout the day.

Only new strategy entries follow the schedule. Positions retain their exit rules. Existing round restrictions and session limits still apply. Paper saves its schedule across restarts with bots paused. The funded preset survives restarts. Each active schedule ends with its session and never rearms it.

### Off-hours sizing

In **Paper → Strategy signals → Daily schedule & off-hours** or **Funded → Funded schedule**, enable **Off-hours sizing (ET)** and save. It starts off and works independently of the daily strategy schedule. In Funded setup, review the saved values or change them for that session before authorizing it.

The default window runs from **9 PM until 9 AM New York time** every day. The start is inclusive and the end is exclusive. You can also set a daytime window. Choose **50%** (default), **25%** or **Custom** (0.01% through 100%, up to two decimal places). This is the share of the normal automated buy budget. A $2 budget becomes $1 at 50%, or $0.50 at 25%. For Late Trend the percentage applies after the balance and dollar ceilings and before confidence sizing. The same reduction applies to a separate Hypervisor sizing reference. The worker rounds budgets down to cents and skips amounts below the market minimum.

Daily limits, spread checks, trading windows and position protections remain in force. An entry awaiting submission cannot carry the higher budget into off-hours. Manual trades and exits are unaffected.

### Offline Hypervisor price archive

Stop the worker that owns the ledger before using this command. Specify the ledger path explicitly. First inspect the eligible count and estimated reclaimable payload bytes:

```sh
python -m terminal.archive_prices --db /path/to/terminal.sqlite --dry-run
```

To archive, choose a new path on reliable storage with enough free space for the archive and database transaction:

```sh
python -m terminal.archive_prices --db /path/to/terminal.sqlite --archive /path/to/prices-archive.sqlite
```

The command takes the worker's ledger lock, copies observations only for rounds with both a payout and settlement timestamp, checks SQLite integrity and compares every archived row with the ledger before pruning. Pending and incomplete rounds and all trading records remain. IDs are preserved and future observations receive IDs above the pre-prune high-water mark. The archive is a SQLite database containing `hypervisor_prices` and their `hypervisor_rounds`. Keep it with your backups. If a failure leaves an archive file, inspect it and choose a fresh filename when retrying.

The dry-run payload size is an estimate, not the number of bytes the database file will shrink. The post-prune reusable byte count reports whole free SQLite pages, which SQLite can reuse. Pruning does not shrink the file; reclaiming filesystem space requires a separate offline `VACUUM`, after making and verifying a full ledger backup and ensuring adequate free disk space. To recover observations, stop the worker and restore rows from the archive into a disposable ledger copy first, checking for ID and `(slug, bucket)` conflicts. The archive contains original payloads and round settlement metadata.
