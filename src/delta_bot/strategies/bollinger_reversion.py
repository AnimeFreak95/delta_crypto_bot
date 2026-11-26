"""Bollinger-band re-entry mean-reversion strategy for 15m / 1h ranges."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, bollinger_bands, rsi
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class BollingerReversionStrategy(BaseStrategy):
    name = "bollinger_reversion"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=48.0,
            partial_tp_r=1.2,
            partial_tp_pct=0.45,
            trail_trigger_r=1.3,
            trail_atr_mult=1.7,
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
        if len(series) < 65 or regime != "ranging":
            return None

        h, l, c = series.highs, series.lows, series.closes
        upper, mid, lower = bollinger_bands(c, 20, 2.0)
        rsi_values = rsi(c, 14)
        adx_values, _, _ = adx(h, l, c, 14)
        atr_now = float(atr(h, l, c, 14)[-1])
        if atr_now <= 0 or adx_values[-1] >= 23.0 or np.isnan(upper[-1]):
            return None

        if htf_series is not None and len(htf_series) >= 55:
            htf_adx, _, _ = adx(htf_series.highs, htf_series.lows, htf_series.closes, 14)
            if htf_adx[-1] >= 28.0:
                return None

        side = None
        if c[-2] <= lower[-2] and c[-1] > lower[-1] and rsi_values[-1] <= 40.0:
            side = "long"
        elif c[-2] >= upper[-2] and c[-1] < upper[-1] and rsi_values[-1] >= 60.0:
            side = "short"
        if side is None:
            return None

        structure = analyze_market_structure(h, l, c, left=3, right=3)
        sl, tp1, tp2 = build_technical_levels(
            side, float(c[-1]), atr_now, structure, spec, 0.006, 0.025, 1.4, 2.8,
            self.params.partial_tp_r, 1.9, 0.35,
        )
        # The middle Bollinger band is the natural first reversion target when it remains >0.8R away.
        band_mid = float(mid[-1])
        if side == "long" and band_mid > c[-1] + 0.8 * (c[-1] - sl):
            tp1 = spec.round_price(min(tp1, band_mid))
        elif side == "short" and band_mid < c[-1] - 0.8 * (sl - c[-1]):
            tp1 = spec.round_price(max(tp1, band_mid))

        patterns = detect_candle_patterns(
            series.opens, h, l, c, rsi_values, structure
        )
        matched = patterns.bull_patterns if side == "long" else patterns.bear_patterns
        return SignalCandidate(
            symbol=spec.symbol, product_id=spec.product_id, strategy=self.name, style="swing",
            timeframe=series.timeframe, side=side, entry_price=float(c[-1]), stop_loss=sl,
            take_profit_1=tp1, take_profit_2=tp2, atr=atr_now,
            raw_score=float(np.clip(60.0 + max(0.0, 23.0 - float(adx_values[-1])) * 0.4, 0, 100)),
            regime=regime, session=session, candle_patterns=matched,
            indicators_summary={"bb_upper": round(float(upper[-1]), 6),
                                "bb_mid": round(band_mid, 6), "bb_lower": round(float(lower[-1]), 6),
                                "rsi": round(float(rsi_values[-1]), 2),
                                "adx": round(float(adx_values[-1]), 2)},
            rationale=f"{side.title()} Bollinger band re-entry in a low-ADX range",
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours, partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r, trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )
