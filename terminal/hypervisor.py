"""Causal observations and budget rules for BTC/ETH round contracts."""

import json
import math
from datetime import datetime
from decimal import Decimal

from .status_context import ET, NYSE_CLOSED, NYSE_EARLY, NYSE_END, NYSE_START

VERSION = 1
INTERVAL = 5
STOP = "Hypervisor stop"
D = Decimal


def supported(market):
    return bool(market and market["asset"] in {"BTC", "ETH"} and market["minutes"] in (5, 15, 60)
                and market["end"] - market["start"] == market["minutes"] * 60)


def session(now):
    local = datetime.fromtimestamp(now, ET)
    day = local.date()
    if not NYSE_START <= day <= NYSE_END:
        return "Calendar unavailable"
    if day.weekday() >= 5 or day.isoformat() in NYSE_CLOSED:
        return "Closed"
    minute = local.hour * 60 + local.minute
    close = (13 if day.isoformat() in NYSE_EARLY else 16) * 60
    if 560 <= minute < 580:
        return "Open window"
    if close - 10 <= minute < close + 10:
        return "Close window"
    return "Core hours" if 570 <= minute < close else "Off hours"


def observe(market, book, history, midpoints, now):
    local = datetime.fromtimestamp(now, ET)
    sample = {
        "version": VERSION, "time": now, "quadrant": local.minute // 15 + 1, "time_et": local.isoformat(),
        "seconds_elapsed": now - market["start"],
        "seconds_left": market["end"] - now, "session": session(now),
        "target": market.get("target"), "reference_time": None, "reference_price": None,
        "distance_usd": None, "distance_bps": None, "index_bps_s": None, "contract_cents_s": None,
        "book_time": book["time"] if book else None, "book_observed": book.get("observed", book["time"]) if book else None,
        "book_fresh": bool(book and book["open"] and 0 <= now - book["time"] <= 5
                           and 0 <= now - book.get("observed", book["time"]) <= 5),
        "mid": None, "spread": None, "issue": None,
    }
    # Completed candles only. A future or forming candle cannot improve an earlier decision.
    stamp = next((s for s in range(math.floor(now) - 1, math.ceil(now - 5) - 1, -1) if s in history), None)
    if stamp is not None:
        price = float(history[stamp]["close"])
        target = float(market["target"]) if market.get("target") is not None else 0
        if math.isfinite(price) and math.isfinite(target) and min(price, target) > 0:
            sample.update(reference_time=stamp, reference_price=price, distance_usd=price - target,
                          distance_bps=(price / target - 1) * 10000)
            prior = history.get(stamp - 10)
            if prior and math.isfinite(base := float(prior["close"])) and base > 0:
                sample["index_bps_s"] = (price / base - 1) * 1000
    if book and book["open"] and book["bid"] and book["ask"] and book["bid"][0][0] < book["ask"][0][0]:
        bid, ask = book["bid"][0][0], book["ask"][0][0]
        mid = (bid + ask) / 2
        sample.update(mid=float(mid), spread=float(ask - bid))
        # At most one valid quote per second in this history, using venue time.
        previous = next(((t, p) for t, p in reversed(midpoints) if 8 <= book["time"] - t <= 12), None)
        if previous:
            sample["contract_cents_s"] = float(mid - previous[1]) * 100 / (book["time"] - previous[0])
    if sample["seconds_elapsed"] < 0 or sample["seconds_left"] <= 0:
        sample["issue"] = "Round is outside its trading window"
    elif sample["mid"] is None or not sample["book_fresh"]:
        sample["issue"] = "Waiting for a fresh two-sided book"
    elif sample["index_bps_s"] is None or sample["contract_cents_s"] is None:
        sample["issue"] = "Waiting for target and ten-second price history"
    return sample


def entry(sample, side, stage):
    """Return the largest permitted fraction of the original round budget."""
    if sample["issue"]:
        return D(0), sample["issue"]
    if sample["seconds_elapsed"] < 15 or sample["seconds_left"] <= 30:
        return D(0), "Round open or expiry buffer"
    if sample["spread"] > .05:
        return D(0), "Spread exceeds five cents"
    direction = 1 if side == "UP" else -1
    distance = direction * sample["distance_bps"]
    velocity = direction * sample["index_bps_s"]
    contract = direction * sample["contract_cents_s"]
    if distance <= 0 or velocity < 0 or contract < 0:
        return D(0), "Target distance or price velocity opposes entry"
    strong = distance >= 3 and velocity >= .10 and contract > 0
    if stage != "entry" and not strong:
        return D(0), "Follow-up requires strengthening index and contract prices"
    fraction = D(".50") if stage == "entry" else D(".25")
    if not strong:
        fraction *= D(".5")
    if sample["quadrant"] in (1, 4):
        fraction *= D(".75")
    if sample["session"] != "Core hours":
        fraction *= D(".5") if sample["session"] in {"Open window", "Close window", "Calendar unavailable"} else D(".75")
    return fraction, "Aligned prices" if strong else "Weak alignment"


def stop_reason(sample, side, bid, average):
    # A fresh executable bid can trigger the loss limit even without an index sample.
    if not sample["book_fresh"] or sample["seconds_elapsed"] < 0 or sample["seconds_left"] <= 0:
        return None
    width = D(".06") if sample["seconds_left"] <= 60 or sample["session"] in {"Open window", "Close window"} else D(".10")
    if bid <= average - width:
        return "Bid fell below the average entry by the stop distance"
    sign = 1 if side == "UP" else -1
    if (not sample["issue"] and sign * sample["distance_bps"] <= -2
            and sign * sample["index_bps_s"] < 0 and sign * sample["contract_cents_s"] < 0):
        return "Target crossed with adverse index and contract velocity"
    return None


class PriceJournal:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS hypervisor_rounds (
                slug TEXT PRIMARY KEY, end REAL NOT NULL, payout TEXT, settled_at REAL, next_poll REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS hypervisor_pending ON hypervisor_rounds(next_poll, end) WHERE payout IS NULL;
            CREATE TABLE IF NOT EXISTS hypervisor_prices (
                id INTEGER PRIMARY KEY, slug TEXT NOT NULL, bucket INTEGER NOT NULL, payload TEXT NOT NULL,
                UNIQUE(slug, bucket)
            );
        """)

    def save(self, market, sample, book, demo):
        payload = {**sample, "market": market, "demo": demo,
                   "book": {"source": book["source"], "open": book["open"],
                            "bid": book["bid"][:8], "ask": book["ask"][:8]} if book else None}
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO hypervisor_rounds(slug, end) VALUES (?, ?)",
                              (market["slug"], market["end"]))
            self.conn.execute("INSERT OR IGNORE INTO hypervisor_prices(slug, bucket, payload) VALUES (?,?,?)",
                              (market["slug"], int(sample["time"] // INTERVAL),
                               json.dumps(payload, default=str, allow_nan=False, separators=(",", ":"))))

    def due(self, now):
        return [r[0] for r in self.conn.execute("""
            SELECT slug FROM hypervisor_rounds WHERE payout IS NULL AND end <= ? AND next_poll <= ?
            ORDER BY next_poll, end LIMIT 4
        """, (now, now))]

    def tried(self, slug, now):
        with self.conn:
            self.conn.execute("UPDATE hypervisor_rounds SET next_poll = ? WHERE slug = ?", (now + 120, slug))

    def settle(self, slug, payout, now):
        with self.conn:
            self.conn.execute("UPDATE hypervisor_rounds SET payout=?, settled_at=? WHERE slug=? AND payout IS NULL",
                              (str(payout), now, slug))

    def rows(self, after, through):
        for ident, payload, payout, settled_at in self.conn.execute("""
            SELECT p.id, p.payload, r.payout, r.settled_at FROM hypervisor_prices p
            JOIN hypervisor_rounds r USING(slug) WHERE p.id > ? AND p.id <= ? ORDER BY p.id LIMIT 256
        """, (after, through)):
            yield {**json.loads(payload), "id": ident, "outcome_up": payout, "outcome_received": settled_at}
