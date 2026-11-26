"""Backtest the supplied pivot and VWAP setups across configured symbols and lower timeframes."""

from __future__ import annotations

import argparse
import time
from typing import Dict

from delta_bot.config import load_config
from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.execution.backtester import WalkForwardBacktester
from delta_bot.models import CandleSeries, ProductSpec


STRATEGIES = ("pivot_doge", "pivot_eth", "vwap_htf_trend")
TIMEFRAMES = ("1m", "5m", "15m", "1h")
ENTRY_TIMEFRAMES = {
    "pivot_doge": ["1m", "5m", "15m"],
    "pivot_eth": ["1m", "5m", "15m"],
    "vwap_htf_trend": ["1m", "5m", "15m"],
}


def _metrics(row: Dict[str, float] | None, capital: float) -> str:
    if not row:
        return "trades=  0 WR=   -- PF=  -- net=$   0.00"
    trades = int(row["trades"])
    win_rate = row["wins"] / trades * 100.0 if trades else 0.0
    losses = row["gross_losses"]
    pf = row["gross_wins"] / losses if losses else (99.0 if row["gross_wins"] else 0.0)
    roi = row["net_pnl"] / capital * 100.0
    return f"trades={trades:3d} WR={win_rate:5.1f}% PF={pf:5.2f} net=${row['net_pnl']:+8.2f} contrib={roi:+6.2f}%"


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare supplied TradingView strategy setups")
    parser.add_argument("--days", type=int, default=30, help="Lookback days for all timeframes (default: 30)")
    parser.add_argument("--capital", type=float, default=None, help="Initial capital USD")
    parser.add_argument("--symbols", type=str, default=None, help="Comma-separated symbols; default is configured universe")
    parser.add_argument("--config", type=str, default=None, help="Config JSON path")
    args = parser.parse_args()
    if args.days < 30:
        parser.error("--days must be at least 30 for a minimum 1m/15m comparison window")

    base_config = load_config(args.config)
    if args.capital is not None:
        base_config.initial_capital_usd = args.capital

    client = DeltaRestClient(base_url=base_config.prod_rest_url)
    universe = DeltaUniverse(
        client=client,
        crypto_only=base_config.scanner.crypto_only,
        excluded_symbols=base_config.scanner.excluded_symbols,
        allowed_crypto_symbols=base_config.scanner.allowed_crypto_symbols,
        allowed_gold_symbols=base_config.scanner.allowed_gold_symbols,
        allowed_silver_symbols=base_config.scanner.allowed_silver_symbols,
        restrict_to_allowlist=base_config.scanner.restrict_to_allowlist,
    )
    available = universe.refresh_products()
    requested = (
        [symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()]
        if args.symbols
        else list(available)
    )
    selected = [symbol for symbol in requested if symbol in available]
    for symbol in sorted(set(requested) - set(selected)):
        print(f"Skipping {symbol}: not an available configured Delta perpetual")
    if not selected:
        parser.error("No requested symbols are available in the configured Delta universe")

    end_ts = int(time.time())
    start_ts = end_ts - args.days * 86400
    datasets: Dict[str, Dict[str, CandleSeries]] = {}
    products: Dict[str, ProductSpec] = {}
    for symbol in selected:
        print(f"Fetching {symbol} ({args.days} days)...", flush=True)
        timeframe_data: Dict[str, CandleSeries] = {}
        for timeframe in TIMEFRAMES:
            series = client.get_candles(symbol, timeframe, start_ts=start_ts, end_ts=end_ts)
            if len(series) > 210:
                timeframe_data[timeframe] = series
            time.sleep(0.08)
        if set(TIMEFRAMES).issubset(timeframe_data):
            datasets[symbol] = timeframe_data
            products[symbol] = available[symbol]
            print("  " + ", ".join(f"{tf}={len(timeframe_data[tf])}" for tf in TIMEFRAMES), flush=True)
        else:
            missing = sorted(set(TIMEFRAMES) - set(timeframe_data))
            print(f"  Skipping {symbol}: insufficient history for {', '.join(missing)}", flush=True)

    if not datasets:
        raise RuntimeError("No requested symbols returned sufficient history on all benchmark timeframes")

    print(
        f"\nBenchmarking {', '.join(STRATEGIES)} across {len(datasets)} symbols "
        f"and 1m/5m/15m entries ({args.days} days).",
        flush=True,
    )
    for name in STRATEGIES:
        cfg = load_config(args.config)
        cfg.initial_capital_usd = base_config.initial_capital_usd
        cfg.scanner.min_signal_score = 58.0
        for params in cfg.strategies.values():
            params.enabled = False
        params = cfg.strategies.get(name)
        if params is None:
            raise RuntimeError(f"Missing strategy configuration for {name}")
        params.enabled = True
        params.timeframes = ENTRY_TIMEFRAMES[name]

        report = WalkForwardBacktester(cfg).run(datasets, products, warmup_bars=300)
        total_losses = sum(row["gross_losses"] for row in report.by_strategy.values())
        total_wins = sum(row["gross_wins"] for row in report.by_strategy.values())
        profit_factor = total_wins / total_losses if total_losses else (99.0 if total_wins else 0.0)
        shortlisted = (
            report.total_trades >= 30
            and profit_factor > 1.0
            and report.roi_pct > 0.0
            and report.max_drawdown_pct < cfg.risk.hard_drawdown_pct
        )
        print(
            f"\n{name}: trades={report.total_trades} WR={report.win_rate_pct:.1f}% "
            f"PF={profit_factor:.2f} ROI={report.roi_pct:+.2f}% "
            f"maxDD={report.max_drawdown_pct:.2f}% fees=${report.total_fees_usd:.2f} "
            f"shortlisted={shortlisted}",
            flush=True,
        )
        for timeframe in ENTRY_TIMEFRAMES[name]:
            key = f"{name}|{timeframe}"
            print(f"  {timeframe:4s} {_metrics(report.by_strategy_timeframe.get(key), base_config.initial_capital_usd)}")
        print("  Symbol/timeframe detail:")
        for symbol in sorted(datasets):
            rows = [
                f"{tf}: {_metrics(report.by_symbol_timeframe.get(f'{symbol}|{tf}'), base_config.initial_capital_usd)}"
                for tf in ENTRY_TIMEFRAMES[name]
            ]
            print(f"    {symbol}: " + " | ".join(rows))

    print("\nHistorical screening is not a guarantee of future performance.")


if __name__ == "__main__":
    main()
