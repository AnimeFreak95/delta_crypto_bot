"""Smoke tests for newly added strategy candidates."""

from __future__ import annotations

import numpy as np

from delta_bot.analysis.regime import classify_regime
from delta_bot.models import CandleSeries, ProductSpec
from delta_bot.strategies import (
    BollingerReversionStrategy,
    ChannelRetestStrategy,
    DonchianBreakoutStrategy,
    DogePivotBreakoutStrategy,
    EthPivotBreakoutStrategy,
    SupertrendFlipStrategy,
    VwapHtfTrendStrategy,
)


def _series(symbol: str, timeframe: str, bars: int, step: int, offset: float = 0.0) -> CandleSeries:
    ts = np.arange(bars, dtype=np.float64) * step + 1700000000.0 + offset
    phase = np.linspace(0.0, 20.0 * np.pi, bars)
    closes = 100.0 + np.linspace(0.0, 15.0, bars) + np.sin(phase) * 2.2
    opens = np.r_[closes[0], closes[:-1]]
    highs = np.maximum(opens, closes) + 0.5
    lows = np.minimum(opens, closes) - 0.5
    volumes = 1000.0 + np.abs(np.cos(phase)) * 300.0
    return CandleSeries(symbol, timeframe, ts, opens, highs, lows, closes, volumes)


def test_candidate_strategies_evaluate_without_invalid_levels():
    spec = ProductSpec(
        product_id=1,
        symbol="BTCUSD",
        description="Bitcoin perpetual",
        contract_type="perpetual_futures",
        contract_value=0.001,
        tick_size=0.5,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=20.0,
        settling_asset="USD",
    )
    one_hour = _series("BTCUSD", "1h", 320, 3600)
    four_hour = _series("BTCUSD", "4h", 120, 14400)
    strategies = (
        DonchianBreakoutStrategy(),
        SupertrendFlipStrategy(),
        BollingerReversionStrategy(),
        ChannelRetestStrategy(),
        DogePivotBreakoutStrategy(),
        EthPivotBreakoutStrategy(),
        VwapHtfTrendStrategy(),
    )
    for strategy in strategies:
        tf = strategy.params.timeframes[0]
        series = one_hour if tf in ("15m", "1h") else four_hour
        regime = "ranging" if strategy.name == "bollinger_reversion" else classify_regime(
            series.highs, series.lows, series.closes
        )
        signal = strategy.evaluate(series, spec, None, regime, "london_ny_overlap", four_hour)
        if signal is not None:
            assert signal.stop_loss < signal.entry_price < signal.take_profit_1 <= signal.take_profit_2
            assert signal.raw_score >= 0


def test_supplied_strategy_pivots_require_right_side_confirmation():
    strategy = DogePivotBreakoutStrategy()
    highs = np.array([1.0, 2.0, 5.0, 3.0, 2.0, 1.0])
    assert strategy._pivot_level(highs, current_index=4, is_high=True) is None
    assert strategy._pivot_level(highs, current_index=5, is_high=True) == 5.0

    lows = np.array([5.0, 4.0, 1.0, 3.0, 4.0, 5.0])
    assert strategy._pivot_level(lows, current_index=5, is_high=False) == 1.0


def test_supplied_strategies_are_enabled_for_requested_timeframes():
    from delta_bot.config import load_config
    from delta_bot.scanner.market_scanner import MarketScanner
    from delta_bot.strategies.swing_pullback import SwingTrendPullbackStrategy

    cfg = load_config()
    for name in ("swing_pullback", "supertrend_flip"):
        assert cfg.strategies[name].enabled is True
        assert "1m" not in cfg.strategies[name].timeframes
        assert "5m" not in cfg.strategies[name].timeframes
        assert "15m" not in cfg.strategies[name].timeframes
        assert cfg.strategies[name].symbol_timeframes == {}
    for disabled_name in (
        "pivot_eth",
        "pivot_doge",
        "vwap_ema_exhaustion",
        "scalp_sweep",
        "scalp_vwap",
        "swing_squeeze",
        "vwap_htf_trend",
    ):
        assert cfg.strategies[disabled_name].enabled is False
    assert "asia" in cfg.scanner.blocked_sessions
    assert cfg.risk.breakeven_trigger_r == 1.0
    assert cfg.risk.early_risk_cut_trigger_r == 0.65
    scanner = MarketScanner.__new__(MarketScanner)
    scanner.config = cfg
    loaded = {strategy.name for strategy in scanner._build_strategies()}
    assert loaded == {"swing_pullback", "supertrend_flip"}

    # Verify intraday (1h) swing_pullback requires trending regime, never ranging
    pb = SwingTrendPullbackStrategy(cfg.strategies["swing_pullback"])
    series_1h = _series("BTCUSD", "1h", bars=220, step=3600)
    spec = ProductSpec(
        product_id=1,
        symbol="BTCUSD",
        description="BTC",
        contract_type="perpetual_futures",
        contract_value=0.001,
        tick_size=0.5,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=20.0,
        settling_asset="USD",
    )
    assert pb.evaluate(series_1h, spec, None, "ranging", "ny", None) is None


def test_vwap_ema_exhaustion_and_symbol_timeframes():
    from delta_bot.config import StrategyParams
    from delta_bot.strategies.vwap_ema_exhaustion import VwapEmaExhaustionStrategy

    params = StrategyParams(
        timeframes=["15m"],
        symbol_timeframes={"BTCUSD": ["15m", "5m"]},
    )
    assert params.timeframes_for("BTCUSD") == ["15m", "5m"]
    assert params.timeframes_for("ETHUSD") == ["15m"]

    strat = VwapEmaExhaustionStrategy()
    series = _series("BTCUSD", "15m", bars=120, step=900)
    spec = ProductSpec(
        product_id=1,
        symbol="BTCUSD",
        description="BTC",
        contract_type="perpetual_futures",
        contract_value=0.001,
        tick_size=0.5,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=20.0,
        settling_asset="USD",
    )
    sig = strat.evaluate(series, spec, None, "ranging", "ny", None)
    assert sig is None or (sig.strategy == "vwap_ema_exhaustion" and sig.stop_loss != sig.entry_price)


def test_score_trend_quality_rewards_htf_strength_and_penalizes_fee_drag():
    from delta_bot.strategies.base import score_trend_quality

    spec = ProductSpec(
        product_id=1,
        symbol="BTCUSD",
        description="BTC",
        contract_type="perpetual_futures",
        contract_value=0.001,
        tick_size=0.5,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=1.0,
        maintenance_margin_pct=0.5,
        max_exchange_leverage=20.0,
        settling_asset="USD",
    )
    # Clean 2.5% stop has low fee-to-risk (~4.7%) and favorable negative funding for long
    clean_adj = score_trend_quality("long", 100.0, 97.5, spec, funding_rate_pct=-0.01)
    # Tight 0.8% stop has high fee-to-risk (~14.7% >= 11%) -> -6.0 penalty
    tight_adj = score_trend_quality("long", 100.0, 99.2, spec, funding_rate_pct=-0.01)
    assert clean_adj - tight_adj == 6.0

    # Strong trending 4h HTF (ADX >= 25 + rising EMA20) adds +4.0 for long
    import numpy as np
    from delta_bot.models import CandleSeries

    n = 80
    closes = np.linspace(100.0, 140.0, n)
    htf_up = CandleSeries(
        symbol="BTCUSD",
        timeframe="4h",
        timestamps=np.arange(n, dtype=np.float64) * 14400.0,
        opens=closes - 0.3,
        highs=closes + 0.6,
        lows=closes - 0.5,
        closes=closes,
        volumes=np.full(n, 1000.0),
    )
    htf_adj = score_trend_quality("long", 100.0, 97.5, spec, funding_rate_pct=0.0, htf_series=htf_up)
    assert htf_adj == 4.0
