"""Tests for technical indicators, candlestick patterns, and Delta crypto universe filtering."""

from __future__ import annotations

import numpy as np

from delta_bot.analysis.indicators import (
    adx,
    analyze_market_structure,
    atr,
    rsi,
    session_vwap,
    ttm_squeeze,
)
from delta_bot.analysis.patterns import detect_candle_patterns
from delta_bot.config import DEFAULT_GOLD_TOKENS, DEFAULT_TOP20_CRYPTO
from delta_bot.exchange.universe import is_allowed_perpetual, is_crypto_perpetual


def test_crypto_perpetual_filter_excludes_tradfi_and_metals():
    btc = {
        "symbol": "BTCUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "Bitcoin Perpetual futures, quoted, settled & margined in US Dollar",
        "product_specs": {"tags": ["layer_1"]},
    }
    nvda = {
        "symbol": "NVDABUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "NVIDIA bStocks Token perpetual future quoted in USD",
        "product_specs": {"top_tag": "tradfi", "tags": ["xStock"]},
    }
    xaut = {
        "symbol": "XAUTUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "Tether Gold Token perpetual future quoted in USD",
        "product_specs": {"top_tag": "tradfi", "tags": ["metal"]},
    }
    spx_meme = {
        "symbol": "SPXUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "SPX perpetual future quoted in USD",
        "product_specs": {"tags": ["meme"]},
    }
    silver = {
        "symbol": "SILVERUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "Silver perpetual future quoted in USD",
        "product_specs": {"top_tag": "tradfi", "tags": ["metal"]},
    }
    bnb = {
        "symbol": "BNBUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "BNB perpetual future quoted in USD",
        "product_specs": {"tags": ["layer_1"]},
    }
    shib = {
        "symbol": "1000SHIBUSD",
        "contract_type": "perpetual_futures",
        "state": "live",
        "description": "1000SHIB perpetual future quoted in USD",
        "product_specs": {"tags": ["meme"]},
    }
    assert is_crypto_perpetual(btc) is True
    assert is_crypto_perpetual(bnb) is True
    assert is_crypto_perpetual(shib) is True
    assert is_crypto_perpetual(spx_meme) is True
    assert is_crypto_perpetual(nvda) is False
    assert is_crypto_perpetual(xaut) is False

    # Top-20 crypto + Gold allowlist mode
    top20 = set(DEFAULT_TOP20_CRYPTO)
    gold = set(DEFAULT_GOLD_TOKENS)
    assert is_allowed_perpetual(btc, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is True
    assert is_allowed_perpetual(bnb, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is True
    assert is_allowed_perpetual(shib, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is True
    assert is_allowed_perpetual(xaut, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is True
    assert is_allowed_perpetual(spx_meme, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is False
    assert is_allowed_perpetual(nvda, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is False
    assert is_allowed_perpetual(silver, allowed_crypto_symbols=top20, allowed_gold_symbols=gold, restrict_to_allowlist=True) is False


def test_indicators_and_non_repainting_pivots():
    n = 120
    ts = np.arange(n, dtype=np.float64) * 900.0 + 1700000000.0
    closes = 100.0 + np.sin(np.linspace(0, 6 * np.pi, n)) * 5.0 + np.linspace(0, 4, n)
    opens = closes - 0.3
    highs = closes + 0.8
    lows = closes - 0.8
    vols = np.full(n, 1000.0)

    atr_vals = atr(highs, lows, closes, 14)
    rsi_vals = rsi(closes, 14)
    vwap_vals, up, lo = session_vwap(ts, highs, lows, closes, vols)
    adx_vals, pdi, mdi = adx(highs, lows, closes, 14)
    sqz_on, sqz_cnt, mom = ttm_squeeze(highs, lows, closes)

    assert len(atr_vals) == n and np.all(atr_vals > 0)
    assert np.all((rsi_vals >= 0) & (rsi_vals <= 100))
    assert np.all(up >= vwap_vals) and np.all(vwap_vals >= lo)
    assert len(adx_vals) == n and len(sqz_on) == n and len(mom) == n

    # Pivot confirmation must never include indices within last `right` bars
    right = 3
    struct = analyze_market_structure(highs, lows, closes, left=3, right=right)
    for idx, _ in struct.swing_highs + struct.swing_lows:
        assert idx < n - right


def test_candlestick_pattern_recognition():
    # Bullish engulfing on final bar
    opens = np.array([102.0, 101.0, 98.5], dtype=np.float64)
    closes = np.array([101.0, 99.0, 102.5], dtype=np.float64)
    highs = np.array([102.5, 101.2, 103.0], dtype=np.float64)
    lows = np.array([100.5, 98.8, 98.2], dtype=np.float64)
    rsi_arr = np.array([45.0, 38.0, 52.0], dtype=np.float64)
    struct = analyze_market_structure(highs, lows, closes, left=1, right=1)
    pat = detect_candle_patterns(opens, highs, lows, closes, rsi_arr, struct)
    assert "BULLISH_ENGULFING" in pat.bull_patterns
    assert pat.bull_score > 0

    # Bearish pin bar on final bar
    opens2 = np.array([100.0, 101.0, 102.0], dtype=np.float64)
    closes2 = np.array([101.0, 102.0, 101.5], dtype=np.float64)
    highs2 = np.array([101.2, 102.3, 106.5], dtype=np.float64)
    lows2 = np.array([99.8, 100.8, 101.2], dtype=np.float64)
    pat2 = detect_candle_patterns(opens2, highs2, lows2, closes2, rsi_arr, struct)
    assert "BEARISH_PIN_BAR" in pat2.bear_patterns
    assert pat2.bear_score > 0
