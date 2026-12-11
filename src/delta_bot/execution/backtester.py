"""SPEC-TV-EXEC-001 compliant Walk-Forward Multi-Asset Backtester with Online Adaptive Learning."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional
import numpy as np

from delta_bot.analysis.regime import classify_regime, classify_session
from delta_bot.config import BotConfig
from delta_bot.exchange.delta_client import RESOLUTION_SECONDS
from delta_bot.execution.paper_broker import PaperBroker
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import CandleSeries, ProductSpec, SignalCandidate, TickerSnapshot
from delta_bot.risk.risk_manager import RiskManager
from delta_bot.strategies import (
    BaseStrategy,
    BollingerReversionStrategy,
    ChannelRetestStrategy,
    DonchianBreakoutStrategy,
    DogePivotBreakoutStrategy,
    EthPivotBreakoutStrategy,
    ScalpLiquiditySweepStrategy,
    ScalpVwapMomentumStrategy,
    SupertrendFlipStrategy,
    SwingSqueezeBreakoutStrategy,
    SwingTrendPullbackStrategy,
    VwapEmaExhaustionStrategy,
    VwapHtfTrendStrategy,
)


@dataclass
class BacktestReport:
    initial_capital_usd: float
    final_equity_usd: float
    net_profit_usd: float
    roi_pct: float
    total_trades: int
    wins: int
    losses: int
    win_rate_pct: float
    profit_factor: float
    max_drawdown_pct: float
    avg_leverage: float
    total_fees_usd: float
    by_strategy: Dict[str, Dict[str, float]]
    by_strategy_timeframe: Dict[str, Dict[str, float]]
    by_symbol_timeframe: Dict[str, Dict[str, float]]
    by_symbol: Dict[str, Dict[str, float]]
    learning_buckets: List[Dict]


def _group_trade(
    groups: Dict[str, Dict[str, float]],
    key: str,
    trade: Dict,
) -> None:
    pnl = float(trade["net_pnl_usd"])
    rec = groups.setdefault(
        key,
        {"trades": 0, "wins": 0, "net_pnl": 0.0, "gross_wins": 0.0, "gross_losses": 0.0},
    )
    rec["trades"] += 1
    rec["wins"] += int(pnl > 0.0)
    rec["net_pnl"] = round(rec["net_pnl"] + pnl, 2)
    if pnl > 0.0:
        rec["gross_wins"] = round(rec["gross_wins"] + pnl, 2)
    else:
        rec["gross_losses"] = round(rec["gross_losses"] + abs(pnl), 2)


class WalkForwardBacktester:
    """
    Chronologically replays multi-asset historical Delta Exchange India candles.
    - Enforces 1-bar signal-to-fill latency (signal evaluated on bar t -> filled at bar t+1 open + slippage).
    - Conservative intra-bar SL/TP checks (Liquidation -> SL -> Partial TP1 -> TP2 -> Trailing Ratchet -> Max Hold).
    - Feeds every closed trade sequentially into AdaptiveLearner so out-of-sample learning works identically to live.
    """

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def _build_strategies(self) -> List[BaseStrategy]:
        scfg = self.config.strategies
        mapping = {
            "scalp_vwap": ScalpVwapMomentumStrategy,
            "scalp_sweep": ScalpLiquiditySweepStrategy,
            "swing_squeeze": SwingSqueezeBreakoutStrategy,
            "swing_pullback": SwingTrendPullbackStrategy,
            "donchian_breakout": DonchianBreakoutStrategy,
            "supertrend_flip": SupertrendFlipStrategy,
            "bollinger_reversion": BollingerReversionStrategy,
            "channel_retest": ChannelRetestStrategy,
            "pivot_doge": DogePivotBreakoutStrategy,
            "pivot_eth": EthPivotBreakoutStrategy,
            "vwap_htf_trend": VwapHtfTrendStrategy,
            "vwap_ema_exhaustion": VwapEmaExhaustionStrategy,
        }
        out: List[BaseStrategy] = []
        for name, cls in mapping.items():
            p = scfg.get(name)
            if p is None or p.enabled:
                out.append(cls(params=p))
        return out

    def run(
        self,
        datasets: Dict[str, Dict[str, CandleSeries]],  # symbol -> timeframe -> CandleSeries
        products: Dict[str, ProductSpec],
        warmup_bars: int = 100,
    ) -> BacktestReport:
        store = BotStore(":memory:")
        learner = AdaptiveLearner(store, self.config.learning)
        risk = RiskManager(self.config, store)
        broker = PaperBroker(self.config, store, learner)
        strategies = self._build_strategies()
        # Map (symbol, timeframe) -> strategies configured for that symbol & timeframe
        strategies_by_sym_tf: Dict[tuple[str, str], List[BaseStrategy]] = {}
        for sym in datasets:
            for strat in strategies:
                params = self.config.strategies.get(strat.name)
                timeframes = params.timeframes_for(sym) if params else getattr(strat, "params").timeframes
                for timeframe in timeframes:
                    strategies_by_sym_tf.setdefault((sym, timeframe), []).append(strat)

        # Determine finest timeframe per symbol for non-duplicated price tick monitoring
        tf_order = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}
        finest_tf: Dict[str, str] = {}
        for sym, tf_map in datasets.items():
            finest_tf[sym] = min(tf_map.keys(), key=lambda t: tf_order.get(t, 9999))

        # Build unified chronological event timeline across (symbol, timeframe, bar_index)
        events: List[tuple[float, str, str, int]] = []
        for sym, tf_map in datasets.items():
            for tf, ser in tf_map.items():
                for idx in range(warmup_bars, len(ser) - 1):
                    events.append((float(ser.timestamps[idx]), sym, tf, idx))
        events.sort(key=lambda x: x[0])

        peak_eq = self.config.initial_capital_usd
        max_dd_pct = 0.0
        htf_map = {"1m": "1h", "5m": "1h", "15m": "1h", "1h": "4h", "4h": "4h"}

        # Track most recent known price per symbol for accurate portfolio equity
        last_prices: Dict[str, float] = {}
        pending_signals: List[tuple[SignalCandidate, int]] = []  # (signal, execute_after_ts)
        active_symbols: set[str] = set()

        for bar_ts, sym, tf, idx in events:
            ser = datasets[sym][tf]
            spec = products[sym]
            next_open = float(ser.opens[idx + 1])
            next_high = float(ser.highs[idx + 1])
            next_low = float(ser.lows[idx + 1])
            next_close = float(ser.closes[idx + 1])
            next_ts = float(ser.timestamps[idx + 1])
            last_prices[sym] = float(ser.closes[idx])

            # 1. Execute any armed pending signals for this symbol at next_open (1-bar latency)
            portfolio_dirty = False
            still_pending = []
            for sig, arm_ts in pending_signals:
                if sig.symbol == sym and next_ts >= arm_ts:
                    sig_exec = SignalCandidate(**{**sig.__dict__, "entry_price": next_open})
                    acct = broker.get_account_summary(last_prices)
                    open_pos = broker.get_open_positions(include_shadow=True)
                    if sig_exec.shadow_only:
                        broker.open_shadow_position(sig_exec, spec, now_ts=next_ts)
                        active_symbols.add(sym)
                        portfolio_dirty = True
                    else:
                        dec = risk.evaluate_candidate(sig_exec, spec, acct["equity_usd"], open_pos, next_ts)
                        if dec.approved and dec.plan is not None:
                            opened = broker.open_position(dec.plan, spec, now_ts=next_ts, is_shadow=False)
                            if opened is not None:
                                active_symbols.add(sym)
                                portfolio_dirty = True
                else:
                    still_pending.append((sig, arm_ts))
            pending_signals = still_pending

            # 2. Simulate intra-bar adverse & favorable price excursions conservatively on finest timeframe
            open_for_sym = (
                [p for p in broker.get_open_positions(include_shadow=True) if p.symbol == sym]
                if tf == finest_tf[sym] and sym in active_symbols
                else []
            )
            if open_for_sym:
                for p in open_for_sym:
                    adverse_px = next_low if p.side == "long" else next_high
                    favorable_px = next_high if p.side == "long" else next_low
                    # Conservative order: Open -> Adverse (SL/Liq checked first!) -> Favorable (TP1/TP2)
                    # Trailing SL ratchets at bar close so intra-bar noise cannot falsely hit a newly raised trail
                    for check_px in (next_open, adverse_px, favorable_px):
                        snap = TickerSnapshot(
                            symbol=sym,
                            product_id=spec.product_id,
                            mark_price=check_px,
                            spot_price=check_px,
                            best_bid=check_px,
                            best_ask=check_px,
                            volume_contracts=0.0,
                            turnover_usd=0.0,
                            oi_usd=0.0,
                            funding_rate_pct=0.01,
                            price_change_24h_pct=0.0,
                            timestamp=next_ts,
                        )
                        closed_now = broker.process_market_ticks({sym: snap}, products, now_ts=next_ts)
                        if closed_now:
                            portfolio_dirty = True
                            if not any(p.symbol == sym for p in broker.get_open_positions(include_shadow=True)):
                                active_symbols.discard(sym)
                            break
                    else:
                        # Bar close updates trailing ratchet cleanly without re-evaluating against same-bar wicks
                        close_snap = TickerSnapshot(
                            symbol=sym,
                            product_id=spec.product_id,
                            mark_price=next_close,
                            spot_price=next_close,
                            best_bid=next_close,
                            best_ask=next_close,
                            volume_contracts=0.0,
                            turnover_usd=0.0,
                            oi_usd=0.0,
                            funding_rate_pct=0.01,
                            price_change_24h_pct=0.0,
                            timestamp=next_ts,
                        )
                        closed_now = broker.process_market_ticks({sym: close_snap}, products, now_ts=next_ts)
                        if closed_now:
                            portfolio_dirty = True
                            if not any(
                                p.symbol == sym for p in broker.get_open_positions(include_shadow=True)
                            ):
                                active_symbols.discard(sym)

            best_sig: Optional[SignalCandidate] = None
            timeframe_strategies = strategies_by_sym_tf.get((sym, tf), [])
            if timeframe_strategies:
                # 3. Evaluate only configured entry timeframes, using confirmed history (zero lookahead).
                window_start = max(0, idx + 1 - 260)
                sub = CandleSeries(
                    symbol=sym,
                    timeframe=tf,
                    timestamps=ser.timestamps[window_start : idx + 1],
                    opens=ser.opens[window_start : idx + 1],
                    highs=ser.highs[window_start : idx + 1],
                    lows=ser.lows[window_start : idx + 1],
                    closes=ser.closes[window_start : idx + 1],
                    volumes=ser.volumes[window_start : idx + 1],
                )
                htf_tf = htf_map.get(tf, "1h")
                htf_ser = None
                if htf_tf in datasets[sym]:
                    full_htf = datasets[sym][htf_tf]
                    htf_closed_by = bar_ts - RESOLUTION_SECONDS.get(htf_tf, 0)
                    idx_h = int(np.searchsorted(full_htf.timestamps, htf_closed_by, side="right"))
                    if idx_h >= 60:
                        h_start = max(0, idx_h - 300)
                        htf_ser = CandleSeries(
                            symbol=sym,
                            timeframe=htf_tf,
                            timestamps=full_htf.timestamps[h_start:idx_h],
                            opens=full_htf.opens[h_start:idx_h],
                            highs=full_htf.highs[h_start:idx_h],
                            lows=full_htf.lows[h_start:idx_h],
                            closes=full_htf.closes[h_start:idx_h],
                            volumes=full_htf.volumes[h_start:idx_h],
                        )

                regime = classify_regime(sub.highs, sub.lows, sub.closes)
                session = classify_session(bar_ts)
                blocked_sessions = {s.lower() for s in self.config.scanner.blocked_sessions}
                high_chop_sessions = {s.lower() for s in self.config.scanner.high_chop_sessions}
                if session.lower() not in blocked_sessions:
                    min_score = (
                        self.config.scanner.high_chop_min_score
                        if session.lower() in high_chop_sessions
                        else self.config.scanner.min_signal_score
                    )
                    for strat in timeframe_strategies:
                        sig = strat.evaluate(sub, spec, ticker=None, regime=regime, session=session, htf_series=htf_ser)
                        if sig is None:
                            continue
                        p = self.config.strategies.get(strat.name)
                        if p is not None:
                            sig.max_hold_hours = p.max_hold_for(tf)
                        sig = learner.apply_learning(sig)
                        if sig.effective_score >= min_score or sig.shadow_only:
                            if best_sig is None or sig.effective_score > best_sig.effective_score:
                                best_sig = sig

            if best_sig is not None and not any(s.symbol == sym for s, _ in pending_signals):
                pending_signals.append((best_sig, next_ts))

            # The finest available timeframe already provides the portfolio's highest-resolution mark.
            if tf == finest_tf[sym] and (sym in active_symbols or portfolio_dirty):
                acct = broker.get_account_summary(last_prices)
                eq = acct["equity_usd"]
                peak_eq = max(peak_eq, eq)
                dd = ((peak_eq - eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd)

        # Flatten any open trades at end of backtest
        final_ts = events[-1][0] if events else 0.0
        for p in broker.get_open_positions(include_shadow=True):
            px = last_prices.get(p.symbol, p.entry_price)
            spec = products[p.symbol]
            broker._close_position(p, px, "BACKTEST_EOD_CLOSE", spec, final_ts)

        acct_end = broker.get_account_summary(last_prices)
        trades = store.get_recent_trades(limit=5000, include_shadow=False)
        wins = [t for t in trades if t["net_pnl_usd"] > 0]
        losses = [t for t in trades if t["net_pnl_usd"] <= 0]
        gross_win = sum(t["net_pnl_usd"] for t in wins)
        gross_loss = abs(sum(t["net_pnl_usd"] for t in losses))
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

        by_strat: Dict[str, Dict[str, float]] = {}
        by_strat_tf: Dict[str, Dict[str, float]] = {}
        by_sym_tf: Dict[str, Dict[str, float]] = {}
        by_sym: Dict[str, Dict[str, float]] = {}
        for t in trades:
            for grp, key in ((by_strat, t["strategy"]), (by_sym, t["symbol"])):
                _group_trade(grp, key, t)
            _group_trade(by_strat_tf, f"{t['strategy']}|{t['timeframe']}", t)
            _group_trade(by_sym_tf, f"{t['symbol']}|{t['timeframe']}", t)

        avg_lev = sum(t["leverage"] for t in trades) / len(trades) if trades else 0.0
        total_fees = sum(t["fees_usd"] for t in trades)
        buckets = store.get_all_learning_buckets()
        store.close()

        final_eq = acct_end["equity_usd"]
        net_profit = final_eq - self.config.initial_capital_usd
        return BacktestReport(
            initial_capital_usd=self.config.initial_capital_usd,
            final_equity_usd=round(final_eq, 2),
            net_profit_usd=round(net_profit, 2),
            roi_pct=round(net_profit / self.config.initial_capital_usd * 100.0, 2),
            total_trades=len(trades),
            wins=len(wins),
            losses=len(losses),
            win_rate_pct=round((len(wins) / len(trades) * 100.0) if trades else 0.0, 2),
            profit_factor=round(pf, 3),
            max_drawdown_pct=round(max_dd_pct, 2),
            avg_leverage=round(avg_lev, 2),
            total_fees_usd=round(total_fees, 2),
            by_strategy=by_strat,
            by_strategy_timeframe=by_strat_tf,
            by_symbol_timeframe=by_sym_tf,
            by_symbol=by_sym,
            learning_buckets=buckets,
        )
