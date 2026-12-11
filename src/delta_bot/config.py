"""Configuration loader combining defaults, JSON config file, and environment overrides."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field


DEFAULT_TOP20_CRYPTO = [
    "BTCUSD",
    "ETHUSD",
    "XRPUSD",
    "BNBUSD",
    "SOLUSD",
    "TRXUSD",
    "DOGEUSD",
    "ADAUSD",
    "BCHUSD",
    "LINKUSD",
    "AVAXUSD",
    "SUIUSD",
    "LTCUSD",
    "DOTUSD",
    "HBARUSD",
    "1000SHIBUSD",
    "UNIUSD",
    "AAVEUSD",
    "NEARUSD",
    "HYPEUSD",
]

DEFAULT_GOLD_TOKENS = ["XAUTUSD", "PAXGUSD"]
DEFAULT_SILVER_TOKENS = ["SLVONUSD", "SILVERUSD"]


class ScannerConfig(BaseModel):
    scan_interval_seconds: int = 60
    min_24h_turnover_usd: float = 250_000.0
    max_universe_candidates: int = 24
    crypto_only: bool = True
    restrict_to_allowlist: bool = True
    allowed_crypto_symbols: List[str] = Field(default_factory=lambda: list(DEFAULT_TOP20_CRYPTO))
    allowed_gold_symbols: List[str] = Field(default_factory=lambda: list(DEFAULT_GOLD_TOKENS))
    allowed_silver_symbols: List[str] = Field(default_factory=lambda: list(DEFAULT_SILVER_TOKENS))
    excluded_symbols: List[str] = Field(default_factory=list)
    pinned_symbols: List[str] = Field(
        default_factory=lambda: ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "XAUTUSD", "PAXGUSD", "SLVONUSD"]
    )
    min_signal_score: float = 58.0
    candle_lookback_bars: int = 260
    blocked_sessions: List[str] = Field(default_factory=lambda: ["asia"])
    high_chop_sessions: List[str] = Field(default_factory=lambda: ["london_ny_overlap"])
    high_chop_min_score: float = 68.0


class RiskConfig(BaseModel):
    risk_per_trade_pct: float = 1.25
    max_open_positions: int = 6
    max_same_direction_positions: int = 3
    exclude_risk_free_from_caps: bool = True
    max_margin_utilization_pct: float = 65.0
    max_single_position_margin_pct: float = 20.0
    daily_loss_limit_pct: float = 4.5
    soft_drawdown_pct: float = 8.0
    hard_drawdown_pct: float = 15.0
    min_liq_buffer_mult: float = 1.5
    max_fee_to_risk_ratio: float = 0.14
    consecutive_loss_cooldown_bars: int = 3
    symbol_cooldown_minutes: int = 30
    early_risk_cut_trigger_r: float = 0.65
    early_risk_cut_sl_r: float = -0.35
    breakeven_trigger_r: float = 1.0
    tight_trail_trigger_r: float = 1.8
    tight_trail_atr_mult: float = 1.35


class StrategyParams(BaseModel):
    enabled: bool = True
    timeframes: List[str] = Field(default_factory=lambda: ["15m"])
    symbol_timeframes: Dict[str, List[str]] = Field(default_factory=dict)
    only_symbol_timeframes: bool = False
    max_hold_hours: float = 24.0
    timeframe_max_hold_hours: Dict[str, float] = Field(
        default_factory=lambda: {"1m": 3.0, "5m": 8.0, "15m": 20.0, "1h": 48.0, "4h": 72.0}
    )
    partial_tp_r: float = 1.2
    partial_tp_pct: float = 0.4
    trail_trigger_r: float = 1.0
    trail_atr_mult: float = 1.5
    use_session_filter: bool = False

    def timeframes_for(self, symbol: str) -> List[str]:
        if self.only_symbol_timeframes:
            return list(self.symbol_timeframes.get(symbol.upper(), []))
        return list(self.symbol_timeframes.get(symbol.upper(), self.timeframes))

    def max_hold_for(self, timeframe: str) -> float:
        tf_cap = self.timeframe_max_hold_hours.get(timeframe)
        return min(self.max_hold_hours, tf_cap) if tf_cap is not None else self.max_hold_hours


class LearningConfig(BaseModel):
    enabled: bool = True
    min_trades_for_adaptation: int = 8
    decay_half_life_trades: int = 20
    min_score_multiplier: float = 0.55
    max_score_multiplier: float = 1.40
    throttle_expectancy_threshold_r: float = -0.25
    throttle_min_trades: int = 12
    shadow_recovery_trades: int = 4


class BotConfig(BaseModel):
    mode: Literal["paper", "testnet", "live"] = "paper"
    initial_capital_usd: float = 1000.0
    min_leverage: float = 5.0
    max_leverage: float = 20.0
    default_leverage: float = 10.0
    fee_gst_multiplier: float = 1.18
    slippage_ticks: int = 1
    db_path: str = "data/delta_bot.db"
    prod_rest_url: str = "https://api.india.delta.exchange"
    prod_ws_url: str = "wss://socket.india.delta.exchange"
    testnet_rest_url: str = "https://cdn-ind.testnet.deltaex.org"
    testnet_ws_url: str = "wss://socket-ind.testnet.deltaex.org"
    testnet_api_key: str = ""
    testnet_api_secret: str = ""
    live_api_key: str = ""
    live_api_secret: str = ""
    confirm_live_trading: bool = False
    tv_webhook_secret: str = ""
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 8080
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    strategies: Dict[str, StrategyParams] = Field(default_factory=dict)
    learning: LearningConfig = Field(default_factory=LearningConfig)

    @property
    def active_rest_url(self) -> str:
        return self.testnet_rest_url if self.mode == "testnet" else self.prod_rest_url

    @property
    def active_ws_url(self) -> str:
        return self.testnet_ws_url if self.mode == "testnet" else self.prod_ws_url

    @property
    def active_credentials(self) -> tuple[str, str]:
        if self.mode == "testnet":
            return self.testnet_api_key, self.testnet_api_secret
        if self.mode == "live":
            return self.live_api_key, self.live_api_secret
        return "", ""


def load_config(config_path: Optional[str | Path] = None) -> BotConfig:
    """Load BotConfig from JSON file and apply environment variable overrides."""
    raw: dict = {}
    if config_path is None:
        default_candidate = Path(__file__).resolve().parents[2] / "config" / "default.json"
        if default_candidate.exists():
            config_path = default_candidate

    if config_path is not None and Path(config_path).exists():
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))

    # Env overrides
    env_map = {
        "DELTA_BOT_MODE": ("mode", str),
        "DELTA_BOT_CAPITAL_USD": ("initial_capital_usd", float),
        "DELTA_BOT_MIN_LEVERAGE": ("min_leverage", float),
        "DELTA_BOT_MAX_LEVERAGE": ("max_leverage", float),
        "DELTA_BOT_DB_PATH": ("db_path", str),
        "DELTA_TESTNET_API_KEY": ("testnet_api_key", str),
        "DELTA_TESTNET_API_SECRET": ("testnet_api_secret", str),
        "DELTA_LIVE_API_KEY": ("live_api_key", str),
        "DELTA_LIVE_API_SECRET": ("live_api_secret", str),
        "DELTA_BOT_HOST": ("dashboard_host", str),
        "DELTA_BOT_PORT": ("dashboard_port", int),
        "TV_WEBHOOK_SECRET": ("tv_webhook_secret", str),
    }
    for env_key, (field_name, caster) in env_map.items():
        val = os.getenv(env_key)
        if val is not None and val != "":
            raw[field_name] = caster(val)

    confirm_live = os.getenv("DELTA_CONFIRM_LIVE_TRADING")
    if confirm_live is not None:
        raw["confirm_live_trading"] = confirm_live.lower() in {"1", "true", "yes"}

    cfg = BotConfig(**raw)
    if cfg.min_leverage < 1.0 or cfg.max_leverage < cfg.min_leverage:
        raise ValueError(f"Invalid leverage bounds: min={cfg.min_leverage}, max={cfg.max_leverage}")
    if cfg.mode == "live" and not cfg.confirm_live_trading:
        raise RuntimeError(
            "Safety guard: live mode requires confirm_live_trading=true / DELTA_CONFIRM_LIVE_TRADING=true."
        )
    return cfg
