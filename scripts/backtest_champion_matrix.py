"""Parallel walk-forward backtest matrix for LTF & Champion Pine Script strategies per symbol."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import time
from typing import Dict, List, Tuple

from delta_bot.config import StrategyParams, load_config
from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.execution.backtester import WalkForwardBacktester
from delta_bot.models import CandleSeries, ProductSpec


DEFAULT_SYMBOLS = [
    "BTCUSD",
    "ETHUSD",
    "SOLUSD",
    "DOGEUSD",
    "XRPUSD",
    "AVAXUSD",
    "XAUTUSD",
    "SLVONUSD",
]

STRATEGY_TEST_GRID: Dict[str, List[str]] = {
    "scalp_vwap": ["5m", "15m"],
    "scalp_sweep": ["5m", "15m"],
    "swing_squeeze": ["5m", "15m", "1h"],
    "swing_pullback": ["5m", "15m", "1h"],
    "supertrend_flip": ["15m", "1h"],
    "vwap_ema_exhaustion": ["5m", "15m"],
}

TIMEFRAMES = ("5m", "15m", "1h")
HTF_MAP = {"1m": "1h", "5m": "1h", "15m": "1h", "1h": "4h"}


def _run_one(
    args_tuple: Tuple[str, str, Dict[str, Dict[str, CandleSeries]], Dict[str, ProductSpec]]
) -> Tuple[str, str, dict]:
    strat_name, tf, sub_datasets, products = args_tuple
    cfg = load_config()
    cfg.scanner.min_signal_score = 58.0
    for p in cfg.strategies.values():
        p.enabled = False
    if strat_name not in cfg.strategies:
        cfg.strategies[strat_name] = StrategyParams(enabled=True, timeframes=[tf])
    else:
        cfg.strategies[strat_name].enabled = True
        cfg.strategies[strat_name].timeframes = [tf]

    report = WalkForwardBacktester(cfg).run(sub_datasets, products, warmup_bars=210)
    return strat_name, tf, {
        "trades": report.total_trades,
        "wr": report.win_rate_pct,
        "pf": report.profit_factor,
        "roi": report.roi_pct,
        "dd": report.max_drawdown_pct,
        "fees": report.total_fees_usd,
        "by_symbol_timeframe": report.by_symbol_timeframe,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Parallel backtest of LTF & Champion Pine strategies")
    parser.add_argument("--days", type=int, default=21)
    parser.add_argument("--include-1m", action="store_true")
    parser.add_argument("--symbols", type=str, default=",".join(DEFAULT_SYMBOLS))
    args = parser.parse_args()

    tfs_to_fetch = ("1m", "5m", "15m", "1h") if args.include_1m else TIMEFRAMES
    grid = dict(STRATEGY_TEST_GRID)
    if args.include_1m:
        for k in ("scalp_vwap", "scalp_sweep", "vwap_ema_exhaustion"):
            grid[k] = ["1m"] + grid[k]

    base_config = load_config()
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
    selected = [s.strip().upper() for s in args.symbols.split(",") if s.strip().upper() in available]

    end_ts = int(time.time())
    start_ts = end_ts - args.days * 86400
    datasets: Dict[str, Dict[str, CandleSeries]] = {}
    products: Dict[str, ProductSpec] = {}
    for sym in selected:
        print(f"Fetching {sym} ({args.days}d)...", flush=True)
        tf_map: Dict[str, CandleSeries] = {}
        for tf in tfs_to_fetch:
            ser = client.get_candles(sym, tf, start_ts=start_ts, end_ts=end_ts)
            if len(ser) > 210:
                tf_map[tf] = ser
            time.sleep(0.05)
        if set(tfs_to_fetch).issubset(tf_map):
            datasets[sym] = tf_map
            products[sym] = available[sym]
            print("  " + ", ".join(f"{tf}={len(tf_map[tf])}" for tf in tfs_to_fetch), flush=True)

    tasks = []
    for strat_name, tfs in grid.items():
        for tf in tfs:
            htf = HTF_MAP.get(tf, "1h")
            sub_datasets = {
                sym: {k: v for k, v in tf_dict.items() if k in (tf, htf)}
                for sym, tf_dict in datasets.items()
            }
            tasks.append((strat_name, tf, sub_datasets, products))

    print(f"\n=== RUNNING {len(tasks)} PARALLEL BACKTESTS ACROSS {len(datasets)} SYMBOLS ({args.days}d) ===", flush=True)
    results: List[Tuple[str, str, dict]] = []
    with ProcessPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_run_one, t) for t in tasks]
        for fut in as_completed(futs):
            strat_name, tf, res = fut.result()
            results.append((strat_name, tf, res))
            print(
                f"{strat_name:22s} [{tf:3s}] -> trades={res['trades']:3d} WR={res['wr']:5.1f}% "
                f"PF={res['pf']:5.2f} ROI={res['roi']:+6.2f}% maxDD={res['dd']:5.2f}% fees=${res['fees']:.2f}",
                flush=True,
            )

    best_per_symbol: Dict[str, List[tuple]] = {sym: [] for sym in datasets}
    for strat_name, tf, res in results:
        for sym in sorted(datasets):
            row = res["by_symbol_timeframe"].get(f"{sym}|{tf}")
            if row and row["trades"] >= 2:
                losses = row["gross_losses"]
                spf = row["gross_wins"] / losses if losses else (99.0 if row["gross_wins"] else 0.0)
                swr = row["wins"] / row["trades"] * 100.0
                if row["net_pnl"] > 0 and spf >= 1.15:
                    best_per_symbol[sym].append(
                        (row["net_pnl"], spf, swr, int(row["trades"]), strat_name, tf)
                    )

    print("\n=== BEST PROFITABLE STRATEGY + TIMEFRAME PER SYMBOL ===")
    for sym in sorted(best_per_symbol):
        winners = sorted(best_per_symbol[sym], reverse=True)
        if not winners:
            print(f"  {sym:10s}: none profitable with >=2 trades")
        else:
            top = ", ".join(
                f"{st}({tf}): ${pnl:+.2f} PF={pf:.2f} WR={wr:.0f}% n={n}"
                for pnl, pf, wr, n, st, tf in winners[:4]
            )
            print(f"  {sym:10s}: {top}")


if __name__ == "__main__":
    main()
