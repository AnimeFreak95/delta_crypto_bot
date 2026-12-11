"""Live-feed realistic Paper Broker modeling Delta Exchange India fees, GST, slippage, funding, and 5x-20x margin."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Dict, List, Optional, Tuple

from delta_bot.config import BotConfig
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import ApprovedOrderPlan, Position, ProductSpec, SignalCandidate, TickerSnapshot, TradeRecord

logger = logging.getLogger(__name__)


class PaperBroker:
    """Executes and manages paper & shadow positions against real Delta Exchange India live market data."""

    def __init__(
        self,
        config: BotConfig,
        store: BotStore,
        learner: AdaptiveLearner,
    ) -> None:
        self.config = config
        self.store = store
        self.learner = learner
        self._last_persist_ts: Dict[str, float] = {}
        if self.store.get_kv("paper_wallet_balance") is None:
            self.store.set_kv("paper_wallet_balance", float(config.initial_capital_usd))

    def get_wallet_balance(self) -> float:
        return float(self.store.get_kv("paper_wallet_balance", self.config.initial_capital_usd))

    def _set_wallet_balance(self, balance: float) -> None:
        self.store.set_kv("paper_wallet_balance", round(balance, 6))

    def get_open_positions(self, include_shadow: bool = True) -> List[Position]:
        return self.store.load_positions(include_shadow=include_shadow)

    def get_account_summary(self, prices: Optional[Dict[str, float]] = None) -> Dict[str, float]:
        wallet = self.get_wallet_balance()
        positions = self.get_open_positions(include_shadow=False)
        unrealized = 0.0
        used_margin = 0.0
        for pos in positions:
            px = (prices or {}).get(pos.symbol) or pos.last_mark_price or pos.entry_price
            unrealized += pos.unrealized_pnl(px)
            used_margin += pos.margin_used_usd
        equity = wallet + unrealized
        return {
            "wallet_balance_usd": round(wallet, 4),
            "unrealized_pnl_usd": round(unrealized, 4),
            "equity_usd": round(equity, 4),
            "used_margin_usd": round(used_margin, 4),
            "free_margin_usd": round(max(0.0, equity - used_margin), 4),
            "open_positions": len(positions),
        }

    def _calc_fee(self, notional: float, fee_rate: float) -> float:
        return notional * fee_rate * self.config.fee_gst_multiplier

    def _apply_slippage(self, side_action: str, price: float, spec: ProductSpec, ticker: Optional[TickerSnapshot]) -> float:
        slip = self.config.slippage_ticks * spec.tick_size
        if side_action == "buy":
            base = max(price, ticker.best_ask) if (ticker and ticker.best_ask > 0) else price
            return spec.round_price(base + slip)
        base = min(price, ticker.best_bid) if (ticker and ticker.best_bid > 0) else price
        return spec.round_price(max(spec.tick_size, base - slip))

    def open_position(
        self,
        plan: ApprovedOrderPlan,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot] = None,
        now_ts: Optional[float] = None,
        is_shadow: bool = False,
    ) -> Position:
        ts = now_ts if now_ts is not None else time.time()
        sig = plan.signal
        fill_action = "buy" if sig.side == "long" else "sell"
        fill_price = self._apply_slippage(fill_action, sig.entry_price, spec, ticker)

        notional = plan.contracts * spec.contract_value * fill_price
        entry_fee = self._calc_fee(notional, spec.taker_fee_rate)
        if not is_shadow:
            self._set_wallet_balance(self.get_wallet_balance() - entry_fee)

        pos = Position(
            position_id=f"POS-{uuid.uuid4().hex[:12]}",
            symbol=sig.symbol,
            product_id=sig.product_id,
            strategy=sig.strategy,
            style=sig.style,
            timeframe=sig.timeframe,
            side=sig.side,
            contracts=plan.contracts,
            initial_contracts=plan.contracts,
            contract_value=spec.contract_value,
            entry_price=fill_price,
            stop_loss=sig.stop_loss,
            initial_stop_loss=sig.stop_loss,
            take_profit_1=sig.take_profit_1,
            take_profit_2=sig.take_profit_2,
            leverage=plan.leverage,
            margin_used_usd=round(notional / plan.leverage, 4),
            liquidation_price=plan.liquidation_price,
            atr_at_entry=sig.atr,
            trail_trigger_r=sig.trail_trigger_r,
            trail_atr_mult=sig.trail_atr_mult,
            partial_tp_pct=sig.partial_tp_pct,
            partial_tp_taken=False,
            max_hold_hours=sig.max_hold_hours,
            opened_ts=ts,
            last_funding_ts=ts,
            fees_paid_usd=entry_fee,
            funding_paid_usd=0.0,
            realized_partial_pnl_usd=0.0,
            regime=sig.regime,
            session=sig.session,
            candle_patterns=list(sig.candle_patterns),
            indicators_summary=dict(sig.indicators_summary),
            raw_score=sig.raw_score,
            effective_score=sig.effective_score,
            highest_favorable_price=fill_price,
            lowest_adverse_price=fill_price,
            trailing_active=False,
            is_shadow=is_shadow,
            last_mark_price=fill_price,
            rationale=sig.rationale,
        )
        self.store.upsert_position(pos)
        logger.info(
            "OPEN %s %s %s (%s) | qty=%d lev=%.1fx entry=%.5f sl=%.5f tp1=%.5f tp2=%.5f score=%.1f",
            "SHADOW" if is_shadow else "PAPER",
            pos.side.upper(),
            pos.symbol,
            pos.strategy,
            pos.contracts,
            pos.leverage,
            pos.entry_price,
            pos.stop_loss,
            pos.take_profit_1,
            pos.take_profit_2,
            pos.effective_score,
        )
        return pos

    def open_shadow_position(
        self,
        sig: SignalCandidate,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot] = None,
        now_ts: Optional[float] = None,
    ) -> Position:
        plan = ApprovedOrderPlan(
            signal=sig,
            contracts=1,
            notional_usd=spec.notional_per_contract(sig.entry_price),
            leverage=self.config.default_leverage,
            margin_used_usd=spec.notional_per_contract(sig.entry_price) / self.config.default_leverage,
            risk_usd=spec.notional_per_contract(sig.entry_price) * sig.stop_distance_pct,
            liquidation_price=0.0,
        )
        return self.open_position(plan, spec, ticker=ticker, now_ts=now_ts, is_shadow=True)

    def _close_position(
        self,
        pos: Position,
        exit_price: float,
        exit_reason: str,
        spec: Optional[ProductSpec],
        now_ts: float,
        ticker: Optional[TickerSnapshot] = None,
    ) -> TradeRecord:
        close_action = "sell" if pos.side == "long" else "buy"
        if spec is not None and exit_reason != "LIQUIDATION":
            fill_exit = self._apply_slippage(close_action, exit_price, spec, ticker)
        else:
            fill_exit = exit_price

        qty_rem = pos.contracts * pos.contract_value
        if pos.side == "long":
            rem_gross = (fill_exit - pos.entry_price) * qty_rem
        else:
            rem_gross = (pos.entry_price - fill_exit) * qty_rem

        taker_rate = spec.taker_fee_rate if spec else 0.0005
        exit_fee = self._calc_fee(qty_rem * fill_exit, taker_rate)
        total_fees = pos.fees_paid_usd + exit_fee
        total_gross = pos.realized_partial_pnl_usd + rem_gross
        net_pnl = total_gross - total_fees - pos.funding_paid_usd

        if not pos.is_shadow:
            # Entry fee was already deducted; partial pnl was already credited; credit remaining pnl - exit_fee
            self._set_wallet_balance(self.get_wallet_balance() + rem_gross - exit_fee)

        risk_per_unit = abs(pos.entry_price - pos.initial_stop_loss)
        initial_risk_usd = max(1e-8, risk_per_unit * pos.initial_contracts * pos.contract_value)
        r_mult = net_pnl / initial_risk_usd

        if pos.side == "long":
            mfe_r = max(0.0, (pos.highest_favorable_price - pos.entry_price) / max(risk_per_unit, 1e-12))
            mae_r = max(0.0, (pos.entry_price - pos.lowest_adverse_price) / max(risk_per_unit, 1e-12))
        else:
            mfe_r = max(0.0, (pos.entry_price - pos.highest_favorable_price) / max(risk_per_unit, 1e-12))
            mae_r = max(0.0, (pos.lowest_adverse_price - pos.entry_price) / max(risk_per_unit, 1e-12))

        trade = TradeRecord(
            trade_id=f"TRD-{uuid.uuid4().hex[:12]}",
            symbol=pos.symbol,
            strategy=pos.strategy,
            style=pos.style,
            timeframe=pos.timeframe,
            side=pos.side,
            contracts=pos.initial_contracts,
            contract_value=pos.contract_value,
            entry_price=pos.entry_price,
            exit_price=fill_exit,
            initial_stop_loss=pos.initial_stop_loss,
            take_profit_1=pos.take_profit_1,
            take_profit_2=pos.take_profit_2,
            leverage=pos.leverage,
            margin_used_usd=pos.margin_used_usd,
            opened_ts=pos.opened_ts,
            closed_ts=now_ts,
            exit_reason=exit_reason,
            gross_pnl_usd=round(total_gross, 4),
            fees_usd=round(total_fees, 4),
            funding_usd=round(pos.funding_paid_usd, 4),
            net_pnl_usd=round(net_pnl, 4),
            r_multiple=round(r_mult, 3),
            mae_r=round(mae_r, 3),
            mfe_r=round(mfe_r, 3),
            regime=pos.regime,
            session=pos.session,
            candle_patterns=pos.candle_patterns,
            indicators_summary=pos.indicators_summary,
            raw_score=pos.raw_score,
            effective_score=pos.effective_score,
            is_shadow=pos.is_shadow,
            rationale=pos.rationale,
        )
        self.store.delete_position(pos.position_id)
        self.store.insert_trade(trade)
        self.learner.on_trade_closed(trade)
        logger.info(
            "CLOSE %s %s %s (%s) | reason=%s exit=%.5f net=%.2f USD (%.2f R)",
            "SHADOW" if pos.is_shadow else "PAPER",
            pos.side.upper(),
            pos.symbol,
            pos.strategy,
            exit_reason,
            fill_exit,
            trade.net_pnl_usd,
            trade.r_multiple,
        )
        return trade

    def close_position_manual(
        self,
        position_id: str,
        mark_price: float,
        spec: Optional[ProductSpec],
        ticker: Optional[TickerSnapshot] = None,
        now_ts: Optional[float] = None,
    ) -> Optional[TradeRecord]:
        """Manually close an open paper/shadow position at current mark price."""
        ts = now_ts if now_ts is not None else time.time()
        for pos in self.get_open_positions(include_shadow=True):
            if pos.position_id == position_id:
                px = mark_price if mark_price > 0 else (pos.last_mark_price or pos.entry_price)
                return self._close_position(pos, px, "MANUAL", spec, ts, ticker)
        return None

    def process_market_ticks(
        self,
        tickers: Dict[str, TickerSnapshot],
        products: Dict[str, ProductSpec],
        now_ts: Optional[float] = None,
        persist_interval_sec: float = 10.0,
    ) -> List[TradeRecord]:
        """Monitor all open positions: funding, partial TP1, trailing SL, SL/TP2, liquidation, max hold."""
        ts = now_ts if now_ts is not None else time.time()
        closed: List[TradeRecord] = []
        for pos in self.get_open_positions(include_shadow=True):
            tick = tickers.get(pos.symbol)
            spec = products.get(pos.symbol)
            if tick is None or tick.mark_price <= 0:
                continue

            prev_sl = pos.stop_loss
            prev_partial = pos.partial_tp_taken
            prev_trailing = pos.trailing_active
            prev_funding = pos.funding_paid_usd

            px = tick.mark_price
            pos.last_mark_price = px

            # Update MFE/MAE excursions
            if pos.side == "long":
                pos.highest_favorable_price = max(pos.highest_favorable_price, px)
                pos.lowest_adverse_price = min(pos.lowest_adverse_price, px)
            else:
                pos.highest_favorable_price = min(pos.highest_favorable_price, px)
                pos.lowest_adverse_price = max(pos.lowest_adverse_price, px)

            # 8h funding settlement
            fund_interval = spec.funding_interval_sec if spec else 28800
            if ts - pos.last_funding_ts >= fund_interval and tick.funding_rate_pct != 0:
                intervals = int((ts - pos.last_funding_ts) // fund_interval)
                notional_now = pos.contracts * pos.contract_value * px
                rate = (tick.funding_rate_pct / 100.0) * intervals
                # Positive funding: longs pay shorts
                charge = notional_now * rate if pos.side == "long" else -notional_now * rate
                pos.funding_paid_usd += charge
                pos.last_funding_ts += intervals * fund_interval
                if not pos.is_shadow:
                    self._set_wallet_balance(self.get_wallet_balance() - charge)

            # 1. Liquidation check (only on non-shadow with valid liq)
            if not pos.is_shadow and pos.liquidation_price > 0:
                if (pos.side == "long" and px <= pos.liquidation_price) or (
                    pos.side == "short" and px >= pos.liquidation_price
                ):
                    closed.append(self._close_position(pos, pos.liquidation_price, "LIQUIDATION", spec, ts, tick))
                    continue

            # 2. Stop Loss check
            if (pos.side == "long" and px <= pos.stop_loss) or (pos.side == "short" and px >= pos.stop_loss):
                is_be = (pos.side == "long" and pos.stop_loss >= pos.entry_price) or (
                    pos.side == "short" and pos.stop_loss <= pos.entry_price
                )
                reason = "TRAILING_SL" if pos.trailing_active else ("BREAKEVEN_SL" if (pos.partial_tp_taken or is_be) else "STOP_LOSS")
                closed.append(self._close_position(pos, pos.stop_loss, reason, spec, ts, tick))
                continue

            # 3. Partial Take Profit (TP1) -> close slice & shift SL to breakeven
            if not pos.partial_tp_taken and pos.contracts >= 2:
                hit_tp1 = (pos.side == "long" and px >= pos.take_profit_1) or (
                    pos.side == "short" and px <= pos.take_profit_1
                )
                if hit_tp1:
                    close_qty = max(1, int(pos.contracts * pos.partial_tp_pct))
                    if close_qty >= pos.contracts:
                        close_qty = pos.contracts - 1
                    if close_qty >= 1:
                        slice_units = close_qty * pos.contract_value
                        part_gross = (
                            (pos.take_profit_1 - pos.entry_price) * slice_units
                            if pos.side == "long"
                            else (pos.entry_price - pos.take_profit_1) * slice_units
                        )
                        taker_rate = spec.taker_fee_rate if spec else 0.0005
                        part_fee = self._calc_fee(slice_units * pos.take_profit_1, taker_rate)
                        pos.contracts -= close_qty
                        pos.realized_partial_pnl_usd += part_gross
                        pos.fees_paid_usd += part_fee
                        pos.partial_tp_taken = True
                        pos.margin_used_usd = round((pos.contracts * pos.contract_value * pos.entry_price) / pos.leverage, 4)
                        if not pos.is_shadow:
                            self._set_wallet_balance(self.get_wallet_balance() + part_gross - part_fee)

                        # Shift SL to breakeven + fee buffer
                        fee_pad = pos.entry_price * 0.0012
                        if pos.side == "long":
                            be = spec.round_price(pos.entry_price + fee_pad) if spec else (pos.entry_price + fee_pad)
                            pos.stop_loss = max(pos.stop_loss, be)
                        else:
                            be = spec.round_price(pos.entry_price - fee_pad) if spec else (pos.entry_price - fee_pad)
                            pos.stop_loss = min(pos.stop_loss, be)

            # 4. Full Take Profit (TP2)
            hit_tp2 = (pos.side == "long" and px >= pos.take_profit_2) or (
                pos.side == "short" and px <= pos.take_profit_2
            )
            if hit_tp2:
                closed.append(self._close_position(pos, pos.take_profit_2, "TAKE_PROFIT_2", spec, ts, tick))
                continue

            # 4.5. Early Risk-Cut (+0.65R -> -0.35R SL) & Breakeven Protection (+1.0R -> entry+fee)
            r_now = pos.current_r_multiple(px)
            cut_trigger = getattr(self.config.risk, "early_risk_cut_trigger_r", 0.65)
            cut_sl_r = getattr(self.config.risk, "early_risk_cut_sl_r", -0.35)
            if cut_trigger > 0 and r_now >= cut_trigger and cut_sl_r < 0:
                risk_unit = abs(pos.entry_price - pos.initial_stop_loss)
                if risk_unit > 0:
                    if pos.side == "long":
                        cut_sl = pos.entry_price + cut_sl_r * risk_unit
                        cut_sl = spec.round_price(cut_sl) if spec else cut_sl
                        if cut_sl > pos.stop_loss and cut_sl < px:
                            pos.stop_loss = cut_sl
                    else:
                        cut_sl = pos.entry_price - cut_sl_r * risk_unit
                        cut_sl = spec.round_price(cut_sl) if spec else cut_sl
                        if cut_sl < pos.stop_loss and cut_sl > px:
                            pos.stop_loss = cut_sl

            be_trigger = getattr(self.config.risk, "breakeven_trigger_r", 1.0)
            if be_trigger > 0 and r_now >= be_trigger:
                fee_pad = pos.entry_price * 0.0012
                if pos.side == "long":
                    be = spec.round_price(pos.entry_price + fee_pad) if spec else (pos.entry_price + fee_pad)
                    if be > pos.stop_loss and be < px:
                        pos.stop_loss = be
                else:
                    be = spec.round_price(pos.entry_price - fee_pad) if spec else (pos.entry_price - fee_pad)
                    if be < pos.stop_loss and be > px:
                        pos.stop_loss = be

            # 5. Trailing Stop Ratchet (tightens automatically once MFE passes tight_trail_trigger_r)
            if r_now >= pos.trail_trigger_r:
                pos.trailing_active = True
                tight_r = getattr(self.config.risk, "tight_trail_trigger_r", 1.8)
                tight_mult = getattr(self.config.risk, "tight_trail_atr_mult", 1.35)
                risk_unit = abs(pos.entry_price - pos.initial_stop_loss)
                mfe_r_now = (
                    (pos.highest_favorable_price - pos.entry_price) / risk_unit
                    if pos.side == "long" and risk_unit > 0
                    else ((pos.entry_price - pos.highest_favorable_price) / risk_unit if risk_unit > 0 else 0.0)
                )
                eff_mult = min(pos.trail_atr_mult, tight_mult) if mfe_r_now >= tight_r else pos.trail_atr_mult
                trail_dist = eff_mult * pos.atr_at_entry
                if pos.side == "long":
                    cand_sl = pos.highest_favorable_price - trail_dist
                    if spec:
                        cand_sl = spec.round_price(cand_sl)
                    if cand_sl > pos.stop_loss and cand_sl < px:
                        pos.stop_loss = cand_sl
                else:
                    cand_sl = pos.highest_favorable_price + trail_dist
                    if spec:
                        cand_sl = spec.round_price(cand_sl)
                    if cand_sl < pos.stop_loss and cand_sl > px:
                        pos.stop_loss = cand_sl

            # 6. Max Hold Timeout (never hold indefinitely like value investing)
            held_hours = (ts - pos.opened_ts) / 3600.0
            if held_hours >= pos.max_hold_hours:
                closed.append(self._close_position(pos, px, "MAX_HOLD_TIMEOUT", spec, ts, tick))
                continue

            state_changed = (
                pos.stop_loss != prev_sl
                or pos.partial_tp_taken != prev_partial
                or pos.trailing_active != prev_trailing
                or pos.funding_paid_usd != prev_funding
            )
            last_saved = self._last_persist_ts.get(pos.position_id, 0.0)
            if state_changed or (ts - last_saved) >= persist_interval_sec:
                self.store.upsert_position(pos)
                self._last_persist_ts[pos.position_id] = ts

        return closed
