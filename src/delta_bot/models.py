"""Core domain models for market data, technical signals, positions, trades, and adaptive learning."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional
import numpy as np


Side = Literal["long", "short"]
TradeStyle = Literal["scalp", "swing", "opportunistic"]
RegimeType = Literal["trending_up", "trending_down", "ranging", "high_vol_chop"]


@dataclass(frozen=True)
class ProductSpec:
    product_id: int
    symbol: str
    description: str
    contract_type: str
    contract_value: float
    tick_size: float
    maker_fee_rate: float
    taker_fee_rate: float
    initial_margin_pct: float
    maintenance_margin_pct: float
    max_exchange_leverage: float
    settling_asset: str
    tags: List[str] = field(default_factory=list)
    funding_interval_sec: int = 28800

    def round_price(self, price: float) -> float:
        if self.tick_size <= 0:
            return price
        steps = round(price / self.tick_size)
        decimals = max(0, len(f"{self.tick_size:.10f}".rstrip("0").split(".")[-1]) if "." in f"{self.tick_size:.10f}" else 0)
        return round(steps * self.tick_size, decimals)

    def notional_per_contract(self, price: float) -> float:
        return self.contract_value * price


@dataclass(frozen=True)
class TickerSnapshot:
    symbol: str
    product_id: int
    mark_price: float
    spot_price: float
    best_bid: float
    best_ask: float
    volume_contracts: float
    turnover_usd: float
    oi_usd: float
    funding_rate_pct: float  # e.g. 0.01 means +0.01% per 8h
    price_change_24h_pct: float
    timestamp: float

    @property
    def spread_bps(self) -> float:
        if self.best_bid <= 0 or self.best_ask <= 0:
            return 0.0
        mid = 0.5 * (self.best_bid + self.best_ask)
        return ((self.best_ask - self.best_bid) / mid) * 10_000.0 if mid > 0 else 0.0


@dataclass
class CandleSeries:
    symbol: str
    timeframe: str
    timestamps: np.ndarray  # Unix seconds, ascending
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volumes: np.ndarray

    def __len__(self) -> int:
        return len(self.closes)

    def tail(self, n: int) -> "CandleSeries":
        return CandleSeries(
            symbol=self.symbol,
            timeframe=self.timeframe,
            timestamps=self.timestamps[-n:],
            opens=self.opens[-n:],
            highs=self.highs[-n:],
            lows=self.lows[-n:],
            closes=self.closes[-n:],
            volumes=self.volumes[-n:],
        )


@dataclass
class SignalCandidate:
    symbol: str
    product_id: int
    strategy: str
    style: TradeStyle
    timeframe: str
    side: Side
    entry_price: float
    stop_loss: float
    take_profit_1: float
    take_profit_2: float
    atr: float
    raw_score: float  # 0..100 technical confluence score before adaptive learning
    regime: RegimeType
    session: str
    candle_patterns: List[str]
    indicators_summary: Dict[str, Any]
    rationale: str
    funding_rate_pct: float = 0.0
    max_hold_hours: float = 24.0
    partial_tp_pct: float = 0.4
    trail_trigger_r: float = 1.0
    trail_atr_mult: float = 1.5
    learned_multiplier: float = 1.0
    effective_score: float = 0.0
    shadow_only: bool = False
    created_ts: float = 0.0

    @property
    def stop_distance(self) -> float:
        return abs(self.entry_price - self.stop_loss)

    @property
    def stop_distance_pct(self) -> float:
        return (self.stop_distance / self.entry_price) if self.entry_price > 0 else 0.0

    @property
    def risk_reward_tp2(self) -> float:
        if self.stop_distance <= 0:
            return 0.0
        return abs(self.take_profit_2 - self.entry_price) / self.stop_distance


@dataclass
class ApprovedOrderPlan:
    signal: SignalCandidate
    contracts: int
    notional_usd: float
    leverage: float
    margin_used_usd: float
    risk_usd: float
    liquidation_price: float
    entry_order_type: Literal["market_order", "limit_order"] = "market_order"


@dataclass
class Position:
    position_id: str
    symbol: str
    product_id: int
    strategy: str
    style: TradeStyle
    timeframe: str
    side: Side
    contracts: int
    initial_contracts: int
    contract_value: float
    entry_price: float
    stop_loss: float
    initial_stop_loss: float
    take_profit_1: float
    take_profit_2: float
    leverage: float
    margin_used_usd: float
    liquidation_price: float
    atr_at_entry: float
    trail_trigger_r: float
    trail_atr_mult: float
    partial_tp_pct: float
    partial_tp_taken: bool
    max_hold_hours: float
    opened_ts: float
    last_funding_ts: float
    fees_paid_usd: float
    funding_paid_usd: float
    realized_partial_pnl_usd: float
    regime: RegimeType
    session: str
    candle_patterns: List[str]
    indicators_summary: Dict[str, Any]
    raw_score: float
    effective_score: float
    highest_favorable_price: float
    lowest_adverse_price: float
    trailing_active: bool = False
    is_shadow: bool = False
    last_mark_price: float = 0.0
    rationale: str = ""

    def unrealized_pnl(self, current_price: float) -> float:
        qty = self.contracts * self.contract_value
        if self.side == "long":
            return (current_price - self.entry_price) * qty
        return (self.entry_price - current_price) * qty

    def current_r_multiple(self, current_price: float) -> float:
        risk_per_unit = abs(self.entry_price - self.initial_stop_loss)
        if risk_per_unit <= 0:
            return 0.0
        if self.side == "long":
            return (current_price - self.entry_price) / risk_per_unit
        return (self.entry_price - current_price) / risk_per_unit


@dataclass
class TradeRecord:
    trade_id: str
    symbol: str
    strategy: str
    style: TradeStyle
    timeframe: str
    side: Side
    contracts: int
    contract_value: float
    entry_price: float
    exit_price: float
    initial_stop_loss: float
    take_profit_1: float
    take_profit_2: float
    leverage: float
    margin_used_usd: float
    opened_ts: float
    closed_ts: float
    exit_reason: str
    gross_pnl_usd: float
    fees_usd: float
    funding_usd: float
    net_pnl_usd: float
    r_multiple: float
    mae_r: float
    mfe_r: float
    regime: RegimeType
    session: str
    candle_patterns: List[str]
    indicators_summary: Dict[str, Any]
    raw_score: float
    effective_score: float
    is_shadow: bool = False
    rationale: str = ""
