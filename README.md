# Delta Exchange India 24/7 Cloud Crypto & Metals Perpetual Bot

Autonomous, adaptive multi-strategy trading bot built for **Delta Exchange India Perpetual Futures**, scoped to **Top 20 Crypto Perpetuals, Gold Tokens, and configured Silver Tokens**.

---

## Allowed Asset Universe (Top 20 Crypto + Gold + Silver)

Configured in [`config/default.json`](config/default.json):
- **Top 20 Crypto Perpetuals:** `BTCUSD`, `ETHUSD`, `XRPUSD`, `BNBUSD`, `SOLUSD`, `TRXUSD`, `DOGEUSD`, `ADAUSD`, `BCHUSD`, `LINKUSD`, `AVAXUSD`, `SUIUSD`, `LTCUSD`, `DOTUSD`, `HBARUSD`, `1000SHIBUSD`, `UNIUSD`, `AAVEUSD`, `NEARUSD`, `HYPEUSD`
- **Gold Token Perpetuals:** `XAUTUSD` (Tether Gold Token), `PAXGUSD` (PAX Gold Token)
- **Silver Perpetuals:** `SLVONUSD`, `SILVERUSD` (included only when live and configured)
- **Excluded:** Tokenized stocks/ETFs (`*BUSD`, `xStock`) and micro-cap altcoins outside the allowlist.

---

## Dashboard Views (`http://<host>:8080`)

1. **Capital & Margin KPIs:** Initial Capital, Current Equity, Wallet Balance, Net PnL ($ & ROI %), Used/Free Margin, Leverage Range (`5x–20x`), Win Rate & Profit Factor, Total Fees+GST.
2. **Equity Curve (USD):** Live interactive TradingView Lightweight Charts area curve.
3. **Drawdown Curve (DD %):** Live peak-to-trough drawdown % curve + Daily DD vs. Daily Limit (`4.5%`) & Hard Halt (`15%`).
4. **Learning Curve of the Bot:** Chronological Cumulative R-Multiple and Rolling 10-Trade Expectancy (R) + Rolling Win Rate %.
5. **Bot Learnings Panel:** Synthesized insights (boosted setups, auto-throttled Shadow Mode buckets, candlestick pattern edge, session performance, and MFE/MAE exit calibration advisories) + full `Strategy × Regime × Timeframe` matrix.
6. **Full Trade History:** Filterable by strategy, symbol, and shadow/paper status with exact Fees, Funding, R-multiple, MFE/MAE, and Candle Patterns.

---

## Free Ways to Deploy Online 24/7 (Without Keeping Your Laptop On)

| Cloud Provider | Free Tier Specs | Truly 24/7 Without Sleeping? | Notes & Gotchas |
| :--- | :--- | :--- | :--- |
| **1. Oracle Cloud Infrastructure (OCI) — Best Option** | Always Free ARM Ampere VM (up to **2 OCPUs, 12 GB RAM**, 200 GB disk, 10 TB/mo egress) | **Yes — 24/7 native Linux VPS** | Requires card identity check ($1 auth hold); ARM capacity in popular regions may require retrying VM creation; keep bot running so CPU isn't idle 0%. |
| **2. Google Cloud Platform (GCP) `e2-micro` — Easiest Backup** | Always Free **`e2-micro`** (shared vCPU, **1 GB RAM**, 30 GB HDD in `us-west1`, `us-central1`, or `us-east1`) | **Yes — 750 hrs/mo free** | Lightweight footprint (~150 MB RAM for this bot) fits well; **add a 2 GB swapfile** and limit `max_universe_candidates` / Docker memory cleanly. |
| **Render / Koyeb / Fly.io (Not recommended for free 24/7 bots)** | PaaS containers | **No** | Free web tiers sleep after ~15m inactivity or scale-to-zero, which disconnects live WebSocket/SL monitoring. |

### Step-by-Step: Free 24/7 Deploy on Oracle Cloud or GCP `e2-micro` (Ubuntu Linux)

1. **Create an Ubuntu 22.04/24.04 VM** (OCI Always Free ARM or GCP `e2-micro` in `us-central1` / `us-west1` / `us-east1`). For dashboard-only access, keep port `8080` private and use `ssh -L 8080:127.0.0.1:8080 user@vm-ip`. For TradingView webhooks, point a DNS name to the VM and terminate HTTPS on port `443` with a reverse proxy to `127.0.0.1:8080`.
2. **Add 2 GB swap (important on 1 GB GCP `e2-micro`):**
   ```bash
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   ```
3. **Install Docker & run 24/7:**
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
   git clone <your-repo-or-copy-delta_bot> && cd delta_bot
   cp .env.example .env
   sudo docker compose up -d --build
   ```
   *(Or run directly without Docker via `systemd` using [`delta_bot.service`](delta_bot.service).)*

---

## Quick Local Commands

```bash
cd delta_bot
.venv/bin/pytest -v
.venv/bin/python scripts/check_universe.py
.venv/bin/python scripts/run_backtest.py --symbols BTCUSD,ETHUSD,SOLUSD,XRPUSD,XAUTUSD --days 30 --capital 1000
.venv/bin/python scripts/run_bot.py --mode paper --capital 1000
.venv/bin/python scripts/compare_new_strategies.py --days 365
```

## TradingView Webhook Alerts

The FastAPI endpoint accepts TradingView alert JSON at `/api/webhook/tradingview`. It queues alerts into the bot's normal risk and execution pipeline; it does **not** place trades in TradingView's own Paper Trading account. In `paper` mode, executions are simulated in this bot's SQLite-backed paper ledger.

1. Set a long random `TV_WEBHOOK_SECRET` in the bot's environment. The endpoint returns `503` until this is configured.
2. Deploy the service behind HTTPS on port `443` (for example, with a domain-backed reverse proxy); the bot listens on port `8080` internally. Do not expose the dashboard/control API directly to the public internet.
3. Configure the TradingView alert webhook URL as `https://YOUR_DOMAIN/api/webhook/tradingview`.
4. For a strategy order-fill alert, use a JSON alert message. Replace `YOUR_SECRET` and make the stop/target values available from your Pine script's plots or alert expression:

   ```json
   {
     "secret": "YOUR_SECRET",
     "event_id": "{{ticker}}:{{interval}}:{{time}}:{{strategy.order.action}}",
     "symbol": "{{ticker}}",
     "side": "{{strategy.order.action}}",
     "timeframe": "{{interval}}",
     "entry_price": {{strategy.order.price}},
     "stop_loss": {{plot("Stop Loss")}},
     "take_profit_1": {{plot("Take Profit 1")}},
     "take_profit_2": {{plot("Take Profit 2")}},
     "score": 75,
     "rationale": "TradingView alert"
   }
   ```

   `side` must resolve to `buy`, `sell`, `long`, or `short`; TradingView minute intervals such as `15`/`60` are normalized to `15m`/`1h`. Stop-loss and take-profit levels must be on the correct side of entry. TP fields may be omitted and will default to 1.5R and 2.5R. The `event_id` is persisted for 30 days to make TradingView retries idempotent.
5. Initially run with `DELTA_BOT_MODE=paper`. A valid alert is queued and executed on the next bot cycle, subject to risk checks; it is not an immediate TradingView fill.

The GCP deployment script keeps dashboard port 8080 private and removes its legacy public firewall rule. Access the dashboard through an SSH tunnel:

```bash
gcloud compute ssh delta-india-bot --zone=us-central1-a --project=YOUR_GCP_PROJECT -- -L 8081:127.0.0.1:8080
```

Then open `http://127.0.0.1:8081`. The dashboard/control API is unauthenticated; do not expose port 8080 publicly. TradingView webhooks require a domain-backed HTTPS proxy/load balancer and a reviewed ingress policy before enabling alerts.

## Candidate Strategy Evaluation

Four additional candidates are included but disabled by default: Donchian breakout, Supertrend flip, Bollinger reversion, and channel breakout retest, each evaluated on 1h/4h entries. Run `scripts/compare_new_strategies.py` to compare them using Delta history, the walk-forward simulator, fees, funding, and slippage assumptions. The script only shortlists candidates with at least 30 trades, positive net ROI, profit factor above 1.0, and drawdown below the configured hard limit. Historical shortlisting is not evidence of future profitability; enable a candidate in `config/default.json` only after review and paper forward-testing.

The supplied TradingView setups are implemented and enabled in the default configuration: DOGE-style confirmed pivot breakouts, ETH-style confirmed pivot breakouts, and session VWAP pullbacks with completed-HTF EMA confirmation. All three are configured for 1m/5m/15m entries. They use the bot's standard risk sizing and remain subject to its risk gates. Compare them on all available configured markets with:

```bash
.venv/bin/python scripts/compare_supplied_strategies.py --days 30
```

The report includes portfolio performance, timeframe results, and symbol/timeframe trade breakdowns. The bot uses its own risk-sized fills, fees, slippage, stops, targets, and max-hold management; pivot breakouts are filled through the bot's next-bar execution model rather than resting TradingView stop orders. It does not reproduce TradingView's fixed contract quantity, broker fills, or session-end flattening exactly. The latest 30-day multi-market benchmark was negative overall for all three strategies, so monitor them in paper mode before considering live trading. Restart the bot after config changes; the dashboard reports the strategies loaded by the current process.
