"""Strategy take-profit examples. All prices passed to the model are per contract."""
import math
from itertools import pairwise
from statistics import mean

SOURCE = "KNN take profit"
DEFAULT_MARGIN = 0.01
K = 12
RADIUS = 1.5


def features(history, market, now):
    boundary = int(now) // 60 * 60
    if boundary - 180 < market["start"] or now >= market["end"]:
        return
    # Require the final one-second publication from each completed minute.
    try:
        prices = [history[t]["close"] for t in range(boundary - 301, boundary, 60)]
    except KeyError:
        return
    changes = [b - a for a, b in pairwise(prices)]
    scale = math.sqrt(mean(delta * delta for delta in changes))
    gaps = [p - float(market["target"]) for p in prices[-3:]]
    if not scale or not abs(gaps[0]) > abs(gaps[1]) > abs(gaps[2]):
        return
    return (boundary, (gaps[-1] / scale, (abs(gaps[0]) - abs(gaps[-1])) / (2 * scale),
                       (market["end"] - now) / (market["minutes"] * 60)))


class Model:
    def __init__(self, conn, margin, *, funded=False):
        self.table = "funded_knn_examples" if funded else "knn_examples"
        index = "funded_knn_history" if funded else "knn_history"
        self.conn = conn
        self.margin = float(margin)
        if not math.isfinite(self.margin) or not 0 <= self.margin <= 1:
            raise ValueError("KNN margin must be between 0 and 1 dollar per contract")
        self.training_cutoff = math.inf
        self.trade_from = -math.inf
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.table} (
            slug TEXT, minute INTEGER, market TEXT, side TEXT, end REAL, gap REAL,
            speed REAL, remaining REAL, sale REAL, label REAL, settled REAL,
            PRIMARY KEY(slug, minute, side))""")
        conn.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {self.table}(market,side,settled)")

    def pending(self, now):
        return [row[0] for row in self.conn.execute(
            f"SELECT DISTINCT slug FROM {self.table} WHERE end <= ? AND settled IS NULL", (now,))]

    def settle(self, slug, payout, now):
        with self.conn:
            self.conn.execute(f"""UPDATE {self.table} SET settled=?, label=sale-
                CASE side WHEN 'UP' THEN ? ELSE 1-? END
                WHERE slug=? AND end<=? AND settled IS NULL""", (now, float(payout), float(payout), slug, now))

    def observe(self, market, side, minute, vector, sale, now):
        slug = market["slug"]
        key = f"{market['asset']}-{market['minutes']}"
        with self.conn:
            inserted = self.conn.execute(f"""INSERT OR IGNORE INTO {self.table}
                VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL)""",
                (slug, minute, key, side, market["end"], *vector, sale)).rowcount
        if not inserted or market["start"] < self.trade_from:
            return False
        # Match the held side and target side exactly. One vote per distinct round.
        best = {}
        for other, gap, speed, remaining, quote, label in self.conn.execute(
            f"""SELECT slug,gap,speed,remaining,sale,label FROM {self.table}
               WHERE market=? AND side=? AND slug!=? AND settled<?""",
            (key, side, slug, min(now, self.training_cutoff))):
            if (gap > 0) - (gap < 0) != (vector[0] > 0) - (vector[0] < 0):
                continue
            distance = math.dist((*vector, sale * 10), (gap, speed, remaining, quote * 10))
            if distance <= RADIUS and (other not in best or distance < best[other][0]):
                best[other] = (distance, label)
        neighbors = sorted(best.values(), key=lambda item: item[0])[:K]
        return len(neighbors) == K and mean(label for _, label in neighbors) > self.margin
