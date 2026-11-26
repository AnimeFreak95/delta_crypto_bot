"""Donchian breakout retest strategy for 1h / 4h entries."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class ChannelRetestStrategy(BaseStrategy):
    name = "channel_retest"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=96.0,
            partial_tp_r=1.5,
            partial_tp_pct=0.35,
            trail_trigger_r=1.6,
            trail_atr_mult=2.1,
        )

    def evaluate(
        self,
        series: CandleSeries,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot],
        regime: RegimeType,
        session: str,
        htf_series: Optional[CandleSeries] = None,
    ) -> Optional[SignalCandidate]:
        if len(series) < 210 or regime == "high_vol_chop":
            return None

        h, l, c = series.highs, series.lows, series.closes
        resistance = float(np.max(h[-22:-2]))
        support = float(np.min(l[-22:-2]))
        atr_now = float(atr(h, l, c, 14)[-1])
        adx_values, plus_di, minus_di = adx(h, l, c, 14)
        ema50, ema200 = ema(c, 50), ema(c, 200)
        if atr_now <= 0 or adx_values[-1] < 17.0:
            return None

        htf_bull = htf_series is None or len(htf_series) < 55
        htf_bear = htf_bull
        if htf_series is not None and len(htf_series) >= 55:
            htf_ema = ema(htf_series.closes, 50)
            htf_bull = htf_series.closes[-1] > htf_ema[-1]
            htf_bear = htf_series.closes[-1] < htf_ema[-1]

        side = None
        if (
            c[-2] > resistance and l[-1] <= resistance + 0.25 * atr_now
            and c[-1] > resistance and c[-1] > series.opens[-1]
            and ema50[-1] > ema200[-1] and plus_di[-1] > minus_di[-1] and htf_bull
        ):
            side = "long"
        elif (
            c[-2] < support and h[-1] >= support - 0.25 * atr_now
            and c[-1] < support and c[-1] < series.opens[-1]
            and ema50[-1] < ema200[-1] and minus_di[-1] > plus_di[-1] and htf_bear
        ):
            side = "short"
        if side is None:
            return None

        structure = analyze_market_structure(h, l, c, left=4, right=4)
        sl, tp1, tp2 = build_technical_levels(
            side, float(c[-1]), atr_now, structure, spec, 0.01, 0.05, 1.8, 3.5,
            self.params.partial_tp_r, 2.6, 0.45,
        )
        patterns = detect_candle_patterns(
            series.opens, h, l, c, np.full(len(c), 50.0), structure
        )
        matched = patterns.bull_patterns if side == "long" else patterns.bear_patterns
        return SignalCandidate(
            symbol=spec.symbol, product_id=spec.product_id, strategy=self.name, style="swing",
            timeframe=series.timeframe, side=side, entry_price=float(c[-1]), stop_loss=sl,
            take_profit_1=tp1, take_profit_2=tp2, atr=atr_now,
            raw_score=float(np.clip(60.0 + min(10.0, (float(adx_values[-1]) - 17.0) * 0.5), 0, 100)),
            regime=regime, session=session, candle_patterns=matched,
            indicators_summary={"retest_resistance": resistance, "retest_support": support,
                                "adx": round(float(adx_values[-1]), 2)},
            rationale=f"{side.title()} retest and reclaim of the prior 20-bar channel",
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours, partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r, trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )
