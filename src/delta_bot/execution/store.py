"""SQLite WAL state persistence for positions, trades, equity curve, signals, and learning memory."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from delta_bot.models import Position, SignalCandidate, TradeRecord


class BotStore:
    """Thread-safe SQLite storage with WAL mode for 24/7 persistence across restarts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_ts REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS positions (
                position_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                product_id INTEGER NOT NULL,
                strategy TEXT NOT NULL,
                style TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                side TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                initial_contracts INTEGER NOT NULL,
                contract_value REAL NOT NULL,
                entry_price REAL NOT NULL,
                stop_loss REAL NOT NULL,
                initial_stop_loss REAL NOT NULL,
                take_profit_1 REAL NOT NULL,
                take_profit_2 REAL NOT NULL,
                leverage REAL NOT NULL,
                margin_used_usd REAL NOT NULL,
                liquidation_price REAL NOT NULL,
                atr_at_entry REAL NOT NULL,
                trail_trigger_r REAL NOT NULL,
                trail_atr_mult REAL NOT NULL,
                partial_tp_pct REAL NOT NULL,
                partial_tp_taken INTEGER NOT NULL,
                max_hold_hours REAL NOT NULL,
                opened_ts REAL NOT NULL,
                last_funding_ts REAL NOT NULL,
                fees_paid_usd REAL NOT NULL,
                funding_paid_usd REAL NOT NULL,
                realized_partial_pnl_usd REAL NOT NULL,
                regime TEXT NOT NULL,
                session TEXT NOT NULL,
                candle_patterns_json TEXT NOT NULL,
                indicators_json TEXT NOT NULL,
                raw_score REAL NOT NULL,
                effective_score REAL NOT NULL,
                highest_favorable_price REAL NOT NULL,
                lowest_adverse_price REAL NOT NULL,
                trailing_active INTEGER NOT NULL,
                is_shadow INTEGER NOT NULL,
                last_mark_price REAL NOT NULL,
                rationale TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS trades (
                trade_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                style TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                side TEXT NOT NULL,
                contracts INTEGER NOT NULL,
                contract_value REAL NOT NULL,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                initial_stop_loss REAL NOT NULL,
                take_profit_1 REAL NOT NULL,
                take_profit_2 REAL NOT NULL,
                leverage REAL NOT NULL,
                margin_used_usd REAL NOT NULL,
                opened_ts REAL NOT NULL,
                closed_ts REAL NOT NULL,
                exit_reason TEXT NOT NULL,
                gross_pnl_usd REAL NOT NULL,
                fees_usd REAL NOT NULL,
                funding_usd REAL NOT NULL,
                net_pnl_usd REAL NOT NULL,
                r_multiple REAL NOT NULL,
                mae_r REAL NOT NULL,
                mfe_r REAL NOT NULL,
                regime TEXT NOT NULL,
                session TEXT NOT NULL,
                candle_patterns_json TEXT NOT NULL,
                indicators_json TEXT NOT NULL,
                raw_score REAL NOT NULL,
                effective_score REAL NOT NULL,
                is_shadow INTEGER NOT NULL,
                rationale TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_trades_closed ON trades(closed_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_trades_bucket ON trades(strategy, regime, timeframe);

            CREATE TABLE IF NOT EXISTS learning_buckets (
                bucket_key TEXT PRIMARY KEY,
                strategy TEXT NOT NULL,
                regime TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                total_trades INTEGER NOT NULL,
                wins INTEGER NOT NULL,
                decayed_expectancy_r REAL NOT NULL,
                avg_mfe_r REAL NOT NULL,
                avg_mae_r REAL NOT NULL,
                learned_multiplier REAL NOT NULL,
                throttled INTEGER NOT NULL,
                shadow_trades_since_throttle INTEGER NOT NULL,
                recommended_trail_trigger_r REAL,
                updated_ts REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learning_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_ts REAL NOT NULL,
                bucket_key TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                equity_usd REAL NOT NULL,
                wallet_balance_usd REAL NOT NULL,
                unrealized_pnl_usd REAL NOT NULL,
                used_margin_usd REAL NOT NULL,
                drawdown_pct REAL NOT NULL,
                open_positions INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS signals_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                side TEXT NOT NULL,
                raw_score REAL NOT NULL,
                effective_score REAL NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webhook_events (
                event_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                received_ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_webhook_events_received ON webhook_events(received_ts);
            """
        )
        for tbl in ("positions", "trades"):
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if "rationale" not in cols:
                self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN rationale TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            return json.loads(row["value_json"])

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state(key, value_json, updated_ts)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_ts = excluded.updated_ts
                """,
                (key, json.dumps(value), time.time()),
            )
            self._conn.commit()

    def claim_webhook_event(self, event_id: str, symbol: str, now_ts: Optional[float] = None) -> bool:
        """Persistently accept an external alert ID once, preventing retried alerts from duplicating entries."""
        received_ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute(
                "DELETE FROM webhook_events WHERE received_ts < ?",
                (received_ts - 30 * 86400,),
            )
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO webhook_events(event_id, symbol, received_ts)
                VALUES (?, ?, ?)
                """,
                (event_id, symbol, received_ts),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def upsert_position(self, pos: Position) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO positions (
                    position_id, symbol, product_id, strategy, style, timeframe, side,
                    contracts, initial_contracts, contract_value, entry_price, stop_loss,
                    initial_stop_loss, take_profit_1, take_profit_2, leverage, margin_used_usd,
                    liquidation_price, atr_at_entry, trail_trigger_r, trail_atr_mult,
                    partial_tp_pct, partial_tp_taken, max_hold_hours, opened_ts, last_funding_ts,
                    fees_paid_usd, funding_paid_usd, realized_partial_pnl_usd, regime, session,
                    candle_patterns_json, indicators_json, raw_score, effective_score,
                    highest_favorable_price, lowest_adverse_price, trailing_active, is_shadow,
                    last_mark_price, rationale
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(position_id) DO UPDATE SET
                    contracts = excluded.contracts,
                    stop_loss = excluded.stop_loss,
                    margin_used_usd = excluded.margin_used_usd,
                    partial_tp_taken = excluded.partial_tp_taken,
                    last_funding_ts = excluded.last_funding_ts,
                    fees_paid_usd = excluded.fees_paid_usd,
                    funding_paid_usd = excluded.funding_paid_usd,
                    realized_partial_pnl_usd = excluded.realized_partial_pnl_usd,
                    highest_favorable_price = excluded.highest_favorable_price,
                    lowest_adverse_price = excluded.lowest_adverse_price,
                    trailing_active = excluded.trailing_active,
                    last_mark_price = excluded.last_mark_price,
                    rationale = excluded.rationale
                """,
                (
                    pos.position_id,
                    pos.symbol,
                    pos.product_id,
                    pos.strategy,
                    pos.style,
                    pos.timeframe,
                    pos.side,
                    pos.contracts,
                    pos.initial_contracts,
                    pos.contract_value,
                    pos.entry_price,
                    pos.stop_loss,
                    pos.initial_stop_loss,
                    pos.take_profit_1,
                    pos.take_profit_2,
                    pos.leverage,
                    pos.margin_used_usd,
                    pos.liquidation_price,
                    pos.atr_at_entry,
                    pos.trail_trigger_r,
                    pos.trail_atr_mult,
                    pos.partial_tp_pct,
                    int(pos.partial_tp_taken),
                    pos.max_hold_hours,
                    pos.opened_ts,
                    pos.last_funding_ts,
                    pos.fees_paid_usd,
                    pos.funding_paid_usd,
                    pos.realized_partial_pnl_usd,
                    pos.regime,
                    pos.session,
                    json.dumps(pos.candle_patterns),
                    json.dumps(pos.indicators_summary),
                    pos.raw_score,
                    pos.effective_score,
                    pos.highest_favorable_price,
                    pos.lowest_adverse_price,
                    int(pos.trailing_active),
                    int(pos.is_shadow),
                    pos.last_mark_price,
                    pos.rationale,
                ),
            )
            self._conn.commit()

    def delete_position(self, position_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM positions WHERE position_id = ?", (position_id,))
            self._conn.commit()

    def load_positions(self, include_shadow: bool = True) -> List[Position]:
        with self._lock:
            sql = "SELECT * FROM positions" + ("" if include_shadow else " WHERE is_shadow = 0")
            rows = self._conn.execute(sql).fetchall()
            out: List[Position] = []
            for r in rows:
                out.append(
                    Position(
                        position_id=r["position_id"],
                        symbol=r["symbol"],
                        product_id=int(r["product_id"]),
                        strategy=r["strategy"],
                        style=r["style"],
                        timeframe=r["timeframe"],
                        side=r["side"],
                        contracts=int(r["contracts"]),
                        initial_contracts=int(r["initial_contracts"]),
                        contract_value=float(r["contract_value"]),
                        entry_price=float(r["entry_price"]),
                        stop_loss=float(r["stop_loss"]),
                        initial_stop_loss=float(r["initial_stop_loss"]),
                        take_profit_1=float(r["take_profit_1"]),
                        take_profit_2=float(r["take_profit_2"]),
                        leverage=float(r["leverage"]),
                        margin_used_usd=float(r["margin_used_usd"]),
                        liquidation_price=float(r["liquidation_price"]),
                        atr_at_entry=float(r["atr_at_entry"]),
                        trail_trigger_r=float(r["trail_trigger_r"]),
                        trail_atr_mult=float(r["trail_atr_mult"]),
                        partial_tp_pct=float(r["partial_tp_pct"]),
                        partial_tp_taken=bool(r["partial_tp_taken"]),
                        max_hold_hours=float(r["max_hold_hours"]),
                        opened_ts=float(r["opened_ts"]),
                        last_funding_ts=float(r["last_funding_ts"]),
                        fees_paid_usd=float(r["fees_paid_usd"]),
                        funding_paid_usd=float(r["funding_paid_usd"]),
                        realized_partial_pnl_usd=float(r["realized_partial_pnl_usd"]),
                        regime=r["regime"],
                        session=r["session"],
                        candle_patterns=json.loads(r["candle_patterns_json"]),
                        indicators_summary=json.loads(r["indicators_json"]),
                        raw_score=float(r["raw_score"]),
                        effective_score=float(r["effective_score"]),
                        highest_favorable_price=float(r["highest_favorable_price"]),
                        lowest_adverse_price=float(r["lowest_adverse_price"]),
                        trailing_active=bool(r["trailing_active"]),
                        is_shadow=bool(r["is_shadow"]),
                        last_mark_price=float(r["last_mark_price"]),
                        rationale=str(r["rationale"]) if "rationale" in r.keys() else "",
                    )
                )
            return out

    def insert_trade(self, t: TradeRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trades (
                    trade_id, symbol, strategy, style, timeframe, side, contracts, contract_value,
                    entry_price, exit_price, initial_stop_loss, take_profit_1, take_profit_2,
                    leverage, margin_used_usd, opened_ts, closed_ts, exit_reason,
                    gross_pnl_usd, fees_usd, funding_usd, net_pnl_usd, r_multiple, mae_r, mfe_r,
                    regime, session, candle_patterns_json, indicators_json, raw_score,
                    effective_score, is_shadow, rationale
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    t.trade_id,
                    t.symbol,
                    t.strategy,
                    t.style,
                    t.timeframe,
                    t.side,
                    t.contracts,
                    t.contract_value,
                    t.entry_price,
                    t.exit_price,
                    t.initial_stop_loss,
                    t.take_profit_1,
                    t.take_profit_2,
                    t.leverage,
                    t.margin_used_usd,
                    t.opened_ts,
                    t.closed_ts,
                    t.exit_reason,
                    t.gross_pnl_usd,
                    t.fees_usd,
                    t.funding_usd,
                    t.net_pnl_usd,
                    t.r_multiple,
                    t.mae_r,
                    t.mfe_r,
                    t.regime,
                    t.session,
                    json.dumps(t.candle_patterns),
                    json.dumps(t.indicators_summary),
                    t.raw_score,
                    t.effective_score,
                    int(t.is_shadow),
                    t.rationale,
                ),
            )
            self._conn.commit()

    def get_recent_trades(
        self,
        limit: int = 100,
        include_shadow: bool = False,
        strategy: Optional[str] = None,
        regime: Optional[str] = None,
        timeframe: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if not include_shadow:
            clauses.append("is_shadow = 0")
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if regime:
            clauses.append("regime = ?")
            params.append(regime)
        if timeframe:
            clauses.append("timeframe = ?")
            params.append(timeframe)
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM trades {where} ORDER BY closed_ts DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def get_trades_chronological(
        self,
        limit: int = 1000,
        include_shadow: bool = False,
    ) -> List[Dict[str, Any]]:
        where = "" if include_shadow else "WHERE is_shadow = 0"
        sql = f"SELECT * FROM (SELECT * FROM trades {where} ORDER BY closed_ts DESC LIMIT ?) ORDER BY closed_ts ASC"
        with self._lock:
            rows = self._conn.execute(sql, (limit,)).fetchall()
            return [dict(r) for r in rows]

    def upsert_learning_bucket(self, row: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO learning_buckets (
                    bucket_key, strategy, regime, timeframe, total_trades, wins,
                    decayed_expectancy_r, avg_mfe_r, avg_mae_r, learned_multiplier,
                    throttled, shadow_trades_since_throttle, recommended_trail_trigger_r, updated_ts
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(bucket_key) DO UPDATE SET
                    total_trades = excluded.total_trades,
                    wins = excluded.wins,
                    decayed_expectancy_r = excluded.decayed_expectancy_r,
                    avg_mfe_r = excluded.avg_mfe_r,
                    avg_mae_r = excluded.avg_mae_r,
                    learned_multiplier = excluded.learned_multiplier,
                    throttled = excluded.throttled,
                    shadow_trades_since_throttle = excluded.shadow_trades_since_throttle,
                    recommended_trail_trigger_r = excluded.recommended_trail_trigger_r,
                    updated_ts = excluded.updated_ts
                """,
                (
                    row["bucket_key"],
                    row["strategy"],
                    row["regime"],
                    row["timeframe"],
                    row["total_trades"],
                    row["wins"],
                    row["decayed_expectancy_r"],
                    row["avg_mfe_r"],
                    row["avg_mae_r"],
                    row["learned_multiplier"],
                    int(row["throttled"]),
                    row["shadow_trades_since_throttle"],
                    row.get("recommended_trail_trigger_r"),
                    row["updated_ts"],
                ),
            )
            self._conn.commit()

    def get_learning_bucket(self, bucket_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learning_buckets WHERE bucket_key = ?", (bucket_key,)
            ).fetchone()
            return dict(row) if row else None

    def get_all_learning_buckets(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM learning_buckets ORDER BY updated_ts DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def log_learning_event(self, bucket_key: str, event_type: str, details: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO learning_events(event_ts, bucket_key, event_type, details_json) VALUES (?,?,?,?)",
                (time.time(), bucket_key, event_type, json.dumps(details)),
            )
            self._conn.commit()

    def get_learning_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM learning_events ORDER BY event_ts DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_equity_snapshot(
        self,
        ts: float,
        equity_usd: float,
        wallet_balance_usd: float,
        unrealized_pnl_usd: float,
        used_margin_usd: float,
        drawdown_pct: float,
        open_positions: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO equity_snapshots (
                    ts, equity_usd, wallet_balance_usd, unrealized_pnl_usd,
                    used_margin_usd, drawdown_pct, open_positions
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (ts, equity_usd, wallet_balance_usd, unrealized_pnl_usd, used_margin_usd, drawdown_pct, open_positions),
            )
            self._conn.commit()

    def get_equity_history(self, limit: int = 500) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM equity_snapshots ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
            return list(reversed([dict(r) for r in rows]))

    def log_signal(
        self,
        sig: SignalCandidate,
        status: str,
        reason: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO signals_log (
                    ts, symbol, strategy, timeframe, side, raw_score, effective_score,
                    status, reason, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    sig.created_ts or time.time(),
                    sig.symbol,
                    sig.strategy,
                    sig.timeframe,
                    sig.side,
                    sig.raw_score,
                    sig.effective_score,
                    status,
                    reason,
                    json.dumps(
                        {
                            "entry": sig.entry_price,
                            "sl": sig.stop_loss,
                            "tp1": sig.take_profit_1,
                            "tp2": sig.take_profit_2,
                            "regime": sig.regime,
                            "patterns": sig.candle_patterns,
                            "rationale": sig.rationale,
                        }
                    ),
                ),
            )
            self._conn.commit()

    def get_recent_signals(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signals_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
