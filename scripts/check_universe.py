"""Quick diagnostic script to inspect the configured Delta perpetual universe & Stage-1 scanner."""

from __future__ import annotations

from delta_bot.config import load_config
from delta_bot.exchange.delta_client import DeltaRestClient
from delta_bot.exchange.universe import DeltaUniverse
from delta_bot.execution.store import BotStore
from delta_bot.learning.adaptive_learner import AdaptiveLearner
from delta_bot.scanner.market_scanner import MarketScanner


def main() -> None:
    cfg = load_config()
    client = DeltaRestClient(base_url=cfg.prod_rest_url)
    universe = DeltaUniverse(
        client=client,
        crypto_only=True,
        excluded_symbols=cfg.scanner.excluded_symbols,
        allowed_crypto_symbols=cfg.scanner.allowed_crypto_symbols,
        allowed_gold_symbols=cfg.scanner.allowed_gold_symbols,
        allowed_silver_symbols=cfg.scanner.allowed_silver_symbols,
        restrict_to_allowlist=cfg.scanner.restrict_to_allowlist,
    )
    store = BotStore(":memory:")
    learner = AdaptiveLearner(store, cfg.learning)
    scanner = MarketScanner(client, universe, cfg, learner)

    tickers = universe.fetch_crypto_tickers()
    top = scanner.select_top_candidates(tickers)
    print(f"Total configured Delta Exchange India Perpetuals: {len(universe.products)}")
    print(f"Top {len(top)} Scanner Candidates:")
    for t in top:
        print(
            f"  {t.symbol:12s} mark={t.mark_price:<11.5g} 24h_turn=${t.turnover_usd/1e6:7.2f}M "
            f"chg={t.price_change_24h_pct:+6.2f}% fund={t.funding_rate_pct:+.4f}% spread={t.spread_bps:.1f}bps"
        )
    store.close()


if __name__ == "__main__":
    main()
