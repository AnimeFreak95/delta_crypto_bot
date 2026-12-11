"""Supertrend direction-change strategy for 15m / 1h trend entries."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema, relative_volume, rsi
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy, build_technical_levels, score_trend_quality


def _supertrend(
    highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, length: int = 10, multiplier: float = 3.0
) -> tuple[np.ndarray, np.ndarray]:
    atr_values = atr(highs, lows, closes, length)
    mid = (highs + lows) / 2.0
    upper = mid + multiplier * atr_values
    lower = mid - multiplier * atr_values
    line = np.full(len(closes), np.nan, dtype=np.float64)
    direction = np.ones(len(closes), dtype=np.int8)
    if len(closes) == 0:
        return line, direction

    final_upper, final_lower = upper.copy(), lower.copy()
    line[0] = lower[0]
    for i in range(1, len(closes)):
        if upper[i] < final_upper[i - 1] or closes[i - 1] > final_upper[i - 1]:
            final_upper[i] = upper[i]
        else:
            final_upper[i] = final_upper[i - 1]
        if lower[i] > final_lower[i - 1] or closes[i - 1] < final_lower[i - 1]:
            final_lower[i] = lower[i]
        else:
            final_lower[i] = final_lower[i - 1]

        if direction[i - 1] > 0:
            direction[i] = -1 if closes[i] < final_lower[i] else 1
        else:
            direction[i] = 1 if closes[i] > final_upper[i] else -1
        line[i] = final_lower[i] if direction[i] > 0 else final_upper[i]
    return line, direction


class SupertrendFlipStrategy(BaseStrategy):
    name = "supertrend_flip"

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["1h", "4h"],
            max_hold_hours=96.0,
            partial_tp_r=1.5,
            partial_tp_pct=0.35,
            trail_trigger_r=1.5,
            trail_atr_mult=2.0,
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
        if len(series) < 80 or regime == "high_vol_chop":
            return None

        h, l, c = series.highs, series.lows, series.closes
        line, direction = _supertrend(h, l, c)
        atr_now = float(atr(h, l, c, 14)[-1])
        adx_values, plus_di, minus_di = adx(h, l, c, 14)
        ema50, ema200 = ema(c, 50), ema(c, min(200, len(c) - 1))
        if atr_now <= 0 or adx_values[-1] < 18.0:
            return None

        htf_bull = htf_series is None or len(htf_series) < 55
        htf_bear = htf_bull
        if htf_series is not None and len(htf_series) >= 55:
            htf_ema = ema(htf_series.closes, 50)
            htf_bull = htf_series.closes[-1] > htf_ema[-1]
            htf_bear = htf_series.closes[-1] < htf_ema[-1]

        side = None
        if direction[-2] < 0 and direction[-1] > 0 and c[-1] > ema50[-1] > ema200[-1] and plus_di[-1] > minus_di[-1] and htf_bull:
            side = "long"
        elif direction[-2] > 0 and direction[-1] < 0 and c[-1] < ema50[-1] < ema200[-1] and minus_di[-1] > plus_di[-1] and htf_bear:
            side = "short"
        if side is None:
            return None

        structure = analyze_market_structure(h, l, c, left=3, right=3)
        sl, tp1, tp2 = build_technical_levels(
            side, float(c[-1]), atr_now, structure, spec, 0.008, 0.035, 1.8, 3.2,
            self.params.partial_tp_r, 2.5, 0.4,
        )
        rsi_vals = rsi(c, 14)
        rvol_now = float(relative_volume(series.volumes, 20)[-1])
        patterns = detect_candle_patterns(
            series.opens, h, l, c, rsi_vals, structure
        )
        matched = patterns.bull_patterns if side == "long" else patterns.bear_patterns
        pat_score = patterns.bull_score if side == "long" else patterns.bear_score
        funding = ticker.funding_rate_pct if ticker else 0.0
        raw_score = 58.0 + min(10.0, max(0.0, (float(adx_values[-1]) - 18.0) * 0.6))
        if (side == "long" and regime == "trending_up") or (side == "short" and regime == "trending_down"):
            raw_score += 6.0
        if rvol_now >= 1.15:
            raw_score += 5.0
        if pat_score > 0:
            raw_score += pat_score * 0.5
        raw_score += score_trend_quality(
            side=side,
            entry_price=float(c[-1]),
            stop_loss=sl,
            spec=spec,
            funding_rate_pct=funding,
            htf_series=htf_series,
            funding_bonus_val=4.0,
            funding_penalty_val=6.0,
        )
        return SignalCandidate(
            symbol=spec.symbol, product_id=spec.product_id, strategy=self.name, style="swing",
            timeframe=series.timeframe, side=side, entry_price=float(c[-1]), stop_loss=sl,
            take_profit_1=tp1, take_profit_2=tp2, atr=atr_now,
            raw_score=float(np.clip(raw_score, 0.0, 100.0)),
            regime=regime, session=session, candle_patterns=matched,
            indicators_summary={"supertrend": round(float(line[-1]), 6),
                                "adx": round(float(adx_values[-1]), 2)},
            rationale=f"{side.title()} Supertrend flip aligned with EMA and higher timeframe",
            funding_rate_pct=funding,
            max_hold_hours=self.params.max_hold_hours, partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r, trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )
