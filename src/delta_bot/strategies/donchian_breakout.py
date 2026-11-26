"""Donchian channel breakout strategy for 1h / 4h trend continuation."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema, relative_volume
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class DonchianBreakoutStrategy(BaseStrategy):
    name = "donchian_breakout"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=96.0,
            partial_tp_r=1.6,
            partial_tp_pct=0.35,
            trail_trigger_r=1.7,
            trail_atr_mult=2.2,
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
        if len(series) < 205 or regime == "high_vol_chop":
            return None

        h, l, c, v = series.highs, series.lows, series.closes, series.volumes
        upper = float(np.max(h[-21:-1]))
        lower = float(np.min(l[-21:-1]))
        atr_now = float(atr(h, l, c, 14)[-1])
        adx_arr, plus_di, minus_di = adx(h, l, c, 14)
        ema50, ema200 = ema(c, 50), ema(c, 200)
        rvol_now = float(relative_volume(v, 20)[-1])
        if atr_now <= 0 or rvol_now < 1.05 or adx_arr[-1] < 20.0:
            return None

        htf_bull = htf_series is None or len(htf_series) < 55
        htf_bear = htf_bull
        if htf_series is not None and len(htf_series) >= 55:
            htf_ema = ema(htf_series.closes, 50)
            htf_bull = htf_series.closes[-1] > htf_ema[-1]
            htf_bear = htf_series.closes[-1] < htf_ema[-1]

        side = None
        matched: list[str] = []
        score = 0.0
        if c[-2] <= upper and c[-1] > upper and ema50[-1] > ema200[-1] and plus_di[-1] > minus_di[-1] and htf_bull:
            side = "long"
            score = 59.0 + min(10.0, max(0.0, (float(adx_arr[-1]) - 20.0) * 0.5))
            matched = detect_candle_patterns(
                series.opens, h, l, c, np.full(len(c), 50.0), analyze_market_structure(h, l, c)
            ).bull_patterns
        elif c[-2] >= lower and c[-1] < lower and ema50[-1] < ema200[-1] and minus_di[-1] > plus_di[-1] and htf_bear:
            side = "short"
            score = 59.0 + min(10.0, max(0.0, (float(adx_arr[-1]) - 20.0) * 0.5))
            matched = detect_candle_patterns(
                series.opens, h, l, c, np.full(len(c), 50.0), analyze_market_structure(h, l, c)
            ).bear_patterns
        if side is None:
            return None

        structure = analyze_market_structure(h, l, c, left=4, right=4)
        sl, tp1, tp2 = build_technical_levels(
            side, float(c[-1]), atr_now, structure, spec, 0.012, 0.055, 2.0, 3.8,
            self.params.partial_tp_r, 2.8, 0.5,
        )
        return SignalCandidate(
            symbol=spec.symbol, product_id=spec.product_id, strategy=self.name, style="swing",
            timeframe=series.timeframe, side=side, entry_price=float(c[-1]), stop_loss=sl,
            take_profit_1=tp1, take_profit_2=tp2, atr=atr_now, raw_score=float(np.clip(score, 0, 100)),
            regime=regime, session=session, candle_patterns=matched,
            indicators_summary={"donchian_high": upper, "donchian_low": lower,
                                "adx": round(float(adx_arr[-1]), 2), "rvol": round(rvol_now, 2)},
            rationale=f"{side.title()} close breakout of the prior 20-bar Donchian channel",
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours, partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r, trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )
