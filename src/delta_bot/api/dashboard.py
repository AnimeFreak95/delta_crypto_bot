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

import json
import time
from typing import Any, Dict, List, Literal, Optional
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from delta_bot.analysis.regime import classify_session
from delta_bot.bot.engine import TradingBotEngine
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
            "liquidation_distance_pct": (
                round(abs(mark - pos.liquidation_price) / mark * 100.0, 2)
                if mark > 0 and pos.liquidation_price > 0
                else None
            ),
        }
    )
    return row


def create_app(engine: TradingBotEngine) -> FastAPI:
    app = FastAPI(title="Delta Exchange India 24/7 AI Crypto Bot", version="2.0.0")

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
        prices = {sym: snap.mark_price for sym, snap in engine.latest_tickers.items()}
        acct = engine.broker.get_account_summary(prices)
        now_ts = time.time()
        peak_eq, current_dd_pct, daily_dd_pct = engine.risk.update_equity_anchors(acct["equity_usd"], now_ts)
        ticker_ages = [
            max(0.0, now_ts - tick.timestamp)
            for tick in engine.latest_tickers.values()
        ]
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
        max_dd_pct = max(
            [current_dd_pct] + [float(pt.get("drawdown_pct") or 0.0) for pt in raw_eq_history]
        )
        equity_curve = _normalize_equity_curve(raw_eq_history, acct["equity_usd"], current_dd_pct)

        open_positions = [
            _position_dashboard_row(
                pos,
                prices.get(pos.symbol, pos.last_mark_price),
                now_ts,
            )
            for pos in engine.store.load_positions(include_shadow=False)
        ]
        learning_buckets = engine.store.get_all_learning_buckets()
        learning_curve = engine.learner.build_learning_curve(limit=500)
        learnings_summary = engine.learner.build_learnings_summary()
        recent_signals = engine.store.get_recent_signals(limit=40)
        loaded_strategies = {strategy.name: strategy for strategy in engine.scanner.strategies}
        all_strategy_names = set(STRATEGY_LABELS) | set(engine.config.strategies) | set(loaded_strategies)
        strategy_status = []
        for name in all_strategy_names:
            strategy = loaded_strategies.get(name)
            params = engine.config.strategies.get(name) or (
                getattr(strategy, "params", None) if strategy else None
            )
            active = strategy is not None
            strategy_status.append(
                {
                    "name": name,
                    "label": STRATEGY_LABELS.get(name, name.replace("_", " ").title()),
                    "active": active,
                    "timeframes": list(params.timeframes) if params else [],
                    "symbol_timeframes": dict(params.symbol_timeframes) if params else {},
                    "status": "ACTIVE" if active else (
                        "DISABLED" if params and not params.enabled else "NOT LOADED"
                    ),
                }
            )
        strategy_status.sort(key=lambda item: (not item["active"], item["label"]))

        # Categorise universe: GOLD / SILVER / TOP20_CRYPTO
        gold_set = {s.upper() for s in engine.config.scanner.allowed_gold_symbols}
        silver_set = {s.upper() for s in engine.config.scanner.allowed_silver_symbols}
        allowed_universe: List[Dict[str, Any]] = []
        for sym in sorted(engine.universe.products.keys()):
            tick = engine.latest_tickers.get(sym)
            if sym in gold_set:
                cat = "GOLD"
            elif sym in silver_set:
                cat = "SILVER"
            else:
                cat = "TOP20_CRYPTO"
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

        # Enrich trades: parse candle patterns + map exit reason label + surface entry rationale
        formatted_trades = []
        for t in all_trades:
            row = dict(t)
            try:
                row["candle_patterns"] = json.loads(row.get("candle_patterns_json") or "[]")
            except Exception:
                row["candle_patterns"] = []
            raw_exit = str(row.get("exit_reason") or "")
            row["exit_reason_label"] = EXIT_REASON_LABELS.get(raw_exit, raw_exit)
            # entry rationale: may come from rationale field on the trade record or indicators_summary
            row["entry_rationale"] = row.get("rationale") or row.get("entry_reason") or ""
            formatted_trades.append(row)

        # Enrich signals with exit reason label too (for display consistency)
        formatted_signals = []
        for sig in recent_signals:
            row = dict(sig)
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
            },
            "cycle": engine.last_cycle_summary,
            "server_ts": now_ts,
            "last_scan_ts": engine.last_scan_ts or None,
            "market_data": {
                "status": "stale" if market_data_stale else "fresh",
                "age_seconds": round(market_data_age, 1) if market_data_age is not None else None,
                "ticker_count": len(engine.latest_tickers),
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
            "learning_events": learnings_summary.get("events", []),
            "recent_signals": formatted_signals,
        }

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
        return _DASHBOARD_HTML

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
_DASHBOARD_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Delta India AI Bot — 24/7 Crypto Trading Terminal</title>
<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{
  --bg:#080d18;--surface:#0e1726;--border:#203148;--text:#e7edf7;--muted:#8292a9;
  --blue:#58a6ff;--green:#3dd9ad;--red:#fb7185;--amber:#fbbf24;--violet:#b8a2ff;--silver:#aab8ca;
  --gold-bg:#1a1000;--gold-border:#b45309;--silver-bg:#0d1420;--silver-border:#475569;
  --card-h:88px;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth;scroll-padding-top:122px}
body{font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:radial-gradient(ellipse at 15% -15%,rgba(38,93,154,.2),transparent 42%),var(--bg);color:var(--text);font-size:13px;line-height:1.45}

/* NAV */
nav{display:flex;justify-content:space-between;align-items:center;padding:13px max(20px,calc((100vw - 1500px)/2));
    background:rgba(9,15,27,.92);backdrop-filter:blur(16px);border-bottom:1px solid rgba(126,160,197,.16);flex-wrap:wrap;gap:8px;position:sticky;top:0;z-index:99}
.nav-left{display:flex;align-items:center;gap:10px}
.bot-name{font-size:15px;font-weight:750;letter-spacing:.15px}
.pill{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:999px;font-size:11px;font-weight:700;border:1px solid transparent}
.pill.paper{background:#0c1a40;border-color:#2563eb;color:#93c5fd}
.pill.live{background:#0a1f14;border-color:#15803d;color:#4ade80}
.pill.testnet{background:#211708;border-color:#b45309;color:#fbbf24}
.pill.running{background:#0a1a10;border-color:var(--green);color:var(--green)}
.pill.paused{background:#1c1200;border-color:var(--amber);color:var(--amber)}
.feed-status{font-size:11px;color:var(--green);padding:3px 8px;border:1px solid #166534;border-radius:999px}
.feed-status.stale{color:var(--amber);border-color:#92400e}
.feed-status.unavailable{color:var(--red);border-color:#991b1b}
.pill.shadow{background:#1a0d40;border-color:var(--violet);color:var(--violet)}
.dot{width:7px;height:7px;border-radius:50%;background:currentColor;animation:blink 1.4s infinite}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.3}}
.nav-right{display:flex;gap:6px}
.btn{padding:6px 13px;border:none;border-radius:6px;font-size:12px;font-weight:600;cursor:pointer;transition:.15s}
.btn-primary{background:var(--blue);color:#fff}
.btn-primary:hover{background:#2563eb}
.btn-success{background:#14532d;color:#4ade80;border:1px solid #15803d}
.btn-success:hover{background:#166534}
.btn-danger{background:#450a0a;color:#f87171;border:1px solid #dc2626}
.btn-danger:hover{background:#7f1d1d}
.btn:disabled{opacity:.4;cursor:not-allowed}
#scan-time{font-size:11px;color:var(--muted);margin-left:4px}
.ui-alert{display:none;margin:10px 20px 0;padding:9px 12px;border:1px solid #991b1b;border-radius:7px;background:#260d14;color:#fecaca}
.ui-alert.visible{display:block}

/* HERO + PRIMARY NAV */
.hero{max-width:1500px;margin:22px auto 16px;padding:24px 28px;border:1px solid rgba(109,153,198,.24);border-radius:16px;
  background:linear-gradient(112deg,rgba(18,39,66,.96),rgba(14,24,41,.96) 55%,rgba(15,35,48,.94));display:flex;align-items:center;justify-content:space-between;gap:24px;
  box-shadow:0 20px 60px rgba(0,0,0,.2);position:relative;overflow:hidden}
.hero:after{content:"";position:absolute;width:420px;height:420px;right:-110px;top:-260px;border-radius:50%;background:rgba(61,217,173,.09);filter:blur(8px);pointer-events:none}
.hero-copy,.hero-equity{position:relative;z-index:1}
.hero-eyebrow{font-size:10px;font-weight:750;letter-spacing:1.6px;text-transform:uppercase;color:#92b9e8;margin-bottom:8px}
.hero h1{font-size:clamp(23px,3vw,34px);line-height:1.1;letter-spacing:-.7px;margin-bottom:8px}
.hero-copy p{color:#a7b6c9;font-size:13px}
.hero-equity{text-align:right;min-width:220px}
.hero-equity-label{color:#a7b6c9;font-size:11px;text-transform:uppercase;letter-spacing:1px}
.hero-equity-value{font-size:clamp(28px,4vw,40px);font-weight:750;letter-spacing:-1.3px;line-height:1.2;font-variant-numeric:tabular-nums}
.hero-equity-sub{font-size:12px;color:#a7b6c9;margin-top:3px}
.section-nav{position:sticky;top:54px;z-index:90;display:flex;gap:4px;overflow-x:auto;padding:8px max(20px,calc((100vw - 1500px)/2));background:rgba(8,13,24,.92);backdrop-filter:blur(14px);border-bottom:1px solid rgba(126,160,197,.12)}
.section-nav a{white-space:nowrap;text-decoration:none;padding:8px 13px;border-radius:7px;color:#8fa1b8;font-size:12px;font-weight:650;border:1px solid transparent;transition:.15s}
.section-nav a:hover,.section-nav a.active{background:#17263a;border-color:#2c4664;color:#e4efff}

/* KPI STRIP */
.kpi-strip{max-width:1500px;margin:0 auto;display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;padding:14px 20px 0}
.kpi{background:linear-gradient(150deg,#111d2e,#0d1625);border:1px solid rgba(109,153,198,.18);border-radius:11px;padding:14px 15px;min-height:var(--card-h);box-shadow:0 8px 20px rgba(0,0,0,.1);transition:transform .15s,border-color .15s}
.kpi:hover{transform:translateY(-2px);border-color:#3a5b7d}
.kpi-label{font-size:10px;color:#90a2ba;text-transform:uppercase;letter-spacing:.8px;margin-bottom:7px}
.kpi-val{font-size:21px;font-weight:750;line-height:1.1;font-variant-numeric:tabular-nums}
.kpi-sub{font-size:11px;color:var(--muted);margin-top:3px}

/* SECTION */
.section{max-width:1500px;margin:0 auto;padding:16px 20px 20px;scroll-margin-top:114px}
.section-title{font-size:11px;font-weight:750;color:#93a6bf;text-transform:uppercase;letter-spacing:1px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center}
.charts-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
.two-col{display:grid;grid-template-columns:repeat(auto-fit,minmax(400px,1fr));gap:14px;margin-top:12px}

/* PANELS */
.panel{background:linear-gradient(155deg,rgba(16,26,42,.98),rgba(12,20,33,.98));border:1px solid rgba(109,153,198,.18);border-radius:12px;padding:16px;box-shadow:0 12px 28px rgba(0,0,0,.12)}
.panel-title{font-size:11px;font-weight:750;color:#afbed1;text-transform:uppercase;letter-spacing:.75px;margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.chart-wrap{height:255px;width:100%}

/* TABLES */
.scroll-tbl{overflow:auto;border-radius:8px;border:1px solid var(--border)}
.scroll-tbl.h200{max-height:200px}
.scroll-tbl.h320{max-height:320px}
.scroll-tbl.h260{max-height:260px}
table{width:100%;border-collapse:collapse;font-size:11.5px}
#trades-tbl{font-size:13px}
#trades-tbl th{font-size:10.5px;padding:10px 12px}
#trades-tbl td{padding:11px 12px;line-height:1.5}
#trades-tbl tr:nth-child(even) td{background:rgba(95,133,176,.045)}
#open-pos td{font-size:12.5px;padding-top:11px;padding-bottom:11px}
#open-pos .position-live td{background:rgba(49,196,141,.055)}
#open-pos .position-live td:first-child{box-shadow:inset 3px 0 0 var(--green)}
.position-pnl{font-size:14px;font-weight:750;white-space:nowrap}
th{background:#111e30;color:#95a8c0;font-weight:700;padding:9px 11px;text-align:left;position:sticky;top:0;white-space:nowrap;text-transform:uppercase;font-size:10px;letter-spacing:.4px}
td{padding:9px 11px;border-bottom:1px solid rgba(109,153,198,.12);vertical-align:top;max-width:260px;word-break:break-word;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:none}
tr:hover td{background:rgba(255,255,255,.025)}

/* FILTERS */
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px}
select{background:#0a1020;color:var(--text);border:1px solid var(--border);border-radius:6px;padding:5px 8px;font-size:11.5px}

/* COLOR */
.pos{color:var(--green)} .neg{color:var(--red)} .warn{color:var(--amber)} .muted{color:var(--muted)}

/* BADGES */
.badge{display:inline-block;padding:2px 7px;border-radius:4px;font-size:10px;font-weight:700}
.badge-long{background:#0a2a1a;color:var(--green);border:1px solid #166534}
.badge-short{background:#2a0a0a;color:var(--red);border:1px solid #991b1b}
.badge-shadow{background:#1a0d40;color:var(--violet);border:1px solid #6d28d9}
.badge-gold{background:var(--gold-bg);color:var(--amber);border:1px solid var(--gold-border)}
.badge-silver{background:var(--silver-bg);color:var(--silver);border:1px solid var(--silver-border)}

/* SIGNAL FEED */
.signal-row{display:flex;align-items:flex-start;gap:10px;padding:8px 0;border-bottom:1px solid var(--border)}
.signal-row:last-child{border-bottom:none}
.signal-sym{font-weight:700;min-width:90px}
.signal-score{font-size:11px;font-weight:700;padding:2px 6px;border-radius:4px;background:#0a1a2a;color:var(--blue);min-width:36px;text-align:center}
.signal-rationale{font-size:11px;color:var(--muted);flex:1;line-height:1.4}

/* UNIVERSE PILLS */
.pill-grid{display:flex;flex-wrap:wrap;gap:6px}
.asset-pill{padding:5px 10px;border-radius:6px;font-size:11.5px;border:1px solid var(--border);background:#0a1020;display:flex;flex-direction:column;gap:2px;min-width:100px}
.asset-pill.GOLD{border-color:var(--gold-border);background:var(--gold-bg)}
.asset-pill.SILVER{border-color:var(--silver-border);background:var(--silver-bg);color:var(--silver)}
.asset-pill .sym{font-weight:700;font-size:12px}
.asset-pill .px-info{font-size:10px;color:var(--muted)}

/* STRATEGY STATUS */
.strategy-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.strategy-card{background:#0b1523;border:1px solid rgba(109,153,198,.17);border-radius:10px;padding:13px 14px;display:grid;gap:7px;transition:border-color .15s}
.strategy-card.active{border-color:rgba(61,217,173,.38);background:linear-gradient(140deg,rgba(15,48,43,.5),#0b1523 72%)}
.strategy-card.inactive{opacity:.78}
.strategy-card-top{display:flex;justify-content:space-between;align-items:center;gap:10px}
.strategy-name{font-weight:700;font-size:13px;color:#e3ebf7;line-height:1.25}
.strategy-status{font-size:10px;font-weight:800;letter-spacing:.55px;padding:3px 9px;border-radius:999px;white-space:nowrap;flex-shrink:0}
.strategy-status.active{color:var(--green);background:rgba(34,211,160,.11);border:1px solid rgba(34,211,160,.34)}
.strategy-status.inactive{color:#aab8ca;background:rgba(148,163,184,.08);border:1px solid rgba(148,163,184,.24)}
.strategy-timeframes{font-size:11px;color:#93a6bf}
.strategy-sym-overrides{display:flex;flex-wrap:wrap;gap:4px;margin-top:2px}
.sym-tf-chip{font-size:10px;padding:2px 6px;border-radius:5px;background:rgba(59,130,246,.12);border:1px solid rgba(59,130,246,.28);color:#93c5fd;white-space:nowrap}
.strategy-help{font-size:11px;color:var(--muted);line-height:1.45}
.strategy-legend{font-size:11px;color:var(--muted);margin:0 0 12px}

/* INSIGHTS */
.insight{padding:8px 10px;border-left:3px solid var(--blue);background:#08111f;border-radius:4px;font-size:12px;line-height:1.5;margin-bottom:5px}
.insight.SHADOW_THROTTLED{border-color:var(--red)}
.insight.BOOSTED_EDGE{border-color:var(--green)}
.insight.EXIT_CALIBRATION{border-color:var(--amber)}

/* TOOLTIP for exit/entry reason */
.reason-cell{cursor:help;border-bottom:1px dashed var(--muted)}
:focus-visible{outline:2px solid #60a5fa;outline-offset:2px}
@media(max-width:720px){
  nav{align-items:flex-start;padding:10px 12px}
  .hero{margin:14px 12px 10px;padding:19px;align-items:flex-start;flex-direction:column;gap:16px}
  .hero-equity{text-align:left}
  .section-nav{top:52px;padding-left:12px;padding-right:12px}
  .nav-left{flex-wrap:wrap}
  .nav-right{width:100%;flex-wrap:wrap}
  .nav-right .btn{flex:1}
  .kpi-strip{grid-template-columns:repeat(2,minmax(0,1fr));padding-left:12px;padding-right:12px}
  .kpi{padding:10px;min-height:76px}
  .kpi-val{font-size:18px}
  .section{padding-left:12px;padding-right:12px}
  .charts-row,.two-col{grid-template-columns:minmax(0,1fr)}
  .chart-wrap{height:210px}
  table{font-size:12px}
}
@media(min-width:721px) and (max-width:1100px){
  .hero{margin-left:20px;margin-right:20px}
  .section-nav{padding-left:20px;padding-right:20px}
  .kpi-strip{grid-template-columns:repeat(4,minmax(0,1fr))}
}
</style>
</head>
<body>

<!-- ═══════ NAV BAR ═══════ -->
<nav>
  <div class="nav-left">
    <span class="bot-name">⚡ Delta India AI Bot</span>
    <span class="pill paper" id="mode-pill">PAPER</span>
    <span class="pill running" id="status-pill"><span class="dot"></span> RUNNING</span>
    <span class="feed-status unavailable" id="feed-status" role="status">Market feed: waiting</span>
    <span id="scan-time"></span>
  </div>
  <div class="nav-right">
    <button class="btn btn-primary" onclick="triggerScan()">⟳ Scan Now</button>
    <button class="btn btn-success" id="btn-resume" onclick="toggleBot(false)">▶ Resume</button>
    <button class="btn btn-danger" id="btn-pause" onclick="toggleBot(true)">⏸ Pause</button>
  </div>
</nav>
<div class="ui-alert" id="ui-alert" role="alert" aria-live="polite"></div>
<header class="hero">
  <div class="hero-copy">
    <div class="hero-eyebrow">Automated strategy operations</div>
    <h1>Trading overview</h1>
    <p>Portfolio health, active risk and strategy performance in one view.</p>
  </div>
  <div class="hero-equity">
    <div class="hero-equity-label">Live account equity</div>
    <div class="hero-equity-value" id="hero-equity">$—</div>
    <div class="hero-equity-sub" id="hero-equity-sub">Awaiting account data</div>
  </div>
</header>
<div class="section-nav" aria-label="Dashboard sections">
  <a href="#overview" class="active">Overview</a>
  <a href="#performance">Performance</a>
  <a href="#signals">Signals</a>
  <a href="#history">Trade history</a>
  <a href="#analytics">Analytics</a>
  <a href="#markets">Markets</a>
  <a href="#strategies">Strategies</a>
</div>

<!-- ═══════ KPI STRIP ═══════ -->
<div class="kpi-strip" id="overview" style="padding-top:14px">
  <div id="kpi-strip" style="display:contents"></div>
</div>

<!-- ═══════ OPEN POSITIONS ═══════ -->
<div class="section" id="positions" style="padding-bottom:0">
  <div class="panel">
    <div class="panel-title">🏦 Open Positions & Risk <span class="muted" id="position-summary"></span></div>
    <div class="scroll-tbl h200">
      <table id="open-pos">
        <tr><th>Symbol</th><th>Strategy · TF</th><th>Side</th><th>Qty</th><th>Lev</th><th>Entry → Mark</th><th>uPnL · R</th><th>SL</th><th>TP1 / TP2</th><th>Liq. buffer</th><th>Held</th></tr>
      </table>
    </div>
  </div>
</div>

<!-- ═══════ CHARTS ═══════ -->
<div class="section" id="performance">
  <div class="section-title">Performance Charts</div>
  <div class="charts-row">
    <div class="panel">
      <div class="panel-title">📈 Equity Curve (USD) <span class="muted" id="eq-sub"></span></div>
      <div class="chart-wrap" id="equity-chart"></div>
    </div>
    <div class="panel">
      <div class="panel-title">📉 Drawdown (DD %) <span class="muted" id="dd-sub"></span></div>
      <div class="chart-wrap" id="dd-chart"></div>
    </div>
    <div class="panel">
      <div class="panel-title">🧠 Learning Curve <span class="muted" id="lc-sub">Cum R: right axis · rolling expectancy: left axis</span></div>
      <div class="chart-wrap" id="learning-chart"></div>
    </div>
  </div>
</div>

<!-- ═══════ SIGNAL FEED + INSIGHTS ═══════ -->
<div class="section" id="signals" style="padding-top:0">
  <div class="two-col">
    <div class="panel">
      <div class="panel-title">🔭 Live Signal Feed <span class="muted" id="sig-count"></span></div>
      <div class="scroll-tbl h260" id="signal-feed-wrap">
        <table id="signal-feed">
          <tr><th>Time</th><th>Symbol</th><th>Side</th><th>Strategy</th><th>Score</th><th>Entry Reason</th></tr>
        </table>
      </div>
    </div>
    <div class="panel">
      <div class="panel-title">💡 Bot Learnings & Self-Adaptation</div>
      <div id="learnings-feed"></div>
    </div>
  </div>
</div>

<!-- ═══════ TRADE HISTORY ═══════ -->
<div class="section" id="history" style="padding-top:0">
  <div class="panel">
    <div class="panel-title">📋 Full Trade History</div>
    <div class="filters">
      <select id="flt-strat" onchange="renderTrades()"><option value="ALL">All Strategies</option></select>
      <select id="flt-sym" onchange="renderTrades()"><option value="ALL">All Symbols</option></select>
      <select id="flt-shadow" onchange="renderTrades()">
        <option value="REAL">Paper / Live Trades Only</option>
        <option value="ALL">Include Shadow Trades</option>
      </select>
    </div>
    <div class="scroll-tbl h320">
      <table id="trades-tbl"></table>
    </div>
  </div>
</div>

<!-- ═══════ LEARNING MATRIX ═══════ -->
<div class="section" id="analytics" style="padding-top:0">
  <div class="two-col">
    <div class="panel">
      <div class="panel-title">🎯 Candle Pattern Performance</div>
      <div class="scroll-tbl h200">
        <table id="pattern-tbl">
          <tr><th>Pattern</th><th>Trades</th><th>WR %</th><th>Avg R</th><th>Net PnL</th></tr>
        </table>
      </div>
    </div>
    <div class="panel">
      <div class="panel-title">🔁 Adaptive Strategy × Regime × Timeframe</div>
      <div class="scroll-tbl h200">
        <table id="learn-tbl">
          <tr><th>Bucket</th><th>Trades</th><th>WR</th><th>Exp R</th><th>MFE/MAE</th><th>Mult</th><th>Status</th></tr>
        </table>
      </div>
    </div>
  </div>
</div>

<!-- ═══════ UNIVERSE ═══════ -->
<div class="section" id="markets" style="padding-top:0">
  <div class="panel">
    <div class="panel-title">🌐 Allowed Universe — Top 20 Crypto · Gold · Silver on Delta India</div>
    <div class="pill-grid" id="universe-pills"></div>
  </div>
</div>
<div class="section" id="strategies" style="padding-top:0">
  <div class="panel">
    <div class="panel-title">🧭 Strategy Status <span class="muted" id="strategy-summary"></span></div>
    <p class="strategy-legend">Active means loaded by the current scanner and eligible to generate signals. Disabled or not loaded strategies are shown for visibility only.</p>
    <div class="strategy-grid" id="strategy-grid"></div>
  </div>
</div>

<script>
// ─── Charts ───
const chartOpts = {
  layout:{background:{color:'#0d1424'}, textColor:'#8898aa'},
  grid:{vertLines:{color:'#1a2236'}, horzLines:{color:'#1a2236'}},
  timeScale:{timeVisible:true, secondsVisible:false},
  rightPriceScale:{borderColor:'#1a2236'},
};
const chartsAvailable = typeof LightweightCharts !== 'undefined';
let eqChart, eqSeries, ddChart, ddSeries, lcChart, cumRSeries, rollRSeries;
if (chartsAvailable) {
  eqChart = LightweightCharts.createChart(document.getElementById('equity-chart'), chartOpts);
  eqSeries = eqChart.addAreaSeries({lineColor:'#3b82f6',topColor:'rgba(59,130,246,0.3)',bottomColor:'rgba(59,130,246,0.02)',lineWidth:2});
  ddChart = LightweightCharts.createChart(document.getElementById('dd-chart'), chartOpts);
  ddSeries = ddChart.addAreaSeries({lineColor:'#f1536b',topColor:'rgba(241,83,107,0.05)',bottomColor:'rgba(241,83,107,0.35)',lineWidth:2});
  lcChart = LightweightCharts.createChart(document.getElementById('learning-chart'), {
    ...chartOpts,
    leftPriceScale:{visible:true,borderColor:'#1a2236'},
  });
  cumRSeries = lcChart.addLineSeries({color:'#22d3a0', lineWidth:2, title:'Cum R', priceScaleId:'right'});
  rollRSeries = lcChart.addLineSeries({color:'#f59e0b', lineWidth:2, title:'Rolling 10-trade expectancy', priceScaleId:'left'});
  if (typeof ResizeObserver !== 'undefined') {
    ['equity-chart','dd-chart','learning-chart'].forEach(id => {
      const element = document.getElementById(id);
      new ResizeObserver(() => {
        const chart = id === 'equity-chart' ? eqChart : id === 'dd-chart' ? ddChart : lcChart;
        chart.applyOptions({width:element.clientWidth,height:element.clientHeight});
      }).observe(element);
    });
  } else {
    window.addEventListener('resize', () => {
      eqChart.applyOptions({width:document.getElementById('equity-chart').clientWidth});
      ddChart.applyOptions({width:document.getElementById('dd-chart').clientWidth});
      lcChart.applyOptions({width:document.getElementById('learning-chart').clientWidth});
    });
  }
} else {
  ['equity-chart','dd-chart','learning-chart'].forEach(id => {
    document.getElementById(id).textContent = 'Charts unavailable; the data tables remain available.';
  });
}

// ─── State ───
let cachedTrades = [];
let isBusy = false;
let loadInFlight = false;
let scanInProgress = false;
const sectionLinks = [...document.querySelectorAll('.section-nav a')];
sectionLinks.forEach(link => link.addEventListener('click', () => {
  sectionLinks.forEach(item => item.classList.toggle('active', item === link));
}));
if (typeof IntersectionObserver !== 'undefined') {
  const sectionObserver = new IntersectionObserver(entries => {
    const visible = entries.filter(entry => entry.isIntersecting)
      .sort((a,b) => b.intersectionRatio - a.intersectionRatio)[0];
    if (!visible) return;
    const activeLink = sectionLinks.find(link => link.getAttribute('href') === `#${visible.target.id}`);
    if (activeLink) sectionLinks.forEach(link => link.classList.toggle('active', link === activeLink));
  }, {rootMargin:'-145px 0px -65% 0px',threshold:[0,.25,.5]});
  ['overview','performance','signals','history','analytics','markets','strategies']
    .forEach(id => sectionObserver.observe(document.getElementById(id)));
}
const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, ch =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])
);
function showAlert(message) {
  const alert = document.getElementById('ui-alert');
  alert.textContent = message;
  alert.classList.add('visible');
}
function clearAlert() {
  const alert = document.getElementById('ui-alert');
  alert.textContent = '';
  alert.classList.remove('visible');
}
function formatAge(seconds) {
  if (seconds === null || !Number.isFinite(Number(seconds))) return 'unavailable';
  return `${Math.max(0, Math.round(Number(seconds)))}s ago`;
}

// ─── Controls ───
async function toggleBot(pause) {
  if (isBusy) return;
  isBusy = true;
  document.getElementById('btn-pause').disabled = true;
  document.getElementById('btn-resume').disabled = true;
  try {
    const res = await fetch('/api/control/' + (pause ? 'pause' : 'resume'), {method:'POST'});
    if (!res.ok) throw new Error(`Control request failed (${res.status})`);
    clearAlert();
    await load();
  } catch (error) {
    showAlert(`Could not ${pause ? 'pause' : 'resume'} the bot: ${error.message}`);
  } finally {
    isBusy = false;
    document.getElementById('btn-pause').disabled = false;
    document.getElementById('btn-resume').disabled = false;
  }
}

async function triggerScan() {
  if (scanInProgress) return;
  scanInProgress = true;
  const button = document.querySelector('.nav-right .btn-primary');
  button.disabled = true;
  button.textContent = 'Scanning…';
  try {
    const res = await fetch('/api/control/scan-now', {method:'POST'});
    if (!res.ok) throw new Error(`Scan request failed (${res.status})`);
    clearAlert();
    await load();
  } catch (error) {
    showAlert(`Manual scan failed: ${error.message}`);
  } finally {
    scanInProgress = false;
    button.disabled = false;
    button.textContent = '⟳ Scan Now';
  }
}

// ─── Trade Render ───
function renderTrades() {
  const fs = document.getElementById('flt-strat').value;
  const fsym = document.getElementById('flt-sym').value;
  const fsh = document.getElementById('flt-shadow').value;
  const rows = cachedTrades.filter(t => {
    if (fsh === 'REAL' && t.is_shadow) return false;
    if (fs !== 'ALL' && t.strategy !== fs) return false;
    if (fsym !== 'ALL' && t.symbol !== fsym) return false;
    return true;
  });
  const tbl = document.getElementById('trades-tbl');
  tbl.innerHTML = `<tr>
    <th>Closed (UTC)</th><th>Symbol</th><th>Style / Strat</th><th>Side</th><th>Lev</th>
    <th>Entry → Exit</th><th>Entry Reason</th><th>Exit Explanation</th>
    <th>Fees</th><th>Net PnL</th><th>R</th><th>MFE/MAE</th><th>Regime · Patterns</th>
  </tr>` + rows.map(t => {
    const dt = new Date(t.closed_ts * 1000).toISOString().slice(0,16).replace('T',' ');
    const pats = escapeHtml((t.candle_patterns || []).join(', ') || '—');
    const shBadge = t.is_shadow ? ' <span class="badge badge-shadow">SHD</span>' : '';
    const sideBadge = t.side === 'long'
      ? '<span class="badge badge-long">LONG</span>'
      : '<span class="badge badge-short">SHORT</span>';
    const pnlCls = Number(t.net_pnl_usd) >= 0 ? 'pos' : 'neg';
    const rCls = Number(t.r_multiple) >= 0 ? 'pos' : 'neg';
    const entryReason = escapeHtml(t.entry_rationale || '—');
    const exitExpl = escapeHtml(t.exit_reason_label || t.exit_reason || '—');
    return `<tr>
      <td>${dt}</td>
      <td><strong>${escapeHtml(t.symbol)}</strong>${shBadge}</td>
      <td>${escapeHtml(t.style)} / ${escapeHtml(t.strategy)}<br><span class="muted">${escapeHtml(t.timeframe)}</span></td>
      <td>${sideBadge}</td>
      <td>${escapeHtml(t.leverage)}x</td>
      <td>${escapeHtml(t.entry_price)}<br>→ ${escapeHtml(t.exit_price)}</td>
      <td class="muted" title="${entryReason}">${entryReason.length > 60 ? entryReason.slice(0,60)+'…' : entryReason}</td>
      <td title="${exitExpl}">${exitExpl}</td>
      <td>$${(Number(t.fees_usd)+Number(t.funding_usd)).toFixed(2)}</td>
      <td class="${pnlCls}">$${Number(t.net_pnl_usd).toFixed(2)}</td>
      <td class="${rCls}">${t.r_multiple}R</td>
      <td>${t.mfe_r}R / ${t.mae_r}R</td>
      <td>${escapeHtml(t.regime)}<br><span class="muted">${pats}</span></td>
    </tr>`;
  }).join('');
}

// ─── Main Load ───
async function load() {
  if (loadInFlight) return;
  loadInFlight = true;
  try {
  const res = await fetch('/api/state', {cache:'no-store'});
  if (!res.ok) throw new Error(`Dashboard state request failed (${res.status})`);
  const d = await res.json();
  clearAlert();

  // NAV badges
  const modePill = document.getElementById('mode-pill');
  modePill.textContent = d.mode.toUpperCase();
  modePill.className = 'pill ' + (d.mode === 'live' ? 'live' : d.mode === 'testnet' ? 'testnet' : 'paper');

  const statusPill = document.getElementById('status-pill');
  statusPill.innerHTML = d.paused
    ? '⏸ PAUSED'
    : '<span class="dot"></span> RUNNING';
  statusPill.className = 'pill ' + (d.paused ? 'paused' : 'running');

  const scanAge = d.last_scan_ts ? (d.server_ts - d.last_scan_ts) : null;
  document.getElementById('scan-time').textContent = d.last_scan_ts
    ? `Last successful scan: ${formatAge(scanAge)}`
    : 'No successful scan yet';
  const feed = d.market_data || {};
  const feedStatus = document.getElementById('feed-status');
  const feedFresh = feed.status === 'fresh';
  feedStatus.className = 'feed-status ' + (feedFresh ? '' : feed.ticker_count ? 'stale' : 'unavailable');
  feedStatus.textContent = feedFresh
    ? `Feed ${formatAge(feed.age_seconds)} · ${feed.ticker_count} symbols`
    : `Feed ${feed.ticker_count ? 'stale' : 'unavailable'} · ${formatAge(feed.age_seconds)}`;

  // KPI strip
  const s = d.summary;
  const pnlCls = s.net_pnl_usd >= 0 ? 'pos' : 'neg';
  const ddCls = s.current_dd_pct > 8 ? 'neg' : s.current_dd_pct > 4 ? 'warn' : 'pos';
  document.getElementById('hero-equity').textContent = `$${s.equity_usd.toFixed(2)}`;
  const heroPnl = `${s.net_pnl_usd >= 0 ? '+' : ''}$${s.net_pnl_usd.toFixed(2)} (${s.roi_pct >= 0 ? '+' : ''}${s.roi_pct}%)`;
  document.getElementById('hero-equity-sub').textContent = `${heroPnl} · ${s.open_positions} active position${s.open_positions === 1 ? '' : 's'}`;
  const kpis = [
    { label:'Initial Capital',  val: '$'+s.initial_capital_usd.toFixed(2),   sub: `Leverage: ${d.leverage_bounds[0]}x–${d.leverage_bounds[1]}x` },
    { label:'Current Equity',   val: '$'+s.equity_usd.toFixed(2),            sub: `Wallet: $${s.wallet_balance_usd.toFixed(2)}` },
    { label:'Net PnL / ROI',    val: `<span class="${pnlCls}">${s.net_pnl_usd>=0?'+':''}$${s.net_pnl_usd.toFixed(2)}</span>`, sub: `ROI: ${s.roi_pct>=0?'+':''}${s.roi_pct}%` },
    { label:'DD (Cur / Max)',   val: `<span class="${ddCls}">${s.current_dd_pct}% / ${s.max_dd_pct}%</span>`, sub: `Daily: ${s.daily_dd_pct}% · Halt: ${s.hard_dd_limit_pct}%` },
    { label:'Win Rate / PF',    val: `${s.win_rate_pct}%`, sub: `${s.total_trades} trades · PF ${s.profit_factor}` },
    { label:'Margin Used / Free', val: `$${s.used_margin_usd.toFixed(0)} / $${s.free_margin_usd.toFixed(0)}`, sub: `Open: ${s.open_positions} · Fees: $${s.total_fees_usd}` },
    { label:'Open Position uPnL', val: `<span class="${s.unrealized_pnl_usd >= 0 ? 'pos' : 'neg'}">${s.unrealized_pnl_usd >= 0 ? '+' : ''}$${s.unrealized_pnl_usd.toFixed(2)}</span>`, sub: 'Mark-to-market; excludes unrealized fees/funding' },
  ];
  document.getElementById('kpi-strip').innerHTML = kpis.map(k =>
    `<div class="kpi"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div><div class="kpi-sub">${k.sub}</div></div>`
  ).join('');

  // Equity + DD charts
  if (chartsAvailable && d.equity_curve && d.equity_curve.length) {
    eqSeries.setData(d.equity_curve.map(pt => ({time: pt.ts, value: pt.equity_usd})));
    ddSeries.setData(d.equity_curve.map(pt => ({time: pt.ts, value: -Math.abs(pt.drawdown_pct)})));
    document.getElementById('eq-sub').textContent = `Peak: $${s.peak_equity_usd}`;
    document.getElementById('dd-sub').textContent = `Max: ${s.max_dd_pct}% · Halt at ${s.hard_dd_limit_pct}%`;
  }

  // Learning curve
  const lc = d.learning_curve || [];
  if (chartsAvailable && lc.length) {
    cumRSeries.setData(lc.map(pt => ({time: pt.ts, value: pt.cum_r})));
    rollRSeries.setData(lc.map(pt => ({time: pt.ts, value: pt.rolling_avg_r})));
    const last = lc[lc.length - 1];
    document.getElementById('lc-sub').textContent = `Cum R: ${last.cum_r}R · Roll10 WR: ${last.rolling_win_rate_pct}%`;
  } else {
    document.getElementById('lc-sub').textContent = 'Awaiting first closed trade';
  }

  // Signal feed
  const sigs = d.recent_signals || [];
  document.getElementById('sig-count').textContent = `${sigs.length} signals`;
  document.getElementById('signal-feed').innerHTML =
    '<tr><th>Time (UTC)</th><th>Symbol</th><th>Side</th><th>Strategy / TF</th><th>Score</th><th>Status / Risk Decision</th><th>Entry Reason</th></tr>' +
    (sigs.length ? sigs.map(sig => {
      const dt = new Date((sig.ts || 0) * 1000).toISOString().slice(11,16);
      const side = (sig.side || '').toLowerCase();
      const sideBadge = side === 'long'
        ? '<span class="badge badge-long">LONG</span>'
        : '<span class="badge badge-short">SHORT</span>';
      const reason = escapeHtml(sig.rationale || sig.entry_reason || '—');
      const status = escapeHtml(sig.status || 'UNKNOWN');
      const outcome = escapeHtml(sig.reason || '');
      return `<tr>
        <td>${dt}</td>
        <td><strong>${escapeHtml(sig.symbol)}</strong></td>
        <td>${sideBadge}</td>
        <td>${escapeHtml(sig.strategy || '—')}<br><span class="muted">${escapeHtml(sig.timeframe || '')}</span></td>
        <td><span class="signal-score">${(sig.effective_score || sig.raw_score || 0).toFixed(0)}</span></td>
        <td><strong>${status}</strong>${outcome ? `<br><span class="muted">${outcome}</span>` : ''}</td>
        <td class="muted" title="${reason}">${reason.length > 80 ? reason.slice(0,80)+'…' : reason}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" class="muted">No signals yet — scanner will populate on next cycle</td></tr>');

  // Learnings
  const ls = d.learnings_summary || {};
  document.getElementById('learnings-feed').innerHTML =
    (ls.insights || []).map(i =>
      `<div class="insight ${escapeHtml(i.category)}"><strong>[${escapeHtml(i.category)}]</strong> ${escapeHtml(i.message)}</div>`
    ).join('') || '<div class="muted" style="padding:6px">No learnings yet.</div>';

  // Pattern table
  document.getElementById('pattern-tbl').innerHTML =
    '<tr><th>Pattern</th><th>Trades</th><th>WR %</th><th>Avg R</th><th>Net PnL</th></tr>' +
    ((ls.by_pattern || []).map(p =>
      `<tr><td>${escapeHtml(p.name)}</td><td>${p.trades}</td><td>${p.win_rate_pct}%</td>
       <td class="${p.avg_r>=0?'pos':'neg'}">${p.avg_r}R</td>
       <td class="${p.net_pnl_usd>=0?'pos':'neg'}">$${p.net_pnl_usd}</td></tr>`
    ).join('') || '<tr><td colspan="5" class="muted">No closed trades yet</td></tr>');

  // Learning bucket table
  document.getElementById('learn-tbl').innerHTML =
    '<tr><th>Bucket</th><th>Trades</th><th>WR</th><th>Exp R</th><th>MFE/MAE</th><th>Mult</th><th>Status</th></tr>' +
    ((d.learning_buckets || []).map(b => {
      const wr = b.total_trades ? ((b.wins/b.total_trades)*100).toFixed(0)+'%' : '0%';
      return `<tr>
        <td>${escapeHtml(b.bucket_key)}</td><td>${b.total_trades}</td><td>${wr}</td>
        <td class="${b.decayed_expectancy_r>=0?'pos':'neg'}">${b.decayed_expectancy_r}R</td>
        <td>${b.avg_mfe_r}/${b.avg_mae_r}</td><td>${b.learned_multiplier}x</td>
        <td>${b.throttled ? '<span class="neg">SHADOW</span>' : '<span class="pos">ACTIVE</span>'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" class="muted">Learning matrix populates after trades close</td></tr>');

  // Open positions
  const posRows = (d.open_positions || []);
  const totalOpenPnl = posRows.reduce((total, p) => total + Number(p.unrealized_pnl_usd || 0), 0);
  document.getElementById('position-summary').textContent =
    `${posRows.length} open · uPnL ${totalOpenPnl >= 0 ? '+' : ''}$${totalOpenPnl.toFixed(2)}`;
  document.getElementById('open-pos').innerHTML =
    '<tr><th>Symbol</th><th>Strategy · TF</th><th>Side</th><th>Qty</th><th>Lev</th><th>Entry → Mark</th><th>uPnL · R</th><th>SL</th><th>TP1 / TP2</th><th>Liq. buffer</th><th>Held</th></tr>' +
    (posRows.length ? posRows.map(p => {
      const sideBadge = p.side === 'long'
        ? '<span class="badge badge-long">LONG</span>'
        : '<span class="badge badge-short">SHORT</span>';
      const pnlClass = Number(p.unrealized_pnl_usd) >= 0 ? 'pos' : 'neg';
      const liqBuffer = p.liquidation_distance_pct === null
        ? '—'
        : `${p.liquidation_distance_pct}% <span class="muted">(${escapeHtml(p.liquidation_price)})</span>`;
      return `<tr class="position-live">
        <td><strong>${escapeHtml(p.symbol)}</strong></td>
        <td>${escapeHtml(p.strategy)}<br><span class="muted">${escapeHtml(p.timeframe)} · ${escapeHtml(p.style)}</span></td>
        <td>${sideBadge}</td>
        <td>${escapeHtml(p.contracts)}</td><td>${escapeHtml(p.leverage)}x</td>
        <td>${escapeHtml(p.entry_price)} → ${escapeHtml(p.mark_price)}</td>
        <td class="position-pnl ${pnlClass}">${Number(p.unrealized_pnl_usd) >= 0 ? '+' : ''}$${Number(p.unrealized_pnl_usd).toFixed(2)}<br>${Number(p.current_r).toFixed(2)}R</td>
        <td class="neg">${escapeHtml(p.stop_loss)}</td>
        <td><span class="muted">TP1</span> ${escapeHtml(p.take_profit_1)}<br><span class="pos">TP2</span> ${escapeHtml(p.take_profit_2)}</td>
        <td>${liqBuffer}</td><td>${escapeHtml(p.held_hours)}h${p.partial_tp_taken ? '<br><span class="pos">TP1 partial</span>' : ''}${p.trailing_active ? '<br><span class="warn">Trail active</span>' : ''}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="11" class="muted">No open positions</td></tr>');

  // Trade history
  cachedTrades = d.recent_trades || [];
  const strats = [...new Set(cachedTrades.map(t => t.strategy))];
  const syms = [...new Set(cachedTrades.map(t => t.symbol))];
  const selS = document.getElementById('flt-strat');
  const prevS = selS.value;
  selS.innerHTML = '<option value="ALL">All Strategies</option>' + strats.map(x=>`<option value="${escapeHtml(x)}">${escapeHtml(x)}</option>`).join('');
  if (strats.includes(prevS)) selS.value = prevS;
  const selSym = document.getElementById('flt-sym');
  const prevSym = selSym.value;
  selSym.innerHTML = '<option value="ALL">All Symbols</option>' + syms.map(x=>`<option value="${escapeHtml(x)}">${escapeHtml(x)}</option>`).join('');
  if (syms.includes(prevSym)) selSym.value = prevSym;
  renderTrades();

  // Universe pills — categorized CRYPTO / GOLD / SILVER
  document.getElementById('universe-pills').innerHTML = (d.allowed_universe || []).map(u => {
    const chg = u.change_24h_pct !== null ? ` ${u.change_24h_pct>=0?'▲':'▼'}${Math.abs(u.change_24h_pct)}%` : '';
    const chgCls = u.change_24h_pct >= 0 ? 'pos' : 'neg';
    const px = u.mark_price !== null ? `$${u.mark_price}` : '—';
    const safeCategory = ['GOLD','SILVER','TOP20_CRYPTO'].includes(u.category) ? u.category : 'TOP20_CRYPTO';
    const catBadge = safeCategory === 'GOLD'
      ? '<span class="badge badge-gold" style="font-size:9px;margin-bottom:2px">GOLD</span>'
      : safeCategory === 'SILVER'
        ? '<span class="badge badge-silver" style="font-size:9px;margin-bottom:2px">SILVER</span>'
        : '';
    return `<div class="asset-pill ${safeCategory}">
      ${catBadge}
      <span class="sym">${escapeHtml(u.symbol)}</span>
      <span class="px-info">${px} <span class="${chgCls}">${chg}</span></span>
    </div>`;
  }).join('');

  const strategies = d.strategies || [];
  const activeStrategies = strategies.filter(strategy => strategy.active).length;
  document.getElementById('strategy-summary').textContent =
    `${activeStrategies} active · ${strategies.length - activeStrategies} inactive`;
  document.getElementById('strategy-grid').innerHTML = strategies.length
    ? strategies.map(strategy => {
      const active = Boolean(strategy.active);
      const status = escapeHtml(strategy.status || (active ? 'ACTIVE' : 'DISABLED'));
      const frames = (strategy.timeframes || []).map(escapeHtml).join(' · ') || 'No timeframes configured';
      const overrides = strategy.symbol_timeframes || {};
      const overrideChips = Object.entries(overrides).map(([sym, tfs]) =>
        `<span class="sym-tf-chip">${escapeHtml(sym)}: ${(tfs || []).map(escapeHtml).join('/')}</span>`
      ).join('');
      const overrideHtml = overrideChips
        ? `<div class="strategy-sym-overrides">${overrideChips}</div>`
        : '';
      return `<article class="strategy-card ${active ? 'active' : 'inactive'}">
        <div class="strategy-card-top">
          <span class="strategy-name">${escapeHtml(strategy.label || strategy.name)}</span>
          <span class="strategy-status ${active ? 'active' : 'inactive'}">${status}</span>
        </div>
        <div class="strategy-timeframes">Default timeframes: ${frames}</div>
        ${overrideHtml}
      </article>`;
    }).join('')
    : '<div class="muted">No strategies configured or loaded.</div>';
  } catch (error) {
    showAlert(`Dashboard refresh failed: ${error.message}`);
    const feedStatus = document.getElementById('feed-status');
    feedStatus.className = 'feed-status unavailable';
    feedStatus.textContent = 'Dashboard data unavailable';
  } finally {
    loadInFlight = false;
  }
}

load();
setInterval(load, 10000);
</script>
</body>
</html>"""
