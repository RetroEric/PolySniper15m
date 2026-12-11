"""Learn a round's Late Trend start from comparable, settled shadow entries."""

import json
import math
from dataclasses import dataclass, field
from statistics import mean, stdev

from . import hypervisor, late_trend, stock_sessions

DEFAULT = 390
STARTS = tuple(range(300, 661, 30))
CONTEXT_GRACE = 15
MIN_NEIGHBORS, MAX_NEIGHBORS = 30, 60
LOOKBACK = 45 * 86400


def context(market, history, now):
    sample = hypervisor.observe(market, None, history, (), now)
    stamp = sample["reference_time"]
    if stamp is None:
        return None
    previous_stamp = next((t for t in range(stamp - 60, stamp - 54) if t in history), None)
    if previous_stamp is None:
        return None
    price, base = sample["reference_price"], float(history[previous_stamp]["close"])
    variance = late_trend.realized_variance(history, stamp, seconds=60, min_points=45, min_span=55)
    if variance is None or not math.isfinite(variance) or not math.isfinite(base) or base <= 0:
        return None
    previous, upcoming = stock_sessions.adjacent_events(now)
    transition = (previous[2] if previous and now - previous[0] < 600 else
                  upcoming[2] if upcoming and upcoming[0] - now <= 600 else "")
    # Momentum, distance to the line, and volatility are in basis points.
    momentum = (price / base - 1) * 10_000 * 60 / (stamp - previous_stamp)
    return [sample["session"], transition, math.log1p(abs(momentum)),
            math.log1p(abs(sample["distance_bps"])), math.log1p(math.sqrt(variance * 60) * 10_000 / price)]


def choose(current, examples):
    session, transition, *features = current
    neighbors = []
    for past, returns in examples:
        if past[0] != session:
            continue
        distance = math.dist(features, past[2:]) + (past[1] != transition)
        if distance <= 2:
            neighbors.append((distance, returns))
    neighbors.sort(key=lambda entry: entry[0])
    neighbors = [returns for _, returns in neighbors[:MAX_NEIGHBORS]]
    count = len(neighbors)
    if count < MIN_NEIGHBORS:
        return DEFAULT, count
    baseline = STARTS.index(DEFAULT)
    best, best_lower_bound = DEFAULT, .0025
    for index, candidate in enumerate(STARTS):
        if candidate == DEFAULT:
            continue
        differences = [returns[index] - returns[baseline] for returns in neighbors]
        if sum(change != 0 for change in differences) < 8:
            continue
        lower_bound = mean(differences) - 1.96 * stdev(differences) / math.sqrt(count)
        if lower_bound > best_lower_bound:
            best, best_lower_bound = candidate, lower_bound
    return best, count


@dataclass
class Observation:
    end: int
    quotes: dict = field(default_factory=dict)
    coverage: set = field(default_factory=set)


class Model:
    def __init__(self, conn):
        self.conn = conn
        self.observations = {}
        self.selections = {}
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS late_trend_timing (
                slug TEXT PRIMARY KEY, asset TEXT NOT NULL, end REAL NOT NULL, context TEXT NOT NULL,
                opens_after INTEGER NOT NULL, neighbors INTEGER NOT NULL, quotes TEXT, returns TEXT,
                settled_at REAL, next_poll REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS late_trend_timing_history ON late_trend_timing(asset, end DESC)
                WHERE settled_at IS NOT NULL;
            CREATE INDEX IF NOT EXISTS late_trend_timing_pending ON late_trend_timing(next_poll, end)
                WHERE quotes IS NOT NULL AND settled_at IS NULL;
        """)

    def selection(self, market):
        asset, slug = market["asset"], market["slug"]
        cached = self.selections.get(asset)
        if cached is None or cached[0] != slug:
            row = self.conn.execute("SELECT opens_after, neighbors FROM late_trend_timing WHERE slug=?", (slug,)).fetchone()
            cached = self.selections[asset] = (slug, row)
        return cached[1]

    def start(self, market, history, now):
        slug, asset, end = market["slug"], market["asset"], market["end"]
        elapsed = now - market["start"]
        if not STARTS[0] <= elapsed < STARTS[0] + CONTEXT_GRACE or self.selection(market) is not None:
            return
        features = context(market, history, now)
        if features is None:
            return
        examples = self.conn.execute("""
            SELECT context, returns FROM late_trend_timing
            WHERE asset=? AND settled_at IS NOT NULL AND settled_at<=? AND end<=? AND end>=? AND returns IS NOT NULL
            ORDER BY end DESC LIMIT 4500
        """, (asset, now, market["start"], now - LOOKBACK))
        opening, count = choose(features, ((json.loads(vector), json.loads(returns)) for vector, returns in examples))
        with self.conn:
            self.conn.execute("""
                INSERT INTO late_trend_timing(slug, asset, end, context, opens_after, neighbors) VALUES (?,?,?,?,?,?)
            """, (slug, asset, end, json.dumps(features), opening, count))
        self.selections[asset] = (slug, (opening, count))
        self.observations[slug] = Observation(end)

    def observe(self, slug, elapsed, *, candidate=None):
        sample = self.observations[slug]
        sample.coverage.add(int(elapsed) // 5)
        if candidate:
            side, cost, eligible_through = candidate
            for opening in STARTS:
                if opening <= eligible_through:
                    sample.quotes.setdefault(opening, (side, cost))

    def finish(self, now, close_buffer):
        for slug, sample in list(self.observations.items()):
            if now < sample.end - close_buffer:
                continue
            del self.observations[slug]
            # Missing feed intervals can hide the first qualifying quote. Require coverage
            # throughout the window before treating a start with no quotes as a skipped trade.
            cutoff = (900 - close_buffer) // 5
            if any(sum(bucket in sample.coverage for bucket in range(start, start + 6)) < 5
                   for start in range(STARTS[0] // 5, cutoff, 6)):
                continue
            with self.conn:
                self.conn.execute("UPDATE late_trend_timing SET quotes=? WHERE slug=?",
                                  (json.dumps([sample.quotes.get(start) for start in STARTS]), slug))

    def due(self, now):
        return {row[0] for row in self.conn.execute("""
            SELECT slug FROM late_trend_timing
            WHERE end<=? AND quotes IS NOT NULL AND settled_at IS NULL AND next_poll<=?
            ORDER BY next_poll, end LIMIT 4
        """, (now, now))}

    def tried(self, slug, now):
        with self.conn:
            self.conn.execute("UPDATE late_trend_timing SET next_poll=? WHERE slug=?", (now + 120, slug))

    def settle(self, slug, payout, now):
        row = self.conn.execute("""
            SELECT quotes FROM late_trend_timing WHERE slug=? AND end<=? AND quotes IS NOT NULL AND settled_at IS NULL
        """, (slug, now)).fetchone()
        if row is None:
            return
        actual = float(payout)
        returns = None
        if actual in (0, 1):
            returns = json.dumps([0 if entry is None else (actual if entry[0] == "UP" else 1 - actual) - entry[1]
                                  for entry in json.loads(row[0])])
        with self.conn:
            self.conn.execute("UPDATE late_trend_timing SET returns=?, settled_at=? WHERE slug=?", (returns, now, slug))
