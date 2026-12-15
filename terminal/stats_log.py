"""Bounded, read-only diagnostic snapshots for development and incident review."""

import asyncio
import json
import logging

from .engine import MARKET_KEYS, jsonify, quote_age, scheduled_strategy, usable_book
from .venue import num

INTERVAL = 60
RETENTION = 7 * 24 * 3600
log = logging.getLogger("roundline")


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
            settings = {"strategies": [name for name, enabled in engine.running.items() if enabled],
                        "schedule": schedule, "scheduled": scheduled_strategy(schedule, now),
                        "max_spread": engine.spread, "late_trend_percent": engine.paper_late_trend_percent(),
                        "late_trend_start_auto": engine.late_trend_start_auto(mode),
                        "late_trend_start_after": engine.late_trend_start_after(mode)}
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
    def __init__(self, conn):
        self.conn = conn
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS diagnostic_stats (bucket INTEGER PRIMARY KEY, time REAL NOT NULL, payload TEXT NOT NULL)")

    def sample(self, engine):
        data = snapshot(engine)
        now = data["time"]
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO diagnostic_stats VALUES (?, ?, ?)",
                              (int(now // INTERVAL), now, jsonify(data)))
            self.conn.execute("DELETE FROM diagnostic_stats WHERE time < ?", (now - RETENTION,))

    def read(self, now, hours):
        rows = self.conn.execute("SELECT payload FROM diagnostic_stats WHERE time BETWEEN ? AND ? ORDER BY time",
                                 (now - hours * 3600, now))
        return [json.loads(row[0]) for row in rows]

    async def run(self, engine):
        while True:
            try:
                async with engine.lock:
                    self.sample(engine)
            except Exception:
                log.exception("Diagnostic stats sample failed")
            await asyncio.sleep(INTERVAL)
