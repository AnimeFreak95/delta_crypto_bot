"""Adaptive trade learning engine that learns from every closed trade without overfitting."""

from __future__ import annotations

import json
import math
import time
from typing import Any, Dict, List

from delta_bot.config import LearningConfig
from delta_bot.execution.store import BotStore
from delta_bot.models import SignalCandidate, TradeRecord


class AdaptiveLearner:
    """
    Learns per (strategy, regime, timeframe) bucket and per symbol after every trade:
    1. Exponentially time-decayed expectancy (R-multiple) with Bayesian shrinkage toward prior 1.0x.
    2. Automatic throttling into shadow-only mode when a bucket exhibits persistent negative edge.
    3. Automatic recovery out of shadow mode when recent shadow trades turn net positive.
    4. MFE/MAE exit calibration (recommends tighter trail triggers if winners consistently pull back).
    """

    def __init__(self, store: BotStore, config: LearningConfig) -> None:
        self.store = store
        self.config = config

    @staticmethod
    def bucket_key(strategy: str, regime: str, timeframe: str) -> str:
        return f"{strategy}|{regime}|{timeframe}"

    def _compute_decayed_stats(self, trades: List[Dict[str, Any]]) -> Dict[str, float]:
        if not trades:
            return {
                "n": 0.0,
                "wins": 0.0,
                "decayed_exp_r": 0.0,
                "avg_mfe_r": 0.0,
                "avg_mae_r": 0.0,
            }
        half_life = max(1, self.config.decay_half_life_trades)
        lam = math.log(2.0) / half_life

        w_sum = 0.0
        r_weighted = 0.0
        mfe_weighted = 0.0
        mae_weighted = 0.0
        wins = 0

        # trades are ordered newest first from store.get_recent_trades
        for age, t in enumerate(trades):
            w = math.exp(-lam * age)
            r_val = float(t["r_multiple"])
            w_sum += w
            r_weighted += w * r_val
            mfe_weighted += w * float(t["mfe_r"])
            mae_weighted += w * float(t["mae_r"])
            if r_val > 0:
                wins += 1

        return {
            "n": float(len(trades)),
            "wins": float(wins),
            "decayed_exp_r": r_weighted / w_sum if w_sum > 0 else 0.0,
            "avg_mfe_r": mfe_weighted / w_sum if w_sum > 0 else 0.0,
            "avg_mae_r": mae_weighted / w_sum if w_sum > 0 else 0.0,
        }

    def on_trade_closed(self, trade: TradeRecord) -> Dict[str, Any]:
        """Update learning state immediately when a live, paper, or shadow trade closes."""
        if not self.config.enabled:
            return {"enabled": False}
        # Never pollute live adaptive bucket multipliers/throttling with risk-rejected counterfactuals
        if trade.is_shadow and trade.indicators_summary.get("shadow_source") == "risk_rejected":
            return {"skipped": "risk_rejected_counterfactual"}

        bkey = self.bucket_key(trade.strategy, trade.regime, trade.timeframe)
        existing = self.store.get_learning_bucket(bkey)

        # Fetch up to 80 recent trades in this bucket, excluding risk-rejected counterfactual shadows
        raw_bucket_trades = self.store.get_recent_trades(
            limit=120,
            include_shadow=True,
            strategy=trade.strategy,
            regime=trade.regime,
            timeframe=trade.timeframe,
        )
        all_bucket_trades = []
        for t in raw_bucket_trades:
            if bool(t.get("is_shadow")):
                try:
                    ind = json.loads(t.get("indicators_json") or "{}")
                except Exception:
                    ind = {}
                if ind.get("shadow_source") == "risk_rejected":
                    continue
            all_bucket_trades.append(t)
        all_bucket_trades = all_bucket_trades[:80]
        stats = self._compute_decayed_stats(all_bucket_trades)
        n = int(stats["n"])
        exp_r = stats["decayed_exp_r"]

        # Bayesian shrinkage toward 0.0 R prior until sample size matures
        prior_strength = float(max(1, self.config.min_trades_for_adaptation))
        shrunk_r = (n * exp_r) / (n + prior_strength)
        raw_mult = 1.0 + 0.45 * shrunk_r
        mult = max(self.config.min_score_multiplier, min(self.config.max_score_multiplier, raw_mult))

        was_throttled = bool(existing["throttled"]) if existing else False
        shadow_count = int(existing["shadow_trades_since_throttle"]) if existing else 0
        throttled = was_throttled

        # Throttle check on real/paper performance
        real_trades = [t for t in all_bucket_trades if not bool(t["is_shadow"])]
        if not was_throttled and len(real_trades) >= self.config.throttle_min_trades:
            real_stats = self._compute_decayed_stats(real_trades)
            if real_stats["decayed_exp_r"] < self.config.throttle_expectancy_threshold_r:
                throttled = True
                shadow_count = 0
                self.store.log_learning_event(
                    bkey,
                    "BUCKET_THROTTLED_TO_SHADOW",
                    {
                        "real_trades": len(real_trades),
                        "decayed_expectancy_r": round(real_stats["decayed_exp_r"], 4),
                    },
                )

        # Shadow recovery check (only count throttled-bucket recovery shadows, not risk-rejected counterfactuals)
        elif was_throttled and trade.is_shadow and trade.indicators_summary.get("shadow_source") != "risk_rejected":
            shadow_count += 1
            if shadow_count >= self.config.shadow_recovery_trades:
                recent_shadows = [t for t in all_bucket_trades if bool(t["is_shadow"])][
                    : self.config.shadow_recovery_trades
                ]
                shadow_exp = (
                    sum(float(t["r_multiple"]) for t in recent_shadows) / len(recent_shadows)
                    if recent_shadows
                    else 0.0
                )
                if shadow_exp > 0.10:
                    throttled = False
                    shadow_count = 0
                    mult = max(0.85, min(1.15, 1.0 + 0.45 * shadow_exp))
                    self.store.log_learning_event(
                        bkey,
                        "BUCKET_RECOVERED_FROM_SHADOW",
                        {
                            "shadow_trades": len(recent_shadows),
                            "shadow_expectancy_r": round(shadow_exp, 4),
                        },
                    )

        # MFE / MAE exit calibration advisory: if average winner peaks at >= 1.5R yet final R < 0.45 * MFE_R
        rec_trail = None
        if n >= self.config.min_trades_for_adaptation and stats["avg_mfe_r"] >= 1.5:
            if stats["decayed_exp_r"] < 0.35 * stats["avg_mfe_r"]:
                rec_trail = round(max(0.8, min(1.3, stats["avg_mfe_r"] * 0.55)), 2)

        row = {
            "bucket_key": bkey,
            "strategy": trade.strategy,
            "regime": trade.regime,
            "timeframe": trade.timeframe,
            "total_trades": n,
            "wins": int(stats["wins"]),
            "decayed_expectancy_r": round(exp_r, 4),
            "avg_mfe_r": round(stats["avg_mfe_r"], 4),
            "avg_mae_r": round(stats["avg_mae_r"], 4),
            "learned_multiplier": round(mult, 4),
            "throttled": throttled,
            "shadow_trades_since_throttle": shadow_count,
            "recommended_trail_trigger_r": rec_trail,
            "updated_ts": time.time(),
        }
        self.store.upsert_learning_bucket(row)
        return row

    def apply_learning(self, signal: SignalCandidate) -> SignalCandidate:
        """Adjust signal score & trailing trigger based on learned bucket and symbol performance."""
        if not self.config.enabled:
            signal.learned_multiplier = 1.0
            signal.effective_score = signal.raw_score
            return signal

        bkey = self.bucket_key(signal.strategy, signal.regime, signal.timeframe)
        bucket = self.store.get_learning_bucket(bkey)

        mult = float(bucket["learned_multiplier"]) if bucket else 1.0
        throttled = bool(bucket["throttled"]) if bucket else False
        if bucket and bucket.get("recommended_trail_trigger_r") and signal.trail_trigger_r < 5.0:
            signal.trail_trigger_r = float(bucket["recommended_trail_trigger_r"])

        # Symbol affinity check (penalize chronic wick-stopout coins softly, never ban permanently)
        sym_trades = self.store.get_recent_trades(limit=25, include_shadow=False, symbol=signal.symbol)
        if len(sym_trades) >= 6:
            sym_stats = self._compute_decayed_stats(sym_trades)
            if sym_stats["decayed_exp_r"] < -0.35:
                mult *= 0.78

        mult = max(self.config.min_score_multiplier, min(self.config.max_score_multiplier, mult))
        signal.learned_multiplier = round(mult, 4)
        signal.effective_score = round(min(100.0, signal.raw_score * mult), 2)
        signal.shadow_only = throttled
        return signal

    def build_learning_curve(self, limit: int = 500) -> List[Dict[str, Any]]:
        """Build chronological trade-by-trade learning curve (cumulative R, rolling 10-trade expectancy & win rate)."""
        trades = self.store.get_trades_chronological(limit=limit, include_shadow=False)
        curve: List[Dict[str, Any]] = []
        cum_r = 0.0
        cum_pnl = 0.0
        window_r: List[float] = []
        prev_ts = 0

        for idx, t in enumerate(trades, start=1):
            r_val = float(t["r_multiple"])
            pnl = float(t["net_pnl_usd"])
            raw_s = float(t.get("raw_score") or 1.0)
            eff_s = float(t.get("effective_score") or raw_s)
            mult = round(eff_s / raw_s, 3) if raw_s > 0 else 1.0

            cum_r += r_val
            cum_pnl += pnl
            window_r.append(r_val)
            if len(window_r) > 10:
                window_r.pop(0)

            rolling_avg_r = sum(window_r) / len(window_r)
            rolling_wr = (sum(1 for x in window_r if x > 0) / len(window_r)) * 100.0
            ts_int = max(int(float(t["closed_ts"])), prev_ts + 1)
            prev_ts = ts_int

            curve.append(
                {
                    "trade_num": idx,
                    "ts": ts_int,
                    "closed_ts": float(t["closed_ts"]),
                    "symbol": t["symbol"],
                    "strategy": t["strategy"],
                    "r_multiple": round(r_val, 3),
                    "cum_r": round(cum_r, 3),
                    "rolling_avg_r": round(rolling_avg_r, 3),
                    "rolling_win_rate_pct": round(rolling_wr, 1),
                    "cum_pnl_usd": round(cum_pnl, 2),
                    "applied_multiplier": mult,
                }
            )
        return curve

    def build_learnings_summary(self) -> Dict[str, Any]:
        """Synthesize human-readable learnings across buckets, patterns, sessions, and symbols."""
        buckets = self.store.get_all_learning_buckets()
        trades = self.store.get_recent_trades(limit=500, include_shadow=False)
        events = self.store.get_learning_events(limit=20)

        insights: List[Dict[str, str]] = []

        if not trades:
            insights.append(
                {
                    "category": "WARMUP",
                    "message": (
                        f"Adaptive learner is ready and observing. Minimum {self.config.min_trades_for_adaptation} "
                        f"trades per setup bucket triggers Bayesian score weighting; {self.config.throttle_min_trades} "
                        "poor trades auto-throttles weak setups to zero-risk Shadow Mode."
                    ),
                }
            )
        else:
            boosted = [b for b in buckets if float(b["learned_multiplier"]) > 1.03 and not b["throttled"]]
            boosted.sort(key=lambda b: float(b["decayed_expectancy_r"]), reverse=True)
            for b in boosted[:3]:
                wr = (int(b["wins"]) / max(1, int(b["total_trades"]))) * 100.0
                insights.append(
                    {
                        "category": "BOOSTED_EDGE",
                        "message": (
                            f"{b['bucket_key']} boosted to {b['learned_multiplier']:.2f}x "
                            f"(Decayed Exp: {float(b['decayed_expectancy_r']):+.2f}R, WR: {wr:.1f}% over {b['total_trades']} trades)."
                        ),
                    }
                )

            throttled = [b for b in buckets if bool(b["throttled"])]
            for b in throttled[:3]:
                insights.append(
                    {
                        "category": "SHADOW_THROTTLED",
                        "message": (
                            f"{b['bucket_key']} auto-throttled to zero-risk Shadow Mode "
                            f"(Exp: {float(b['decayed_expectancy_r']):+.2f}R). Needs {self.config.shadow_recovery_trades} positive shadow trades to resume."
                        ),
                    }
                )

            calibrated = [b for b in buckets if b.get("recommended_trail_trigger_r") is not None]
            for b in calibrated[:2]:
                insights.append(
                    {
                        "category": "EXIT_CALIBRATION",
                        "message": (
                            f"{b['bucket_key']}: winners peak at avg {float(b['avg_mfe_r']):.2f}R MFE; "
                            f"learner adjusted trail trigger to {b['recommended_trail_trigger_r']}R to lock profits earlier."
                        ),
                    }
                )

        # Groupings by candlestick pattern, session, and symbol
        by_pattern: Dict[str, Dict[str, float]] = {}
        by_session: Dict[str, Dict[str, float]] = {}
        by_symbol: Dict[str, Dict[str, float]] = {}

        for t in trades:
            r_val = float(t["r_multiple"])
            pnl = float(t["net_pnl_usd"])
            won = 1 if pnl > 0 else 0

            for grp, key in ((by_session, t["session"]), (by_symbol, t["symbol"])):
                rec = grp.setdefault(key, {"trades": 0, "wins": 0, "sum_r": 0.0, "net_pnl": 0.0})
                rec["trades"] += 1
                rec["wins"] += won
                rec["sum_r"] += r_val
                rec["net_pnl"] += pnl

            pats = json.loads(t.get("candle_patterns_json") or "[]")
            for pat in pats or ["NO_PATTERN"]:
                rec = by_pattern.setdefault(pat, {"trades": 0, "wins": 0, "sum_r": 0.0, "net_pnl": 0.0})
                rec["trades"] += 1
                rec["wins"] += won
                rec["sum_r"] += r_val
                rec["net_pnl"] += pnl

        def _finalize(grp: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
            rows = []
            for k, v in grp.items():
                cnt = int(v["trades"])
                rows.append(
                    {
                        "name": k,
                        "trades": cnt,
                        "wins": int(v["wins"]),
                        "win_rate_pct": round((v["wins"] / cnt) * 100.0, 1) if cnt else 0.0,
                        "avg_r": round(v["sum_r"] / cnt, 3) if cnt else 0.0,
                        "net_pnl_usd": round(v["net_pnl"], 2),
                    }
                )
            rows.sort(key=lambda r: (r["avg_r"], r["trades"]), reverse=True)
            return rows

        pat_rows = _finalize(by_pattern)
        sess_rows = _finalize(by_session)
        sym_rows = _finalize(by_symbol)

        if pat_rows and pat_rows[0]["trades"] >= 2:
            top_p = pat_rows[0]
            insights.append(
                {
                    "category": "PATTERN_EDGE",
                    "message": (
                        f"Strongest candle confirmation: {top_p['name']} "
                        f"({top_p['win_rate_pct']}% WR, avg {top_p['avg_r']:+.2f}R across {top_p['trades']} trades)."
                    ),
                }
            )
        if sess_rows and len(sess_rows) >= 2:
            best_s, worst_s = sess_rows[0], sess_rows[-1]
            insights.append(
                {
                    "category": "SESSION_EDGE",
                    "message": (
                        f"Best session: {best_s['name']} ({best_s['avg_r']:+.2f}R avg) vs "
                        f"weakest: {worst_s['name']} ({worst_s['avg_r']:+.2f}R avg)."
                    ),
                }
            )

        return {
            "insights": insights,
            "by_pattern": pat_rows,
            "by_session": sess_rows,
            "by_symbol": sym_rows,
            "events": events,
        }

    @staticmethod
    def build_rejection_analytics(all_trades: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Summarize closed risk-rejected counterfactual shadow trades (Missed Alpha vs Saved Loss)."""
        rejected_trades: List[Dict[str, Any]] = []
        by_reason: Dict[str, Dict[str, Any]] = {}
        for row in all_trades:
            if not bool(row.get("is_shadow")):
                continue
            try:
                ind = json.loads(row.get("indicators_json") or "{}")
            except Exception:
                ind = {}
            if ind.get("shadow_source") != "risk_rejected":
                continue
            reason = str(ind.get("counterfactual_rejection_reason") or "Risk cap").split(":")[0].strip()
            r_val = float(row.get("r_multiple") or 0.0)
            rejected_trades.append(row)
            agg = by_reason.setdefault(
                reason, {"reason": reason, "count": 0, "wins": 0, "net_r": 0.0}
            )
            agg["count"] += 1
            if r_val > 0:
                agg["wins"] += 1
            agg["net_r"] += r_val

        total = len(rejected_trades)
        wins = sum(1 for t in rejected_trades if float(t.get("r_multiple") or 0.0) > 0)
        net_r = sum(float(t.get("r_multiple") or 0.0) for t in rejected_trades)
        reason_rows = []
        for agg in by_reason.values():
            cnt = agg["count"]
            nr = round(agg["net_r"], 3)
            reason_rows.append(
                {
                    "reason": agg["reason"],
                    "count": cnt,
                    "wins": agg["wins"],
                    "win_rate_pct": round((agg["wins"] / cnt) * 100.0, 1) if cnt else 0.0,
                    "net_r": nr,
                    "verdict": "MISSED_ALPHA" if nr > 0 else "PROTECTED",
                }
            )
        reason_rows.sort(key=lambda item: item["count"], reverse=True)
        return {
            "total_tracked": total,
            "wins": wins,
            "losses": total - wins,
            "win_rate_pct": round((wins / total) * 100.0, 1) if total else 0.0,
            "net_r": round(net_r, 3),
            "avg_r": round(net_r / total, 3) if total else 0.0,
            "by_reason": reason_rows,
        }
