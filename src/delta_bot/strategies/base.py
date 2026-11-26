"""Strategy base class and technical SL/TP construction helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from delta_bot.analysis.indicators import MarketStructure
from delta_bot.models import CandleSeries, ProductSpec, RegimeType, Side, SignalCandidate, TickerSnapshot


def build_technical_levels(
    side: Side,
    entry_price: float,
    atr_val: float,
    structure: MarketStructure,
    spec: ProductSpec,
    min_stop_pct: float,
    max_stop_pct: float,
    atr_floor_mult: float,
    atr_cap_mult: float,
    tp1_r: float,
    tp2_r: float,
    swing_pad_atr: float = 0.4,
) -> tuple[float, float, float]:
    """Compute SL anchored to confirmed technical structure & TP1/TP2 aligned with S/R & R:R."""
    min_dist = max(entry_price * min_stop_pct, atr_val * atr_floor_mult, spec.tick_size * 4)
    max_dist = max(min_dist * 1.25, min(entry_price * max_stop_pct, atr_val * atr_cap_mult))

    if side == "long":
        raw_struct_dist = (entry_price - structure.nearest_support) + swing_pad_atr * atr_val
        sl_dist = min(max(raw_struct_dist, min_dist), max_dist)
        sl = spec.round_price(entry_price - sl_dist)
        if sl >= entry_price:
            sl = spec.round_price(entry_price - min_dist)

        actual_dist = max(entry_price - sl, spec.tick_size)
        tp1_rr = entry_price + actual_dist * tp1_r
        # Snap TP1 slightly inside nearby resistance if that resistance gives >= 0.9R
        if structure.nearest_resistance > entry_price + actual_dist * 0.9:
            tp1 = min(tp1_rr, structure.nearest_resistance - 0.1 * atr_val)
        else:
            tp1 = tp1_rr
        tp2 = entry_price + actual_dist * tp2_r
        return sl, spec.round_price(tp1), spec.round_price(tp2)

    raw_struct_dist = (structure.nearest_resistance - entry_price) + swing_pad_atr * atr_val
    sl_dist = min(max(raw_struct_dist, min_dist), max_dist)
    sl = spec.round_price(entry_price + sl_dist)
    if sl <= entry_price:
        sl = spec.round_price(entry_price + min_dist)

    actual_dist = max(sl - entry_price, spec.tick_size)
    tp1_rr = entry_price - actual_dist * tp1_r
    if structure.nearest_support < entry_price - actual_dist * 0.9:
        tp1 = max(tp1_rr, structure.nearest_support + 0.1 * atr_val)
    else:
        tp1 = tp1_rr
    tp2 = entry_price - actual_dist * tp2_r
    return sl, spec.round_price(tp1), spec.round_price(tp2)


class BaseStrategy(ABC):
    name: str = "base"
    requires_regime: bool = True

    @abstractmethod
    def evaluate(
        self,
        series: CandleSeries,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot],
        regime: RegimeType,
        session: str,
        htf_series: Optional[CandleSeries] = None,
    ) -> Optional[SignalCandidate]:
        """Evaluate latest confirmed bar and return SignalCandidate if setup triggers."""
