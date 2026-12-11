"""Multi-day Swing Strategy 1: TTM Squeeze Volatility Breakout (1h / 4h)."""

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
    ttm_squeeze,
)
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels


class SwingSqueezeBreakoutStrategy(BaseStrategy):
    name = "swing_squeeze"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=144.0,
            partial_tp_r=1.8,
            partial_tp_pct=0.35,
            trail_trigger_r=1.8,
            trail_atr_mult=2.5,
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
        if len(series) < 100 or session == "asia" or regime == "high_vol_chop":
            return None

        o, h, l, c, v, ts = (
            series.opens,
            series.highs,
            series.lows,
            series.closes,
            series.volumes,
            series.timestamps,
        )
        sqz_on, sqz_count, mom = ttm_squeeze(h, l, c, length=20, bb_mult=2.0, kc_mult=1.35)
        ema50 = ema(c, 50)
        ema200 = ema(c, 200) if len(c) >= 200 else ema(c, 100)
        adx_arr, plus_di, minus_di = adx(h, l, c, 14)
        atr_arr = atr(h, l, c, 14)
        rsi_arr = rsi(c, 14)
        rvol_arr = relative_volume(v, 20)
        structure = analyze_market_structure(h, l, c, left=4, right=4)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)

        close_now = float(c[-1])
        atr_now = float(atr_arr[-1])
        mom_now = float(mom[-1])
        mom_prev = float(mom[-2])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])

        if atr_now <= 0 or close_now <= 0 or rvol_now < 1.05 or adx_now < 18.0:
            return None

        fired = (not sqz_on[-1] and sqz_count[-2] >= 3) or (
            not sqz_on[-1] and not sqz_on[-2] and sqz_count[-3] >= 3
        )
        if not fired:
            return None

        # Mandatory HTF alignment (price + EMA20 > EMA50)
        htf_bull = True
        htf_bear = True
        if htf_series is not None and len(htf_series) >= 55:
            htf_ema20 = ema(htf_series.closes, 20)
            htf_ema50 = ema(htf_series.closes, 50)
            htf_bull = float(htf_series.closes[-1]) > float(htf_ema50[-1]) and float(htf_ema20[-1]) >= float(htf_ema50[-1]) * 0.998
            htf_bear = float(htf_series.closes[-1]) < float(htf_ema50[-1]) and float(htf_ema20[-1]) <= float(htf_ema50[-1]) * 1.002

        funding = ticker.funding_rate_pct if ticker else 0.0
        side = None
        score = 0.0
        matched = []

        if (
            mom_now > 0
            and mom_now > mom_prev
            and close_now > float(ema50[-1])
            and close_now > float(ema200[-1])
            and htf_bull
            and plus_di[-1] > minus_di[-1]
        ):
            side = "long"
            score = 58.0
            if adx_now >= 20.0 and adx_now > float(adx_arr[-3]):
                score += 8.0
            if rvol_now >= 1.35:
                score += 8.0
            if structure.bos_bull:
                score += 7.0
            if patterns.bull_score > 0:
                score += patterns.bull_score * 0.6
            matched = patterns.bull_patterns

        elif (
            mom_now < 0
            and mom_now < mom_prev
            and close_now < float(ema50[-1])
            and close_now < float(ema200[-1])
            and htf_bear
            and minus_di[-1] > plus_di[-1]
        ):
            side = "short"
            score = 58.0
            if adx_now >= 20.0 and adx_now > float(adx_arr[-3]):
                score += 8.0
            if rvol_now >= 1.35:
                score += 8.0
            if structure.bos_bear:
                score += 7.0
            if patterns.bear_score > 0:
                score += patterns.bear_score * 0.6
            matched = patterns.bear_patterns

        if side is None:
            return None

        sl, tp1, tp2 = build_technical_levels(
            side=side,
            entry_price=close_now,
            atr_val=atr_now,
            structure=structure,
            spec=spec,
            min_stop_pct=0.015,
            max_stop_pct=0.065,
            atr_floor_mult=2.8,
            atr_cap_mult=4.5,
            tp1_r=self.params.partial_tp_r,
            tp2_r=3.0,
            swing_pad_atr=0.6,
        )

        return SignalCandidate(
            symbol=spec.symbol,
            product_id=spec.product_id,
            strategy=self.name,
            style="swing",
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
                "squeeze_bars": int(max(sqz_count[-2], sqz_count[-3])),
                "mom": round(mom_now, 6),
                "adx": round(adx_now, 2),
                "ema50": round(float(ema50[-1]), 6),
                "rvol": round(rvol_now, 2),
            },
            rationale=f"HTF-aligned TTM Squeeze release {side} on {series.timeframe} after {int(max(sqz_count[-2], sqz_count[-3]))} compression bars",
            funding_rate_pct=funding,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(ts[-1]),
        )
