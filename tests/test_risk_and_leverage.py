"""Tests for 5x-20x leverage selection, liquidation guard, risk sizing, and drawdown circuit breakers."""

from __future__ import annotations

import time

from delta_bot.config import BotConfig
from delta_bot.execution.store import BotStore
from delta_bot.models import ProductSpec, SignalCandidate
from delta_bot.risk.risk_manager import RiskManager


def _make_spec(symbol: str = "SOLUSD", contract_value: float = 1.0, max_lev: float = 100.0) -> ProductSpec:
    return ProductSpec(
        product_id=14823,
        symbol=symbol,
        description="Solana perp",
        contract_type="perpetual_futures",
        contract_value=contract_value,
        tick_size=0.0001,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=max_lev,
        settling_asset="USD",
    )


def _make_signal(
    symbol: str = "SOLUSD",
    entry: float = 100.0,
    sl: float = 98.5,
    tp2: float = 103.5,
    style: str = "scalp",
    score: float = 82.0,
) -> SignalCandidate:
    return SignalCandidate(
        symbol=symbol,
        product_id=14823,
        strategy="scalp_vwap",
        style=style,
        timeframe="15m" if style == "scalp" else "1h",
        side="long",
        entry_price=entry,
        stop_loss=sl,
        take_profit_1=(entry + tp2) / 2.0,
        take_profit_2=tp2,
        atr=0.8,
        raw_score=score,
        regime="trending_up",
        session="new_york",
        candle_patterns=["BULLISH_ENGULFING"],
        indicators_summary={},
        rationale="test",
        effective_score=score,
    )


def test_leverage_bounded_and_liquidation_safe():
    cfg = BotConfig(initial_capital_usd=1000.0, min_leverage=5.0, max_leverage=20.0)
    store = BotStore(":memory:")
    rm = RiskManager(cfg, store)
    spec = _make_spec()

    # Tight 1.5% stop scalp -> leverage in [5, 20], liq strictly below SL
    sig = _make_signal(entry=100.0, sl=98.5, style="scalp", score=88.0)
    dec = rm.evaluate_candidate(sig, spec, current_equity=1000.0, open_positions=[], now_ts=time.time())
    assert dec.approved and dec.plan is not None
    assert 5.0 <= dec.plan.leverage <= 20.0
    assert dec.plan.liquidation_price < sig.stop_loss
    assert dec.plan.risk_usd <= 22.0  # ~1.25% risk scaled slightly by confidence

    # Dangerously wide 16% stop incompatible with 5x leverage + 1.5x liq buffer -> rejected
    wide_sig = _make_signal(entry=100.0, sl=84.0, style="swing", score=80.0)
    dec_wide = rm.evaluate_candidate(wide_sig, spec, current_equity=1000.0, open_positions=[], now_ts=time.time())
    assert not dec_wide.approved
    assert "too wide" in dec_wide.reason

    moved_entry = _make_signal(entry=97.0, sl=98.5, tp2=103.5)
    dec_moved = rm.evaluate_candidate(
        moved_entry, spec, current_equity=1000.0, open_positions=[], now_ts=time.time()
    )
    assert not dec_moved.approved
    assert "levels are invalid" in dec_moved.reason
    store.close()


def test_drawdown_circuit_breakers_throttle_and_halt():
    cfg = BotConfig(initial_capital_usd=1000.0)
    store = BotStore(":memory:")
    rm = RiskManager(cfg, store)
    spec = _make_spec()
    now = time.time()

    # Set peak at $1,000 and today's anchor at $1,000
    rm.update_equity_anchors(1000.0, now)
    sig = _make_signal(entry=100.0, sl=98.5)

    # Normal state
    dec_norm = rm.evaluate_candidate(sig, spec, current_equity=1000.0, open_positions=[], now_ts=now)
    assert dec_norm.approved and dec_norm.plan is not None

    # Soft DD (9% drop, on a new UTC day so daily limit isn't triggered, or test daily limit separately)
    tomorrow = now + 86400
    store.set_kv("daily_anchor_date", "1999-01-01")
    dec_soft = rm.evaluate_candidate(sig, spec, current_equity=910.0, open_positions=[], now_ts=tomorrow)
    assert dec_soft.approved and dec_soft.plan is not None
    assert dec_soft.plan.risk_usd < dec_norm.plan.risk_usd

    # Daily loss circuit breaker (>= 4.5% in same day)
    dec_daily = rm.evaluate_candidate(sig, spec, current_equity=860.0, open_positions=[], now_ts=tomorrow)
    assert not dec_daily.approved
    assert "Daily loss" in dec_daily.reason

    # Hard drawdown halt (>= 15% below $1000 peak even on a fresh day)
    day_after = tomorrow + 86400
    dec_hard = rm.evaluate_candidate(sig, spec, current_equity=840.0, open_positions=[], now_ts=day_after)
    assert not dec_hard.approved
    assert "Hard drawdown" in dec_hard.reason
    store.close()


def test_risk_free_positions_excluded_from_direction_cap_and_fee_guard():
    from delta_bot.models import Position

    cfg = BotConfig(initial_capital_usd=1000.0)
    cfg.risk.max_open_positions = 4
    cfg.risk.max_same_direction_positions = 2
    cfg.risk.exclude_risk_free_from_caps = True
    cfg.risk.max_fee_to_risk_ratio = 0.14
    store = BotStore(":memory:")
    rm = RiskManager(cfg, store)
    spec = _make_spec()
    now = time.time()

    def _pos(sym: str, sl: float) -> Position:
        return Position(
            position_id=f"POS-{sym}",
            symbol=sym,
            product_id=1,
            strategy="swing_pullback",
            style="swing",
            timeframe="4h",
            side="long",
            contracts=1,
            initial_contracts=1,
            contract_value=1.0,
            entry_price=100.0,
            stop_loss=sl,
            initial_stop_loss=98.0,
            take_profit_1=103.5,
            take_profit_2=106.0,
            leverage=10.0,
            margin_used_usd=10.0,
            liquidation_price=90.5,
            atr_at_entry=1.0,
            trail_trigger_r=1.5,
            trail_atr_mult=2.0,
            partial_tp_pct=0.35,
            partial_tp_taken=False,
            max_hold_hours=48.0,
            opened_ts=now - 3600,
            last_funding_ts=now,
            fees_paid_usd=0.05,
            funding_paid_usd=0.0,
            realized_partial_pnl_usd=0.0,
            regime="trending_up",
            session="london",
            candle_patterns=[],
            indicators_summary={},
            raw_score=75.0,
            effective_score=75.0,
            highest_favorable_price=102.5,
            lowest_adverse_price=99.5,
        )

    # 2 breakeven-protected longs should NOT block a 3rd trend-following long
    be_positions = [_pos("BTCUSD", sl=100.2), _pos("ETHUSD", sl=100.1)]
    sig_ok = _make_signal(symbol="SOLUSD", entry=100.0, sl=98.0, tp2=105.0, score=80.0)
    dec_ok = rm.evaluate_candidate(sig_ok, spec, current_equity=1000.0, open_positions=be_positions, now_ts=now)
    assert dec_ok.approved is True

    # Ultra-tight stop (0.3% SL -> >39% round-trip taker+GST fee drag) must be rejected
    sig_tight = _make_signal(symbol="XRPUSD", entry=100.0, sl=99.7, tp2=101.0, score=80.0)
    dec_fee = rm.evaluate_candidate(sig_tight, spec, current_equity=1000.0, open_positions=[], now_ts=now)
    assert dec_fee.approved is False
    assert "Fee drag too high" in dec_fee.reason
    store.close()
