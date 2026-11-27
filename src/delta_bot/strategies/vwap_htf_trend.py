"""Session VWAP pullback strategy with completed higher-timeframe trend confirmation."""

from __future__ import annotations

import datetime
from typing import Optional

import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema, relative_volume, rsi, session_vwap
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy


class VwapHtfTrendStrategy(BaseStrategy):
    name = "vwap_htf_trend"
    requires_regime = False

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["5m", "15m", "1h"],
            max_hold_hours=24.0,
            partial_tp_r=2.5,
            partial_tp_pct=1.0,
            trail_trigger_r=1.0,
            trail_atr_mult=1.5,
        )

    def _in_session(self, timestamp: float) -> bool:
        hour = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc).hour
        return 7 <= hour < 21

    def evaluate(
        self,
        series: CandleSeries,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot],
        regime: RegimeType,
        session: str,
        htf_series: Optional[CandleSeries] = None,
    ) -> Optional[SignalCandidate]:
        if len(series) < 55 or regime == "high_vol_chop":
            return None
        if getattr(self.params, "use_session_filter", False) and not self._in_session(float(series.timestamps[-1])):
            return None
        if htf_series is None or len(htf_series) < 200:
            return None

        o, h, l, c, v = series.opens, series.highs, series.lows, series.closes, series.volumes
        vwap_values, _, _ = session_vwap(series.timestamps, h, l, c, v)
        local_ema = ema(c, 50)
        local_rsi = rsi(c, 14)
        atr_values = atr(h, l, c, 14)
        adx_arr, _, _ = adx(h, l, c, 14)
        rvol_arr = relative_volume(v, 20)
        htf_ema = ema(htf_series.closes, 200)
        structure = analyze_market_structure(h, l, c, left=3, right=3)
        patterns = detect_candle_patterns(o, h, l, c, local_rsi, structure)

        vwap_now = float(vwap_values[-1])
        vwap_prev = float(vwap_values[-6])
        close_now = float(c[-1])
        open_now = float(o[-1])
        atr_now = float(atr_values[-1])
        adx_now = float(adx_arr[-1])
        rvol_now = float(rvol_arr[-1])
        htf_close = float(htf_series.closes[-1])
        htf_ema_now = float(htf_ema[-1])
        if atr_now <= 0.0 or not np.isfinite(htf_ema_now) or adx_now < 16.0 or rvol_now < 0.9:
            return None

        tolerance = vwap_now * 0.0012
        long_setup = (
            float(l[-1]) <= vwap_now + tolerance
            and close_now > vwap_now
            and open_now <= vwap_now
        )
        short_setup = (
            float(h[-1]) >= vwap_now - tolerance
            and close_now < vwap_now
            and open_now >= vwap_now
        )
        long_signal = (
            long_setup
            and htf_close > htf_ema_now
            and close_now > float(local_ema[-1])
            and float(local_rsi[-1]) >= 55.0
            and vwap_now > vwap_prev
        )
        short_signal = (
            short_setup
            and htf_close < htf_ema_now
            and close_now < float(local_ema[-1])
            and float(local_rsi[-1]) <= 45.0
            and vwap_now < vwap_prev
        )
        if not long_signal and not short_signal:
            return None

        side = "long" if long_signal else "short"
        stop_distance = atr_now * 1.5
        if side == "long":
            stop = spec.round_price(close_now - stop_distance)
            target = spec.round_price(close_now + stop_distance * 2.5)
        else:
            stop = spec.round_price(close_now + stop_distance)
            target = spec.round_price(close_now - stop_distance * 2.5)
        if (side == "long" and not stop < close_now < target) or (
            side == "short" and not target < close_now < stop
        ):
            return None

        score = 60.0
        if adx_now >= 22.0:
            score += 6.0
        if rvol_now >= 1.3:
            score += 6.0
        if self._in_session(float(series.timestamps[-1])):
            score += 5.0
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
            style="scalp" if series.timeframe in {"5m", "15m"} else "swing",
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
                "vwap": round(vwap_now, 6),
                "ema_local": round(float(local_ema[-1]), 6),
                "ema_htf": round(htf_ema_now, 6),
                "rsi": round(float(local_rsi[-1]), 2),
                "adx": round(adx_now, 2),
                "rvol": round(rvol_now, 2),
                "atr": round(atr_now, 6),
            },
            rationale=(
                f"Session VWAP reclaim ({side.upper()}) with HTF EMA200 confirmation on {series.timeframe} "
                f"(ADX={adx_now:.1f}, RVOL={rvol_now:.2f})"
            ),
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=1.0,
            trail_trigger_r=1.0,
            trail_atr_mult=1.5,
            created_ts=float(series.timestamps[-1]),
        )
