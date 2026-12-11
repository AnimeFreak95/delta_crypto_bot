"""2-stage Market Scanner across all Delta Exchange India crypto perpetuals."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import time
from typing import Dict, List, Optional, Tuple

from delta_bot.analysis.regime import classify_regime, classify_session
from delta_bot.config import BotConfig
from delta_bot.exchange.delta_client import RESOLUTION_SECONDS, DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import CandleSeries, ProductSpec, SignalCandidate, TickerSnapshot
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

logger = logging.getLogger(__name__)


def trim_incomplete_bar(series: CandleSeries, now_ts: float) -> CandleSeries:
    """Drop the currently forming candle so strategies never evaluate unconfirmed live bars."""
    if len(series) == 0:
        return series
    sec = RESOLUTION_SECONDS.get(series.timeframe, 60)
    last_bar_start = float(series.timestamps[-1])
    if last_bar_start + sec > now_ts:
        if len(series) == 1:
            return series
        return CandleSeries(
            symbol=series.symbol,
            timeframe=series.timeframe,
            timestamps=series.timestamps[:-1],
            opens=series.opens[:-1],
            highs=series.highs[:-1],
            lows=series.lows[:-1],
            closes=series.closes[:-1],
            volumes=series.volumes[:-1],
        )
    return series


class MarketScanner:
    """
    Stage 1: Filters all ~190+ Delta India crypto perpetuals by liquidity, spread, and volatility/funding activity.
    Stage 2: Fetches MTF candles for top candidates, runs all enabled strategies, applies AdaptiveLearner, and ranks setups.
    """

    def __init__(
        self,
        client: DeltaRestClient,
        universe: DeltaUniverse,
        config: BotConfig,
        learner: AdaptiveLearner,
    ) -> None:
        self.client = client
        self.universe = universe
        self.config = config
        self.learner = learner
        self.strategies: List[BaseStrategy] = self._build_strategies()

    def _build_strategies(self) -> List[BaseStrategy]:
        scfg = self.config.strategies
        strat_map = {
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
        enabled: List[BaseStrategy] = []
        for name, cls in strat_map.items():
            params = scfg.get(name)
            if params is None or params.enabled:
                enabled.append(cls(params=params))
        return enabled

    def select_top_candidates(self, tickers: Dict[str, TickerSnapshot]) -> List[TickerSnapshot]:
        sc = self.config.scanner
        pinned = set(sc.pinned_symbols) | set(sc.allowed_gold_symbols) | set(sc.allowed_silver_symbols)
        allowlist = (
            set(sc.allowed_crypto_symbols) | set(sc.allowed_gold_symbols) | set(sc.allowed_silver_symbols)
        )
        eligible: List[Tuple[float, TickerSnapshot]] = []

        for sym, snap in tickers.items():
            if sc.restrict_to_allowlist and allowlist and sym not in allowlist:
                continue
            is_pinned = sym in pinned
            if snap.turnover_usd < sc.min_24h_turnover_usd:
                continue
            if snap.spread_bps > 45.0 and not is_pinned:
                continue

            # Pre-score liquidity + movement + open interest + funding anomaly
            liq_score = min(40.0, (snap.turnover_usd / 5_000_000.0) * 15.0)
            move_score = min(30.0, abs(snap.price_change_24h_pct) * 2.5)
            fund_score = min(15.0, abs(snap.funding_rate_pct) * 250.0)
            spread_bonus = max(0.0, 15.0 - snap.spread_bps * 0.6)
            pin_bonus = 20.0 if is_pinned else 0.0
            pre_score = liq_score + move_score + fund_score + spread_bonus + pin_bonus
            eligible.append((pre_score, snap))

        eligible.sort(key=lambda item: item[0], reverse=True)
        return [snap for _, snap in eligible[: sc.max_universe_candidates]]

    def _strategy_timeframes(self, strat: BaseStrategy, symbol: Optional[str] = None) -> List[str]:
        params = self.config.strategies.get(strat.name)
        if params is None:
            return list(getattr(strat, "params").timeframes)
        if symbol is not None:
            return list(params.timeframes_for(symbol))
        tfs = set() if params.only_symbol_timeframes else set(params.timeframes)
        for sym_tfs in params.symbol_timeframes.values():
            tfs.update(sym_tfs)
        return sorted(tfs)

    def _required_timeframes(self) -> List[str]:
        tfs = set()
        for strat in self.strategies:
            tfs.update(self._strategy_timeframes(strat))
        # Ensure HTF references exist for 1m/5m/15m -> 1h and 1h -> 4h
        if "1m" in tfs or "5m" in tfs or "15m" in tfs:
            tfs.add("1h")
        if "1h" in tfs:
            tfs.add("4h")
        return sorted(tfs)

    def _required_symbol_timeframes(self, symbol: str) -> List[str]:
        tfs = set()
        for strat in self.strategies:
            tfs.update(self._strategy_timeframes(strat, symbol))
        if "1m" in tfs or "5m" in tfs or "15m" in tfs:
            tfs.add("1h")
        if "1h" in tfs:
            tfs.add("4h")
        return sorted(tfs)

    def scan(
        self,
        tickers: Optional[Dict[str, TickerSnapshot]] = None,
    ) -> Tuple[List[SignalCandidate], Dict[str, TickerSnapshot]]:
        now_ts = time.time()
        all_tickers = tickers if tickers is not None else self.universe.fetch_crypto_tickers()
        candidates = self.select_top_candidates(all_tickers)
        bars = self.config.scanner.candle_lookback_bars

        candle_cache: Dict[Tuple[str, str], CandleSeries] = {}

        def _fetch(sym: str, tf: str) -> Tuple[str, str, Optional[CandleSeries]]:
            try:
                raw = self.client.get_candles(sym, tf, bars=bars)
                return sym, tf, trim_incomplete_bar(raw, now_ts)
            except Exception as exc:
                logger.debug("Candle fetch failed for %s %s: %s", sym, tf, exc)
                return sym, tf, None

        tasks = [(snap.symbol, tf) for snap in candidates for tf in self._required_symbol_timeframes(snap.symbol)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_fetch, sym, tf) for sym, tf in tasks]
            for fut in as_completed(futs):
                sym, tf, ser = fut.result()
                if ser is not None and len(ser) > 30:
                    candle_cache[(sym, tf)] = ser

        raw_signals: List[SignalCandidate] = []
        htf_map = {"1m": "1h", "5m": "1h", "15m": "1h", "1h": "4h", "4h": "4h"}
        blocked_sessions = {s.lower() for s in self.config.scanner.blocked_sessions}
        high_chop_sessions = {s.lower() for s in self.config.scanner.high_chop_sessions}

        for snap in candidates:
            spec = self.universe.get_spec(snap.symbol)
            if spec is None:
                continue
            for strat in self.strategies:
                params = self.config.strategies.get(strat.name)
                tf_list = self._strategy_timeframes(strat, snap.symbol)
                for tf in tf_list:
                    series = candle_cache.get((snap.symbol, tf))
                    if series is None or len(series) < 65:
                        continue
                    htf_series = candle_cache.get((snap.symbol, htf_map.get(tf, "1h")))
                    regime = classify_regime(series.highs, series.lows, series.closes)
                    session = classify_session(float(series.timestamps[-1]))
                    if session.lower() in blocked_sessions:
                        continue
                    sig = strat.evaluate(
                        series=series,
                        spec=spec,
                        ticker=snap,
                        regime=regime,
                        session=session,
                        htf_series=htf_series,
                    )
                    if sig is None:
                        continue
                    if params is not None:
                        sig.max_hold_hours = params.max_hold_for(tf)
                    sig = self.learner.apply_learning(sig)
                    min_score = (
                        self.config.scanner.high_chop_min_score
                        if session.lower() in high_chop_sessions
                        else self.config.scanner.min_signal_score
                    )
                    if sig.effective_score >= min_score or sig.shadow_only:
                        raw_signals.append(sig)

        # Keep top-scoring signal per symbol to avoid conflicting dual positions
        best_per_symbol: Dict[str, SignalCandidate] = {}
        for sig in raw_signals:
            prev = best_per_symbol.get(sig.symbol)
            if prev is None or sig.effective_score > prev.effective_score:
                best_per_symbol[sig.symbol] = sig

        ranked = sorted(best_per_symbol.values(), key=lambda s: s.effective_score, reverse=True)
        return ranked, all_tickers
