"""Scalping Strategy 2: Liquidity Sweep & Mean-Reversion Snap (5m / 15m)."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import (
    adx,
    analyze_market_structure,
    atr,
    bollinger_bands,
    ema,
    relative_volume,
    rsi,
    session_vwap,
)
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class ScalpLiquiditySweepStrategy(BaseStrategy):
    name = "scalp_sweep"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["5m", "15m"],
            max_hold_hours=6.0,
            partial_tp_r=1.3,
            partial_tp_pct=0.45,
            trail_trigger_r=1.4,
            trail_atr_mult=1.8,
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
        if len(series) < 75 or session == "asia" or regime == "high_vol_chop":
            return None

        o, h, l, c, v, ts = (
            series.opens,
            series.highs,
            series.lows,
            series.closes,
            series.volumes,
            series.timestamps,
        )
        bb_up, bb_mid, bb_lo = bollinger_bands(c, 20, 2.2)
        vwap_arr, _, _ = session_vwap(ts, h, l, c, v)
        ema20 = ema(c, 20)
        rsi_arr = rsi(c, 14)
        atr_arr = atr(h, l, c, 14)
        adx_arr, _, _ = adx(h, l, c, 14)
        rvol_arr = relative_volume(v, 20)
        structure = analyze_market_structure(h, l, c, left=3, right=3)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)

        close_now = float(c[-1])
        high_now = float(h[-1])
        low_now = float(l[-1])
        atr_now = float(atr_arr[-1])
        rsi_now = float(rsi_arr[-1])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])
        vwap_now = float(vwap_arr[-1])

        if atr_now <= 0 or np.isnan(bb_up[-1]) or adx_now >= 30.0:
            return None

        # Avoid catching falling knives / fading runaway HTF trends
        htf_allow_long = True
        htf_allow_short = True
        if htf_series is not None and len(htf_series) >= 55:
            htf_adx, htf_pdi, htf_mdi = adx(htf_series.highs, htf_series.lows, htf_series.closes, 14)
            if float(htf_adx[-1]) >= 28.0:
                if htf_mdi[-1] > htf_pdi[-1]:
                    htf_allow_long = False
                else:
                    htf_allow_short = False

        prior_low_20 = float(np.min(l[-21:-1]))
        prior_high_20 = float(np.max(h[-21:-1]))

        swept_low = (
            low_now < min(prior_low_20, float(bb_lo[-1]))
            and close_now > prior_low_20
            and close_now > float(bb_lo[-1])
        )
        swept_high = (
            high_now > max(prior_high_20, float(bb_up[-1]))
            and close_now < prior_high_20
            and close_now < float(bb_up[-1])
        )

        side = None
        score = 0.0
        matched = []

        if (
            swept_low
            and htf_allow_long
            and patterns.bull_score >= 8.0
            and rsi_now <= 38.0
            and rvol_now >= 1.3
            and close_now < vwap_now
        ):
            side = "long"
            score = 56.0 + patterns.bull_score * 0.8
            if "BULLISH_RSI_DIVERGENCE" in patterns.bull_patterns:
                score += 10.0
            if regime == "ranging":
                score += 8.0
            if rvol_now >= 1.6:
                score += 6.0
            matched = patterns.bull_patterns

        elif (
            swept_high
            and htf_allow_short
            and patterns.bear_score >= 8.0
            and rsi_now >= 62.0
            and rvol_now >= 1.3
            and close_now > vwap_now
        ):
            side = "short"
            score = 56.0 + patterns.bear_score * 0.8
            if "BEARISH_RSI_DIVERGENCE" in patterns.bear_patterns:
                score += 10.0
            if regime == "ranging":
                score += 8.0
            if rvol_now >= 1.6:
                score += 6.0
            matched = patterns.bear_patterns

        if side is None:
            return None

        sl, tp1, tp2 = build_technical_levels(
            side=side,
            entry_price=close_now,
            atr_val=atr_now,
            structure=structure,
            spec=spec,
            min_stop_pct=0.008,
            max_stop_pct=0.025,
            atr_floor_mult=2.0,
            atr_cap_mult=3.0,
            tp1_r=self.params.partial_tp_r,
            tp2_r=2.2,
            swing_pad_atr=0.5,
        )

        funding = ticker.funding_rate_pct if ticker else 0.0
        return SignalCandidate(
            symbol=spec.symbol,
            product_id=spec.product_id,
            strategy=self.name,
            style="scalp",
            timeframe=series.timeframe,
            side=side,
            entry_price=close_now,
            stop_loss=sl,
            take_profit_1=tp1,
            take_profit_2=tp2,
            atr=atr_now,
            raw_score=float(np.clip(score, 0.0, 100.0)),
            regime=regime,
            session=session,
            candle_patterns=matched,
            indicators_summary={
                "bb_upper": round(float(bb_up[-1]), 6),
                "bb_lower": round(float(bb_lo[-1]), 6),
                "vwap": round(vwap_now, 6),
                "ema20": round(float(ema20[-1]), 6),
                "rsi": round(rsi_now, 2),
                "adx": round(adx_now, 2),
                "rvol": round(rvol_now, 2),
            },
            rationale=f"Liquidity sweep {side} reversal ({', '.join(matched)})",
            funding_rate_pct=funding,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(ts[-1]),
        )
