"""Candlestick pattern recognition and RSI divergence detector."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List
import numpy as np

from delta_bot.analysis.indicators import MarketStructure


@dataclass(frozen=True)
class PatternAnalysis:
    bull_patterns: List[str]
    bear_patterns: List[str]
    bull_score: float
    bear_score: float
    body_ratio: float
    upper_wick_ratio: float
    lower_wick_ratio: float


def detect_candle_patterns(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    rsi_arr: np.ndarray,
    structure: MarketStructure,
) -> PatternAnalysis:
    """Analyze the latest 3 confirmed candles + RSI swing divergence."""
    n = len(closes)
    if n < 3:
        return PatternAnalysis([], [], 0.0, 0.0, 0.0, 0.0, 0.0)

    o0, h0, l0, c0 = float(opens[-1]), float(highs[-1]), float(lows[-1]), float(closes[-1])
    o1, h1, l1, c1 = float(opens[-2]), float(highs[-2]), float(lows[-2]), float(closes[-2])
    o2, h2, l2, c2 = float(opens[-3]), float(highs[-3]), float(lows[-3]), float(closes[-3])

    rng0 = max(h0 - l0, 1e-12)
    rng1 = max(h1 - l1, 1e-12)
    rng2 = max(h2 - l2, 1e-12)

    body0 = abs(c0 - o0)
    body1 = abs(c1 - o1)
    body2 = abs(c2 - o2)

    upper_wick0 = h0 - max(o0, c0)
    lower_wick0 = min(o0, c0) - l0

    body_ratio = body0 / rng0
    upper_wick_ratio = upper_wick0 / rng0
    lower_wick_ratio = lower_wick0 / rng0

    bull: List[str] = []
    bear: List[str] = []
    bull_pts = 0.0
    bear_pts = 0.0

    # 1. Engulfing
    if c1 < o1 and c0 > o0 and c0 >= o1 and o0 <= c1 and body0 > body1:
        bull.append("BULLISH_ENGULFING")
        bull_pts += 12.0
    if c1 > o1 and c0 < o0 and c0 <= o1 and o0 >= c1 and body0 > body1:
        bear.append("BEARISH_ENGULFING")
        bear_pts += 12.0

    # 2. Pin Bar / Hammer / Shooting Star
    if lower_wick_ratio >= 0.55 and body_ratio <= 0.30 and upper_wick_ratio <= 0.18:
        bull.append("BULLISH_PIN_BAR")
        bull_pts += 10.0
    if upper_wick_ratio >= 0.55 and body_ratio <= 0.30 and lower_wick_ratio <= 0.18:
        bear.append("BEARISH_PIN_BAR")
        bear_pts += 10.0

    # 3. Morning Star / Evening Star (3-bar reversal)
    if (
        c2 < o2
        and (body2 / rng2) > 0.45
        and (body1 / rng1) < 0.35
        and c0 > o0
        and c0 > (o2 + c2) * 0.5
    ):
        bull.append("MORNING_STAR")
        bull_pts += 11.0
    if (
        c2 > o2
        and (body2 / rng2) > 0.45
        and (body1 / rng1) < 0.35
        and c0 < o0
        and c0 < (o2 + c2) * 0.5
    ):
        bear.append("EVENING_STAR")
        bear_pts += 11.0

    # 4. Inside Bar Breakout
    if h1 < h2 and l1 > l2:
        if c0 > h1 and c0 > o0:
            bull.append("INSIDE_BAR_BULL_BREAK")
            bull_pts += 8.0
        elif c0 < l1 and c0 < o0:
            bear.append("INSIDE_BAR_BEAR_BREAK")
            bear_pts += 8.0

    # 5. Strong Momentum Candle
    if c0 > o0 and body_ratio >= 0.70 and upper_wick_ratio <= 0.15:
        bull.append("STRONG_BULL_EXPANSION")
        bull_pts += 6.0
    elif c0 < o0 and body_ratio >= 0.70 and lower_wick_ratio <= 0.15:
        bear.append("STRONG_BEAR_EXPANSION")
        bear_pts += 6.0

    # 6. RSI Swing Divergence using confirmed fractal pivots
    if len(structure.swing_lows) >= 2 and len(rsi_arr) == n:
        idx_a, px_a = structure.swing_lows[-2]
        idx_b, px_b = structure.swing_lows[-1]
        if (n - 1 - idx_b) <= 12 and px_b < px_a and rsi_arr[idx_b] > rsi_arr[idx_a] + 2.5:
            bull.append("BULLISH_RSI_DIVERGENCE")
            bull_pts += 11.0

    if len(structure.swing_highs) >= 2 and len(rsi_arr) == n:
        idx_a, px_a = structure.swing_highs[-2]
        idx_b, px_b = structure.swing_highs[-1]
        if (n - 1 - idx_b) <= 12 and px_b > px_a and rsi_arr[idx_b] < rsi_arr[idx_a] - 2.5:
            bear.append("BEARISH_RSI_DIVERGENCE")
            bear_pts += 11.0

    return PatternAnalysis(
        bull_patterns=bull,
        bear_patterns=bear,
        bull_score=min(25.0, bull_pts),
        bear_score=min(25.0, bear_pts),
        body_ratio=body_ratio,
        upper_wick_ratio=upper_wick_ratio,
        lower_wick_ratio=lower_wick_ratio,
    )
