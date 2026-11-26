"""Delta Exchange India perpetual universe registry (Top 20 Crypto + Gold tokens) & contract math."""

from __future__ import annotations

from typing import Dict, Iterable, Optional, Set
import time

from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.models import ProductSpec, TickerSnapshot


_NON_CRYPTO_TOP_TAGS = {"tradfi", "stocks", "commodities", "forex", "indices"}
_NON_CRYPTO_TAGS = {"xstock", "metal", "commodity", "equity", "etf"}
_NON_CRYPTO_DESC_KEYWORDS = ("bstocks", "xstock", "ondo token", "gold token", "silver", "etf", "stock")


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default


def is_allowed_perpetual(
    raw_product: dict,
    excluded_symbols: Optional[Set[str]] = None,
    allowed_crypto_symbols: Optional[Set[str]] = None,
    allowed_gold_symbols: Optional[Set[str]] = None,
    allowed_silver_symbols: Optional[Set[str]] = None,
    restrict_to_allowlist: bool = True,
) -> bool:
    """Return True strictly for allowed Top-20 crypto perpetuals and explicitly allowed Gold/Silver tokens."""
    if raw_product.get("contract_type") != "perpetual_futures":
        return False
    if raw_product.get("state") not in (None, "live"):
        return False

    sym = str(raw_product.get("symbol", "")).upper()
    if excluded_symbols and sym in excluded_symbols:
        return False

    metals_set = {s.upper() for s in (allowed_gold_symbols or set())} | {
        s.upper() for s in (allowed_silver_symbols or set())
    }
    if sym in metals_set:
        return True

    crypto_set = {s.upper() for s in (allowed_crypto_symbols or set())}
    if restrict_to_allowlist and crypto_set:
        if sym not in crypto_set:
            return False

    specs = raw_product.get("product_specs") or {}
    top_tag = str(specs.get("top_tag") or "").lower()
    if top_tag in _NON_CRYPTO_TOP_TAGS:
        return False

    tags = {str(t).lower() for t in (specs.get("tags") or [])}
    if tags & _NON_CRYPTO_TAGS:
        return False

    desc = str(raw_product.get("description") or "").lower()
    if any(k in desc for k in _NON_CRYPTO_DESC_KEYWORDS):
        return False

    return True


# Backward-compatible helper alias
def is_crypto_perpetual(raw_product: dict, excluded_symbols: Optional[Set[str]] = None) -> bool:
    return is_allowed_perpetual(
        raw_product,
        excluded_symbols=excluded_symbols,
        restrict_to_allowlist=False,
    )


def parse_product_spec(raw: dict) -> ProductSpec:
    specs = raw.get("product_specs") or {}
    return ProductSpec(
        product_id=int(raw["id"]),
        symbol=str(raw["symbol"]),
        description=str(raw.get("description") or ""),
        contract_type=str(raw.get("contract_type") or "perpetual_futures"),
        contract_value=_safe_float(raw.get("contract_value"), 1.0),
        tick_size=_safe_float(raw.get("tick_size"), 0.01),
        maker_fee_rate=_safe_float(raw.get("maker_commission_rate"), 0.0002),
        taker_fee_rate=_safe_float(raw.get("taker_commission_rate"), 0.0005),
        initial_margin_pct=_safe_float(raw.get("initial_margin"), 1.0),
        maintenance_margin_pct=_safe_float(raw.get("maintenance_margin"), 0.5),
        max_exchange_leverage=_safe_float(raw.get("default_leverage"), 20.0),
        settling_asset=str((raw.get("settling_asset") or {}).get("symbol") or "USD"),
        tags=[str(t) for t in (specs.get("tags") or [])],
        funding_interval_sec=int(specs.get("rate_exchange_interval") or 28800),
    )


def parse_ticker_snapshot(raw: dict, now_ts: Optional[float] = None) -> TickerSnapshot:
    quotes = raw.get("quotes") or {}
    mark = _safe_float(raw.get("mark_price") or raw.get("close"))
    spot = _safe_float(raw.get("spot_price"), mark)
    best_bid = _safe_float(quotes.get("best_bid"), mark)
    best_ask = _safe_float(quotes.get("best_ask"), mark)
    open_px = _safe_float(raw.get("open"), mark)
    change_pct = ((mark - open_px) / open_px * 100.0) if open_px > 0 else 0.0

    return TickerSnapshot(
        symbol=str(raw.get("symbol")),
        product_id=int(raw.get("product_id") or 0),
        mark_price=mark,
        spot_price=spot,
        best_bid=best_bid,
        best_ask=best_ask,
        volume_contracts=_safe_float(raw.get("volume")),
        turnover_usd=_safe_float(raw.get("turnover_usd")),
        oi_usd=_safe_float(raw.get("oi_value_usd")),
        funding_rate_pct=_safe_float(raw.get("funding_rate")),
        price_change_24h_pct=change_pct,
        timestamp=now_ts if now_ts is not None else time.time(),
    )


class DeltaUniverse:
    """Maintains Delta Exchange India allowed perpetual products (Top 20 Crypto + Gold) and live tickers."""

    def __init__(
        self,
        client: DeltaRestClient,
        crypto_only: bool = True,
        excluded_symbols: Optional[Iterable[str]] = None,
        allowed_crypto_symbols: Optional[Iterable[str]] = None,
        allowed_gold_symbols: Optional[Iterable[str]] = None,
        allowed_silver_symbols: Optional[Iterable[str]] = None,
        restrict_to_allowlist: bool = True,
        refresh_ttl_seconds: int = 900,
    ) -> None:
        self.client = client
        self.crypto_only = crypto_only
        self.excluded_symbols = {s.upper() for s in (excluded_symbols or [])}
        self.allowed_crypto_symbols = {s.upper() for s in (allowed_crypto_symbols or [])}
        self.allowed_gold_symbols = {s.upper() for s in (allowed_gold_symbols or [])}
        self.allowed_silver_symbols = {s.upper() for s in (allowed_silver_symbols or [])}
        self.restrict_to_allowlist = restrict_to_allowlist
        self.refresh_ttl_seconds = refresh_ttl_seconds
        self.products: Dict[str, ProductSpec] = {}
        self._last_refresh_ts: float = 0.0

    def refresh_products(self, force: bool = False) -> Dict[str, ProductSpec]:
        now = time.time()
        if not force and self.products and (now - self._last_refresh_ts) < self.refresh_ttl_seconds:
            return self.products

        raw_list = self.client.get_products(contract_types="perpetual_futures", states="live")
        parsed: Dict[str, ProductSpec] = {}
        for item in raw_list:
            if self.crypto_only and not is_allowed_perpetual(
                item,
                excluded_symbols=self.excluded_symbols,
                allowed_crypto_symbols=self.allowed_crypto_symbols,
                allowed_gold_symbols=self.allowed_gold_symbols,
                allowed_silver_symbols=self.allowed_silver_symbols,
                restrict_to_allowlist=self.restrict_to_allowlist,
            ):
                continue
            spec = parse_product_spec(item)
            parsed[spec.symbol] = spec

        self.products = parsed
        self._last_refresh_ts = now
        return self.products

    def fetch_crypto_tickers(self) -> Dict[str, TickerSnapshot]:
        self.refresh_products()
        raw_tickers = self.client.get_tickers(contract_types="perpetual_futures")
        now = time.time()
        out: Dict[str, TickerSnapshot] = {}
        for t in raw_tickers:
            sym = str(t.get("symbol") or "")
            if sym in self.products:
                snap = parse_ticker_snapshot(t, now_ts=now)
                if snap.mark_price > 0:
                    out[sym] = snap
        return out

    def get_spec(self, symbol: str) -> Optional[ProductSpec]:
        if symbol not in self.products:
            self.refresh_products()
        return self.products.get(symbol)
