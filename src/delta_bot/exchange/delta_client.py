"""Delta Exchange India REST v2 & WebSocket market data client."""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import hmac
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlencode

import numpy as np
import requests
import websockets

from delta_bot.models import CandleSeries

logger = logging.getLogger(__name__)

RESOLUTION_SECONDS: Dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "12h": 43200,
    "1d": 86400,
}


class DeltaAPIError(RuntimeError):
    """Raised when Delta Exchange India returns an API error."""


class DeltaRestClient:
    """Resilient Delta Exchange India REST API v2 client supporting public, testnet, and live endpoints."""

    def __init__(
        self,
        base_url: str = "https://api.india.delta.exchange",
        api_key: str = "",
        api_secret: str = "",
        timeout: int = 15,
        max_retries: int = 4,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "DeltaCryptoBot/1.0",
            }
        )

    def _sign_headers(self, method: str, path: str, query_string: str, body_str: str) -> Dict[str, str]:
        if not self.api_key or not self.api_secret:
            raise DeltaAPIError("Authenticated endpoint called without API key/secret configured.")
        timestamp = str(int(time.time()))
        sig_data = f"{method}{timestamp}{path}{query_string}{body_str}"
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            sig_data.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "api-key": self.api_key,
            "timestamp": timestamp,
            "signature": signature,
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        auth: bool = False,
    ) -> Any:
        method = method.upper()
        query_string = f"?{urlencode(params)}" if params else ""
        body_str = json.dumps(json_body, separators=(",", ":")) if json_body is not None else ""
        url = f"{self.base_url}{path}{query_string}"

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries):
            headers: Dict[str, str] = {}
            if auth:
                headers = self._sign_headers(method, path, query_string, body_str)
            elif json_body is not None:
                headers = {"Content-Type": "application/json"}
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    data=body_str if body_str else None,
                    headers=headers,
                    timeout=self.timeout,
                )
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise DeltaAPIError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                payload = resp.json()
                if not payload.get("success", True) or "error" in payload and payload["error"]:
                    raise DeltaAPIError(f"Delta API error on {path}: {payload.get('error')}")
                return payload.get("result", payload)
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries - 1:
                    time.sleep(0.5 * (2**attempt))
        raise DeltaAPIError(f"Delta request failed after {self.max_retries} attempts ({url}): {last_err}")

    # --- Public Market Endpoints ---
    def get_products(
        self,
        contract_types: str = "perpetual_futures",
        states: str = "live",
    ) -> List[Dict[str, Any]]:
        return self.request(
            "GET",
            "/v2/products",
            params={"contract_types": contract_types, "states": states},
            auth=False,
        )

    def get_tickers(self, contract_types: str = "perpetual_futures") -> List[Dict[str, Any]]:
        return self.request(
            "GET",
            "/v2/tickers",
            params={"contract_types": contract_types},
            auth=False,
        )

    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        return self.request("GET", f"/v2/tickers/{symbol}", auth=False)

    def get_orderbook(self, symbol: str) -> Dict[str, Any]:
        return self.request("GET", f"/v2/l2orderbook/{symbol}", auth=False)

    def get_candles(
        self,
        symbol: str,
        resolution: str,
        bars: int = 260,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
    ) -> CandleSeries:
        if resolution not in RESOLUTION_SECONDS:
            raise ValueError(f"Unsupported resolution '{resolution}'. Supported: {sorted(RESOLUTION_SECONDS)}")
        sec = RESOLUTION_SECONDS[resolution]
        now_s = int(time.time())
        end_s = end_ts if end_ts is not None else ((now_s // sec) * sec + sec)
        start_s = start_ts if start_ts is not None else (end_s - bars * sec)

        chunk_span = sec * 2000
        rows_by_ts: Dict[int, Dict[str, float]] = {}
        cur = start_s
        while cur < end_s:
            nxt = min(cur + chunk_span, end_s)
            chunk = self.request(
                "GET",
                "/v2/history/candles",
                params={"symbol": symbol, "resolution": resolution, "start": cur, "end": nxt},
                auth=False,
            )
            for r in chunk or []:
                t = int(r["time"])
                rows_by_ts[t] = {
                    "o": float(r["open"]),
                    "h": float(r["high"]),
                    "l": float(r["low"]),
                    "c": float(r["close"]),
                    "v": float(r.get("volume") or 0.0),
                }
            cur = nxt

        if not rows_by_ts:
            return CandleSeries(
                symbol=symbol,
                timeframe=resolution,
                timestamps=np.array([], dtype=np.float64),
                opens=np.array([], dtype=np.float64),
                highs=np.array([], dtype=np.float64),
                lows=np.array([], dtype=np.float64),
                closes=np.array([], dtype=np.float64),
                volumes=np.array([], dtype=np.float64),
            )

        sorted_ts = sorted(rows_by_ts.keys())
        return CandleSeries(
            symbol=symbol,
            timeframe=resolution,
            timestamps=np.array(sorted_ts, dtype=np.float64),
            opens=np.array([rows_by_ts[t]["o"] for t in sorted_ts], dtype=np.float64),
            highs=np.array([rows_by_ts[t]["h"] for t in sorted_ts], dtype=np.float64),
            lows=np.array([rows_by_ts[t]["l"] for t in sorted_ts], dtype=np.float64),
            closes=np.array([rows_by_ts[t]["c"] for t in sorted_ts], dtype=np.float64),
            volumes=np.array([rows_by_ts[t]["v"] for t in sorted_ts], dtype=np.float64),
        )

    # --- Authenticated Account & Order Endpoints (Testnet / Live) ---
    def get_wallet_balances(self) -> List[Dict[str, Any]]:
        return self.request("GET", "/v2/wallet/balances", auth=True)

    def get_positions(self, product_id: Optional[int] = None) -> List[Dict[str, Any]]:
        params = {"product_id": product_id} if product_id is not None else None
        return self.request("GET", "/v2/positions/margined", params=params, auth=True)

    def get_open_orders(self, product_id: Optional[int] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"state": "open"}
        if product_id is not None:
            params["product_id"] = product_id
        return self.request("GET", "/v2/orders", params=params, auth=True)

    def set_order_leverage(self, product_id: int, leverage: float) -> Any:
        lev_int = str(int(round(leverage)))
        return self.request(
            "POST",
            f"/v2/products/{product_id}/orders/leverage",
            json_body={"leverage": lev_int},
            auth=True,
        )

    def place_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/v2/orders", json_body=payload, auth=True)

    def edit_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("PUT", "/v2/orders", json_body=payload, auth=True)

    def cancel_order(self, order_id: int, product_id: int) -> Any:
        return self.request(
            "DELETE",
            "/v2/orders",
            json_body={"id": order_id, "product_id": product_id},
            auth=True,
        )


class DeltaWebSocketFeed:
    """Async WebSocket ticker & mark-price cache with automatic reconnect and daemon thread runner."""

    def __init__(self, ws_url: str = "wss://socket.india.delta.exchange") -> None:
        self.ws_url = ws_url
        self.latest_prices: Dict[str, float] = {}
        self.latest_tickers: Dict[str, Dict[str, Any]] = {}
        self.connected: bool = False
        self.ready_state: str = "CLOSED"
        self.last_message_ts: float = 0.0
        self.last_error: str = ""
        self.last_close_code: Optional[int] = None
        self.retry_count: int = 0
        self.system_status: Optional[Dict[str, Any]] = None
        self.connection_events: deque[Dict[str, Any]] = deque(maxlen=50)
        self._stop_requested: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def stop(self) -> None:
        self._stop_requested = True
        self.ready_state = "CLOSING"
        if self._loop is not None and self._stop_event is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except RuntimeError:
                pass

    def start_background(
        self,
        symbols: Iterable[str],
        on_update: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        sym_list = list(symbols)
        if not sym_list:
            return
        previous_thread = self._thread if self._thread and self._thread.is_alive() else None
        if previous_thread and not self._stop_requested:
            return
        self._stop_requested = False

        def _runner() -> None:
            if previous_thread:
                previous_thread.join()
            asyncio.run(self.stream_tickers(sym_list, on_update=on_update))

        self._thread = threading.Thread(target=_runner, name="delta-ws-feed", daemon=True)
        self._thread.start()

    def stop_background(self, timeout: float = 3.0) -> None:
        self.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    async def stream_tickers(
        self,
        symbols: Iterable[str],
        on_update: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        sym_list = list(symbols)
        if not sym_list:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        if self._stop_requested:
            self._stop_event.set()

        backoff = 1.0
        while not self._stop_requested and not self._stop_event.is_set():
            self.ready_state = "CONNECTING"
            try:
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=10) as ws:
                    self.connected = True
                    self.ready_state = "OPEN"
                    backoff = 1.0
                    self.connection_events.append({"ts": time.time(), "event": "connected"})
                    sub_msg = {
                        "type": "subscribe",
                        "payload": {
                            "channels": [
                                {"name": "v2/ticker", "symbols": sym_list},
                            ]
                        },
                    }
                    await ws.send(json.dumps(sub_msg))
                    while not self._stop_requested and not self._stop_event.is_set():
                        receive_task = asyncio.create_task(ws.recv())
                        stop_task = asyncio.create_task(self._stop_event.wait())
                        done, pending = await asyncio.wait(
                            {receive_task, stop_task},
                            timeout=35.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for task in pending:
                            task.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if stop_task in done and stop_task.result():
                            break
                        if receive_task not in done:
                            raise asyncio.TimeoutError("No market feed heartbeat received for 35 seconds")
                        raw = receive_task.result()
                        msg = json.loads(raw)
                        self.last_message_ts = time.time()
                        detail = msg.get("payload") or msg.get("data") or {}
                        if not isinstance(detail, dict):
                            detail = {}
                        status = str(
                            msg.get("status") or detail.get("status") or
                            msg.get("type") or detail.get("type") or
                            msg.get("event") or detail.get("event") or ""
                        ).lower()
                        if status in {"maintenance_scheduled", "maintenance_started", "api_fallback"}:
                            self.system_status = {
                                "status": status,
                                "message": str(
                                    msg.get("message") or msg.get("description") or
                                    detail.get("message") or detail.get("description") or ""
                                ),
                                "ts": self.last_message_ts,
                            }
                        sym = msg.get("symbol")
                        if sym and ("mark_price" in msg or "close" in msg):
                            price = float(msg.get("mark_price") or msg.get("close") or 0.0)
                            if price > 0:
                                self.latest_prices[sym] = price
                            self.latest_tickers[sym] = msg
                            if on_update:
                                on_update(sym, msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                if self._stop_requested or self._stop_event.is_set():
                    break
                self.retry_count += 1
                self.last_error = str(exc)
                close_code = getattr(exc, "code", None)
                if close_code is not None:
                    self.last_close_code = int(close_code)
                self.connection_events.append(
                    {
                        "ts": time.time(),
                        "event": "disconnected",
                        "error": self.last_error[:240],
                        "close_code": self.last_close_code,
                        "retry": self.retry_count,
                    }
                )
                logger.warning("WebSocket stream interrupted (%s); reconnecting in %.1fs", exc, backoff)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)
            finally:
                self.connected = False
                self.ready_state = "CLOSED"
