"""24/7 Autonomous Cloud Trading Bot Engine orchestrating Scanner, Risk, Execution & Learning."""

from __future__ import annotations

from collections import deque
import logging
import threading
import time
from typing import Deque, Dict, List, Optional

from delta_bot.config import BotConfig
from delta_bot.exchange.delta_client import DeltaRestClient, DeltaWebSocketFeed
from delta_bot.exchange.universe import DeltaUniverse, parse_ticker_snapshot
from delta_bot.execution.delta_broker import DeltaExchangeBroker
from delta_bot.execution.paper_broker import PaperBroker
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import SignalCandidate, TickerSnapshot
from delta_bot.risk.risk_manager import RiskManager
from delta_bot.scanner.market_scanner import MarketScanner

logger = logging.getLogger(__name__)


class TradingBotEngine:
    """
    Continuous 24/7 bot engine:
    - Refreshes live Delta Exchange India crypto perpetual universe
    - Runs 2-stage MarketScanner across all crypto perpetuals
    - Evaluates dynamic 5x-20x RiskManager + Drawdown circuit breakers
    - Routes executions to PaperBroker (live feed + real specs) or DeltaExchangeBroker (Testnet/Live)
    - Supports external TradingView webhook signals queued through the same risk & learning pipeline
    """

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.store = BotStore(config.db_path)
        self.learner = AdaptiveLearner(self.store, config.learning)
        self.risk = RiskManager(config, self.store)

        # Public market data always sourced from Delta India Production for full 190+ asset accuracy
        self.market_client = DeltaRestClient(base_url=config.prod_rest_url)
        self.universe = DeltaUniverse(
            client=self.market_client,
            crypto_only=config.scanner.crypto_only,
            excluded_symbols=config.scanner.excluded_symbols,
            allowed_crypto_symbols=config.scanner.allowed_crypto_symbols,
            allowed_gold_symbols=config.scanner.allowed_gold_symbols,
            allowed_silver_symbols=config.scanner.allowed_silver_symbols,
            restrict_to_allowlist=config.scanner.restrict_to_allowlist,
        )
        self.scanner = MarketScanner(
            client=self.market_client,
            universe=self.universe,
            config=config,
            learner=self.learner,
        )

        if config.mode == "paper":
            self.broker = PaperBroker(config, self.store, self.learner)
            self.trade_client = None
        else:
            api_key, api_secret = config.active_credentials
            self.trade_client = DeltaRestClient(
                base_url=config.active_rest_url,
                api_key=api_key,
                api_secret=api_secret,
            )
            self.broker = DeltaExchangeBroker(config, self.trade_client, self.store, self.learner)

        self.external_queue: Deque[SignalCandidate] = deque(maxlen=50)
        self.latest_tickers: Dict[str, TickerSnapshot] = {}
        self.last_scan_ts: float = 0.0
        self.last_cycle_summary: Dict[str, object] = {}
        self.paused: bool = bool(self.store.get_kv("bot_paused", False))
        self.ws_feed = DeltaWebSocketFeed(ws_url=config.prod_ws_url)
        self._trade_lock = threading.RLock()
        self._ws_restart_lock = threading.Lock()
        self._last_ws_eval_ts: Dict[str, float] = {}
        self._logged_signal_keys: Deque[tuple] = deque(maxlen=1000)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _log_signal_once(self, sig: SignalCandidate, status: str, reason: str) -> None:
        key = (sig.symbol, sig.strategy, sig.timeframe, sig.side, int(sig.created_ts), status)
        if status == "REJECTED" and key in self._logged_signal_keys:
            return
        self._logged_signal_keys.append(key)
        self.store.log_signal(sig, status, reason)

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self.store.set_kv("bot_paused", paused)

    def reconnect_market_feed(self) -> None:
        """Restart the Delta ticker stream without changing bot pause state."""
        with self._ws_restart_lock:
            symbols = list(self.universe.products)
            if not symbols:
                symbols = list(self.universe.refresh_products())
            self.ws_feed.stop_background()
            self.ws_feed.start_background(symbols, on_update=self._on_ws_ticker)

    def submit_external_signal(self, sig: SignalCandidate) -> None:
        sig = self.learner.apply_learning(sig)
        self.external_queue.append(sig)

    def run_once(self) -> Dict[str, object]:
        """Execute one complete scan -> risk -> trade -> monitor -> snapshot cycle."""
        now_ts = time.time()
        tickers = self.universe.fetch_crypto_tickers()
        self.latest_tickers = tickers
        prices = {sym: snap.mark_price for sym, snap in tickers.items()}

        # 1. Monitor open positions first (SL/TP/Trailing/Funding/Timeout)
        with self._trade_lock:
            if isinstance(self.broker, PaperBroker):
                closed = self.broker.process_market_ticks(tickers, self.universe.products, now_ts=now_ts)
            else:
                closed = self.broker.sync_and_manage(tickers, self.universe.products, now_ts=now_ts)

            acct = self.broker.get_account_summary(prices)
            _, total_dd_pct, daily_dd_pct = self.risk.update_equity_anchors(acct["equity_usd"], now_ts)

            # 2. Scan for new setups if not paused
            scanned_signals: List[SignalCandidate] = []
            opened_count = 0
            if not self.paused:
                scanned_signals, tickers = self.scanner.scan(tickers=tickers)
                while self.external_queue:
                    scanned_signals.insert(0, self.external_queue.popleft())

                for sig in scanned_signals:
                    spec = self.universe.get_spec(sig.symbol)
                    if spec is None:
                        continue
                    tick = tickers.get(sig.symbol)
                    if tick and tick.mark_price > 0:
                        sig.entry_price = tick.mark_price

                    if sig.shadow_only:
                        if isinstance(self.broker, PaperBroker):
                            self.broker.open_shadow_position(sig, spec, ticker=tick, now_ts=now_ts)
                        self._log_signal_once(sig, "SHADOW_ONLY", "Bucket throttled; testing shadow recovery")
                        continue

                    open_positions = self.store.load_positions(include_shadow=False)
                    decision = self.risk.evaluate_candidate(
                        signal=sig,
                        spec=spec,
                        current_equity=acct["equity_usd"],
                        open_positions=open_positions,
                        now_ts=now_ts,
                    )
                    if not decision.approved or decision.plan is None:
                        self._log_signal_once(sig, "REJECTED", decision.reason)
                        skip_counterfactual = decision.reason.startswith("Position already open") or decision.reason.startswith(
                            "Stop-loss and take-profit levels are invalid"
                        )
                        if not skip_counterfactual and isinstance(self.broker, PaperBroker):
                            shadow_keys = {
                                (p.symbol, p.strategy, p.side)
                                for p in self.store.load_positions(include_shadow=True)
                                if p.is_shadow
                            }
                            if (sig.symbol, sig.strategy, sig.side) not in shadow_keys:
                                sig.indicators_summary = {
                                    **sig.indicators_summary,
                                    "shadow_source": "risk_rejected",
                                    "counterfactual_rejection_reason": decision.reason,
                                }
                                self.broker.open_shadow_position(sig, spec, ticker=tick, now_ts=now_ts)
                        continue

                    if isinstance(self.broker, PaperBroker):
                        self.broker.open_position(decision.plan, spec, ticker=tick, now_ts=now_ts, is_shadow=False)
                    else:
                        self.broker.open_position(decision.plan, spec, ticker=tick, now_ts=now_ts)
                    self._log_signal_once(
                        sig,
                        "EXECUTED",
                        f"Opened {decision.plan.contracts} contracts @ {decision.plan.leverage}x",
                    )
                    opened_count += 1
                    acct = self.broker.get_account_summary(prices)

            self.store.record_equity_snapshot(
                ts=now_ts,
                equity_usd=acct["equity_usd"],
                wallet_balance_usd=acct["wallet_balance_usd"],
                unrealized_pnl_usd=acct["unrealized_pnl_usd"],
                used_margin_usd=acct["used_margin_usd"],
                drawdown_pct=round(total_dd_pct, 3),
                open_positions=int(acct["open_positions"]),
            )
            self.last_scan_ts = now_ts
            self.last_cycle_summary = {
                "ts": now_ts,
                "mode": self.config.mode,
                "paused": self.paused,
                "crypto_perpetuals": len(self.universe.products),
                "signals_found": len(scanned_signals),
                "opened": opened_count,
                "closed": len(closed),
                "equity_usd": acct["equity_usd"],
                "total_dd_pct": round(total_dd_pct, 2),
                "daily_dd_pct": round(daily_dd_pct, 2),
                "ws_connected": self.ws_feed.connected,
            }
        return self.last_cycle_summary

    def _on_ws_ticker(self, sym: str, msg: dict) -> None:
        """Update in-memory ticker cache from WebSocket push and evaluate open positions in real time."""
        now_ts = time.time()
        snap = parse_ticker_snapshot(msg, now_ts=now_ts)
        if snap.mark_price <= 0:
            return
        prev = self.latest_tickers.get(sym)
        if prev is not None:
            snap = TickerSnapshot(
                symbol=sym,
                product_id=snap.product_id or prev.product_id,
                mark_price=snap.mark_price,
                spot_price=snap.spot_price if snap.spot_price > 0 else prev.spot_price,
                best_bid=snap.best_bid if snap.best_bid > 0 else prev.best_bid,
                best_ask=snap.best_ask if snap.best_ask > 0 else prev.best_ask,
                volume_contracts=snap.volume_contracts or prev.volume_contracts,
                turnover_usd=snap.turnover_usd or prev.turnover_usd,
                oi_usd=snap.oi_usd or prev.oi_usd,
                funding_rate_pct=snap.funding_rate_pct if "funding_rate" in msg else prev.funding_rate_pct,
                price_change_24h_pct=snap.price_change_24h_pct if "open" in msg else prev.price_change_24h_pct,
                timestamp=now_ts,
            )
        self.latest_tickers[sym] = snap

        if not isinstance(self.broker, PaperBroker):
            return
        if now_ts - self._last_ws_eval_ts.get(sym, 0.0) < 0.5:
            return
        self._last_ws_eval_ts[sym] = now_ts
        with self._trade_lock:
            open_for_sym = [p for p in self.broker.get_open_positions(include_shadow=True) if p.symbol == sym]
            if open_for_sym:
                self.broker.process_market_ticks({sym: snap}, self.universe.products, now_ts=now_ts)

    def _tick_open_positions(self) -> None:
        """Fast 10s check for active open positions; uses live WS cache when fresh, REST otherwise."""
        with self._trade_lock:
            open_pos = self.store.load_positions(include_shadow=True)
            if not open_pos:
                return
            try:
                now_ts = time.time()
                ws_fresh = self.ws_feed.connected and (now_ts - self.ws_feed.last_message_ts) < 15.0
                tickers = self.latest_tickers if ws_fresh else self.universe.fetch_crypto_tickers()
                if not ws_fresh:
                    self.latest_tickers = tickers
                if isinstance(self.broker, PaperBroker):
                    self.broker.process_market_ticks(tickers, self.universe.products, now_ts=now_ts)
                else:
                    self.broker.sync_and_manage(tickers, self.universe.products, now_ts=now_ts)
            except Exception as exc:
                logger.warning("Fast position tick monitor error: %s", exc)

    def _run_loop(self) -> None:
        logger.info("Starting 24/7 TradingBotEngine in mode=%s", self.config.mode)
        scan_interval = max(15, self.config.scanner.scan_interval_seconds)
        next_scan = 0.0
        while not self._stop_event.is_set():
            now = time.time()
            try:
                if now >= next_scan:
                    self.run_once()
                    next_scan = now + scan_interval
                else:
                    self._tick_open_positions()
            except Exception as exc:
                logger.exception("Error in 24/7 bot loop: %s", exc)
            self._stop_event.wait(timeout=10.0)

    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if not self.universe.products:
            try:
                self.universe.refresh_products()
            except Exception as exc:
                logger.warning("Initial universe refresh failed before WS start: %s", exc)
        if self.universe.products:
            self.ws_feed.start_background(
                list(self.universe.products.keys()),
                on_update=self._on_ws_ticker,
            )
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="delta-bot-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.ws_feed.stop_background()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.store.close()
