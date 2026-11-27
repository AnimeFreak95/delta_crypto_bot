"""Confirmed pivot breakout strategies based on the supplied 15-minute DOGE/ETH setups."""

from __future__ import annotations

import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema, relative_volume, rsi
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy


try:
    _NEW_YORK = ZoneInfo("America/New_York")
except Exception:
    _NEW_YORK = datetime.timezone(datetime.timedelta(hours=-5))


class PivotBreakoutStrategy(BaseStrategy):
    """Fractal pivot breakout, filtered by local and completed higher-timeframe EMA trend."""

    requires_regime = False
    left_bars = 2
    right_bars = 3
    ltf_ema_length = 100
    htf_ema_length = 20
    atr_multiplier = 3.0
    reward_multiple = 1.5

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["5m", "15m"],
            max_hold_hours=3.25,
            partial_tp_r=1.5,
            partial_tp_pct=1.0,
            trail_trigger_r=10.0,
            trail_atr_mult=3.0,
        )

    def _active_window(self, timestamp: float) -> bool:
        local = datetime.datetime.fromtimestamp(timestamp, tz=_NEW_YORK)
        if local.weekday() == 0:
            return False
        minutes = local.hour * 60 + local.minute
        return 8 * 60 + 15 <= minutes < 11 * 60 + 30

    def _pivot_level(self, values: np.ndarray, current_index: int, is_high: bool) -> Optional[float]:
        last_confirmable = current_index - self.right_bars
        for pivot_index in range(last_confirmable, self.left_bars - 1, -1):
            window = values[pivot_index - self.left_bars : pivot_index + self.right_bars + 1]
            if len(window) == self.left_bars + self.right_bars + 1:
                pivot = float(values[pivot_index])
                if (is_high and pivot >= float(np.max(window))) or (
                    not is_high and pivot <= float(np.min(window))
                ):
                    return pivot
        return None

    def evaluate(
        self,
        series: CandleSeries,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot],
        regime: RegimeType,
        session: str,
        htf_series: Optional[CandleSeries] = None,
    ) -> Optional[SignalCandidate]:
        min_bars = max(self.ltf_ema_length, 20) + 2
        if len(series) < min_bars:
            return None
        if getattr(self.params, "use_session_filter", False) and not self._active_window(float(series.timestamps[-1])):
            return None
        if htf_series is None or len(htf_series) < self.htf_ema_length:
            return None

        o, h, l, c, v = series.opens, series.highs, series.lows, series.closes, series.volumes
        atr_now = float(atr(h, l, c, 14)[-1])
        if atr_now <= 0.0:
            return None
        local_ema = float(ema(c, self.ltf_ema_length)[-1])
        htf_ema = float(ema(htf_series.closes, self.htf_ema_length)[-1])
        adx_arr, plus_di, minus_di = adx(h, l, c, 14)
        rvol_arr = relative_volume(v, 20)
        rsi_arr = rsi(c, 14)
        structure = analyze_market_structure(h, l, c, left=self.left_bars, right=self.right_bars)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)
        close_now = float(c[-1])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])

        if regime == "high_vol_chop" or adx_now < 16.0 or rvol_now < 0.9:
            return None

        prev_high_level = self._pivot_level(h, len(h) - 2, is_high=True)
        high_level = self._pivot_level(h, len(h) - 1, is_high=True)
        prev_low_level = self._pivot_level(l, len(l) - 2, is_high=False)
        low_level = self._pivot_level(l, len(l) - 1, is_high=False)

        long_signal = (
            high_level is not None
            and prev_high_level is not None
            and float(h[-1]) > high_level
            and float(h[-2]) <= prev_high_level
            and close_now > local_ema
            and close_now > htf_ema
            and plus_di[-1] >= minus_di[-1]
        )
        short_signal = (
            low_level is not None
            and prev_low_level is not None
            and float(l[-1]) < low_level
            and float(l[-2]) >= prev_low_level
            and close_now < local_ema
            and close_now < htf_ema
            and minus_di[-1] >= plus_di[-1]
        )
        if not long_signal and not short_signal:
            return None

        side = "long" if long_signal else "short"
        stop_distance = atr_now * self.atr_multiplier
        if side == "long":
            stop = spec.round_price(close_now - stop_distance)
            target = spec.round_price(close_now + stop_distance * self.reward_multiple)
        else:
            stop = spec.round_price(close_now + stop_distance)
            target = spec.round_price(close_now - stop_distance * self.reward_multiple)
        if (side == "long" and not stop < close_now < target) or (
            side == "short" and not target < close_now < stop
        ):
            return None

        score = 59.0
        if adx_now >= 22.0:
            score += 6.0
        if rvol_now >= 1.3:
            score += 7.0
        if self._active_window(float(series.timestamps[-1])) or session == "london_ny_overlap":
            score += 6.0
        if (side == "long" and regime == "trending_up") or (side == "short" and regime == "trending_down"):
            score += 6.0
        pat_score = patterns.bull_score if side == "long" else patterns.bear_score
        matched = patterns.bull_patterns if side == "long" else patterns.bear_patterns
        if pat_score > 0:
            score += min(10.0, pat_score * 0.6)

        return SignalCandidate(
            symbol=spec.symbol,
            product_id=spec.product_id,
            strategy=self.name,
            style="scalp",
            timeframe=series.timeframe,
            side=side,
            entry_price=close_now,
            stop_loss=stop,
            take_profit_1=target,
            take_profit_2=target,
            atr=atr_now,
            raw_score=float(np.clip(score, 0.0, 95.0)),
            regime=regime,
            session=session,
            candle_patterns=matched,
            indicators_summary={
                "pivot_high": high_level,
                "pivot_low": low_level,
                "ema_local": round(local_ema, 6),
                "ema_htf": round(htf_ema, 6),
                "adx": round(adx_now, 2),
                "rvol": round(rvol_now, 2),
                "atr": round(atr_now, 6),
            },
            rationale=(
                f"Confirmed pivot breakout ({side.upper()}) aligned with {self.ltf_ema_length}/{self.htf_ema_length} "
                f"EMA trend (ADX={adx_now:.1f}, RVOL={rvol_now:.2f})"
            ),
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=1.0,
            trail_trigger_r=10.0,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )


class DogePivotBreakoutStrategy(PivotBreakoutStrategy):
    name = "pivot_doge"


class EthPivotBreakoutStrategy(PivotBreakoutStrategy):
    name = "pivot_eth"
    right_bars = 5
    ltf_ema_length = 200
    htf_ema_length = 50
