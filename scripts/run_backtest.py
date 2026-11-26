"""CLI entrypoint to run a Walk-Forward Backtest on real Delta Exchange India historical data."""

from __future__ import annotations

import argparse
import json
import time
from typing import Dict

from delta_bot.config import load_config
from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.execution.backtester import WalkForwardBacktester
from delta_bot.models import CandleSeries, ProductSpec


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-Forward Backtest on Delta Exchange India Perpetuals")
    parser.add_argument(
        "--symbols",
        type=str,
        default="BTCUSD,ETHUSD,SOLUSD,XRPUSD,DOGEUSD",
        help="Comma-separated Delta India crypto perpetual symbols",
    )
    parser.add_argument("--days", type=int, default=60, help="Lookback days of Delta historical data")
    parser.add_argument("--capital", type=float, default=1000.0, help="Initial capital USD")
    parser.add_argument("--config", type=str, default=None, help="Config JSON path")
    args = parser.parse_args()

    cfg = load_config(args.config)
    cfg.initial_capital_usd = args.capital
    # Keep 15m/1h/4h for fast multi-asset historical test unless 5m explicitly desired
    cfg.strategies["scalp_vwap"].timeframes = ["15m"]
    cfg.strategies["scalp_sweep"].timeframes = ["15m"]
    cfg.strategies["swing_squeeze"].timeframes = ["1h", "4h"]
    cfg.strategies["swing_pullback"].timeframes = ["1h", "4h"]

    client = DeltaRestClient(base_url=cfg.prod_rest_url)
    universe = DeltaUniverse(
        client=client,
        crypto_only=True,
        excluded_symbols=cfg.scanner.excluded_symbols,
        allowed_crypto_symbols=cfg.scanner.allowed_crypto_symbols,
        allowed_gold_symbols=cfg.scanner.allowed_gold_symbols,
        allowed_silver_symbols=cfg.scanner.allowed_silver_symbols,
        restrict_to_allowlist=cfg.scanner.restrict_to_allowlist,
    )
    all_prods = universe.refresh_products()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    now_s = int(time.time())
    start_s = now_s - args.days * 86400

    datasets: Dict[str, Dict[str, CandleSeries]] = {}
    products: Dict[str, ProductSpec] = {}
    for sym in symbols:
        spec = all_prods.get(sym)
        if spec is None:
            print(f"Skipping {sym}: not found in Delta India crypto perpetuals")
            continue
        products[sym] = spec
        datasets[sym] = {}
        for tf in ("15m", "1h", "4h"):
            print(f"Fetching {sym} {tf} ({args.days}d) from api.india.delta.exchange...")
            ser = client.get_candles(sym, tf, start_ts=start_s, end_ts=now_s)
            datasets[sym][tf] = ser
            print(f"  -> {len(ser)} bars")

    bt = WalkForwardBacktester(cfg)
    report = bt.run(datasets, products, warmup_bars=100)
    print("\n================ WALK-FORWARD BACKTEST REPORT ================")
    print(f"Initial Capital : ${report.initial_capital_usd:.2f}")
    print(f"Final Equity    : ${report.final_equity_usd:.2f}")
    print(f"Net Profit      : ${report.net_profit_usd:+.2f} ({report.roi_pct:+.2f}%)")
    print(f"Total Trades    : {report.total_trades} (Wins={report.wins}, Losses={report.losses}, WR={report.win_rate_pct}%)")
    print(f"Profit Factor   : {report.profit_factor}")
    print(f"Max Drawdown    : {report.max_drawdown_pct}%")
    print(f"Avg Leverage    : {report.avg_leverage}x")
    print(f"Total Fees+GST  : ${report.total_fees_usd:.2f}")
    print("\nBy Strategy:", json.dumps(report.by_strategy, indent=2))
    print("\nBy Symbol:", json.dumps(report.by_symbol, indent=2))
    print(f"\nAdaptive Learning Buckets Formed: {len(report.learning_buckets)}")
    for b in report.learning_buckets[:10]:
        print(
            f"  {b['bucket_key']:35s} n={b['total_trades']:3d} expR={b['decayed_expectancy_r']:+.3f} "
            f"mult={b['learned_multiplier']:.2f}x throttled={bool(b['throttled'])}"
        )


if __name__ == "__main__":
    main()
