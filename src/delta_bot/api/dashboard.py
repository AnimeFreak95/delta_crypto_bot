"""FastAPI monitoring dashboard — best-in-class terminal UI for Delta India Trading Bot.

Sections:
  - Top nav bar with live mode/status badge + Pause/Resume CTA (immediate refresh on click)
  - 6-card KPI strip (Capital, Equity, PnL+ROI, DD, Win Rate+PF, Margin/Fees)
  - 3-column charts: Equity Curve | DD Curve | Learning Curve
  - Signal Feed: live latest scanner signals with entry rationale, score, side
  - Open Positions table with entry reason column
  - Trade History table with Entry Reason (rationale) + Exit Explanation columns
  - Learnings panel: insights + pattern matrix + bucket matrix
  - Universe pills: CRYPTO / GOLD / SILVER categories with live price & 24h change
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Literal, Optional
from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from delta_bot.analysis.regime import classify_session
from delta_bot.bot.engine import TradingBotEngine
from delta_bot.execution.paper_broker import PaperBroker
from delta_bot.models import SignalCandidate


# ---------------------------------------------------------------------------
# Human-readable exit reason labels
# ---------------------------------------------------------------------------
EXIT_REASON_LABELS: Dict[str, str] = {
    "STOP_LOSS": "❌ SL Hit — Price breached technical stop",
    "TRAILING_SL": "🔒 Trailing Stop — Profit locked, then reversed",
    "BREAKEVEN_SL": "🔄 Breakeven Exit — SL moved to entry after TP1",
    "TAKE_PROFIT_1": "🎯 TP1 Hit — First partial target reached",
    "TAKE_PROFIT_2": "✅ Full Target Hit — TP2 reached",
    "MAX_HOLD_TIMEOUT": "⏱ Max Hold Time — Position closed on timeout",
    "LIQUIDATION": "💀 Liquidated — Margin exhausted",
    "BACKTEST_EOD_CLOSE": "📅 Backtest End — Closed at end of data",
    "MANUAL": "🖱 Manual Close — Triggered via dashboard",
}

STRATEGY_LABELS: Dict[str, str] = {
    "scalp_vwap": "VWAP Momentum",
    "scalp_sweep": "Liquidity Sweep",
    "swing_squeeze": "TTM Squeeze Breakout",
    "swing_pullback": "Trend Pullback",
    "donchian_breakout": "Donchian Breakout",
    "supertrend_flip": "Supertrend Flip",
    "bollinger_reversion": "Bollinger Reversion",
    "channel_retest": "Channel Retest",
    "pivot_doge": "DOGE Pivot Breakout",
    "pivot_eth": "ETH Pivot Breakout",
    "vwap_htf_trend": "Higher-Timeframe VWAP Trend",
    "vwap_ema_exhaustion": "VWAP + 9 EMA Exhaustion",
}


class TradingViewWebhookPayload(BaseModel):
    secret: str = Field(default="", repr=False)
    event_id: Optional[str] = Field(default=None, min_length=1, max_length=160)
    symbol: str = Field(min_length=1, max_length=40)
    side: Literal["long", "short", "buy", "sell"]
    timeframe: str = "15m"
    strategy: str = "tv_webhook"
    style: Literal["scalp", "swing", "opportunistic"] = "scalp"
    entry_price: float = Field(gt=0, allow_inf_nan=False)
    stop_loss: float = Field(gt=0, allow_inf_nan=False)
    take_profit_1: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit_2: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    score: float = Field(default=75.0, ge=0, le=100, allow_inf_nan=False)
    rationale: str = "TradingView Pine Alert"

    @field_validator("event_id", mode="before")
    @classmethod
    def normalize_event_id(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @field_validator("timeframe", mode="before")
    @classmethod
    def normalize_timeframe(cls, value: object) -> str:
        interval = str(value).strip()
        aliases = {
            "1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m",
            "60": "1h", "120": "2h", "240": "4h", "360": "6h", "720": "12h",
            "D": "1d", "1D": "1d",
        }
        normalized = aliases.get(interval, interval)
        if normalized not in {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}:
            raise ValueError("timeframe must be a supported Delta resolution")
        return normalized

    @field_validator("symbol", "strategy")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be empty")
        return normalized

    @model_validator(mode="after")
    def validate_order_levels(self) -> "TradingViewWebhookPayload":
        is_long = self.side in ("long", "buy")
        invalid_stop = self.stop_loss >= self.entry_price if is_long else self.stop_loss <= self.entry_price
        if invalid_stop:
            raise ValueError("stop_loss must be below entry for long signals and above entry for short signals")
        for target in (self.take_profit_1, self.take_profit_2):
            invalid_target = target is not None and (
                target <= self.entry_price if is_long else target >= self.entry_price
            )
            if invalid_target:
                raise ValueError("take-profit levels must be beyond entry in the signal direction")
        if self.take_profit_1 is not None and self.take_profit_2 is not None:
            invalid_target_order = (
                self.take_profit_2 < self.take_profit_1
                if is_long
                else self.take_profit_2 > self.take_profit_1
            )
            if invalid_target_order:
                raise ValueError("take_profit_2 must be at least as far from entry as take_profit_1")
        return self


def _normalize_equity_curve(
    raw_curve: List[Dict[str, Any]],
    current_equity: float,
    current_dd_pct: float,
) -> List[Dict[str, Any]]:
    """Ensure strictly ascending integer seconds timestamps so TradingView Lightweight Charts renders smoothly."""
    out: List[Dict[str, Any]] = []
    prev_ts = 0
    for pt in raw_curve:
        ts_int = max(int(float(pt["ts"])), prev_ts + 1)
        prev_ts = ts_int
        out.append(
            {
                "ts": ts_int,
                "equity_usd": round(float(pt["equity_usd"]), 2),
                "drawdown_pct": round(float(pt["drawdown_pct"]), 3),
                "used_margin_usd": round(float(pt.get("used_margin_usd") or 0.0), 2),
            }
        )
    if not out:
        now_int = int(time.time())
        out.append(
            {
                "ts": now_int,
                "equity_usd": round(current_equity, 2),
                "drawdown_pct": round(current_dd_pct, 3),
                "used_margin_usd": 0.0,
            }
        )
    return out


def _position_dashboard_row(pos: Any, mark_price: float, now_ts: float) -> Dict[str, Any]:
    row = dict(pos.__dict__)
    mark = mark_price if mark_price > 0 else pos.last_mark_price or pos.entry_price
    row.update(
        {
            "mark_price": round(mark, 8),
            "unrealized_pnl_usd": round(pos.unrealized_pnl(mark), 4),
            "current_r": round(pos.current_r_multiple(mark), 3),
            "held_hours": round(max(0.0, now_ts - pos.opened_ts) / 3600.0, 2),
            "entry_rationale": getattr(pos, "rationale", "") or "",
            "risk_usd": round(
                abs(pos.entry_price - pos.initial_stop_loss) * pos.initial_contracts * pos.contract_value,
                4,
            ),
            "mfe_r": round(
                max(
                    0.0,
                    ((pos.highest_favorable_price - pos.entry_price) if pos.side == "long" else
                     (pos.entry_price - pos.highest_favorable_price))
                    / max(abs(pos.entry_price - pos.initial_stop_loss), 1e-12),
                ),
                3,
            ),
            "mae_r": round(
                max(
                    0.0,
                    ((pos.entry_price - pos.lowest_adverse_price) if pos.side == "long" else
                     (pos.lowest_adverse_price - pos.entry_price))
                    / max(abs(pos.entry_price - pos.initial_stop_loss), 1e-12),
                ),
                3,
            ),
            "liquidation_distance_pct": (
                round(abs(mark - pos.liquidation_price) / mark * 100.0, 2)
                if mark > 0 and pos.liquidation_price > 0
                else None
            ),
        }
    )
    return row


def _build_state_payload(engine: TradingBotEngine) -> Dict[str, Any]:
    prices = {sym: snap.mark_price for sym, snap in engine.latest_tickers.items()}
    acct = engine.broker.get_account_summary(prices)
    now_ts = time.time()
    peak_eq, current_dd_pct, daily_dd_pct = engine.risk.update_equity_anchors(acct["equity_usd"], now_ts)
    ticker_ages = [max(0.0, now_ts - tick.timestamp) for tick in engine.latest_tickers.values()]
    market_data_age = max(ticker_ages) if ticker_ages else None
    market_data_stale = market_data_age is None or market_data_age > 30.0

    all_trades = engine.store.get_recent_trades(limit=250, include_shadow=True)
    real_trades = [t for t in all_trades if not bool(t["is_shadow"])]
    wins = [t for t in real_trades if float(t["net_pnl_usd"]) > 0]
    losses = [t for t in real_trades if float(t["net_pnl_usd"]) <= 0]
    gross_win = sum(float(t["net_pnl_usd"]) for t in wins)
    gross_loss = abs(sum(float(t["net_pnl_usd"]) for t in losses))
    profit_factor = round(gross_win / gross_loss, 3) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate_pct = round((len(wins) / len(real_trades)) * 100.0, 2) if real_trades else 0.0
    total_fees = round(sum(float(t["fees_usd"]) for t in real_trades), 2)

    initial_cap = engine.config.initial_capital_usd
    net_pnl_usd = round(acct["equity_usd"] - initial_cap, 2)
    roi_pct = round((net_pnl_usd / initial_cap) * 100.0, 2) if initial_cap > 0 else 0.0

    raw_eq_history = engine.store.get_equity_history(limit=600)
    max_dd_pct = max([current_dd_pct] + [float(pt.get("drawdown_pct") or 0.0) for pt in raw_eq_history])
    equity_curve = _normalize_equity_curve(raw_eq_history, acct["equity_usd"], current_dd_pct)

    open_positions = [
        _position_dashboard_row(pos, prices.get(pos.symbol, pos.last_mark_price), now_ts)
        for pos in engine.store.load_positions(include_shadow=False)
    ]
    daily_start_equity = float(engine.store.get_kv("daily_start_equity_usd", initial_cap))
    total_open_risk_usd = sum(float(pos.get("risk_usd") or 0.0) for pos in open_positions)
    long_exposure_usd = sum(
        float(pos.get("contracts") or 0.0) * float(pos.get("contract_value") or 0.0) *
        float(pos.get("mark_price") or 0.0)
        for pos in open_positions if pos.get("side") == "long"
    )
    short_exposure_usd = sum(
        float(pos.get("contracts") or 0.0) * float(pos.get("contract_value") or 0.0) *
        float(pos.get("mark_price") or 0.0)
        for pos in open_positions if pos.get("side") == "short"
    )
    risk_unit_usd = max(
        float(acct["equity_usd"]) * engine.config.risk.risk_per_trade_pct / 100.0,
        1e-12,
    )
    feed = engine.ws_feed
    learning_buckets = engine.store.get_all_learning_buckets()
    learning_curve = engine.learner.build_learning_curve(limit=1000)
    learnings_summary = engine.learner.build_learnings_summary()
    rejection_analytics = engine.learner.build_rejection_analytics(all_trades)
    recent_signals = engine.store.get_recent_signals(limit=40)
    loaded_strategies = {strategy.name: strategy for strategy in engine.scanner.strategies}
    all_strategy_names = set(STRATEGY_LABELS) | set(engine.config.strategies) | set(loaded_strategies)
    strategy_status = []
    for name in all_strategy_names:
        strategy = loaded_strategies.get(name)
        params = engine.config.strategies.get(name) or (getattr(strategy, "params", None) if strategy else None)
        active = strategy is not None
        strategy_status.append(
            {
                "name": name,
                "label": STRATEGY_LABELS.get(name, name.replace("_", " ").title()),
                "active": active,
                "timeframes": list(params.timeframes) if params else [],
                "symbol_timeframes": dict(params.symbol_timeframes) if params else {},
                "status": "ACTIVE" if active else ("DISABLED" if params and not params.enabled else "NOT LOADED"),
            }
        )
    strategy_status.sort(key=lambda item: (not item["active"], item["label"]))

    gold_set = {s.upper() for s in engine.config.scanner.allowed_gold_symbols}
    silver_set = {s.upper() for s in engine.config.scanner.allowed_silver_symbols}
    allowed_universe: List[Dict[str, Any]] = []
    for sym in sorted(engine.universe.products.keys()):
        tick = engine.latest_tickers.get(sym)
        cat = "GOLD" if sym in gold_set else ("SILVER" if sym in silver_set else "TOP20_CRYPTO")
        allowed_universe.append(
            {
                "symbol": sym,
                "category": cat,
                "mark_price": round(tick.mark_price, 6) if tick else None,
                "turnover_usd": round(tick.turnover_usd, 2) if tick else None,
                "change_24h_pct": round(tick.price_change_24h_pct, 2) if tick else None,
                "funding_rate_pct": round(tick.funding_rate_pct, 4) if tick else None,
            }
        )

    formatted_trades = []
    for t in all_trades:
        row = dict(t)
        try:
            row["candle_patterns"] = json.loads(row.get("candle_patterns_json") or "[]")
        except Exception:
            row["candle_patterns"] = []
        raw_exit = str(row.get("exit_reason") or "")
        row["exit_reason_label"] = EXIT_REASON_LABELS.get(raw_exit, raw_exit)
        row["entry_rationale"] = row.get("rationale") or row.get("entry_reason") or ""
        formatted_trades.append(row)

    formatted_signals = []
    for sig in recent_signals:
        row = dict(sig)
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except Exception:
            payload = {}
        if not row.get("rationale"):
            row["rationale"] = payload.get("rationale") or ""
        row["exit_reason_label"] = EXIT_REASON_LABELS.get(str(row.get("exit_reason") or ""), "")
        formatted_signals.append(row)

    return {
        "summary": {
            **acct,
            "initial_capital_usd": round(initial_cap, 2),
            "peak_equity_usd": round(peak_eq, 2),
            "net_pnl_usd": net_pnl_usd,
            "roi_pct": roi_pct,
            "current_dd_pct": round(current_dd_pct, 2),
            "max_dd_pct": round(max_dd_pct, 2),
            "daily_dd_pct": round(daily_dd_pct, 2),
            "daily_loss_limit_pct": engine.config.risk.daily_loss_limit_pct,
            "hard_dd_limit_pct": engine.config.risk.hard_drawdown_pct,
            "total_trades": len(real_trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": win_rate_pct,
            "profit_factor": profit_factor,
            "total_fees_usd": total_fees,
            "daily_pnl_usd": round(acct["equity_usd"] - daily_start_equity, 2),
            "daily_start_equity_usd": round(daily_start_equity, 2),
            "used_margin_pct": round(
                (acct["used_margin_usd"] / acct["equity_usd"] * 100.0)
                if acct["equity_usd"] > 0 else 0.0,
                2,
            ),
            "total_open_risk_usd": round(total_open_risk_usd, 2),
            "total_open_risk_r": round(total_open_risk_usd / risk_unit_usd, 3),
            "long_exposure_usd": round(long_exposure_usd, 2),
            "short_exposure_usd": round(short_exposure_usd, 2),
            "net_directional_exposure_usd": round(long_exposure_usd - short_exposure_usd, 2),
        },
        "cycle": engine.last_cycle_summary,
        "server_ts": now_ts,
        "last_scan_ts": engine.last_scan_ts or None,
        "market_data": {
            "status": "stale" if market_data_stale else "fresh",
            "age_seconds": round(market_data_age, 1) if market_data_age is not None else None,
            "ticker_count": len(engine.latest_tickers),
        },
        "feed_diagnostics": {
            "connected": bool(feed.connected),
            "ready_state": feed.ready_state,
            "last_error": feed.last_error or None,
            "close_code": feed.last_close_code,
            "retry_count": feed.retry_count,
            "last_heartbeat_ts": feed.last_message_ts or None,
            "system_status": feed.system_status,
            "events": list(feed.connection_events),
        },
        "mode": engine.config.mode,
        "paused": engine.paused,
        "leverage_bounds": [engine.config.min_leverage, engine.config.max_leverage],
        "allowed_universe": allowed_universe,
        "open_positions": open_positions,
        "recent_trades": formatted_trades,
        "equity_curve": equity_curve,
        "learning_curve": learning_curve,
        "learning_buckets": learning_buckets,
        "strategies": strategy_status,
        "learnings_summary": learnings_summary,
        "rejection_analytics": rejection_analytics,
        "learning_events": learnings_summary.get("events", []),
        "recent_signals": formatted_signals,
    }


def create_app(engine: TradingBotEngine) -> FastAPI:
    app = FastAPI(title="Delta Exchange India 24/7 AI Crypto Bot", version="2.1.0")
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "mode": engine.config.mode,
            "paused": engine.paused,
            "last_scan_ts": engine.last_scan_ts,
            "allowed_perpetuals": len(engine.universe.products),
        }

    @app.get("/api/state")
    def get_state() -> Dict[str, Any]:
        return _build_state_payload(engine)

    @app.websocket("/ws/state")
    async def ws_state(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(_build_state_payload(engine))
                await asyncio.sleep(2.5)
        except WebSocketDisconnect:
            return
        except Exception:
            return

    @app.get("/api/candles/{symbol}")
    def get_symbol_candles(
        symbol: str,
        timeframe: str = Query(default="15m"),
        bars: int = Query(default=120, ge=10, le=500),
    ) -> Dict[str, Any]:
        sym = symbol.upper()
        if timeframe not in {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}:
            raise HTTPException(status_code=422, detail="Unsupported timeframe")
        try:
            series = engine.market_client.get_candles(sym, timeframe, bars=bars)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch candles for {sym}: {exc}") from exc
        candles = [
            {
                "ts": float(series.timestamps[i]),
                "open": float(series.opens[i]),
                "high": float(series.highs[i]),
                "low": float(series.lows[i]),
                "close": float(series.closes[i]),
                "volume": float(series.volumes[i]),
            }
            for i in range(len(series))
        ]
        return {"symbol": sym, "timeframe": timeframe, "candles": candles}

    @app.post("/api/positions/{position_id}/close")
    def close_position_endpoint(position_id: str) -> Dict[str, Any]:
        if not isinstance(engine.broker, PaperBroker):
            raise HTTPException(status_code=400, detail="Manual dashboard close is only enabled in paper mode")
        with engine._trade_lock:
            pos = next((p for p in engine.broker.get_open_positions(include_shadow=True) if p.position_id == position_id), None)
            if pos is None:
                raise HTTPException(status_code=404, detail="Position not found")
            tick = engine.latest_tickers.get(pos.symbol)
            spec = engine.universe.get_spec(pos.symbol)
            px = tick.mark_price if (tick and tick.mark_price > 0) else (pos.last_mark_price or pos.entry_price)
            trade = engine.broker.close_position_manual(position_id, px, spec, ticker=tick)
            if trade is None:
                raise HTTPException(status_code=404, detail="Position not found")
            return {"closed": True, "trade_id": trade.trade_id, "net_pnl_usd": trade.net_pnl_usd}

    @app.post("/api/control/pause")
    def pause_bot() -> Dict[str, Any]:
        engine.set_paused(True)
        return {"paused": True}

    @app.post("/api/control/resume")
    def resume_bot() -> Dict[str, Any]:
        engine.set_paused(False)
        return {"paused": False}

    @app.post("/api/control/scan-now")
    def scan_now() -> Dict[str, Any]:
        return engine.run_once()

    @app.post("/api/control/reconnect-feed")
    def reconnect_feed() -> Dict[str, Any]:
        try:
            engine.reconnect_market_feed()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Could not restart market feed: {exc}") from exc
        return {"reconnecting": True}

    @app.post("/api/webhook/tradingview")
    def tv_webhook(
        payload: TradingViewWebhookPayload,
        x_webhook_secret: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        expected = engine.config.tv_webhook_secret
        supplied = x_webhook_secret or payload.secret
        if not expected:
            raise HTTPException(status_code=503, detail="TradingView webhook is disabled: configure TV_WEBHOOK_SECRET")
        if supplied != expected:
            raise HTTPException(status_code=401, detail="Invalid TradingView webhook secret")

        sym = payload.symbol.upper().replace("DELTAIN:", "").replace("DELTA:", "").replace(".P", "")
        spec = engine.universe.get_spec(sym)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"Symbol {sym} not in allowed Delta India universe (Top 20 Crypto + Gold + Silver)")

        side = "long" if payload.side.lower() in ("long", "buy") else "short"
        sl_dist = abs(payload.entry_price - payload.stop_loss)
        tp1 = payload.take_profit_1 or (
            payload.entry_price + sl_dist * 1.5 if side == "long" else payload.entry_price - sl_dist * 1.5
        )
        tp2 = payload.take_profit_2 or (
            payload.entry_price + sl_dist * 2.5 if side == "long" else payload.entry_price - sl_dist * 2.5
        )
        sig = SignalCandidate(
            symbol=sym,
            product_id=spec.product_id,
            strategy=payload.strategy,
            style="swing" if payload.style == "swing" else "scalp",
            timeframe=payload.timeframe,
            side=side,
            entry_price=payload.entry_price,
            stop_loss=spec.round_price(payload.stop_loss),
            take_profit_1=spec.round_price(tp1),
            take_profit_2=spec.round_price(tp2),
            atr=sl_dist / 2.0,
            raw_score=payload.score,
            regime="ranging",
            session=classify_session(time.time()),
            candle_patterns=["TRADINGVIEW_ALERT"],
            indicators_summary={"source": "tradingview_webhook"},
            rationale=payload.rationale,
            created_ts=time.time(),
        )
        if payload.event_id and not engine.store.claim_webhook_event(payload.event_id, sym):
            return {"accepted": True, "duplicate": True, "symbol": sym, "side": side}
        engine.submit_external_signal(sig)
        return {"accepted": True, "queued": True, "symbol": sym, "side": side}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        capital = float(engine.config.initial_capital_usd)
        return (
            _DASHBOARD_HTML
            .replace("__INITIAL_CAPITAL__", f"{capital:,.2f}")
            .replace("__INITIAL_CAPITAL_VALUE__", str(capital))
        )

    return app


# ---------------------------------------------------------------------------
# Dashboard HTML — Best-in-class terminal inspired by TradingView / Bybit / Hyperliquid
# Key UX improvements:
#  - Pause/Resume: immediate load() after click (no 10s poll wait)
#  - Status pill always current: color-coded RUNNING (green) / PAUSED (amber)
#  - Signal Feed: live scanner output with entry rationale & score
#  - Entry Reason column in Trade History (rationale field)
#  - Exit Explanation column (human-readable EXIT_REASON_LABELS mapping)
#  - Universe pills: CRYPTO / GOLD (amber) / SILVER (slate-blue) color-coded
# ---------------------------------------------------------------------------
_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "index.html"
_DASHBOARD_HTML = _TEMPLATE_PATH.read_text(encoding="utf-8")
