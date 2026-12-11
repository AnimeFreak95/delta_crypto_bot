"""Multi-day Swing & Opportunistic Strategy 2: Trend Pullback + Funding Confluence (1h / 4h)."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import (
    adx,
    analyze_market_structure,
    atr,
    ema,
    macd,
    relative_volume,
    rsi,
)
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels, score_trend_quality


class SwingTrendPullbackStrategy(BaseStrategy):
    name = "swing_pullback"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=120.0,
            partial_tp_r=1.7,
            partial_tp_pct=0.35,
            trail_trigger_r=1.7,
            trail_atr_mult=2.4,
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
        if len(series) < 100 or regime == "high_vol_chop":
            return None

        o, h, l, c, v, ts = (
            series.opens,
            series.highs,
            series.lows,
            series.closes,
            series.volumes,
            series.timestamps,
        )
        ema20 = ema(c, 20)
        ema50 = ema(c, 50)
        ema200 = ema(c, 200) if len(c) >= 200 else ema(c, 100)
        _, _, macd_hist = macd(c)
        rsi_arr = rsi(c, 14)
        atr_arr = atr(h, l, c, 14)
        adx_arr, plus_di, minus_di = adx(h, l, c, 14)
        rvol_arr = relative_volume(v, 20)
        structure = analyze_market_structure(h, l, c, left=4, right=4)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)

        close_now = float(c[-1])
        low_now = float(l[-1])
        high_now = float(h[-1])
        e20 = float(ema20[-1])
        e50 = float(ema50[-1])
        e200 = float(ema200[-1])
        atr_now = float(atr_arr[-1])
        rsi_now = float(rsi_arr[-1])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])

        if atr_now <= 0 or close_now <= 0 or adx_now < 20.0 or rvol_now < 1.0:
            return None
        if regime == "ranging" and adx_now < 23.0:
            return None
        # Intraday trend pullbacks (<= 1h) require active directional trend + ADX >= 25 to avoid chop.
        if series.timeframe in ("1m", "5m", "15m", "1h") and (
            regime not in ("trending_up", "trending_down") or adx_now < 25.0
        ):
            return None

        # Mandatory 4h/1h HTF Macro + Slope Filter so pullbacks never fight rolling-over HTF trends
        htf_bull = True
        htf_bear = True
        if htf_series is not None and len(htf_series) >= 55:
            htf_e20 = ema(htf_series.closes, 20)
            htf_e50 = ema(htf_series.closes, 50)
            htf_slope_up = float(htf_e20[-1]) > float(htf_e20[-4])
            htf_slope_dn = float(htf_e20[-1]) < float(htf_e20[-4])
            htf_bull = float(htf_series.closes[-1]) > float(htf_e50[-1]) and float(htf_e20[-1]) > float(htf_e50[-1]) and htf_slope_up
            htf_bear = float(htf_series.closes[-1]) < float(htf_e50[-1]) and float(htf_e20[-1]) < float(htf_e50[-1]) and htf_slope_dn

        funding = ticker.funding_rate_pct if ticker else 0.0
        side = None
        score = 0.0
        matched = []

        in_bull_trend = e20 > e50 > e200 and close_now > e200 and adx_now >= 20.0 and htf_bull
        pulled_back_long = min(low_now, float(l[-2])) <= e20 + 0.35 * atr_now and close_now > e20 and close_now >= e50
        macd_turning_up = macd_hist[-1] > macd_hist[-2]

        in_bear_trend = e20 < e50 < e200 and close_now < e200 and adx_now >= 20.0 and htf_bear
        pulled_back_short = max(high_now, float(h[-2])) >= e20 - 0.35 * atr_now and close_now < e20 and close_now <= e50
        macd_turning_dn = macd_hist[-1] < macd_hist[-2]

        if (
            in_bull_trend
            and pulled_back_long
            and macd_turning_up
            and 45.0 <= rsi_now <= 64.0
            and plus_di[-1] > minus_di[-1]
            and (patterns.bull_score >= 6.0 or float(c[-1]) > float(o[-1]))
        ):
            side = "long"
            score = 57.0
            if regime == "trending_up":
                score += 8.0
            if patterns.bull_score > 0:
                score += patterns.bull_score * 0.8
            if rvol_now >= 1.15:
                score += 6.0
            matched = patterns.bull_patterns

        elif (
            in_bear_trend
            and pulled_back_short
            and macd_turning_dn
            and 36.0 <= rsi_now <= 55.0
            and minus_di[-1] > plus_di[-1]
            and (patterns.bear_score >= 6.0 or float(c[-1]) < float(o[-1]))
        ):
            side = "short"
            score = 57.0
            if regime == "trending_down":
                score += 8.0
            if patterns.bear_score > 0:
                score += patterns.bear_score * 0.8
            if rvol_now >= 1.15:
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
            min_stop_pct=0.015,
            max_stop_pct=0.060,
            atr_floor_mult=2.5,
            atr_cap_mult=4.0,
            tp1_r=self.params.partial_tp_r,
            tp2_r=2.8,
            swing_pad_atr=0.55,
        )
        score += score_trend_quality(
            side=side,
            entry_price=close_now,
            stop_loss=sl,
            spec=spec,
            funding_rate_pct=funding,
            htf_series=htf_series,
        )

        style = "opportunistic" if abs(funding) >= 0.03 else "swing"
        return SignalCandidate(
            symbol=spec.symbol,
            product_id=spec.product_id,
            strategy=self.name,
            style=style,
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
                "ema20": round(e20, 6),
                "ema50": round(e50, 6),
                "ema200": round(e200, 6),
                "adx": round(adx_now, 2),
                "rsi": round(rsi_now, 2),
                "macd_hist": round(float(macd_hist[-1]), 6),
                "funding_pct": round(funding, 4),
            },
            rationale=f"HTF-aligned pullback {side} into EMA20/50 zone on {series.timeframe} (ADX={adx_now:.1f})",
            funding_rate_pct=funding,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(ts[-1]),
        )
