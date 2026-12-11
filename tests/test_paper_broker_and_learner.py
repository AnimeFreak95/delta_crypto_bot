"""Tests for PaperBroker lifecycle (partial TP1, BE, trailing, max hold, funding) and AdaptiveLearner."""

from __future__ import annotations

import time

from delta_bot.config import BotConfig
from delta_bot.execution.paper_broker import PaperBroker
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import ApprovedOrderPlan, ProductSpec, SignalCandidate, TickerSnapshot, TradeRecord


def _spec() -> ProductSpec:
    return ProductSpec(
        product_id=14823,
        symbol="SOLUSD",
        description="Solana perp",
        contract_type="perpetual_futures",
        contract_value=1.0,
        tick_size=0.01,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=50.0,
        settling_asset="USD",
    )


def _tick(px: float, ts: float, funding: float = 0.01) -> TickerSnapshot:
    return TickerSnapshot(
        symbol="SOLUSD",
        product_id=14823,
        mark_price=px,
        spot_price=px,
        best_bid=px,
        best_ask=px,
        volume_contracts=1000.0,
        turnover_usd=5_000_000.0,
        oi_usd=1_000_000.0,
        funding_rate_pct=funding,
        price_change_24h_pct=1.5,
        timestamp=ts,
    )


def test_paper_broker_partial_tp_trailing_and_max_hold():
    cfg = BotConfig(initial_capital_usd=1000.0)
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)
    broker = PaperBroker(cfg, store, learner)
    spec = _spec()
    t0 = 1700000000.0

    sig = SignalCandidate(
        symbol="SOLUSD",
        product_id=14823,
        strategy="scalp_vwap",
        style="scalp",
        timeframe="15m",
        side="long",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit_1=102.0,
        take_profit_2=106.0,
        atr=1.0,
        raw_score=80.0,
        regime="trending_up",
        session="new_york",
        candle_patterns=["BULLISH_ENGULFING"],
        indicators_summary={},
        rationale="test",
        max_hold_hours=4.0,
        partial_tp_pct=0.5,
        trail_trigger_r=1.0,
        trail_atr_mult=1.0,
        effective_score=80.0,
    )
    plan = ApprovedOrderPlan(
        signal=sig,
        contracts=4,
        notional_usd=400.0,
        leverage=10.0,
        margin_used_usd=40.0,
        risk_usd=8.0,
        liquidation_price=90.5,
    )
    pos = broker.open_position(plan, spec, now_ts=t0)
    assert pos.contracts == 4

    # Hit TP1 at 102.5 -> partial close (2 contracts) + move SL to breakeven + trailing ratchet
    closed = broker.process_market_ticks({"SOLUSD": _tick(102.5, t0 + 1800)}, {"SOLUSD": spec}, now_ts=t0 + 1800)
    assert len(closed) == 0
    open_now = broker.get_open_positions(include_shadow=False)[0]
    assert open_now.contracts == 2
    assert open_now.partial_tp_taken is True
    assert open_now.trailing_active is True
    assert open_now.stop_loss >= open_now.entry_price

    # Exceed max_hold_hours (4.5h) -> closes cleanly via MAX_HOLD_TIMEOUT
    closed2 = broker.process_market_ticks({"SOLUSD": _tick(102.6, t0 + 4.5 * 3600)}, {"SOLUSD": spec}, now_ts=t0 + 4.5 * 3600)
    assert len(closed2) == 1
    assert closed2[0].exit_reason == "MAX_HOLD_TIMEOUT"
    assert closed2[0].net_pnl_usd > 0
    store.close()


def test_adaptive_learner_throttles_losers_and_recovers_on_shadow_wins():
    cfg = BotConfig()
    cfg.learning.throttle_min_trades = 12
    cfg.learning.shadow_recovery_trades = 4
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)

    def _record_trade(idx: int, r_mult: float, shadow: bool = False):
        tr = TradeRecord(
            trade_id=f"T-{idx}-{shadow}",
            symbol="XRPUSD",
            strategy="scalp_sweep",
            style="scalp",
            timeframe="5m",
            side="long",
            contracts=100,
            contract_value=1.0,
            entry_price=1.0,
            exit_price=1.0 + 0.01 * r_mult,
            initial_stop_loss=0.99,
            take_profit_1=1.01,
            take_profit_2=1.02,
            leverage=10.0,
            margin_used_usd=10.0,
            opened_ts=1700000000.0 + idx * 600,
            closed_ts=1700000300.0 + idx * 600,
            exit_reason="STOP_LOSS" if r_mult < 0 else "TAKE_PROFIT_2",
            gross_pnl_usd=r_mult,
            fees_usd=0.05,
            funding_usd=0.0,
            net_pnl_usd=r_mult - 0.05,
            r_multiple=r_mult,
            mae_r=1.0 if r_mult < 0 else 0.2,
            mfe_r=0.2 if r_mult < 0 else r_mult,
            regime="high_vol_chop",
            session="asia",
            candle_patterns=[],
            indicators_summary={},
            raw_score=70.0,
            effective_score=70.0,
            is_shadow=shadow,
        )
        store.insert_trade(tr)
        return learner.on_trade_closed(tr)

    # Feed 12 losing real trades -> must throttle to shadow mode
    bucket = {}
    for i in range(12):
        bucket = _record_trade(i, -1.0, shadow=False)
    assert bool(bucket["throttled"]) is True
    assert bucket["learned_multiplier"] < 1.0

    # Verify new signal gets marked shadow_only=True
    sig = SignalCandidate(
        symbol="XRPUSD",
        product_id=14969,
        strategy="scalp_sweep",
        style="scalp",
        timeframe="5m",
        side="long",
        entry_price=1.0,
        stop_loss=0.99,
        take_profit_1=1.01,
        take_profit_2=1.02,
        atr=0.005,
        raw_score=70.0,
        regime="high_vol_chop",
        session="asia",
        candle_patterns=[],
        indicators_summary={},
        rationale="test",
    )
    adapted = learner.apply_learning(sig)
    assert adapted.shadow_only is True

    # Feed 4 winning shadow trades -> must recover automatically!
    for j in range(4):
        bucket = _record_trade(100 + j, 1.5, shadow=True)
    assert bool(bucket["throttled"]) is False
    adapted2 = learner.apply_learning(sig)
    assert adapted2.shadow_only is False

    # Verify learning curve and synthesized learnings
    curve = learner.build_learning_curve()
    assert len(curve) == 12
    assert curve[-1]["trade_num"] == 12
    assert curve[-1]["cum_r"] < 0
    summary = learner.build_learnings_summary()
    assert len(summary["insights"]) >= 1
    assert len(summary["by_session"]) >= 1
    assert len(summary["by_symbol"]) >= 1

    # Non-trailing fixed-target strategies (trail_trigger_r >= 5.0) must not be overridden by MFE calibration
    store.upsert_learning_bucket(
        {
            "bucket_key": "pivot_doge|ranging|15m",
            "strategy": "pivot_doge",
            "regime": "ranging",
            "timeframe": "15m",
            "total_trades": 10,
            "wins": 4,
            "decayed_expectancy_r": 0.1,
            "avg_mfe_r": 2.0,
            "avg_mae_r": 0.8,
            "learned_multiplier": 1.05,
            "throttled": False,
            "shadow_trades_since_throttle": 0,
            "recommended_trail_trigger_r": 1.1,
            "updated_ts": time.time(),
        }
    )
    fixed_target_sig = SignalCandidate(
        symbol="DOGEUSD",
        product_id=1,
        strategy="pivot_doge",
        style="scalp",
        timeframe="15m",
        side="long",
        entry_price=0.2,
        stop_loss=0.19,
        take_profit_1=0.215,
        take_profit_2=0.215,
        atr=0.005,
        raw_score=65.0,
        regime="ranging",
        session="london",
        candle_patterns=[],
        indicators_summary={},
        rationale="fixed target test",
        trail_trigger_r=10.0,
    )
    adapted_fixed = learner.apply_learning(fixed_target_sig)
    assert adapted_fixed.trail_trigger_r == 10.0
    store.close()


def test_rejection_counterfactual_tracking_and_analytics():
    cfg = BotConfig(db_path=":memory:", initial_capital_usd=1000.0)
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)
    broker = PaperBroker(cfg, store, learner)
    spec = _spec()

    from delta_bot.models import TickerSnapshot

    sig = SignalCandidate(
        symbol=spec.symbol,
        product_id=spec.product_id,
        strategy="scalp_vwap",
        style="scalp",
        timeframe="5m",
        side="long",
        entry_price=2000.0,
        stop_loss=1980.0,
        take_profit_1=2030.0,
        take_profit_2=2060.0,
        atr=10.0,
        raw_score=74.0,
        regime="trending_up",
        session="new_york",
        candle_patterns=[],
        indicators_summary={
            "shadow_source": "risk_rejected",
            "counterfactual_rejection_reason": "Max open positions (4) reached",
        },
        rationale="rejected counterfactual test",
    )
    pos = broker.open_shadow_position(sig, spec, now_ts=1700000000.0)
    assert pos.is_shadow is True
    # Real wallet must remain untouched
    assert broker.get_wallet_balance() == 1000.0
    # Hit TP2 on tick
    tick = TickerSnapshot(
        symbol=spec.symbol,
        product_id=spec.product_id,
        mark_price=2065.0,
        spot_price=2065.0,
        best_bid=2065.0,
        best_ask=2065.0,
        volume_contracts=100.0,
        turnover_usd=100000.0,
        oi_usd=100000.0,
        funding_rate_pct=0.0,
        price_change_24h_pct=1.0,
        timestamp=1700000300.0,
    )
    closed = broker.process_market_ticks({spec.symbol: tick}, {spec.symbol: spec}, now_ts=1700000300.0)
    assert len(closed) == 1
    assert closed[0].is_shadow is True
    assert closed[0].exit_reason == "TAKE_PROFIT_2"

    all_trades = store.get_recent_trades(limit=50, include_shadow=True)
    analytics = learner.build_rejection_analytics(all_trades)
    assert analytics["total_tracked"] == 1
    assert analytics["wins"] == 1
    assert analytics["win_rate_pct"] == 100.0
    assert analytics["by_reason"][0]["reason"] == "Max open positions (4) reached"
    assert analytics["by_reason"][0]["verdict"] == "MISSED_ALPHA"
    store.close()


def test_early_breakeven_protection_at_1r():
    from delta_bot.models import TickerSnapshot

    cfg = BotConfig(db_path=":memory:", initial_capital_usd=1000.0)
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)
    broker = PaperBroker(cfg, store, learner)
    spec = _spec()

    sig = SignalCandidate(
        symbol=spec.symbol,
        product_id=spec.product_id,
        strategy="vwap_ema_exhaustion",
        style="scalp",
        timeframe="15m",
        side="long",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit_1=103.0,
        take_profit_2=105.0,
        atr=1.0,
        raw_score=80.0,
        regime="ranging",
        session="london_ny_overlap",
        candle_patterns=[],
        indicators_summary={},
        rationale="breakeven 1r test",
        trail_trigger_r=1.5,
    )
    pos = broker.open_shadow_position(sig, spec, now_ts=1700000000.0)
    assert pos.stop_loss == 98.0

    # Price reaches +1.05R (102.10) -> SL must move to breakeven + fee buffer (>100.0)
    tick_1r = TickerSnapshot(
        symbol=spec.symbol,
        product_id=spec.product_id,
        mark_price=102.1,
        spot_price=102.1,
        best_bid=102.1,
        best_ask=102.1,
        volume_contracts=100.0,
        turnover_usd=5_000_000.0,
        oi_usd=100_000.0,
        funding_rate_pct=0.0,
        price_change_24h_pct=1.0,
        timestamp=1700000060.0,
    )
    closed = broker.process_market_ticks({spec.symbol: tick_1r}, {spec.symbol: spec}, now_ts=1700000060.0)
    assert closed == []
    updated = store.load_positions(include_shadow=True)[0]
    assert updated.stop_loss >= 100.1

    # Price reverses back to 99.9 -> exits at BREAKEVEN_SL instead of full -1R STOP_LOSS
    tick_rev = TickerSnapshot(
        symbol=spec.symbol,
        product_id=spec.product_id,
        mark_price=99.9,
        spot_price=99.9,
        best_bid=99.9,
        best_ask=99.9,
        volume_contracts=100.0,
        turnover_usd=5_000_000.0,
        oi_usd=100_000.0,
        funding_rate_pct=0.0,
        price_change_24h_pct=0.0,
        timestamp=1700000120.0,
    )
    closed_rev = broker.process_market_ticks({spec.symbol: tick_rev}, {spec.symbol: spec}, now_ts=1700000120.0)
    assert len(closed_rev) == 1
    assert closed_rev[0].exit_reason == "BREAKEVEN_SL"
    store.close()


def test_early_risk_cut_and_tight_trail():
    cfg = BotConfig(db_path=":memory:", initial_capital_usd=1000.0)
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)
    broker = PaperBroker(cfg, store, learner)
    spec = _spec()
    t0 = 1700000000.0

    sig_cut = SignalCandidate(
        symbol="SOLUSD",
        product_id=14823,
        strategy="swing_pullback",
        style="swing",
        timeframe="15m",
        side="long",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit_1=103.4,
        take_profit_2=106.0,
        atr=1.0,
        raw_score=75.0,
        regime="trending_up",
        session="london",
        candle_patterns=[],
        indicators_summary={},
        rationale="early risk-cut test",
        max_hold_hours=20.0,
        partial_tp_pct=0.35,
        trail_trigger_r=1.6,
        trail_atr_mult=2.0,
        effective_score=75.0,
    )
    plan_cut = ApprovedOrderPlan(
        signal=sig_cut,
        contracts=4,
        notional_usd=400.0,
        leverage=10.0,
        margin_used_usd=40.0,
        risk_usd=8.0,
        liquidation_price=90.5,
    )
    broker.open_position(plan_cut, spec, now_ts=t0)
    # Price hits +0.7R (101.4) -> SL must move from 98.0 to -0.35R (99.30)
    broker.process_market_ticks({"SOLUSD": _tick(101.4, t0 + 600)}, {"SOLUSD": spec}, now_ts=t0 + 600)
    pos_after_cut = broker.get_open_positions(include_shadow=False)[0]
    assert 99.29 <= pos_after_cut.stop_loss < 100.0

    # Price hits +2.0R (104.0) -> tight trail (1.35 * ATR=1.35) locks SL >= 102.65
    broker.process_market_ticks({"SOLUSD": _tick(104.0, t0 + 900)}, {"SOLUSD": spec}, now_ts=t0 + 900)
    pos_after_trail = broker.get_open_positions(include_shadow=False)[0]
    assert pos_after_trail.trailing_active is True
    assert pos_after_trail.stop_loss >= 102.6
    store.close()
