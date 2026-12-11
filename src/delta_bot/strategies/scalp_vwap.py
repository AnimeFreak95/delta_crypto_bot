"""Scalping Strategy 1: Intraday VWAP Pullback & Reclaim Momentum (5m / 15m)."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import (
    adx,
    analyze_market_structure,
    atr,
    ema,
    relative_volume,
    rsi,
    session_vwap,
)
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class ScalpVwapMomentumStrategy(BaseStrategy):
    name = "scalp_vwap"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["5m", "15m"],
            max_hold_hours=8.0,
            partial_tp_r=1.5,
            partial_tp_pct=0.35,
            trail_trigger_r=1.6,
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
        if len(series) < 90:
            return None
        # Avoid low-liquidity Asian chop & chaotic high-vol chop on intraday VWAP scalps
        if session == "asia" or regime == "high_vol_chop":
            return None

        o, h, l, c, v, ts = (
            series.opens,
            series.highs,
            series.lows,
            series.closes,
            series.volumes,
            series.timestamps,
        )
        vwap_arr, _, _ = session_vwap(ts, h, l, c, v)
        ema20 = ema(c, 20)
        ema50 = ema(c, 50)
        ema200 = ema(c, 200) if len(c) >= 200 else ema(c, 100)
        rsi_arr = rsi(c, 14)
        adx_arr, plus_di, minus_di = adx(h, l, c, 14)
        atr_arr = atr(h, l, c, 14)
        rvol_arr = relative_volume(v, 20)
        structure = analyze_market_structure(h, l, c, left=3, right=3)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)

        close_now = float(c[-1])
        open_now = float(o[-1])
        low_now = float(l[-1])
        high_now = float(h[-1])
        vwap_now = float(vwap_arr[-1])
        vwap_prev = float(vwap_arr[-6])
        atr_now = float(atr_arr[-1])
        rsi_now = float(rsi_arr[-1])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])

        if atr_now <= 0 or close_now <= 0 or adx_now < 18.0:
            return None
        if regime == "ranging" and adx_now < 21.0:
            return None

        tol = vwap_now * 0.0020
        vwap_slope_up = vwap_now > vwap_prev
        vwap_slope_dn = vwap_now < vwap_prev

        # Mandatory HTF trend + slope confirmation (prevents fighting 1h/4h direction)
        htf_bull = True
        htf_bear = True
        if htf_series is not None and len(htf_series) >= 55:
            htf_ema50 = ema(htf_series.closes, 50)
            htf_ema20 = ema(htf_series.closes, 20)
            htf_bull = (
                float(htf_series.closes[-1]) > float(htf_ema50[-1])
                and float(htf_ema20[-1]) >= float(htf_ema50[-1]) * 0.998
                and float(htf_ema20[-1]) >= float(htf_ema20[-3])
            )
            htf_bear = (
                float(htf_series.closes[-1]) < float(htf_ema50[-1])
                and float(htf_ema20[-1]) <= float(htf_ema50[-1]) * 1.002
                and float(htf_ema20[-1]) <= float(htf_ema20[-3])
            )

        long_pullback = (low_now <= vwap_now + tol) and (close_now > vwap_now) and (open_now <= vwap_now + tol)
        short_pullback = (high_now >= vwap_now - tol) and (close_now < vwap_now) and (open_now >= vwap_now - tol)
        funding = ticker.funding_rate_pct if ticker else 0.0

        side = None
        score = 0.0
        matched_patterns = []

        if (
            long_pullback
            and htf_bull
            and close_now > float(ema20[-1])
            and close_now > float(ema200[-1])
            and float(ema20[-1]) > float(ema50[-1])
            and vwap_slope_up
            and plus_di[-1] > minus_di[-1]
            and 53.0 <= rsi_now <= 70.0
            and rvol_now >= 1.1
        ):
            side = "long"
            score = 58.0
            if regime == "trending_up":
                score += 10.0
            if rvol_now >= 1.35:
                score += 8.0
            if session == "london_ny_overlap":
                score += 6.0
            if patterns.bull_score > 0:
                score += patterns.bull_score * 0.7
            if funding < 0.03:
                score += 4.0
            matched_patterns = patterns.bull_patterns

        elif (
            short_pullback
            and htf_bear
            and close_now < float(ema20[-1])
            and close_now < float(ema200[-1])
            and float(ema20[-1]) < float(ema50[-1])
            and vwap_slope_dn
            and minus_di[-1] > plus_di[-1]
            and 30.0 <= rsi_now <= 47.0
            and rvol_now >= 1.1
        ):
            side = "short"
            score = 58.0
            if regime == "trending_down":
                score += 10.0
            if rvol_now >= 1.35:
                score += 8.0
            if session == "london_ny_overlap":
                score += 6.0
            if patterns.bear_score > 0:
                score += patterns.bear_score * 0.7
            if funding > -0.03:
                score += 4.0
            matched_patterns = patterns.bear_patterns

        if side is None:
            return None

        sl, tp1, tp2 = build_technical_levels(
            side=side,
            entry_price=close_now,
            atr_val=atr_now,
            structure=structure,
            spec=spec,
            min_stop_pct=0.008,
            max_stop_pct=0.028,
            atr_floor_mult=2.2,
            atr_cap_mult=3.2,
            tp1_r=self.params.partial_tp_r,
            tp2_r=2.5,
            swing_pad_atr=0.5,
        )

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
            candle_patterns=matched_patterns,
            indicators_summary={
                "vwap": round(vwap_now, 6),
                "ema20": round(float(ema20[-1]), 6),
                "ema50": round(float(ema50[-1]), 6),
                "adx": round(adx_now, 2),
                "rsi": round(rsi_now, 2),
                "rvol": round(rvol_now, 2),
            },
            rationale=f"HTF-aligned VWAP {side} reclaim on {series.timeframe} (ADX={adx_now:.1f}, RVOL={rvol_now:.2f})",
            funding_rate_pct=funding,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(ts[-1]),
        )
