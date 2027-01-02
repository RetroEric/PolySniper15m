"""Bounded, read-only diagnostic snapshots for development and incident review."""

import asyncio
import json
import logging

from .engine import MARKET_KEYS, jsonify, quote_age, scheduled_strategy, usable_book
from .venue import num

INTERVAL = 60
RETENTION = 7 * 24 * 3600
log = logging.getLogger("roundline")


def timing_summary(milliseconds):
    values = sorted(v for v in milliseconds if v is not None and v >= 0)
    if not values:
        return {"samples": 0, "p50": None, "p95": None, "p99": None}
    return {"samples": len(values), **{
        f"p{p}": round(values[(len(values) * p + 99) // 100 - 1], 3) for p in (50, 95, 99)
    }}


def snapshot(engine):
    now = engine.clock()
    markets = {}
    for key in MARKET_KEYS:
        slug = engine.active.get(key)
        book = engine.books.get(slug)
        markets[key] = {
            "slug": slug,
            "book_age_seconds": max(0, quote_age(book, now)) if book else None,
            "book_source": book.get("source") if book else None,
            "book_usable": usable_book(book, now),
        }
    modes = {}
    for mode in ("paper", "live"):
        state = engine.state(mode)
        orders = list(state["orders"].values())
        rows = state["blotter"]
        if mode == "paper":
            schedule = state.get("schedule")
            hours = engine.off_hours(mode)
            settings = {"strategies": [name for name, enabled in engine.running.items() if enabled],
                        "schedule": schedule, "scheduled": scheduled_strategy(schedule, now),
                        "off_hours": hours.model_dump(),
                        "off_hours_percent": hours.percent_at(now),
                        "max_spread": engine.spread, "late_trend_percent": engine.paper_late_trend_percent(),
                        "loss_recovery": state.get("loss_recovery", False),
                        "snipe_recovery": state.get("snipe_recovery", False),
                        "snipe_trend": state.get("snipe_trend", False),
                        "snipe_edge_filter": state.get("snipe_edge_filter", False),
                        "snipe_runner": state.get("snipe_runner", False),
                        "snipe_scale": state.get("snipe_scale", False),
                        "late_trend_start_auto": engine.late_trend_start_auto(mode),
                        "late_trend_start_after": engine.late_trend_start_after(mode),
                        "late_trend_edge_filter": engine.paper_late_trend_filter(),
                        "late_trend_dynamic_sizing": state.get("late_trend_dynamic_sizing", False),
                        "late_trend_rug_test": engine.late_trend_rug_test(mode),
                        "late_trend_slow_reversal": state.get("late_trend_slow_reversal", False),
                        "late_trend_momentum": engine.paper_late_trend_momentum(),
                        "late_trend_offer_band": engine.strategy_test(mode, "late_trend_offer_band"),
                        "late_trend_risk_cap": engine.strategy_test(mode, "late_trend_risk_cap"),
                        "late_trend_loss_pause": engine.strategy_test(mode, "late_trend_loss_pause"),
                        "late_trend_cap_only": state.get("late_trend_cap_only", False),
                        "late_trend_hedge": state.get("late_trend_hedge", False),
                        "hypervisor_enabled": state.get("hypervisor_enabled", False),
                        "hypervisor_reference_balance": engine.paper_hypervisor_reference_balance()}
        else:
            settings = engine.funded_automation_status()
            settings.pop("reason", None)
        modes[mode] = {
            "settings": settings, "per_buy_limit": engine.per_buy_limit(mode),
            "exposure_limit": engine.exposure_limit(mode),
            "metrics": engine.metrics(mode),
            "halted": state["halt"],
            "positions": len(state["positions"]),
            "active_orders": len(engine.active_orders(mode)),
            "uncertain_orders": sum(o.get("state") in {"uncertain", "submitting"} or bool(o.get("lookup_missing")) for o in orders),
            "closed_trades": len(rows),
            "wins": sum(num(row["pnl"]) > 0 for row in rows),
        }
    return {
        "version": 2, "time": now, "demo": engine.demo,
        "worker_age_seconds": max(0, now - engine.maintenance_seen) if engine.maintenance_seen is not None else None,
        "account_connected": engine.venue.signer is not None,
        "private_stream_online": engine.private_online,
        "funded_armed": engine.live_armed,
        "strategies": dict(engine.running),
        "markets": markets,
        "reference_age_seconds": {asset: max(0, now - max(points)) if points else None
                                  for asset, points in ((a, engine.reference.get(a, {})) for a in ("BTC", "ETH"))},
        "modes": modes,
    }


class StatsLog:
    def __init__(self, conn, revision=None):
        self.conn = conn
        self.revision = revision
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS diagnostic_stats (bucket INTEGER PRIMARY KEY, time REAL NOT NULL, payload TEXT NOT NULL)")

    def sample(self, engine):
        data = snapshot(engine)
        data["installed_revision"] = self.revision
        data["ledger_save_ms"] = timing_summary(engine.ledger.save_ms)
        now = data["time"]
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO diagnostic_stats VALUES (?, ?, ?)",
                              (int(now // INTERVAL), now, jsonify(data)))
            self.conn.execute("DELETE FROM diagnostic_stats WHERE time < ?", (now - RETENTION,))

    def read(self, now, hours):
        rows = self.conn.execute("SELECT payload FROM diagnostic_stats WHERE time BETWEEN ? AND ? ORDER BY time",
                                 (now - hours * 3600, now))
        return [json.loads(row[0]) for row in rows]

    def paper_equity_points(self, start, end, interval):
        # Select one existing sample per chart bucket before decoding any diagnostics.
        rows = self.conn.execute("""
            SELECT time, payload FROM diagnostic_stats WHERE bucket IN (
                SELECT MAX(bucket) FROM diagnostic_stats
                WHERE bucket BETWEEN ? AND ? AND time BETWEEN ? AND ?
                GROUP BY bucket / ?
            ) ORDER BY bucket
        """, (int(start // INTERVAL), int(end // INTERVAL), start, end, interval // INTERVAL))
        points = []
        for stamp, payload in rows:
            sample = json.loads(payload)
            age = sample.get("worker_age_seconds")
            metrics = sample["modes"]["paper"]["metrics"]
            points.append({"bucket": int(stamp // interval), "time": stamp, "value": metrics.get("equity"),
                           "worker_ok": None if age is None else int(0 <= age <= 15)})
        return points

    async def run(self, engine):
        while True:
            try:
                async with engine.lock:
                    self.sample(engine)
            except Exception:
                log.exception("Diagnostic stats sample failed")
            await asyncio.sleep(INTERVAL)
