"""CLI entrypoint to run the 24/7 Delta Exchange India crypto perpetual trading bot + dashboard."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import uvicorn

from delta_bot.api.dashboard import create_app
from delta_bot.bot.engine import TradingBotEngine
from delta_bot.config import load_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 24/7 Delta Exchange India Crypto Trading Bot")
    parser.add_argument("--config", type=str, default=None, help="Path to JSON config file")
    parser.add_argument("--mode", choices=["paper", "testnet", "live"], default=None, help="Override execution mode")
    parser.add_argument("--capital", type=float, default=None, help="Override initial capital USD")
    parser.add_argument("--once", action="store_true", help="Run a single scan+trade cycle and exit")
    parser.add_argument("--no-dashboard", action="store_true", help="Run bot loop without FastAPI server")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.mode:
        cfg.mode = args.mode
    if args.capital:
        cfg.initial_capital_usd = args.capital

    engine = TradingBotEngine(cfg)

    if args.once:
        summary = engine.run_once()
        print("Single Cycle Summary:", summary)
        engine.stop()
        return

    def _handle_sig(signum, frame):
        engine.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    engine.start_background()
    if args.no_dashboard:
        stop_wait = threading.Event()
        while not stop_wait.is_set():
            stop_wait.wait(timeout=1.0)
    else:
        app = create_app(engine)
        uvicorn.run(app, host=cfg.dashboard_host, port=cfg.dashboard_port, log_level="info")


if __name__ == "__main__":
    main()
