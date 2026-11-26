"""Compare candidate strategies on Delta historical candles with the existing walk-forward simulator."""

from __future__ import annotations

import argparse
import time
from typing import Dict, List

from delta_bot.config import load_config
from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.execution.backtester import WalkForwardBacktester
from delta_bot.models import CandleSeries, ProductSpec


CANDIDATES = ("donchian_breakout", "supertrend_flip", "bollinger_reversion", "channel_retest")
TIMEFRAMES = ("1h", "4h")


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward comparison of new candidate strategies")
    parser.add_argument("--days", type=int, default=365, help="Historical lookback days (default: 365)")
    parser.add_argument("--capital", type=float, default=None, help="Initial capital USD")
    parser.add_argument("--symbols", type=str, default=None, help="Comma-separated symbols; default is configured allowlist")
    parser.add_argument("--config", type=str, default=None, help="Config JSON path")
    args = parser.parse_args()
    if args.days < 90:
        parser.error("--days must be at least 90 for a meaningful multi-timeframe comparison")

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
        [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        if args.symbols
        else list(available)
    )
    selected = [symbol for symbol in requested if symbol in available]
    missing = sorted(set(requested) - set(selected))
    for symbol in missing:
        print(f"Skipping {symbol}: not an available configured Delta perpetual")
    if not selected:
        parser.error("No requested symbols are available in the configured Delta universe")

    end_ts = int(time.time())
    start_ts = end_ts - args.days * 86400
    datasets: Dict[str, Dict[str, CandleSeries]] = {}
    products: Dict[str, ProductSpec] = {}
    for symbol in selected:
        print(f"Fetching {symbol} ({args.days} days)...", flush=True)
        tf_map: Dict[str, CandleSeries] = {}
        for timeframe in TIMEFRAMES:
            series = client.get_candles(symbol, timeframe, start_ts=start_ts, end_ts=end_ts)
            if len(series) > 210:
                tf_map[timeframe] = series
            time.sleep(0.08)
        if tf_map:
            datasets[symbol] = tf_map
            products[symbol] = available[symbol]
            print("  " + ", ".join(f"{tf}={len(series)} bars" for tf, series in tf_map.items()), flush=True)
        else:
            print("  No usable history; skipping.", flush=True)

    if not datasets:
        raise RuntimeError("Delta returned no usable historical candles for the requested universe")

    print(f"\nBenchmarking {len(CANDIDATES)} strategies across {len(datasets)} symbols.", flush=True)
    results: List[dict] = []
    for name in CANDIDATES:
        cfg = load_config(args.config)
        cfg.initial_capital_usd = base_config.initial_capital_usd
        cfg.scanner.min_signal_score = 58.0
        for params in cfg.strategies.values():
            params.enabled = False
        if name not in cfg.strategies:
            raise RuntimeError(f"Missing strategy configuration for {name}")
        cfg.strategies[name].enabled = True
        report = WalkForwardBacktester(cfg).run(datasets, products, warmup_bars=210)
        result = {
            "strategy": name,
            "symbols": len(datasets),
            "trades": report.total_trades,
            "win_rate_pct": report.win_rate_pct,
            "profit_factor": report.profit_factor,
            "roi_pct": report.roi_pct,
            "max_drawdown_pct": report.max_drawdown_pct,
            "fees_usd": report.total_fees_usd,
        }
        # A candidate is only recommended when it has a meaningful sample, positive net edge,
        # and drawdown below the bot's configured hard-halt threshold.
        result["shortlisted"] = (
            report.total_trades >= 30
            and report.profit_factor > 1.0
            and report.roi_pct > 0.0
            and report.max_drawdown_pct < cfg.risk.hard_drawdown_pct
        )
        results.append(result)
        print(
            f"{name:24s} trades={report.total_trades:4d} WR={report.win_rate_pct:5.1f}% "
            f"PF={report.profit_factor:5.2f} ROI={report.roi_pct:+7.2f}% "
            f"maxDD={report.max_drawdown_pct:5.2f}% fees=${report.total_fees_usd:.2f} "
            f"shortlisted={result['shortlisted']}",
            flush=True,
        )

    shortlisted = [r["strategy"] for r in results if r["shortlisted"]]
    print("\nCandidates meeting the screening criteria:", ", ".join(shortlisted) if shortlisted else "none")
    print("Shortlisting is historical evidence only, not a guarantee of future performance.")


if __name__ == "__main__":
    main()
