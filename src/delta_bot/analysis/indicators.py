"""Technical indicator library (Pine Script v6 parity using Wilder RMA & non-repainting structure)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple
import numpy as np


def sma(values: np.ndarray, length: int) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < length or length <= 0:
        return out
    csum = np.cumsum(values, dtype=np.float64)
    csum[length:] = csum[length:] - csum[:-length]
    out[length - 1 :] = csum[length - 1 :] / length
    return out


def ema(values: np.ndarray, length: int) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or length <= 0:
        return out
    alpha = 2.0 / (length + 1.0)
    out[0] = values[0]
    for i in range(1, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def rma(values: np.ndarray, length: int) -> np.ndarray:
    """Wilder's Moving Average (matches Pine Script ta.rma)."""
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or length <= 0:
        return out
    alpha = 1.0 / length
    out[0] = values[0]
    for i in range(1, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_range(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> np.ndarray:
    n = len(closes)
    tr = np.zeros(n, dtype=np.float64)
    if n == 0:
        return tr
    tr[0] = highs[0] - lows[0]
    for i in range(1, n):
        tr[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    return tr


def atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, length: int = 14) -> np.ndarray:
    return rma(true_range(highs, lows, closes), length)


def rsi(closes: np.ndarray, length: int = 14) -> np.ndarray:
    n = len(closes)
    out = np.full(n, 50.0, dtype=np.float64)
    if n < 2:
        return out
    deltas = np.diff(closes, prepend=closes[0])
    gains = np.where(deltas > 0.0, deltas, 0.0)
    losses = np.where(deltas < 0.0, -deltas, 0.0)
    avg_gain = rma(gains, length)
    avg_loss = rma(losses, length)
    for i in range(n):
        if avg_loss[i] == 0.0:
            out[i] = 100.0 if avg_gain[i] > 0.0 else 50.0
        else:
            rs = avg_gain[i] / avg_loss[i]
            out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def macd(
    closes: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    macd_line = ema(closes, fast) - ema(closes, slow)
    signal_line = ema(macd_line, signal)
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def bollinger_bands(
    closes: np.ndarray, length: int = 20, mult: float = 2.0
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    n = len(closes)
    mid = sma(closes, length)
    std = np.full(n, np.nan, dtype=np.float64)
    for i in range(length - 1, n):
        std[i] = float(np.std(closes[i - length + 1 : i + 1], ddof=0))
    upper = mid + mult * std
    lower = mid - mult * std
    return upper, mid, lower


def keltner_channels(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    length: int = 20,
    mult: float = 1.5,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    mid = ema(closes, length)
    rng = atr(highs, lows, closes, length)
    upper = mid + mult * rng
    lower = mid - mult * rng
    return upper, mid, lower


def ttm_squeeze(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    length: int = 20,
    bb_mult: float = 2.0,
    kc_mult: float = 1.5,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (squeeze_on_bool, consecutive_squeeze_bars, linear_momentum_hist)."""
    n = len(closes)
    bb_up, _, bb_lo = bollinger_bands(closes, length, bb_mult)
    kc_up, _, kc_lo = keltner_channels(highs, lows, closes, length, kc_mult)

    sqz_on = np.zeros(n, dtype=bool)
    sqz_count = np.zeros(n, dtype=np.int32)
    mom = np.zeros(n, dtype=np.float64)

    for i in range(length, n):
        if np.isnan(bb_up[i]) or np.isnan(kc_up[i]):
            continue
        sqz_on[i] = bool(bb_lo[i] > kc_lo[i] and bb_up[i] < kc_up[i])
        if sqz_on[i]:
            sqz_count[i] = sqz_count[i - 1] + 1

        hh = float(np.max(highs[i - length + 1 : i + 1]))
        ll = float(np.min(lows[i - length + 1 : i + 1]))
        midline = 0.5 * (0.5 * (hh + ll) + float(np.mean(closes[i - length + 1 : i + 1])))
        mom[i] = closes[i] - midline

    # Smooth momentum via short EMA so direction slope is clean
    mom_smooth = ema(mom, 3)
    return sqz_on, sqz_count, mom_smooth


def adx(
    highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, length: int = 14
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    n = len(closes)
    if n < 2:
        zeros = np.zeros(n, dtype=np.float64)
        return zeros, zeros, zeros

    up_move = np.zeros(n, dtype=np.float64)
    down_move = np.zeros(n, dtype=np.float64)
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        up_move[i] = up if (up > dn and up > 0) else 0.0
        down_move[i] = dn if (dn > up and dn > 0) else 0.0

    tr = true_range(highs, lows, closes)
    tr_rma = rma(tr, length)
    plus_di = np.divide(100.0 * rma(up_move, length), tr_rma, out=np.zeros_like(tr_rma), where=tr_rma > 0)
    minus_di = np.divide(100.0 * rma(down_move, length), tr_rma, out=np.zeros_like(tr_rma), where=tr_rma > 0)
    denom = plus_di + minus_di
    dx = np.divide(100.0 * np.abs(plus_di - minus_di), denom, out=np.zeros_like(denom), where=denom > 0)
    adx_val = rma(dx, length)
    return adx_val, plus_di, minus_di


def session_vwap(
    timestamps: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Daily UTC-reset VWAP with upper/lower 1.5-sigma bands."""
    n = len(closes)
    vwap_arr = np.copy(closes).astype(np.float64)
    upper_arr = np.copy(closes).astype(np.float64)
    lower_arr = np.copy(closes).astype(np.float64)
    if n == 0:
        return vwap_arr, upper_arr, lower_arr

    day_keys = (timestamps // 86400).astype(np.int64)
    cum_pv = 0.0
    cum_v = 0.0
    cum_p2v = 0.0
    cur_day = day_keys[0] - 1

    for i in range(n):
        if day_keys[i] != cur_day:
            cur_day = day_keys[i]
            cum_pv = 0.0
            cum_v = 0.0
            cum_p2v = 0.0

        tp = (highs[i] + lows[i] + closes[i]) / 3.0
        vol = max(float(volumes[i]), 1e-8)
        cum_pv += tp * vol
        cum_v += vol
        cum_p2v += (tp * tp) * vol

        vwap_val = cum_pv / cum_v
        var = max(0.0, (cum_p2v / cum_v) - (vwap_val * vwap_val))
        sd = float(np.sqrt(var))
        vwap_arr[i] = vwap_val
        upper_arr[i] = vwap_val + 1.5 * sd
        lower_arr[i] = vwap_val - 1.5 * sd

    return vwap_arr, upper_arr, lower_arr


def relative_volume(volumes: np.ndarray, length: int = 20) -> np.ndarray:
    avg_vol = sma(volumes, length)
    valid = (~np.isnan(avg_vol)) & (avg_vol > 0)
    return np.divide(volumes, avg_vol, out=np.ones_like(volumes, dtype=np.float64), where=valid)


@dataclass(frozen=True)
class MarketStructure:
    swing_highs: List[Tuple[int, float]]  # (pivot_index, price)
    swing_lows: List[Tuple[int, float]]
    nearest_resistance: float
    nearest_support: float
    bos_bull: bool
    bos_bear: bool


def analyze_market_structure(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    left: int = 3,
    right: int = 3,
) -> MarketStructure:
    """Detect confirmed (non-repainting) fractal swing highs/lows and Breaks of Structure."""
    n = len(closes)
    swing_highs: List[Tuple[int, float]] = []
    swing_lows: List[Tuple[int, float]] = []

    if n >= left + right + 1:
        # Only inspect pivots up to n - 1 - right so right-side confirmation is strictly complete!
        for p in range(left, n - right):
            win_h = highs[p - left : p + right + 1]
            win_l = lows[p - left : p + right + 1]
            if highs[p] >= np.max(win_h):
                swing_highs.append((p, float(highs[p])))
            if lows[p] <= np.min(win_l):
                swing_lows.append((p, float(lows[p])))

    last_close = float(closes[-1]) if n > 0 else 0.0
    above_res = [px for _, px in swing_highs if px > last_close]
    below_sup = [px for _, px in swing_lows if px < last_close]

    nearest_res = min(above_res) if above_res else (float(np.max(highs[-20:])) if n >= 20 else last_close)
    nearest_sup = max(below_sup) if below_sup else (float(np.min(lows[-20:])) if n >= 20 else last_close)

    bos_bull = False
    bos_bear = False
    if n >= 2 and swing_highs:
        last_sh = swing_highs[-1][1]
        if closes[-1] > last_sh and closes[-2] <= last_sh:
            bos_bull = True
    if n >= 2 and swing_lows:
        last_sl = swing_lows[-1][1]
        if closes[-1] < last_sl and closes[-2] >= last_sl:
            bos_bear = True

    return MarketStructure(
        swing_highs=swing_highs,
        swing_lows=swing_lows,
        nearest_resistance=nearest_res,
        nearest_support=nearest_sup,
        bos_bull=bos_bull,
        bos_bear=bos_bear,
    )
