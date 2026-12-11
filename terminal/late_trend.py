"""Late Trend probability model and BTC 15-minute paper research."""

import json
import math
from decimal import Decimal
from itertools import pairwise

MARKET = "BTC-15"
MODEL = "late-trend-market-volatility-v2"
PAPER_TREND_MODEL = "late-trend-momentum-market-v1"
BASE_MARKET_WEIGHT = Decimal(".50")
PAPER_MARKET_WEIGHT = Decimal(".75")
MIN_EDGE = Decimal(".01")
CHECKPOINTS = (540, 420, 300, 185)
CHECKPOINT_GRACE = 5


def realized_variance(history, latest, *, seconds, min_points, min_span):
    prices = [(stamp, float(history[stamp]["close"])) for stamp in range(latest - seconds, latest + 1)
              if stamp in history]
    if len(prices) < min_points or (span := latest - prices[0][0]) < min_span:
        return None
    squared_moves = sum((after - before) ** 2 for (_, before), (_, after) in pairwise(prices))
    return squared_moves / span


def up_probability(history, target, deadline, now):
    """Project the index using the highest supported short- or longer-window volatility."""
    latest = max((stamp for stamp in history if stamp <= now), default=None)
    if latest is None or now - latest > 5 or deadline <= now or target is None:
        return None
    baseline = realized_variance(history, latest, seconds=60, min_points=30, min_span=50)
    if baseline is None:
        return None
    recent = realized_variance(history, latest, seconds=15, min_points=8, min_span=12)
    longer = realized_variance(history, latest, seconds=300, min_points=120, min_span=240)
    projected = math.sqrt(max(baseline, recent or 0, longer or 0) * (deadline - latest))
    if not math.isfinite(projected) or projected <= 0:
        return None
    distance = float(history[latest]["close"]) - float(target)
    if not math.isfinite(distance):
        return None
    probability = (1 + math.erf(distance / projected / math.sqrt(2))) / 2
    return round(min(.99, max(.01, probability)), 6)


def market_midpoint(book):
    if book["bid"] and book["ask"] and book["bid"][0][0] < book["ask"][0][0]:
        return (book["bid"][0][0] + book["ask"][0][0]) / 2
    return None


def market_adjusted_probability(index_up, midpoint, *, market_weight=BASE_MARKET_WEIGHT):
    if index_up is None or midpoint is None:
        return None
    return (1 - market_weight) * Decimal(str(index_up)) + market_weight * midpoint


def confirms_direction(history, side, now):
    latest = max((stamp for stamp in history if stamp <= now), default=0)
    if not 0 <= now - latest <= 5 or latest - 10 not in history:
        return False
    move = history[latest]["close"] - history[latest - 10]["close"]
    return move > 0 if side == "UP" else move < 0


def side_probability(up, side):
    if up is None:
        return None
    probability = Decimal(str(up))
    return probability if side == "UP" else 1 - probability


class DecisionJournal:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS late_trend_rounds (
                slug TEXT PRIMARY KEY, round_end REAL NOT NULL, payout TEXT, next_poll REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS late_trend_checkpoints (
                slug TEXT NOT NULL, checkpoint INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (slug, checkpoint)
            );
            CREATE INDEX IF NOT EXISTS late_trend_round_end ON late_trend_rounds (round_end DESC);
        """)

    def checkpoints(self, slug):
        return {row[0] for row in self.conn.execute("SELECT checkpoint FROM late_trend_checkpoints WHERE slug = ?", (slug,))}

    def save(self, slug, end, checkpoint, payload):
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO late_trend_rounds (slug, round_end) VALUES (?, ?)", (slug, end))
            self.conn.execute("INSERT OR IGNORE INTO late_trend_checkpoints VALUES (?, ?, ?)",
                              (slug, checkpoint, json.dumps(payload, default=str, allow_nan=False)))

    def due(self, now):
        return [row[0] for row in self.conn.execute("""
            SELECT slug FROM late_trend_rounds WHERE payout IS NULL AND round_end <= ? AND next_poll <= ?
            ORDER BY next_poll, round_end LIMIT 4
        """, (now, now))]

    def tried(self, slug, now):
        with self.conn:
            self.conn.execute("UPDATE late_trend_rounds SET next_poll = ? WHERE slug = ?", (now + 60, slug))

    def settle(self, slug, payout):
        with self.conn:
            self.conn.execute("UPDATE late_trend_rounds SET payout = ? WHERE slug = ? AND payout IS NULL",
                              (str(payout), slug))

    def rows(self, round_limit=-1):
        for slug, end, payout, checkpoint, payload in self.conn.execute("""
            SELECT r.slug, r.round_end, r.payout, c.checkpoint, c.payload
            FROM (SELECT * FROM late_trend_rounds ORDER BY round_end DESC, slug LIMIT ?) r
            JOIN late_trend_checkpoints c ON c.slug = r.slug
            ORDER BY r.round_end DESC, r.slug, c.checkpoint DESC
        """, (round_limit,)):
            yield {"slug": slug, "round_end": end, "payout": payout, "checkpoint": checkpoint, **json.loads(payload)}


def calibration(rows):
    results = []
    samples = {seconds: [] for seconds in CHECKPOINTS}
    for row in rows:
        if row["payout"] is not None and Decimal(row["payout"]) in (0, 1) and row.get("probability_up") is not None:
            samples[row["checkpoint"]].append((row["probability_up"], float(row["payout"]), row.get("market_mid")))
    for checkpoint, sample in samples.items():
        paired = [(forecast, actual, float(mid)) for forecast, actual, mid in sample if mid is not None]
        bins = {}
        for forecast, actual, _ in sample:
            bucket = min(9, int(forecast * 10))
            bins.setdefault(bucket, []).append((forecast, actual))
        results.append({
            "checkpoint_seconds_left": checkpoint,
            "sample_count": len(sample),
            "brier": sum((forecast - actual) ** 2 for forecast, actual, _ in sample) / len(sample) if sample else None,
            "paired_quote_count": len(paired),
            "paired_model_brier": sum((forecast - actual) ** 2 for forecast, actual, _ in paired) / len(paired) if paired else None,
            "paired_market_mid_brier": sum((mid - actual) ** 2 for _, actual, mid in paired) / len(paired) if paired else None,
            "bins": [{"lower": bucket / 10, "count": len(values),
                      "mean_forecast": sum(forecast for forecast, _ in values) / len(values),
                      "observed_up_rate": sum(actual for _, actual in values) / len(values)}
                     for bucket, values in sorted(bins.items())],
        })
    return results
