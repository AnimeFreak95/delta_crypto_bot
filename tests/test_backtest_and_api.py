"""Integration tests for WalkForwardBacktester and FastAPI Dashboard + TradingView Webhook."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np

from delta_bot.api.dashboard import create_app
from delta_bot.bot.engine import TradingBotEngine
from delta_bot.config import BotConfig, load_config
from delta_bot.execution.backtester import WalkForwardBacktester
from delta_bot.models import CandleSeries, Position, ProductSpec, TickerSnapshot


def _synthetic_trending_series(symbol: str, timeframe: str, n: int = 320, step_sec: int = 900) -> CandleSeries:
    rng = np.random.default_rng(42)
    ts = np.arange(n, dtype=np.float64) * step_sec + 1700000000.0
    # Smooth trend + pullbacks so strategies fire cleanly
    t = np.linspace(0, 12 * np.pi, n)
    base = 100.0 + np.linspace(0, 25.0, n) + np.sin(t) * 2.5 + rng.normal(0, 0.25, n)
    opens = np.roll(base, 1)
    opens[0] = base[0]
    closes = base
    highs = np.maximum(opens, closes) + np.abs(rng.normal(0.35, 0.1, n))
    lows = np.minimum(opens, closes) - np.abs(rng.normal(0.35, 0.1, n))
    vols = 1000.0 + np.abs(np.cos(t)) * 800.0
    return CandleSeries(symbol, timeframe, ts, opens, highs, lows, closes, vols)


def test_walk_forward_backtest_runs_end_to_end():
    cfg = BotConfig(initial_capital_usd=1000.0, min_leverage=5.0, max_leverage=20.0)
    cfg.scanner.min_signal_score = 52.0
    spec = ProductSpec(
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
    datasets = {
        "SOLUSD": {
            "15m": _synthetic_trending_series("SOLUSD", "15m", n=400, step_sec=900),
            "1h": _synthetic_trending_series("SOLUSD", "1h", n=250, step_sec=3600),
        }
    }
    bt = WalkForwardBacktester(cfg)
    report = bt.run(datasets, {"SOLUSD": spec}, warmup_bars=100)
    assert report.initial_capital_usd == 1000.0
    assert report.final_equity_usd > 0
    assert report.total_trades >= 1
    assert 5.0 <= report.avg_leverage <= 20.0
    assert sum(row["trades"] for row in report.by_strategy_timeframe.values()) == report.total_trades
    assert sum(row["trades"] for row in report.by_symbol_timeframe.values()) == report.total_trades


def test_dashboard_api_and_tv_webhook(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "bot.db"), tv_webhook_secret="my-secret")
    engine = TradingBotEngine(cfg)
    # Seed spec manually so webhook test needs no external internet call
    engine.universe.products["BTCUSD"] = ProductSpec(
        product_id=27,
        symbol="BTCUSD",
        description="Bitcoin perp",
        contract_type="perpetual_futures",
        contract_value=0.001,
        tick_size=0.5,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        initial_margin_pct=0.5,
        maintenance_margin_pct=0.25,
        max_exchange_leverage=200.0,
        settling_asset="USD",
    )

    client = TestClient(create_app(engine))
    assert client.get("/health").status_code == 200
    state_resp = client.get("/api/state")
    assert state_resp.status_code == 200
    payload = state_resp.json()
    for key in (
        "summary",
        "equity_curve",
        "learning_curve",
        "learnings_summary",
        "allowed_universe",
        "recent_trades",
    ):
        assert key in payload
    assert payload["summary"]["initial_capital_usd"] == 1000.0
    assert "max_dd_pct" in payload["summary"]
    assert payload["feed_diagnostics"]["ready_state"] == "CLOSED"
    assert payload["feed_diagnostics"]["retry_count"] == 0
    for key in ("daily_pnl_usd", "used_margin_pct", "total_open_risk_usd", "long_exposure_usd"):
        assert key in payload["summary"]

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert "learning-chart" in html_resp.text and "dd-chart" in html_resp.text
    assert "$1,000.00" in html_resp.text
    assert "window.__deltaInitialCapital = 1000.0" in html_resp.text

    # Reject bad secret
    bad = client.post(
        "/api/webhook/tradingview",
        json={
            "secret": "wrong",
            "symbol": "DELTAIN:BTCUSD.P",
            "side": "buy",
            "entry_price": 60000,
            "stop_loss": 59100,
        },
    )
    assert bad.status_code == 401

    # Accept valid TradingView alert
    ok = client.post(
        "/api/webhook/tradingview",
        json={
            "secret": "my-secret",
            "event_id": "btc-15m-2024-01-01T00:15:00Z-buy",
            "symbol": "DELTAIN:BTCUSD.P",
            "side": "buy",
            "timeframe": "15",
            "entry_price": 60000,
            "stop_loss": 59100,
        },
    )
    assert ok.status_code == 200
    assert ok.json()["symbol"] == "BTCUSD"
    assert ok.json()["queued"] is True
    assert engine.external_queue[0].timeframe == "15m"
    assert len(engine.external_queue) == 1

    duplicate = client.post(
        "/api/webhook/tradingview",
        json={
            "secret": "my-secret",
            "event_id": "btc-15m-2024-01-01T00:15:00Z-buy",
            "symbol": "BTCUSD",
            "side": "buy",
            "timeframe": "15m",
            "entry_price": 60000,
            "stop_loss": 59100,
        },
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert len(engine.external_queue) == 1

    invalid_stop = client.post(
        "/api/webhook/tradingview",
        json={
            "secret": "my-secret",
            "symbol": "BTCUSD",
            "side": "buy",
            "entry_price": 60000,
            "stop_loss": 60100,
        },
    )
    assert invalid_stop.status_code == 422

    invalid_side = client.post(
        "/api/webhook/tradingview",
        json={
            "secret": "my-secret",
            "symbol": "BTCUSD",
            "side": "hold",
            "entry_price": 60000,
            "stop_loss": 59100,
        },
    )
    assert invalid_side.status_code == 422
    engine.store.close()


def test_dashboard_feed_reconnect_control(tmp_path):
    engine = TradingBotEngine(BotConfig(db_path=str(tmp_path / "feed-reconnect.db")))
    calls = []
    engine.reconnect_market_feed = lambda: calls.append("reconnect")
    client = TestClient(create_app(engine))
    response = client.post("/api/control/reconnect-feed")
    assert response.status_code == 200
    assert response.json() == {"reconnecting": True}
    assert calls == ["reconnect"]
    engine.store.close()


def test_dashboard_state_exposes_freshness_and_open_position_risk(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "dashboard-state.db"))
    engine = TradingBotEngine(cfg)
    now = time.time()
    engine.latest_tickers["BTCUSD"] = TickerSnapshot(
        symbol="BTCUSD",
        product_id=27,
        mark_price=105.0,
        spot_price=105.0,
        best_bid=104.9,
        best_ask=105.1,
        volume_contracts=100.0,
        turnover_usd=1_000_000.0,
        oi_usd=500_000.0,
        funding_rate_pct=0.01,
        price_change_24h_pct=2.0,
        timestamp=now - 5,
    )
    engine.last_scan_ts = now - 60
    engine.ws_feed.last_error = "connection closed"
    engine.ws_feed.last_close_code = 1006
    engine.ws_feed.retry_count = 2
    engine.ws_feed.last_message_ts = now - 3
    engine.ws_feed.system_status = {
        "status": "maintenance_scheduled",
        "message": "Scheduled maintenance",
        "ts": now - 4,
    }
    engine.ws_feed.connection_events.append(
        {"ts": now - 3, "event": "disconnected", "error": "connection closed", "close_code": 1006}
    )
    engine.store.upsert_position(
        Position(
            position_id="POS-dashboard-test",
            symbol="BTCUSD",
            product_id=27,
            strategy="test",
            style="scalp",
            timeframe="5m",
            side="long",
            contracts=1,
            initial_contracts=1,
            contract_value=1.0,
            entry_price=100.0,
            stop_loss=95.0,
            initial_stop_loss=95.0,
            take_profit_1=110.0,
            take_profit_2=115.0,
            leverage=5.0,
            margin_used_usd=20.0,
            liquidation_price=80.0,
            atr_at_entry=2.0,
            trail_trigger_r=1.5,
            trail_atr_mult=2.0,
            partial_tp_pct=0.35,
            partial_tp_taken=False,
            max_hold_hours=8.0,
            opened_ts=now - 3600,
            last_funding_ts=now,
            fees_paid_usd=0.1,
            funding_paid_usd=0.0,
            realized_partial_pnl_usd=0.0,
            regime="trending_up",
            session="london",
            candle_patterns=[],
            indicators_summary={},
            raw_score=70.0,
            effective_score=70.0,
            highest_favorable_price=105.0,
            lowest_adverse_price=100.0,
            last_mark_price=105.0,
        )
    )

    client = TestClient(create_app(engine))
    state = client.get("/api/state").json()
    assert state["last_scan_ts"] == engine.last_scan_ts
    assert state["market_data"]["status"] == "fresh"
    assert state["market_data"]["ticker_count"] == 1
    assert state["feed_diagnostics"]["close_code"] == 1006
    assert state["feed_diagnostics"]["retry_count"] == 2
    assert state["feed_diagnostics"]["system_status"]["status"] == "maintenance_scheduled"
    assert state["feed_diagnostics"]["events"][0]["close_code"] == 1006
    position = state["open_positions"][0]
    assert position["mark_price"] == 105.0
    assert position["unrealized_pnl_usd"] == 5.0
    assert position["current_r"] == 1.0
    assert position["liquidation_distance_pct"] == 23.81
    assert 0.9 <= position["held_hours"] <= 1.1
    engine.latest_tickers["BTCUSD"] = TickerSnapshot(
        **{**engine.latest_tickers["BTCUSD"].__dict__, "timestamp": now - 60}
    )
    stale_state = client.get("/api/state").json()
    assert stale_state["market_data"]["status"] == "stale"

    html = client.get("/").text
    assert "Open Positions & Risk" in html
    assert "Market feed" in html
    assert "Trading overview" in html
    assert 'href="#performance"' in html
    assert 'href="#analytics"' in html
    assert "d.mode === 'testnet' ? 'testnet' : 'paper'" in html
    engine.store.close()


def test_dashboard_lists_configured_active_and_disabled_strategies(tmp_path):
    config_path = Path(__file__).resolve().parents[1] / "config" / "default.json"
    cfg = load_config(config_path)
    cfg.db_path = str(tmp_path / "strategy-status.db")
    engine = TradingBotEngine(cfg)
    client = TestClient(create_app(engine))

    state = client.get("/api/state").json()
    strategies = {item["name"]: item for item in state["strategies"]}
    assert len(strategies) == 12
    assert strategies["swing_pullback"]["active"] is True
    assert strategies["swing_pullback"]["status"] == "ACTIVE"
    assert strategies["swing_pullback"]["timeframes"] == ["1h", "4h"]
    assert strategies["supertrend_flip"]["active"] is True
    assert strategies["supertrend_flip"]["timeframes"] == ["4h"]
    assert strategies["donchian_breakout"]["active"] is False
    assert strategies["donchian_breakout"]["status"] == "DISABLED"

    html = client.get("/").text
    assert 'id="strategies"' in html
    assert "Strategy Status" in html
    assert 'id="asset-tbl"' in html
    assert 'id="trades-tbl"' in html
    assert "#trades-tbl{font-size:13px}" in html
    assert 'id="drawer-chart"' in html
    assert 'id="cmd-backdrop"' in html
    assert client.get("/static/dashboard.css").status_code == 200
    js_resp = client.get("/static/dashboard.js")
    assert js_resp.status_code == 200
    assert "Closed (IST)" in js_resp.text and "IST_OFFSET_SEC" in js_resp.text
    engine.store.close()


def test_dashboard_manual_close_and_persisted_rationale(tmp_path):
    from delta_bot.models import ApprovedOrderPlan, ProductSpec, SignalCandidate

    cfg = BotConfig(db_path=str(tmp_path / "manual-close.db"))
    engine = TradingBotEngine(cfg)
    spec = ProductSpec(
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
    engine.universe.products["SOLUSD"] = spec
    sig = SignalCandidate(
        symbol="SOLUSD",
        product_id=14823,
        strategy="scalp_vwap",
        style="scalp",
        timeframe="15m",
        side="long",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit_1=103.0,
        take_profit_2=105.0,
        atr=1.0,
        raw_score=76.0,
        regime="trending_up",
        session="london",
        candle_patterns=["BULLISH_ENGULFING"],
        indicators_summary={"adx": 24.5},
        rationale="Persisted VWAP reclaim reason",
    )
    plan = ApprovedOrderPlan(
        signal=sig,
        contracts=2,
        notional_usd=200.0,
        leverage=10.0,
        margin_used_usd=20.0,
        risk_usd=4.0,
        liquidation_price=90.5,
    )
    pos = engine.broker.open_position(plan, spec, now_ts=time.time())
    client = TestClient(create_app(engine))

    state_open = client.get("/api/state").json()
    assert state_open["open_positions"][0]["entry_rationale"] == "Persisted VWAP reclaim reason"

    close_resp = client.post(f"/api/positions/{pos.position_id}/close")
    assert close_resp.status_code == 200
    assert close_resp.json()["closed"] is True

    state_closed = client.get("/api/state").json()
    assert len(state_closed["open_positions"]) == 0
    assert state_closed["recent_trades"][0]["entry_rationale"] == "Persisted VWAP reclaim reason"
    assert state_closed["recent_trades"][0]["exit_reason"] == "MANUAL"

    bad_tf = client.get("/api/candles/SOLUSD?timeframe=invalid")
    assert bad_tf.status_code == 422
    engine.store.close()


def test_webhook_is_disabled_without_secret(tmp_path):
    engine = TradingBotEngine(BotConfig(db_path=str(tmp_path / "bot-no-secret.db")))
    client = TestClient(create_app(engine))
    response = client.post(
        "/api/webhook/tradingview",
        json={
            "symbol": "BTCUSD",
            "side": "buy",
            "entry_price": 60000,
            "stop_loss": 59100,
        },
    )
    assert response.status_code == 503
    engine.store.close()


def test_ws_ticker_updates_cache_and_triggers_sl_real_time(tmp_path):
    import time
    from delta_bot.models import ApprovedOrderPlan, ProductSpec, SignalCandidate

    cfg = BotConfig(db_path=str(tmp_path / "ws-rt.db"))
    engine = TradingBotEngine(cfg)
    spec = ProductSpec(
        product_id=1,
        symbol="BTCUSD",
        description="Bitcoin Perpetual",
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
    engine.universe.products["BTCUSD"] = spec
    sig = SignalCandidate(
        symbol="BTCUSD",
        product_id=1,
        strategy="scalp_vwap",
        style="scalp",
        timeframe="5m",
        side="long",
        entry_price=60000.0,
        stop_loss=59500.0,
        take_profit_1=60750.0,
        take_profit_2=61250.0,
        atr=250.0,
        raw_score=75.0,
        regime="trending_up",
        session="london",
        candle_patterns=[],
        indicators_summary={},
        rationale="WS SL test",
    )
    plan = ApprovedOrderPlan(
        signal=sig,
        contracts=10,
        notional_usd=600.0,
        leverage=10.0,
        margin_used_usd=60.0,
        risk_usd=5.0,
        liquidation_price=54500.0,
    )
    engine.broker.open_position(plan, spec, now_ts=time.time())
    assert len(engine.broker.get_open_positions()) == 1

    # Push a WebSocket ticker update above SL -> stays open & updates cache
    engine._on_ws_ticker("BTCUSD", {"symbol": "BTCUSD", "mark_price": 60100.0, "product_id": 1})
    assert engine.latest_tickers["BTCUSD"].mark_price == 60100.0
    assert len(engine.broker.get_open_positions()) == 1

    # Push a WebSocket ticker update below SL (after 0.5s throttle) -> closes immediately
    engine._last_ws_eval_ts["BTCUSD"] = 0.0
    engine._on_ws_ticker("BTCUSD", {"symbol": "BTCUSD", "mark_price": 59400.0, "product_id": 1})
    assert len(engine.broker.get_open_positions()) == 0
    trades = engine.store.get_recent_trades(limit=5)
    assert len(trades) == 1
    assert trades[0]["exit_reason"] == "STOP_LOSS"
    engine.store.close()
