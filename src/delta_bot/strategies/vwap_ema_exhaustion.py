"""VWAP + 9 EMA Exhaustion Reversal Strategy (ported from Champion Pine Script for Delta Perps)."""

from __future__ import annotations

from typing import Optional
import numpy as np

from delta_bot.analysis.indicators import adx, analyze_market_structure, atr, ema, rsi, session_vwap
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import StrategyParams
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, SignalCandidate, TickerSnapshot
from delta_bot.strategies.base import BaseStrategy


class VwapEmaExhaustionStrategy(BaseStrategy):
    """Mean-reversion reversal after extreme VWAP + 9 EMA exhaustion wick and break confirmation."""

    name = "vwap_ema_exhaustion"
    requires_regime = False

    def __init__(self, params: Optional[StrategyParams] = None) -> None:
        self.params = params or StrategyParams(
            timeframes=["5m", "15m"],
            max_hold_hours=18.0,
            partial_tp_r=1.5,
            partial_tp_pct=0.4,
            trail_trigger_r=1.5,
            trail_atr_mult=1.8,
        )

    def _is_exhaustion_bar(
        self,
        idx: int,
        o: np.ndarray,
        h: np.ndarray,
        l: np.ndarray,
        c: np.ndarray,
        v: np.ndarray,
        vwap_arr: np.ndarray,
        upper_arr: np.ndarray,
        ema9_arr: np.ndarray,
        atr_arr: np.ndarray,
        rsi_arr: np.ndarray,
        vol_sma: np.ndarray,
        vwap_stretch: float,
        ema_stretch: float,
        vwap_z_min: float,
        min_wick: float,
        max_close_pos: float,
        vol_spike: float,
        rsi_short_min: float,
        rsi_long_max: float,
    ) -> Optional[str]:
        atr_val = max(float(atr_arr[idx]), 1e-10)
        rng = float(h[idx] - l[idx])
        if rng / atr_val < 0.8:
            return None

        safe_rng = max(rng, 1e-10)
        hi = float(h[idx])
        lo = float(l[idx])
        op = float(o[idx])
        cl = float(c[idx])
        vwap_val = float(vwap_arr[idx])
        vwap_sd = max((float(upper_arr[idx]) - vwap_val) / 1.5, 1e-10)
        ema_val = float(ema9_arr[idx])
        rsi_val = float(rsi_arr[idx])

        if vol_spike > 0 and float(v[idx]) < float(vol_sma[idx]) * vol_spike:
            return None

        upper_wick = hi - max(op, cl)
        lower_wick = min(op, cl) - lo
        uwr = upper_wick / safe_rng
        lwr = lower_wick / safe_rng
        cpos = (cl - lo) / safe_rng

        short_stretch = (
            ((hi - vwap_val) / atr_val >= vwap_stretch)
            and ((hi - ema_val) / atr_val >= ema_stretch)
            and (cl > vwap_val)
            and ((hi - vwap_val) / vwap_sd >= vwap_z_min)
        )
        if (
            short_stretch
            and uwr >= min_wick
            and cpos <= max_close_pos
            and rsi_val >= rsi_short_min
        ):
            return "short"

        long_stretch = (
            ((vwap_val - lo) / atr_val >= vwap_stretch)
            and ((ema_val - lo) / atr_val >= ema_stretch)
            and (cl < vwap_val)
            and ((vwap_val - lo) / vwap_sd >= vwap_z_min)
        )
        if (
            long_stretch
            and lwr >= min_wick
            and cpos >= (1.0 - max_close_pos)
            and rsi_val <= rsi_long_max
        ):
            return "long"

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
        if len(series) < 60:
            return None

        o, h, l, c, v, ts = (
            series.opens,
            series.highs,
            series.lows,
            series.closes,
            series.volumes,
            series.timestamps,
        )
        vwap_arr, upper_arr, _ = session_vwap(ts, h, l, c, v)
        ema9_arr = ema(c, 9)
        atr_arr = atr(h, l, c, 14)
        rsi_arr = rsi(c, 14)
        vol_sma = np.convolve(v, np.ones(20) / 20.0, mode="full")[: len(v)]
        if len(v) >= 20:
            vol_sma[:19] = np.mean(v[:20])

        tf = series.timeframe
        # Calibrated presets from VWAP_EMA_Exhaustion_Strategy.pine
        if tf == "1m":
            vwap_stretch, ema_stretch, vwap_z_min = 2.0, 0.5, 2.5
            min_wick, max_close_pos, vol_spike = 0.55, 0.45, 0.0
            rsi_short_min, rsi_long_max = 70.0, 30.0
            sl_buf_atr, min_sl_atr, max_sl_atr, rr_target = 0.75, 2.0, 8.0, 3.0
        elif tf == "5m":
            vwap_stretch, ema_stretch, vwap_z_min = 2.0, 0.5, 2.0
            min_wick, max_close_pos, vol_spike = 0.50, 0.45, 1.1
            rsi_short_min, rsi_long_max = 60.0, 40.0
            sl_buf_atr, min_sl_atr, max_sl_atr, rr_target = 0.75, 1.5, 8.0, 2.0
        else:  # 15m / 1h champion preset
            vwap_stretch, ema_stretch, vwap_z_min = 1.5, 0.5, 2.2
            min_wick, max_close_pos, vol_spike = 0.50, 0.45, 1.2
            rsi_short_min, rsi_long_max = 62.0, 38.0
            sl_buf_atr, min_sl_atr, max_sl_atr, rr_target = 0.50, 1.0, 5.0, 2.5

        close_now = float(c[-1])
        atr_now = float(atr_arr[-1])
        if atr_now <= 0.0 or close_now <= 0.0:
            return None

        # Check exhaustion on [-2] or [-3] confirmed by break on [-1]
        matched_side: Optional[str] = None
        exh_idx: Optional[int] = None
        for lookback in (len(c) - 2, len(c) - 3):
            if lookback < 25:
                continue
            exh_side = self._is_exhaustion_bar(
                lookback,
                o,
                h,
                l,
                c,
                v,
                vwap_arr,
                upper_arr,
                ema9_arr,
                atr_arr,
                rsi_arr,
                vol_sma,
                vwap_stretch,
                ema_stretch,
                vwap_z_min,
                min_wick,
                max_close_pos,
                vol_spike,
                rsi_short_min,
                rsi_long_max,
            )
            if exh_side == "short" and float(l[-1]) < float(l[lookback]) - spec.tick_size:
                matched_side = "short"
                exh_idx = lookback
                break
            if exh_side == "long" and float(h[-1]) > float(h[lookback]) + spec.tick_size:
                matched_side = "long"
                exh_idx = lookback
                break

        if matched_side is None or exh_idx is None:
            return None

        # Guard against fading runaway HTF trends (mirrors ScalpLiquiditySweepStrategy)
        if htf_series is not None and len(htf_series) >= 55:
            htf_adx, htf_pdi, htf_mdi = adx(htf_series.highs, htf_series.lows, htf_series.closes, 14)
            if float(htf_adx[-1]) >= 28.0:
                if matched_side == "long" and htf_mdi[-1] > htf_pdi[-1]:
                    return None
                if matched_side == "short" and htf_pdi[-1] > htf_mdi[-1]:
                    return None

        if matched_side == "short":
            raw_sl = float(h[exh_idx]) + sl_buf_atr * atr_now
            dist = max(min_sl_atr * atr_now, min(max_sl_atr * atr_now, raw_sl - close_now))
            stop = spec.round_price(close_now + dist)
            tp1 = spec.round_price(close_now - dist * 1.5)
            tp2 = spec.round_price(close_now - dist * rr_target)
            if not (tp2 < close_now < stop):
                return None
        else:
            raw_sl = float(l[exh_idx]) - sl_buf_atr * atr_now
            dist = max(min_sl_atr * atr_now, min(max_sl_atr * atr_now, close_now - raw_sl))
            stop = spec.round_price(close_now - dist)
            tp1 = spec.round_price(close_now + dist * 1.5)
            tp2 = spec.round_price(close_now + dist * rr_target)
            if not (stop < close_now < tp2):
                return None

        vwap_now = float(vwap_arr[-1])
        rsi_now = float(rsi_arr[-1])
        structure = analyze_market_structure(h, l, c, left=3, right=3)
        patterns = detect_candle_patterns(o, h, l, c, rsi_arr, structure)
        matched_pats = list(patterns.bull_patterns if matched_side == "long" else patterns.bear_patterns)
        if "EXHAUSTION_WICK_REVERSAL" not in matched_pats:
            matched_pats.insert(0, "EXHAUSTION_WICK_REVERSAL")

        score = 64.0
        if (matched_side == "short" and rsi_now >= 70.0) or (matched_side == "long" and rsi_now <= 30.0):
            score += 7.0
        if float(v[exh_idx]) >= float(vol_sma[exh_idx]) * 1.5:
            score += 6.0
        if regime == "ranging":
            score += 5.0
        pat_bonus = patterns.bull_score if matched_side == "long" else patterns.bear_score
        if pat_bonus > 0:
            score += min(8.0, pat_bonus * 0.5)

        return SignalCandidate(
            symbol=spec.symbol,
            product_id=spec.product_id,
            strategy=self.name,
            style="scalp" if tf in {"1m", "5m", "15m"} else "swing",
            timeframe=tf,
            side=matched_side,
            entry_price=close_now,
            stop_loss=stop,
            take_profit_1=tp1,
            take_profit_2=tp2,
            atr=atr_now,
            raw_score=min(95.0, score),
            regime=regime,
            session=session,
            candle_patterns=matched_pats,
            indicators_summary={
                "vwap": round(vwap_now, 6),
                "ema9": round(float(ema9_arr[-1]), 6),
                "rsi": round(rsi_now, 2),
                "atr": round(atr_now, 6),
            },
            rationale=(
                f"VWAP + 9 EMA exhaustion wick reversal ({matched_side.upper()}) confirmed on {tf} "
                f"(RSI {rsi_now:.1f})"
            ),
            funding_rate_pct=ticker.funding_rate_pct if ticker else 0.0,
            max_hold_hours=self.params.max_hold_hours,
            partial_tp_pct=self.params.partial_tp_pct,
            trail_trigger_r=self.params.trail_trigger_r,
            trail_atr_mult=self.params.trail_atr_mult,
            created_ts=float(series.timestamps[-1]),
        )
