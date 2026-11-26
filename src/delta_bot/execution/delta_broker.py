"""Delta Exchange India Testnet / Live REST API Broker with Bracket SL/TP & Leverage Sync."""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional

from delta_bot.config import BotConfig
from delta_bot.exchange.delta_client import DeltaAPIError, DeltaRestClient
from delta_bot.execution.paper_broker import PaperBroker
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.models import ApprovedOrderPlan, Position, ProductSpec, TickerSnapshot, TradeRecord

logger = logging.getLogger(__name__)


class DeltaExchangeBroker:
    """
    Executes orders on Delta Exchange India Testnet (`cdn-ind.testnet.deltaex.org`) or Live (`api.india.delta.exchange`),
    while tracking local metadata in SQLite so RiskManager & AdaptiveLearner run identically across modes.
    """

    def __init__(
        self,
        config: BotConfig,
        trade_client: DeltaRestClient,
        store: BotStore,
        learner: AdaptiveLearner,
    ) -> None:
        self.config = config
        self.trade_client = trade_client
        self.store = store
        self.learner = learner
        # Local paper/shadow ledger mirrors open positions & manages shadow recovery trades
        self._shadow_mirror = PaperBroker(config=config, store=store, learner=learner)
        self._exchange_products_by_symbol: Dict[str, int] = {}

    def refresh_exchange_products(self) -> None:
        try:
            prods = self.trade_client.get_products(contract_types="perpetual_futures", states="live")
            self._exchange_products_by_symbol = {str(p["symbol"]): int(p["id"]) for p in prods}
        except Exception as exc:
            logger.warning("Failed refreshing trade-endpoint products: %s", exc)

    def get_account_summary(self, prices: Optional[Dict[str, float]] = None) -> Dict[str, float]:
        try:
            balances = self.trade_client.get_wallet_balances()
            usd_bal = 0.0
            for b in balances:
                if str((b.get("asset_symbol") or b.get("asset") or "")).upper() in ("USD", "USDT"):
                    usd_bal += float(b.get("available_balance") or b.get("balance") or 0.0)
            positions = self.store.load_positions(include_shadow=False)
            unrealized = sum(
                p.unrealized_pnl((prices or {}).get(p.symbol) or p.last_mark_price or p.entry_price)
                for p in positions
            )
            used_margin = sum(p.margin_used_usd for p in positions)
            return {
                "wallet_balance_usd": round(usd_bal, 4),
                "unrealized_pnl_usd": round(unrealized, 4),
                "equity_usd": round(usd_bal + unrealized, 4),
                "used_margin_usd": round(used_margin, 4),
                "free_margin_usd": round(max(0.0, usd_bal - used_margin), 4),
                "open_positions": len(positions),
            }
        except Exception as exc:
            logger.warning("Falling back to local summary after wallet fetch error: %s", exc)
            return self._shadow_mirror.get_account_summary(prices)

    def open_position(
        self,
        plan: ApprovedOrderPlan,
        spec: ProductSpec,
        ticker: Optional[TickerSnapshot] = None,
        now_ts: Optional[float] = None,
    ) -> Optional[Position]:
        if not self._exchange_products_by_symbol:
            self.refresh_exchange_products()

        sig = plan.signal
        target_product_id = self._exchange_products_by_symbol.get(sig.symbol)
        if target_product_id is None:
            logger.info(
                "Symbol %s is not listed on %s; routing as shadow paper check instead.",
                sig.symbol,
                self.config.mode,
            )
            return self._shadow_mirror.open_shadow_position(sig, spec, ticker=ticker, now_ts=now_ts)

        try:
            self.trade_client.set_order_leverage(target_product_id, plan.leverage)
            side_str = "buy" if sig.side == "long" else "sell"
            payload = {
                "product_id": target_product_id,
                "size": int(plan.contracts),
                "side": side_str,
                "order_type": "market_order",
                "bracket_stop_loss_price": str(sig.stop_loss),
                "bracket_take_profit_price": str(sig.take_profit_2),
                "bracket_stop_trigger_method": "mark_price",
            }
            resp = self.trade_client.place_order(payload)
            logger.info("Delta %s order placed: %s", self.config.mode, resp)
            # Record tracked position locally for trailing/max-hold/MFE/MAE monitoring
            return self._shadow_mirror.open_position(plan, spec, ticker=ticker, now_ts=now_ts, is_shadow=False)
        except DeltaAPIError as exc:
            logger.error("Delta order failed on %s: %s", sig.symbol, exc)
            return None

    def sync_and_manage(
        self,
        tickers: Dict[str, TickerSnapshot],
        products: Dict[str, ProductSpec],
        now_ts: Optional[float] = None,
    ) -> List[TradeRecord]:
        return self._shadow_mirror.process_market_ticks(tickers=tickers, products=products, now_ts=now_ts)
