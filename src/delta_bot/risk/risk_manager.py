"""Portfolio risk manager: 5x-20x leverage allocation, liquidation buffer & drawdown controls."""

from __future__ import annotations

import datetime
from typing import List, Optional, Tuple

from delta_bot.config import BotConfig
from delta_bot.execution.store import BotStore
from delta_bot.models import ApprovedOrderPlan, Position, ProductSpec, SignalCandidate


class RiskDecision:
    def __init__(
        self,
        approved: bool,
        reason: str,
        plan: Optional[ApprovedOrderPlan] = None,
    ) -> None:
        self.approved = approved
        self.reason = reason
        self.plan = plan


class RiskManager:
    """
    Enforces strict risk & drawdown controls across all concurrent leveraged positions:
    - Risk-first sizing (caps loss at SL to % of equity, then selects leverage in [5x, 20x])
    - Guarantees liquidation distance >= min_liq_buffer_mult * stop_distance
    - Enforces daily loss limit, soft DD throttle (-8%), hard DD halt (-15%)
    - Caps max concurrent positions, same-direction concentration, and margin utilization
    """

    def __init__(self, config: BotConfig, store: BotStore) -> None:
        self.config = config
        self.store = store

    def update_equity_anchors(self, current_equity: float, now_ts: float) -> Tuple[float, float, float]:
        """Track peak equity and UTC daily starting equity; return (peak_eq, total_dd_pct, daily_dd_pct)."""
        peak_eq = float(self.store.get_kv("peak_equity_usd", self.config.initial_capital_usd))
        if current_equity > peak_eq:
            peak_eq = current_equity
            self.store.set_kv("peak_equity_usd", peak_eq)

        utc_day = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        stored_day = self.store.get_kv("daily_anchor_date")
        daily_start_eq = float(self.store.get_kv("daily_start_equity_usd", current_equity))
        if stored_day != utc_day:
            stored_day = utc_day
            daily_start_eq = current_equity
            self.store.set_kv("daily_anchor_date", stored_day)
            self.store.set_kv("daily_start_equity_usd", daily_start_eq)

        total_dd_pct = max(0.0, (peak_eq - current_equity) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        daily_dd_pct = max(0.0, (daily_start_eq - current_equity) / daily_start_eq * 100.0) if daily_start_eq > 0 else 0.0
        return peak_eq, total_dd_pct, daily_dd_pct

    @staticmethod
    def estimate_liquidation_price(
        side: str,
        entry_price: float,
        leverage: float,
        maintenance_margin_pct: float,
    ) -> float:
        mm_frac = max(0.0025, maintenance_margin_pct / 100.0)
        im_frac = 1.0 / max(1.0, leverage)
        liq_move_frac = max(0.005, im_frac - mm_frac)
        if side == "long":
            return max(0.0, entry_price * (1.0 - liq_move_frac))
        return entry_price * (1.0 + liq_move_frac)

    def _select_leverage(
        self,
        signal: SignalCandidate,
        spec: ProductSpec,
    ) -> Optional[float]:
        """Choose suitable leverage within [min_leverage, max_leverage] (default 5x-20x) with liq safety."""
        stop_pct = signal.stop_distance_pct
        if stop_pct <= 0:
            return None

        mm_frac = max(0.0025, spec.maintenance_margin_pct / 100.0)
        required_liq_frac = stop_pct * self.config.risk.min_liq_buffer_mult + mm_frac
        max_safe_lev = 1.0 / required_liq_frac

        exchange_cap = min(self.config.max_leverage, spec.max_exchange_leverage)
        if max_safe_lev < self.config.min_leverage:
            # Stop is too wide for minimum configured leverage (e.g. >12% SL under 5x leverage)
            return None

        # Base leverage by style + technical confidence + volatility
        atr_pct = (signal.atr / signal.entry_price * 100.0) if signal.entry_price > 0 else 1.0
        score_bonus = max(0.0, (signal.effective_score - 60.0) / 40.0)

        if signal.style == "scalp":
            base_lev = 10.0 + 8.0 * score_bonus
            if atr_pct > 1.2:
                base_lev -= 3.0
        else:
            base_lev = 5.0 + 5.0 * score_bonus
            if atr_pct > 2.5:
                base_lev -= 2.0

        chosen = min(base_lev, exchange_cap, max_safe_lev)
        chosen = max(self.config.min_leverage, chosen)
        return round(chosen, 1)

    @staticmethod
    def is_risk_free(pos: Position) -> bool:
        """Return True if SL is at/beyond breakeven or partial TP already locked profit."""
        if pos.partial_tp_taken:
            return True
        if pos.side == "long":
            return pos.stop_loss >= pos.entry_price
        return pos.stop_loss <= pos.entry_price

    def evaluate_candidate(
        self,
        signal: SignalCandidate,
        spec: ProductSpec,
        current_equity: float,
        open_positions: List[Position],
        now_ts: float,
    ) -> RiskDecision:
        if signal.entry_price <= 0 or signal.stop_loss <= 0:
            return RiskDecision(False, "Entry and stop prices must be positive")
        if signal.side == "long":
            valid_levels = signal.stop_loss < signal.entry_price < signal.take_profit_1 <= signal.take_profit_2
        else:
            valid_levels = signal.stop_loss > signal.entry_price > signal.take_profit_1 >= signal.take_profit_2
        if not valid_levels:
            return RiskDecision(False, "Stop-loss and take-profit levels are invalid for the current entry price")
        if current_equity <= 0:
            return RiskDecision(False, "Zero or negative account equity")

        _, total_dd_pct, daily_dd_pct = self.update_equity_anchors(current_equity, now_ts)
        rcfg = self.config.risk

        if total_dd_pct >= rcfg.hard_drawdown_pct:
            return RiskDecision(False, f"Hard drawdown halt active ({total_dd_pct:.2f}% >= {rcfg.hard_drawdown_pct:.1f}%)")
        if daily_dd_pct >= rcfg.daily_loss_limit_pct:
            return RiskDecision(False, f"Daily loss circuit breaker active ({daily_dd_pct:.2f}% >= {rcfg.daily_loss_limit_pct:.1f}%)")

        real_positions = [p for p in open_positions if not p.is_shadow]

        if any(p.symbol == signal.symbol for p in real_positions):
            return RiskDecision(False, f"Position already open on {signal.symbol}")

        at_risk_positions = (
            [p for p in real_positions if not self.is_risk_free(p)]
            if rcfg.exclude_risk_free_from_caps
            else real_positions
        )

        if len(at_risk_positions) >= rcfg.max_open_positions or len(real_positions) >= rcfg.max_open_positions + 2:
            return RiskDecision(False, f"Max open positions reached ({len(real_positions)}/{rcfg.max_open_positions})")

        same_dir_count = sum(1 for p in at_risk_positions if p.side == signal.side)
        if same_dir_count >= rcfg.max_same_direction_positions:
            return RiskDecision(False, f"Same-direction exposure cap ({same_dir_count} {signal.side}s)")

        # Symbol cooldown after loss
        recent_sym = self.store.get_recent_trades(limit=1, include_shadow=False, symbol=signal.symbol)
        if recent_sym:
            last_trade = recent_sym[0]
            if float(last_trade["net_pnl_usd"]) < 0:
                mins_since = (now_ts - float(last_trade["closed_ts"])) / 60.0
                if mins_since < rcfg.symbol_cooldown_minutes:
                    return RiskDecision(False, f"Post-loss cooldown on {signal.symbol} ({mins_since:.1f}m < {rcfg.symbol_cooldown_minutes}m)")

        # Select safe leverage within [5x, 20x]
        leverage = self._select_leverage(signal, spec)
        if leverage is None:
            return RiskDecision(
                False,
                f"Stop distance {signal.stop_distance_pct*100:.2f}% too wide for min {self.config.min_leverage:.0f}x leverage safety buffer",
            )

        # Drawdown throttle + score confidence scaling
        dd_factor = 0.5 if total_dd_pct >= rcfg.soft_drawdown_pct else 1.0
        conf_factor = 0.75 + 0.50 * max(0.0, min(1.0, (signal.effective_score - 55.0) / 40.0))
        risk_usd = current_equity * (rcfg.risk_per_trade_pct / 100.0) * dd_factor * conf_factor

        target_notional = risk_usd / signal.stop_distance_pct
        max_pos_margin = current_equity * (rcfg.max_single_position_margin_pct / 100.0)
        used_margin = sum(p.margin_used_usd for p in real_positions)
        free_margin_cap = max(0.0, current_equity * (rcfg.max_margin_utilization_pct / 100.0) - used_margin)
        allowed_margin = min(max_pos_margin, free_margin_cap)

        if allowed_margin <= 1.0:
            return RiskDecision(False, f"Insufficient free margin allowance (used={used_margin:.2f} USD)")

        max_notional_by_margin = allowed_margin * leverage
        capped_notional = min(target_notional, max_notional_by_margin)

        notional_per_contract = spec.notional_per_contract(signal.entry_price)
        if notional_per_contract <= 0:
            return RiskDecision(False, "Invalid contract notional")

        contracts = int(capped_notional / notional_per_contract)
        if contracts < 1:
            # Allow 1 minimum contract ONLY if 1-contract risk <= 2.2 * risk_usd and margin fits allowed_margin
            one_contract_margin = notional_per_contract / leverage
            one_contract_risk = notional_per_contract * signal.stop_distance_pct
            if one_contract_margin <= allowed_margin and one_contract_risk <= risk_usd * 2.2:
                contracts = 1
            else:
                return RiskDecision(
                    False,
                    f"1 contract ({notional_per_contract:.2f} USD notional) exceeds risk/margin budget",
                )

        actual_notional = contracts * notional_per_contract
        margin_used = actual_notional / leverage
        actual_risk = actual_notional * signal.stop_distance_pct
        est_round_trip_fees = actual_notional * spec.taker_fee_rate * 2.0 * self.config.fee_gst_multiplier
        if actual_risk > 0 and rcfg.max_fee_to_risk_ratio > 0 and (est_round_trip_fees / actual_risk) > rcfg.max_fee_to_risk_ratio:
            return RiskDecision(
                False,
                f"Fee drag too high ({est_round_trip_fees:.2f} USD = {est_round_trip_fees / actual_risk * 100:.1f}% of risk)",
            )
        liq_price = spec.round_price(
            self.estimate_liquidation_price(signal.side, signal.entry_price, leverage, spec.maintenance_margin_pct)
        )

        # Double check liquidation does not sit inside stop loss
        if signal.side == "long" and liq_price >= signal.stop_loss:
            return RiskDecision(False, f"Liquidation {liq_price} too close to SL {signal.stop_loss}")
        if signal.side == "short" and liq_price <= signal.stop_loss:
            return RiskDecision(False, f"Liquidation {liq_price} too close to SL {signal.stop_loss}")

        plan = ApprovedOrderPlan(
            signal=signal,
            contracts=contracts,
            notional_usd=round(actual_notional, 4),
            leverage=leverage,
            margin_used_usd=round(margin_used, 4),
            risk_usd=round(actual_risk, 4),
            liquidation_price=liq_price,
        )
        return RiskDecision(True, "Approved", plan)
