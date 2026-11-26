"""Market regime classifier and UTC trading session detector."""

from __future__ import annotations

import datetime
import numpy as np

from delta_bot.analysis.indicators import adx, atr, ema
from delta_bot.models import RegimeType


def classify_session(unix_ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(unix_ts, tz=datetime.timezone.utc)
    hour = dt.hour + dt.minute / 60.0
    in_london = 7.0 <= hour < 16.0
    in_ny = 13.5 <= hour < 21.0
    if in_london and in_ny:
        return "london_ny_overlap"
    if in_ny:
        return "new_york"
    if in_london:
        return "london"
    return "asia"


def classify_regime(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
) -> RegimeType:
    """Classify current market state into trending_up, trending_down, ranging, or high_vol_chop."""
    n = len(closes)
    if n < 60:
        return "ranging"

    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    adx_arr, plus_di, minus_di = adx(highs, lows, closes, 14)
    atr_arr = atr(highs, lows, closes, 14)

    last_close = float(closes[-1])
    atr_pct = (float(atr_arr[-1]) / last_close * 100.0) if last_close > 0 else 0.0
    atr_pct_history = atr_arr[-60:] / np.maximum(closes[-60:], 1e-8) * 100.0
    atr_med = float(np.median(atr_pct_history))

    cur_adx = float(adx_arr[-1])
    cur_pdi = float(plus_di[-1])
    cur_mdi = float(minus_di[-1])
    ema20_slope = (ema20[-1] - ema20[-6]) / max(ema20[-6], 1e-8)

    if atr_pct > atr_med * 1.85 and cur_adx < 22.0:
        return "high_vol_chop"
    if cur_adx >= 22.0:
        if ema20[-1] > ema50[-1] and cur_pdi > cur_mdi and ema20_slope > 0:
            return "trending_up"
        if ema20[-1] < ema50[-1] and cur_mdi > cur_pdi and ema20_slope < 0:
            return "trending_down"
    return "ranging"
