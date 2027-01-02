from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from itertools import pairwise
from pathlib import Path
from statistics import median

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import (
    hypervisor,
    knn_exit,
    late_trend,
    late_trend_timing,
    volatility,
)
from .status_context import ET
from .venue import ResolutionCheck, SendBlocked, VenueError, levels_for, num, yes_side

D = Decimal
CENT = D("0.01")
FEE = D("0.0695")
PER_ORDER, EXPOSURE, DEFAULT_DAILY_LOSS_LIMIT, CAPITAL = D(10), D(15), D(10), D(100)
MAX_FUNDED_PER_BUY = D(50)
MAX_FUNDED_EXPOSURE = D(200)
ACTIVE = {"working", "partial", "submitting", "submitted", "uncertain"}
JOURNAL_ERRORS = (sqlite3.Error, ValueError, TypeError, OverflowError)
AUTO_CASH_OUT, AUTO_CASH_OUT_PRICE = "99¢ cash-out", D(".99")
LATE_TREND_CASH_OUT, LATE_TREND_CASH_OUT_PRICE = "Late Trend cash-out", D(".95")
MANUAL_DESK = "manual_desk"
MARKET_KEYS = FUNDED_MARKET_KEYS = ("BTC-15", "ETH-15")
RETIRED_SHORT_KEYS = ("BTC-5", "ETH-5")
RETIRED_HOURLY_KEYS = ("BTC-60", "ETH-60")
RETIRED_MARKET_KEYS = (*RETIRED_SHORT_KEYS, *RETIRED_HOURLY_KEYS)
DEFAULT_STRATEGY_SPREAD, MAX_STRATEGY_SPREAD, SCALP_MIN_NET = D(".02"), D(".05"), D(".01")
SCALP_STOP_GRACE, SCALP_STOP_CONFIRM, SCALP_HARD_STOP_GAP = 8, 3, D(".04")
RANGE_LOOKBACK, RANGE_MAX_HOLD, RANGE_CLOSE_BUFFER = 30, 45, 40
RANGE_MIN_MOVE, RANGE_MAX_TARGET = D(".08"), D(".55")
SNIPE_RANGE_SECONDS = 120
SNIPE, SNIPE_TAKE_PROFIT = "snipe", "Snipe take profit"
SIZING_TESTS = frozenset({"snipe_scale", "snipe_runner", "snipe_recovery", "loss_recovery"})
FUNDED_TESTS = frozenset({
    *SIZING_TESTS, "snipe_trend", "snipe_edge_filter",
    "late_trend_momentum", "late_trend_hedge", "late_trend_offer_band", "late_trend_risk_cap", "late_trend_loss_pause",
})
SNIPE_RECOVER = "Snipe cost recovery"
SNIPE_REVERSAL, SNIPE_FAST_REVERSAL = "Snipe reversal", "Snipe high-velocity reversal"
SNIPE_TRIMS = {SNIPE_REVERSAL, SNIPE_FAST_REVERSAL}
SNIPE_RETEST, SNIPE_CONTINUE = "Snipe retest", "Snipe continued decline"
SNIPE_REVERSAL_EXITS = {*SNIPE_TRIMS, SNIPE_CONTINUE}
SNIPE_EXIT_SOURCES = {SNIPE_TAKE_PROFIT, SNIPE_RECOVER, SNIPE_RETEST, *SNIPE_REVERSAL_EXITS}
SNIPE_CONTINUATION_DROP = D(".03")
SNIPE_MIN_CHANCE, SNIPE_TAKE_PRICE, SNIPE_MIN_NET = D(".65"), D(".85"), D(".05")
SNIPE_TEST_BUDGET = D(5)
SNIPE_STOP_DISTANCE = D(".05")
SNIPE_MIN_REWARD_RATIO = D("1.5")
SNIPE_SCALE_LOSS_LIMIT = D(20)
SNIPE_SCALE_SPREAD = D(".03")
SNIPE_REVERSAL_PRICE, SNIPE_FAST_PRICE = D(".35"), D(".50")
SNIPE_CLOSE_BUFFER = 10
SNIPE_ENTRY_DELAY = 20
CONFIDENCE_SAMPLE_GAP = 3
LATE_TREND = "late_trend"
LATE_TREND_CASH_OUT_CLOSE_BUFFER = 10
RUG_CASH_OUT = "Rug cash-out"
SLOW_REVERSAL_EXIT = "Slow-reversal exit"
LATE_TREND_HEDGE = "Late Trend partial hedge"
LATE_TREND_HEDGE_DROP, LATE_TREND_HEDGE_FLOOR = D(".10"), D(".20")
HOURLY_LATE_TREND = "late_trend_hourly"
HOURLY_CASH_OUT = "1h Late Trend 45¢ cash-out"
HOURLY_EXIT_BID = D(".45")
LATE_TREND_MINUTES, LATE_TREND_CLOSE_BUFFER = 15, 180
DEFAULT_LATE_TREND_START = 480
DEFAULT_LATE_TREND_SPREAD = D(".03")
LATE_TREND_MAX_PRICE = D(".98")
LATE_TREND_OFFER_LOW, LATE_TREND_OFFER_HIGH = D(".80"), D(".90")
LATE_TREND_CONFIDENCE_RAMP_START = 300
LATE_TREND_OPEN_CONFIDENCE, LATE_TREND_CLOSE_CONFIDENCE = D(".80"), D(".75")
LATE_TREND_FULL_SIZE_CONFIDENCE = D(".95")
LATE_TREND_MIN_SIZE_FRACTION = D(".50")
LATE_TREND_RISK_FRACTION = D(".10")
LATE_TREND_STABLE_SECONDS = 10
MAX_LATE_TREND_START = LATE_TREND_MINUTES * 60 - LATE_TREND_CLOSE_BUFFER - LATE_TREND_STABLE_SECONDS - 1
RUG_LOOKBACK, RUG_CONFIRM = 10, 3
RUG_MIN_INDEX_MOVE, RUG_NOISE_MULTIPLE = .0005, 5
RUG_BID_DROP = D(".10")
DEFAULT_LATE_TREND_PERCENT = D("5")
DEFAULT_FUNDED_LATE_TREND_BUDGET = D("8")
DEFAULT_FUNDED_LATE_TREND_PERCENT = D("4")
DEFAULT_PAPER_SETTINGS = {
    "strategy_spread": str(DEFAULT_LATE_TREND_SPREAD), "late_trend_percent": str(DEFAULT_LATE_TREND_PERCENT),
    "late_trend_start_after": DEFAULT_LATE_TREND_START, "late_trend_momentum": True, "late_trend_dynamic_sizing": True,
    "late_trend_rug_test": True, "late_trend_slow_reversal": True,
    "hypervisor_enabled": True, "hypervisor_reference_balance": "1000",
}
# Keep historical comparisons independent of new installation preferences.
REPLAY_PAPER_SETTINGS = {"late_trend_start_after": 600, "late_trend_percent": "1", "strategy_spread": ".02"}
ETH_15_PAPER_ENTRY_CAP = D("5")
log = logging.getLogger("roundline")


@dataclass(frozen=True)
class StrategyProfile:
    min_price: Decimal
    max_price: Decimal
    entry_window: int = 60
    order_lifetime: int = 12


STRATEGY_PROFILES = {
    "scalp": StrategyProfile(D(".85"), D(".97")),
    "range_scalp": StrategyProfile(D(".25"), D(".45"), entry_window=90, order_lifetime=8),
}
FUNDED_STRATEGIES = (LATE_TREND, SNIPE)
STRATEGIES = (*FUNDED_STRATEGIES, *STRATEGY_PROFILES)
# Display order must not change which Paper strategy gets the first attempt in a round.
PAPER_SCAN_ORDER = (*STRATEGY_PROFILES, LATE_TREND, SNIPE)
TIME_OF_DAY = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


def et_date(timestamp):
    return datetime.fromtimestamp(timestamp, ET).date()


def et_day_bounds(today):
    # New York midnights can be 23 or 25 hours apart.
    start = datetime.combine(today, datetime.min.time(), ET)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def realized_drawdowns(recent, now, midnight):
    """Calculate today's net and drawdown alongside the elapsed-hour windows."""
    # Reconciliation can append older exits. Preserve journal order for equal timestamps.
    recent.sort(key=lambda item: item[0])
    daily = peak = rolling_24h = rolling_72h = D(0)
    cutoff = now - 86400
    for stamp, pnl in recent:
        if stamp >= midnight:
            daily += pnl
            peak = max(peak, daily)
        # Preserve the calendar day's recorded exits if the clock moves back.
        # Elapsed windows always end at the current instant.
        if stamp > now:
            continue
        # Gains reduce the decline to zero at a new peak, never below it.
        rolling_72h = max(D(0), rolling_72h - pnl)
        if stamp > cutoff:
            rolling_24h = max(D(0), rolling_24h - pnl)
    return daily, peak - daily, {"24h": rolling_24h, "72h": rolling_72h}


def snipe_trim_size(position, market):
    qty = num(position["qty"])
    step, minimum = num(market["step"]), num(market["minimum"])
    if "snipe_trim_left" in position:
        left = num(position["snipe_trim_left"])
        # A partial full exit can leave exactly one lot, with no second lot to preserve.
        if left == qty and left >= minimum:
            return floor_step(left, step)
        return left if minimum <= left <= qty - minimum else D(0)
    half = floor_step(qty / 2, step)
    return half if min(half, qty - half) >= minimum else floor_step(qty, step)


def snipe_recovery_size(position, market, limit):
    """Cover the full fee-inclusive entry cost at the target, leaving a tradable remainder."""
    step, minimum = num(market["step"]), num(market["minimum"])
    # Above 50¢ a better fill also lowers the fee. Allow half a cent for fee rounding.
    net_price = limit - FEE * limit * (1 - limit)
    quantity = ceil_step((num(position["basis"]) + CENT / 2) / net_price, step)
    return quantity if minimum <= quantity <= num(position["qty"]) - minimum else D(0)


def fee(quantity, price):
    return (FEE * quantity * price * (1 - price)).quantize(CENT, rounding=ROUND_HALF_EVEN)


def late_trend_break_even(quantity, price, depth, preview_fee=D(0)):
    # Keep the full-order check if liquidity returns. A cent-rounded fee can
    # cost more per contract on the partial fill currently available.
    cost = price + max(preview_fee, fee(quantity, price)) / quantity
    if 0 < depth < quantity:
        cost = max(cost, price + fee(depth, price) / depth)
    return cost


def reserve(quantity, limit):
    return quantity * limit + (FEE * quantity / 4).quantize(CENT, rounding=ROUND_CEILING)


def remaining_reserve(order):
    return reserve(num(order["qty"]) - num(order["filled"]), num(order["limit"]))


def reserved_buys(orders):
    return sum((remaining_reserve(order) for order in orders if order["action"] == "buy"), D(0))


def floor_step(value, step):
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_step(value, step):
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def unfilled_ioc(order):
    return (order["kind"] == "immediate" and order["state"] in {"canceled", "expired"}
            and num(order["filled"]) == 0)


def retry_snipe_entry(orders, book):
    if len(orders) != 1:
        return False
    [prior] = orders
    return (prior["source"] == SNIPE and unfilled_ioc(prior)
            and book["time"] > prior.get("snipe_book_time", prior["created"]))


def estimate_size(budget, limit, step):
    quantity = floor_step(budget / (limit + FEE / 4), step)
    if quantity > 0 and reserve(quantity, limit) > budget:
        quantity = max(D(0), floor_step((budget - CENT) / (limit + FEE / 4), step))
    return quantity


def recovery_budget(market, cap, price, target, deficit, *, maker=False):
    """Leave room under the normal cap to earn the base gain plus the outstanding loss."""
    base = floor_step(cap / 2, CENT)
    step = num(market["step"])
    quantity = estimate_size(base, price, step)
    if quantity < num(market["minimum"]):
        raise TradeError("Loss recovery base is below the market minimum")
    if not deficit:
        return base
    entry_rate = D(0) if maker else FEE * price * (1 - price)
    gain = target - price - entry_rate - FEE * target * (1 - target)
    if gain <= 0:
        raise TradeError("Loss recovery needs a positive target gain after fees")
    base_gain = quantity * (target - price) - (0 if maker else fee(quantity, price)) - fee(quantity, target)
    # Allow half a cent per modeled fee and one cent for the buy reserve.
    needed = ceil_step((base_gain + deficit + CENT) / gain, step)
    return min(cap, ceil_step(reserve(needed, price) + CENT, CENT))


def market_key(market):
    return f"{market['asset']}-{market['minutes']}"


def elapsed_label(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def strategy_deadline(market, strategy):
    if strategy == SNIPE:
        return market["end"] - SNIPE_CLOSE_BUFFER
    if strategy != LATE_TREND:
        return market["end"] - STRATEGY_PROFILES[strategy].entry_window
    if market["minutes"] != LATE_TREND_MINUTES:
        raise TradeError("Late Trend is available on 15-minute rounds only")
    return market["end"] - LATE_TREND_CLOSE_BUFFER


def late_trend_window_open(market, now, *, starts_after=DEFAULT_LATE_TREND_START):
    return (market["minutes"] == LATE_TREND_MINUTES
            and market["end"] - market["start"] == LATE_TREND_MINUTES * 60
            and market["start"] + starts_after <= now < market["end"] - LATE_TREND_CLOSE_BUFFER)


def late_trend_threshold(seconds_remaining):
    ramp_seconds = LATE_TREND_CONFIDENCE_RAMP_START - LATE_TREND_CLOSE_BUFFER
    elapsed = min(ramp_seconds, max(0, LATE_TREND_CONFIDENCE_RAMP_START - seconds_remaining))
    return LATE_TREND_OPEN_CONFIDENCE - (
        (LATE_TREND_OPEN_CONFIDENCE - LATE_TREND_CLOSE_CONFIDENCE) * num(elapsed) / ramp_seconds
    )


def require_late_trend_window(market, now, *, starts_after):
    if not late_trend_window_open(market, now, starts_after=starts_after):
        raise TradeError(f"Late Trend requires a 15-minute round from {elapsed_label(starts_after)} elapsed "
                         f"until {elapsed_label(LATE_TREND_CLOSE_BUFFER)} remaining")


def validate_late_trend_start(seconds):
    if type(seconds) is not int or not 0 <= seconds <= MAX_LATE_TREND_START:
        raise TradeError(f"Late Trend start must be between 0:00 and {elapsed_label(MAX_LATE_TREND_START)} elapsed")


def quote_age(book, now):
    return now - book.get("observed", book["time"])


def usable_book(book, now):
    return bool(book and book["open"] and now - book["time"] >= -1 and -1 <= quote_age(book, now) <= 5)


def jsonify(value):
    return json.dumps(value, default=str, separators=(",", ":"), allow_nan=False)


class TradeError(ValueError):
    pass


class ExitSignalChanged(TradeError):
    """The drafted sale no longer has a qualifying signal."""


class SnipeExitChanged(ExitSignalChanged):
    """The drafted sale no longer matches the current Snipe exit plan."""


class EntryPriceOutsideBand(TradeError):
    def __init__(self, price, profile):
        self.price = price
        band = f"{profile.min_price * 100:.0f}–{profile.max_price * 100:.0f}¢"
        super().__init__(f"Waiting for a {band} maker bid")


def validate_schedule(schedule, strategies=None):
    if schedule is None:
        return
    if len(schedule) < 2 or not set(schedule) <= set(STRATEGIES):
        raise TradeError("Set start times for at least two strategies")
    if strategies is not None and set(schedule) != set(strategies):
        raise TradeError("Schedule only the selected funded strategies and give each a start time")
    if any(not re.fullmatch(TIME_OF_DAY, value) for value in schedule.values()):
        raise TradeError("Use 24-hour HH:MM start times")
    if len(set(schedule.values())) != len(schedule):
        raise TradeError("Each strategy needs a different start time")


def scheduled_strategy(schedule, now):
    if schedule is None:
        return None
    minute = datetime.fromtimestamp(now, ET).strftime("%H:%M")
    # Starts earlier today outrank yesterday's starts. Before the first, wrap overnight.
    return max(schedule, key=lambda name: (schedule[name] <= minute, schedule[name]))


class OffHours(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = Field(default=False, strict=True)
    start: str = Field(default="21:00", pattern=TIME_OF_DAY)
    end: str = Field(default="09:00", pattern=TIME_OF_DAY)
    percent: Decimal = Field(default=D(50), ge=CENT, le=100, decimal_places=2)

    @model_validator(mode="after")
    def distinct_times(self):
        if self.start == self.end:
            raise ValueError("Off-hours start and end must differ")
        return self

    def percent_at(self, now):
        if not self.enabled:
            return D(100)
        minute = datetime.fromtimestamp(now, ET).strftime("%H:%M")
        if self.start < self.end:
            active = self.start <= minute < self.end
        else:
            active = minute >= self.start or minute < self.end
        return self.percent if active else D(100)

    def budget(self, amount, now):
        percent = self.percent_at(now)
        return amount if percent == 100 else floor_step(amount * percent / 100, CENT)


@dataclass(frozen=True)
class FundedAutomation:
    id: str
    markets: frozenset[str]
    strategies: frozenset[str]
    budget: Decimal
    max_orders: int | None
    started: float
    expires: float | None
    late_trend_percent: Decimal
    late_trend_rug_test: bool
    late_trend_start_after: int
    late_trend_slow_reversal: bool
    late_trend_dynamic_sizing: bool = False
    hypervisor_cap: bool = False
    hypervisor_reference_balance: Decimal | None = None
    late_trend_start_auto: bool = False
    max_spread: Decimal = DEFAULT_STRATEGY_SPREAD
    late_trend_edge_filter: bool = False
    schedule: dict[str, str] | None = None
    tests: frozenset[str] = frozenset()
    knn_margin: Decimal | None = None
    off_hours: OffHours = OffHours()
    revision: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass(frozen=True)
class ConfidenceStreak:
    slug: str
    side: str | None
    started: float | None
    latest: float
    source_times: tuple[int, float]


class Ledger:
    """A single app worker owns the transaction journal for both isolated modes."""

    def __init__(self, path, *, paper_defaults=DEFAULT_PAPER_SETTINGS):
        self.conn = sqlite3.connect(path)
        self.save_ms = deque(maxlen=2048)
        self.funded_save_failed = False
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS ledger (mode TEXT PRIMARY KEY, journal TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS alerts (id TEXT PRIMARY KEY, ts REAL, payload TEXT NOT NULL)")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS mrea (
            asset TEXT, minutes INTEGER, ts REAL, payload TEXT NOT NULL, PRIMARY KEY (asset, minutes)
        )""")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS tradevisor (
            asset TEXT, minutes INTEGER, ts REAL, payload TEXT NOT NULL, PRIMARY KEY (asset, minutes)
        )""")
        self.late_trend = late_trend.DecisionJournal(self.conn)
        self.late_trend_timing = late_trend_timing.Model(self.conn)
        self.prices = hypervisor.PriceJournal(self.conn)
        self.conn.commit()
        # Keep dashboard refreshes and settlement polls independent of settled history.
        with self.conn:
            self.conn.execute("BEGIN")
            self.conn.execute("CREATE INDEX IF NOT EXISTS alerts_recent ON alerts(ts DESC)")
            self.conn.execute("""CREATE INDEX IF NOT EXISTS late_trend_pending
                                 ON late_trend_rounds(next_poll, round_end) WHERE payout IS NULL""")
        self.data = {}
        for mode in ("paper", "live"):
            row = self.conn.execute("SELECT journal FROM ledger WHERE mode = ?", (mode,)).fetchone()
            self.data[mode] = json.loads(row[0]) if row else {
                "cash": "100", "started": time.time(), "positions": {}, "orders": {},
                "blotter": [], "events": [], "halt": False, "spent_depth": {}, "account": None,
            }
            if row is None and mode == "paper":
                self.data[mode].update(paper_defaults)
            for order in self.data[mode]["orders"].values():
                if order["state"] == "submitting":
                    order["state"] = "uncertain"
                    self.data[mode]["halt"] = True
            self.save(mode)

    def save(self, mode):
        started = time.perf_counter()
        try:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO ledger VALUES (?, ?)", (mode, jsonify(self.data[mode])))
        except JOURNAL_ERRORS:
            if mode == "live":
                self.data[mode]["halt"] = True
                self.funded_save_failed = True
                log.error("Funded journal write failed. Entries suspended until worker restart and reconciliation.")
            raise
        self.save_ms.append((time.perf_counter() - started) * 1000)

    def alerts(self):
        return [json.loads(row[0]) for row in self.conn.execute("SELECT payload FROM alerts ORDER BY ts DESC LIMIT 100")]

    def import_alerts(self, alerts):
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO alerts VALUES (?, ?, ?)",
                                  ((a["id"], a["timestamp"], jsonify(a)) for a in alerts if a.get("kind") not in ("mrea", "tradevisor")))
            self.conn.executemany("""
                INSERT INTO mrea VALUES (?, ?, ?, ?)
                ON CONFLICT (asset, minutes) DO UPDATE SET ts = excluded.ts, payload = excluded.payload
                WHERE excluded.ts > mrea.ts
            """, ((a["asset"], a["minutes"], a["timestamp"], jsonify(a)) for a in alerts if a.get("kind") == "mrea"))
            self.conn.executemany("""
                INSERT INTO tradevisor VALUES (?, ?, ?, ?)
                ON CONFLICT (asset, minutes) DO UPDATE SET ts = excluded.ts, payload = excluded.payload
                WHERE excluded.ts > tradevisor.ts
            """, ((a["asset"], a["minutes"], a["timestamp"], jsonify(a)) for a in alerts if a.get("kind") == "tradevisor"))

    def mrea(self, asset, minutes, now):
        row = self.conn.execute("SELECT payload FROM mrea WHERE asset = ? AND minutes = ?", (asset, minutes)).fetchone()
        if row is None:
            return None
        update = json.loads(row[0])
        update["stale"] = not -5 <= now - update["timestamp"] <= minutes * 120
        return update

    def tradevisor(self, asset, minutes, now):
        row = self.conn.execute("SELECT payload FROM tradevisor WHERE asset = ? AND minutes = ?", (asset, minutes)).fetchone()
        if row is None:
            return None
        update = json.loads(row[0])
        update["stale"] = not -5 <= now - update["timestamp"] <= minutes * 120
        return update


class Engine:
    def __init__(self, ledger, venue, *, demo=False, recording: Path | None = None, clock=time.time,
                 paper_scalp_guard=True, late_trend_journal=True, late_trend_comparison_market=None,
                 paper_eth15_entry_guard=False, knn_margin=None):
        self.ledger = ledger
        saved_knn = ledger.data["paper"].get("knn_settings")
        self.paper_knn_enabled = knn_margin is not None or bool(saved_knn and saved_knn["enabled"])
        if knn_margin is None and saved_knn:
            knn_margin = saved_knn["margin"]
        self.live_knn = None
        self.knn = knn_exit.Model(ledger.conn, knn_margin) if knn_margin is not None else None
        self.venue = venue
        self.demo = demo
        self.recording = recording
        self.recording_failed = False
        self.clock = clock
        self.paper_scalp_guard = paper_scalp_guard
        self.late_trend_journal = late_trend_journal
        self.late_trend_comparison_market = late_trend_comparison_market
        self.paper_eth15_entry_guard = paper_eth15_entry_guard
        self.late_trend_eligible = set() if late_trend_comparison_market else None
        self.checkpoint_slug = None
        self.saved_checkpoints = set()
        self.lock = asyncio.Lock()
        self.upgrade_pending = False
        self.restarting = False
        self.pause_generation = 0
        self.disarm_generation = 0
        self.active = {}
        self.markets = {}
        self.books = {}
        self.reference = defaultdict(dict)
        self.tape = defaultdict(lambda: deque(maxlen=80))
        self.midpoints = defaultdict(lambda: deque(maxlen=60))
        self.range_midpoints = defaultdict(lambda: deque(maxlen=RANGE_LOOKBACK + 2))
        self.signals = {}
        self.signal_keys = set()
        self.running = dict.fromkeys(STRATEGIES, False)
        self.spread = num(self.state("paper").get("strategy_spread", DEFAULT_STRATEGY_SPREAD))
        self.previews = {}
        self.account = None
        self.account_expected = False
        self.account_balance = None
        self.account_seen = 0.0
        self.balance_generation = 0
        self.maintenance_seen = None
        self.private_online = False
        self.live_armed = False
        self.automation: FundedAutomation | None = None
        self.automation_reason = "Off"
        self.funded_signals = {}
        self.next_funded_scan = {}
        self.late_trend_streaks: dict[str, ConfidenceStreak] = {}
        self.paper_trend_streaks: dict[str, ConfidenceStreak] = {}
        self.live_trend_streaks: dict[str, ConfidenceStreak] = {}
        self.feed_note = "Connecting to Polymarket US"
        self.relay_status = "Relay off"
        self.last_exit = {}
        self.volatility_settings = {
            "paper": volatility.Settings.model_validate(self.state("paper").get("volatility_settings", {})),
            "live": volatility.Settings(),
        }
        self.volatility_started = dict.fromkeys(self.volatility_settings, self.clock())
        self.volatility_positions = {}
        self.volatility_next_attempt = {}
        self.settlement_attempts = {}
        self.recorded_settlements = set()
        self.order_poll = {}
        self.order_recovery_poll = {}

    def state(self, mode):
        return self.ledger.data[mode]

    def set_paper_strategy(self, name, enabled):
        self.running[name] = enabled

    def hypervisor_sample(self, market):
        slug = market["slug"]
        return hypervisor.observe(market, self.books.get(slug), self.reference.get(market["asset"], {}),
                                  self.range_midpoints.get(slug, ()), self.clock())

    def capture_prices(self):
        for slug in self.active.values():
            market = self.markets.get(slug)
            if hypervisor.supported(market) and market["start"] <= self.clock() < market["end"]:
                self.ledger.prices.save(market, self.hypervisor_sample(market), self.books.get(slug), self.demo)

    def paper_hypervisor_reference_balance(self):
        balance = self.state("paper").get("hypervisor_reference_balance")
        return num(balance) if balance is not None else None

    def set_paper_hypervisor_reference_balance(self, balance):
        self.state("paper")["hypervisor_reference_balance"] = str(balance) if balance is not None else None
        self.ledger.save("paper")

    def off_hours(self, mode):
        if mode == "live" and self.automation:
            return self.automation.off_hours
        return OffHours.model_validate(self.state(mode).get("off_hours", {}))

    def strategy_test(self, mode, name):
        if mode == "paper":
            return self.state(mode).get(name, False)
        return bool(self.automation and name in self.automation.tests)

    def paper_snipe_scale(self, strategy):
        return strategy == SNIPE and self.state("paper").get("snipe_scale", False)

    def hypervisor_plan(self, market, strategy, side, budget, price, *, mode="paper", exclude=None):
        state = self.state(mode)
        slug = market["slug"]
        scale_test = strategy == SNIPE and self.strategy_test(mode, "snipe_scale")
        orders = [o for o in state["orders"].values() if o is not exclude and o["slug"] == slug and o["action"] == "buy"]
        if any(o["source"] != strategy or not o.get("hypervisor") for o in orders):
            raise TradeError("Another entry already owns this round")
        # The first attempt owns the round even after an exit, restart or settings change.
        if mode == "paper" and orders and orders[0].get("late_trend_hypervisor") == "cap_only":
            raise TradeError("Late Trend entry cap only allows one attempt per round")
        if any(o["hypervisor"].get("snipe_scale", False) != scale_test for o in orders):
            raise TradeError("Wait for the next round after changing the Snipe scale-in test")
        if mode == "live" and (not scale_test or not self.automation or any(
                o.get("automation_id") != self.automation.id for o in orders)):
            raise TradeError("Scale-in requires the original funded session")
        if any(o is not exclude for o in self.active_orders(mode, slug)):
            raise TradeError("Waiting for the current round order")
        position = state["positions"].get(slug)
        if position and not position.get("hypervisor"):
            raise TradeError("Existing position is outside the hypervisor")
        if strategy == SNIPE:
            if retry_snipe_entry(orders, self.books[slug]):
                orders = []
            elif len(orders) >= 2 and unfilled_ioc(orders[0]) and num(orders[1]["filled"]) > 0:
                orders = orders[1:]
            if orders and (self.strategy_test(mode, "snipe_recovery") or any(o.get("snipe_recovery") for o in orders)):
                raise TradeError("Snipe recovery sizing allows one filled entry per round")
        if orders and (self.strategy_test(mode, "loss_recovery") or any(o.get("loss_recovery") for o in orders)):
            raise TradeError("Loss recovery allows one filled entry per round")
        stage = "entry"
        reference = (self.paper_hypervisor_reference_balance() if mode == "paper"
                     else self.automation.hypervisor_reference_balance)
        if scale_test:
            if not hypervisor.supported(market) or market["minutes"] != 15 or self.strategy_test(mode, "snipe_runner"):
                raise TradeError("Snipe scale-in needs a 15-minute market and the standard exit")
            # The cap-only test uses a $100 sizing reference. Keep tighter configured
            # allowances and the separate Paper hypervisor's sizing and stop if enabled.
            if not (state.get("hypervisor_enabled") if mode == "paper" else self.automation.hypervisor_cap):
                reference = CAPITAL if reference is None else min(CAPITAL, reference)
            first_cap = self.off_hours(mode).budget(min(SNIPE_TEST_BUDGET, self.per_buy_limit(mode)), self.clock())
            budget = min(budget, first_cap * D("1.5"))
        if reference is not None:
            budget = min(budget, reference)
        if orders:
            first = orders[0]
            if num(first["filled"]) <= 0 or side != first["side"]:
                raise TradeError("First entry did not fill on this side")
            budget = min(budget, num(first["hypervisor"]["round_budget"]))
            if reference is not None:
                original = first["hypervisor"].get("reference_balance")
                reference = min(reference, num(original or first["hypervisor"]["round_budget"]))
            if position:
                stage = "scale"
                bids = (self.paper_depth({"action": "sell", "side": side, "slug": slug}, self.books[slug])
                        if mode == "paper" else levels_for(self.books[slug], side, "sell"))
                bid = next((px for px, depth in bids if depth > 0), D(0))
                if (any(o["hypervisor"]["stage"] != "entry" for o in orders)
                        or self.clock() - position["opened_at"] < 15
                        or bid <= num(position["basis"]) / num(position["qty"])
                        or any(row["slug"] == slug for row in state["blotter"])):
                    raise TradeError("Scale-in needs an improving untrimmed position after 15 seconds")
                if scale_test:
                    held = num(position["qty"])
                    if (len(orders) != 1 or position.get("snipe_custom_exits")
                            or sum(size for px, size in bids if px >= bid) < held
                            or held * bid - fee(held, bid) <= num(position["basis"])):
                        raise TradeError("Snipe needs a profitable full exit at the bid before adding")
            else:
                if scale_test:
                    raise TradeError("Snipe scale-in cannot reopen a closed position")
                stage = "re-entry"
                last_exit = next((row for row in reversed(state["blotter"]) if row["slug"] == slug), None)
                if (any(o["hypervisor"]["stage"] == stage for o in orders) or not last_exit
                        or last_exit["reason"] == "manual" or self.clock() - last_exit["time"] < 45):
                    raise TradeError("Re-entry unavailable or in its 45-second cooldown")
        spent = sum((num(o["gross"]) + num(o["fees"]) for o in orders), D(0))
        plan = self.hypervisor_allowance(mode, market, side, stage, budget, price, spent, reference=reference,
                                         require_full_size=strategy == LATE_TREND, exclude=exclude)
        if scale_test:
            if plan["sample"]["spread"] > float(SNIPE_SCALE_SPREAD):
                raise TradeError("Snipe scale-in test requires a spread of 3¢ or less")
            cap = first_cap if stage == "entry" else min(first_cap, spent) / 2
            allowed = floor_step(min(cap, num(plan["budget"])), CENT)
            if estimate_size(allowed, price, num(market["step"])) < num(market["minimum"]):
                raise TradeError("Snipe scale-in budget is below market minimum")
            plan.update(snipe_scale=True, budget=str(allowed))
        return plan

    def hypervisor_allowance(self, mode, market, side, stage, budget, price, spent=0, *, reference=None,
                            require_full_size=False, exclude=None):
        sample = self.hypervisor_sample(market)
        fraction, reason = hypervisor.entry(sample, side, stage)
        if not fraction:
            raise TradeError(reason)
        totals = self.metrics(mode, exclude=exclude)
        # The normal budget is already adjusted. Apply the same fraction to a separate
        # reference balance so it cannot bypass the reduction or scale the budget twice.
        sizing_basis = budget if reference is None else self.off_hours(mode).budget(reference, self.clock())
        permitted = min(sizing_basis * fraction, budget - spent, totals["daily_loss_limit"] + totals["loss_check"])
        if not require_full_size:
            permitted = min(permitted, self.buying_headroom(mode, totals))
        permitted = floor_step(permitted, CENT)
        if estimate_size(permitted, price, num(market["step"])) < num(market["minimum"]):
            raise TradeError("Hypervisor budget is below market minimum")
        return {"stage": stage, "round_budget": str(budget), "budget": str(permitted),
                "fraction": str(fraction), "reason": reason, "sample": sample,
                "reference_balance": str(reference) if reference is not None else None}

    def require_funded_volatility_armed(self):
        if (self.demo or self.venue.signer is None or not self.state("live")["account"]
                or not self.live_armed or self.state("live")["halt"]):
            raise TradeError("Connect the account and arm funded entries for volatility cash-out")

    def set_volatility(self, mode, settings):
        if mode == "live" and settings.enabled:
            self.require_funded_volatility_armed()
        if settings == self.volatility_settings[mode]:
            return
        self.volatility_settings[mode] = settings
        self.volatility_started[mode] = self.clock()
        for ident in list(self.volatility_positions):
            if ident[0] == mode:
                del self.volatility_positions[ident]
                self.volatility_next_attempt.pop(ident, None)
        if mode == "paper":
            self.state(mode)["volatility_settings"] = settings.model_dump()
        self.event(mode, f"{volatility.SOURCE} {'enabled' if settings.enabled else 'disabled'}")
        self.ledger.save(mode)

    def paper_knn_status(self):
        return {"enabled": self.paper_knn_enabled,
                "margin": self.knn.margin if self.knn else knn_exit.DEFAULT_MARGIN}

    def set_paper_knn(self, enabled, margin):
        self.knn = knn_exit.Model(self.ledger.conn, margin)
        self.paper_knn_enabled = enabled
        self.state("paper")["knn_settings"] = {"enabled": enabled, "margin": str(margin)}
        self.event("paper", f"{knn_exit.SOURCE} {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def set_paper_strategy_spread(self, spread):
        if spread != self.spread:
            self.spread = spread
            self.state("paper")["strategy_spread"] = str(spread)
            self.event("paper", f"Maximum strategy spread set to {spread * 100:.0f}¢")
            self.ledger.save("paper")

    def volatility_status(self, mode, position):
        slug = position["slug"]
        active = self.active_orders(mode, slug) if mode == "live" else []
        pending = next((order for order in active if order["source"] == volatility.SOURCE), None)
        if pending:
            return {**pending["volatility"], "status": "Awaiting reconciliation",
                    "reason": pending["message"] or pending["state"]}
        if (position["source"] == MANUAL_DESK or not self.volatility_settings[mode].enabled or position["key"] not in (*MARKET_KEYS, *RETIRED_SHORT_KEYS)
                or self.clock() >= position["end"]):
            return None
        return self.volatility_positions.get((mode, slug), {"status": "Monitoring", "reason": "Waiting for an observation"})

    def volatility_reading(self, mode, position):
        asset = position["key"].split("-")[0]
        return volatility.assess(self.reference.get(asset, {}), position["side"], self.clock(),
                                 self.volatility_settings[mode],
                                 max(self.volatility_started[mode], position.get("opened_at", 0)))

    def update_volatility_status(self, mode, position, reading, status, reason, *, bid=None, quantity=None):
        ident = (mode, position["slug"])
        prior = self.volatility_positions.get(ident, {})
        details = {"status": status, "reason": reason, "stamp": reading.stamp, "ratio": reading.ratio,
                   "adverse_bps": reading.adverse_bps, "count": reading.count, "bid": bid, "quantity": quantity}
        self.volatility_positions[ident] = details
        if status != "Monitoring" and (status, reason) != (prior.get("status"), prior.get("reason")):
            ratio = "unavailable" if reading.ratio is None else f"{reading.ratio:.2f}×"
            adverse = "unavailable" if reading.adverse_bps is None else f"{reading.adverse_bps:.1f} bp"
            quote = "unavailable" if bid is None else f"{bid * 100:g}¢"
            self.event(mode, f"{position['key']} {position['side']} · {volatility.SOURCE} · {status} · {reason} · "
                       f"ratio {ratio}, adverse {adverse}, {reading.count} confirmations, "
                       f"{position['qty'] if quantity is None else quantity} contracts, bid {quote}")
            self.ledger.save(mode)

    def update_account_balance(self, balance):
        self.account = balance.buying_power
        self.account_balance = balance.current_balance
        self.account_seen = self.clock()
        self.balance_generation += 1
        if self.record_daily_funds("live"):
            # A later deposit or a restart must not erase a lower observation.
            try:
                self.ledger.save("live")
            except JOURNAL_ERRORS as exc:
                raise TradeError("Cannot save daily risk limits. Funded entries suspended") from exc

    async def check_buying_power(self):
        """Keep concurrent private updates and require agreement before relying on a balance."""
        generation = self.balance_generation
        balance = await self.venue.balance()
        if generation == self.balance_generation:
            self.update_account_balance(balance)
        elif self.account != balance.buying_power:
            # The REST response and private update have no shared sequence number.
            raise TradeError("Buying power changed during the balance check")

    async def refresh_funded_balance(self):
        if self.demo or self.venue.signer is None or not self.state("live")["account"]:
            raise TradeError("Connect a verified funded account first")
        try:
            async with asyncio.timeout(5):
                await self.check_buying_power()
        except TradeError:
            raise
        except (VenueError, TimeoutError, ValueError, KeyError, ArithmeticError, TypeError) as exc:
            raise TradeError("Could not refresh the Polymarket US balance") from exc

    def per_buy_limit(self, mode):
        return num(self.state(mode).get("per_buy_limit", PER_ORDER))

    def exposure_limit(self, mode):
        return num(self.state(mode).get("exposure_limit", max(EXPOSURE, self.per_buy_limit(mode)))) if mode == "live" else EXPOSURE

    def buying_headroom(self, mode, totals):
        return min(totals["available"], self.exposure_limit(mode) - totals["exposure"])

    def funded_allocation(self):
        return num(self.state("live").get("allocation", CAPITAL))

    def set_trade_limits(self, mode, per_buy, allocation=None, exposure_limit=None):
        state = self.state(mode)
        state["per_buy_limit"] = str(per_buy)
        if allocation is not None:
            state["allocation"] = str(allocation)
        if exposure_limit is not None:
            state["exposure_limit"] = str(exposure_limit)
        self.event(mode, f"Maximum per buy set to ${per_buy:.2f}"
                   + (f" · Funded allocation ${allocation:.2f}" if allocation is not None else "")
                   + (f" · Exposure cap ${exposure_limit:.2f}" if exposure_limit is not None else ""))
        self.ledger.save(mode)

    def event(self, mode, message, **details):
        events = self.state(mode)["events"]
        events.append({"time": self.clock(), "message": message, **details})
        del events[:-250]

    def daily_loss_base(self, mode, today):
        """Lowest observed cash (Paper) or buying power (Funded) while enabled today."""
        state = self.state(mode)
        if state.get("daily_loss_percent") is None:
            return None
        if mode == "live":
            if self.account is None or et_date(self.account_seen) != today:
                return None
            funds = self.account
        else:
            funds = num(state["cash"])
        low = state.get("daily_funds_low")
        if low and low["date"] == today.isoformat():
            funds = min(funds, num(low["amount"]))
        return max(D(0), funds)

    def record_daily_funds(self, mode):
        state = self.state(mode)
        if state.get("daily_loss_percent") is None:
            return False
        today = et_date(self.clock())
        funds = self.daily_loss_base(mode, today)
        if funds is None:
            return False
        low = state.get("daily_funds_low")
        if low and low["date"] == today.isoformat() and funds == num(low["amount"]):
            return False
        state["daily_funds_low"] = {"date": today.isoformat(), "amount": str(funds)}
        return True

    def set_daily_loss_limit(self, mode, limit, *, percent=None, rolling=None):
        limit = limit.quantize(CENT)
        state = self.state(mode)
        state["daily_loss_limit"] = str(limit)
        state["daily_loss_percent"] = str(percent) if percent is not None else None
        self.record_daily_funds(mode)
        self.event(mode, f"Daily loss limit set to ${limit}"
                   + (f" · Also capped at {percent}% of today's lowest funds" if percent is not None else " · Fixed only"))
        if rolling:
            limits = state.setdefault("rolling_limits", {})
            for window, amount in rolling.items():
                if amount is None:
                    limits.pop(window, None)
                else:
                    limits[window] = str(amount.quantize(CENT))
            self.event(mode, "Rolling drawdown limits · " + " · ".join(
                f"{window} " + (f"${limits[window]}" if window in limits else "off") for window in ("24h", "72h")))
        self.ledger.save(mode)
        if mode == "live" and self.automation and (reason := self.metrics(mode)["loss_limit_reason"]):
            self.stop_funded_automation(reason)

    def change_cash(self, mode, cash):
        # Capture both sides of the first adjustment or settlement after midnight ET.
        # Only the exchange can update the Funded reference.
        if mode == "paper":
            self.record_daily_funds(mode)
        self.state(mode)["cash"] = str(cash)
        if mode == "paper":
            self.record_daily_funds(mode)

    def set_paper_equity(self, amount):
        totals = self.metrics("paper")
        equity = totals["equity"]
        if equity is None:
            raise TradeError("Wait for a current value or settlement on each open paper position")
        if amount == equity:
            return
        cash = totals["cash"] + amount - equity
        if cash < 0:
            raise TradeError("Equity cannot be lower than the value of open paper positions")
        if cash < totals["reserved"]:
            raise TradeError("Equity is too low for the cash reserved by working paper buys")
        self.change_cash("paper", cash)
        self.event("paper", f"Paper equity adjusted from ${equity:.2f} to ${amount:.2f}")
        self.ledger.save("paper")

    def reset_funded_daily_pnl(self):
        state = self.state("live")
        state["daily_pnl_reset"] = {"time": self.clock(), "closed_trades": len(state["blotter"])}
        self.event("live", "Funded daily P&L display reset")
        self.ledger.save("live")

    def paper_late_trend_percent(self):
        return num(self.state("paper").get("late_trend_percent", DEFAULT_PAPER_SETTINGS["late_trend_percent"]))

    def set_paper_late_trend_percent(self, percent):
        self.state("paper")["late_trend_percent"] = str(percent)
        self.event("paper", f"Late Trend size set to {percent}% of available cash")
        self.ledger.save("paper")

    def late_trend_start_auto(self, mode):
        if mode == "live" and self.automation:
            return self.automation.late_trend_start_auto
        return self.state(mode).get("late_trend_start_auto", False)

    def late_trend_manual_start(self, mode):
        if mode == "live" and self.automation:
            return self.automation.late_trend_start_after
        return self.state(mode).get("late_trend_start_after", DEFAULT_LATE_TREND_START)

    def late_trend_timing_selection(self, market):
        if hypervisor.supported(market) and market["minutes"] == LATE_TREND_MINUTES:
            return self.ledger.late_trend_timing.selection(market)
        return None

    def late_trend_start_after(self, mode, market=None):
        if self.late_trend_start_auto(mode):
            selection = self.late_trend_timing_selection(market)
            return selection[0] if selection else late_trend_timing.DEFAULT
        return self.late_trend_manual_start(mode)

    def set_paper_late_trend_start(self, seconds, *, automatic=False):
        if seconds is not None or not automatic:
            validate_late_trend_start(seconds)
            self.state("paper")["late_trend_start_after"] = seconds
        self.state("paper")["late_trend_start_auto"] = automatic
        setting = "Auto" if automatic else f"{elapsed_label(seconds)} elapsed"
        self.event("paper", f"Late Trend start set to {setting}")
        self.ledger.save("paper")

    def paper_late_trend_filter(self):
        return self.state("paper").get("late_trend_edge_filter", False)

    def set_paper_late_trend_filter(self, enabled):
        self.state("paper")["late_trend_edge_filter"] = enabled
        self.event("paper", f"BTC 15m Late Trend edge filter {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def paper_late_trend_dynamic_sizing(self):
        return self.state("paper").get("late_trend_dynamic_sizing", False)

    def set_paper_late_trend_dynamic_sizing(self, enabled):
        self.state("paper")["late_trend_dynamic_sizing"] = enabled
        self.event("paper", f"Late Trend dynamic sizing {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def paper_slow_reversal(self):
        return self.state("paper").get("late_trend_slow_reversal", False)

    def paper_late_trend_momentum(self):
        return self.state("paper").get("late_trend_momentum", False)

    def set_paper_late_trend_momentum(self, enabled):
        self.state("paper")["late_trend_momentum"] = enabled
        self.paper_trend_streaks.clear()
        self.event("paper", f"Late Trend momentum test {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def set_paper_late_trend_offer_band(self, enabled):
        self.state("paper")["late_trend_offer_band"] = enabled
        self.event("paper", f"Late Trend 80–90¢ offer test {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def paper_late_trend_hedge(self):
        return self.state("paper").get("late_trend_hedge", False)

    def set_paper_late_trend_hedge(self, enabled):
        self.state("paper")["late_trend_hedge"] = enabled
        self.event("paper", f"Late Trend partial hedge {'enabled' if enabled else 'disabled'}")
        self.ledger.save("paper")

    def set_paper_slow_reversal(self, enabled):
        self.state("paper")["late_trend_slow_reversal"] = enabled
        self.event("paper", f"Late Trend slow-reversal exit {'enabled' if enabled else 'disabled'} for new positions")
        self.ledger.save("paper")

    def late_trend_rug_test(self, mode):
        if mode == "paper":
            return self.state("paper").get("late_trend_rug_test", False)
        return bool(self.automation and self.automation.late_trend_rug_test)

    def set_paper_late_trend_rug_test(self, enabled):
        self.state("paper")["late_trend_rug_test"] = enabled
        self.event("paper", f"Late Trend rug cash-out test {'enabled' if enabled else 'disabled'} for new positions")
        self.ledger.save("paper")

    def late_trend_budget(self, mode, percent, ceiling=None):
        if mode == "paper":
            # Forecasts also call this on each snapshot. Avoid replaying the P&L history for cash.
            balance = max(D(0), num(self.state("paper")["cash"]) - reserved_buys(self.active_orders("paper")))
        else:
            balance = self.account or D(0)
        if self.state(mode).get("daily_loss_percent") is not None:
            balance = min(balance, self.daily_loss_base(mode, et_date(self.clock())) or D(0))
        limit = self.per_buy_limit(mode)
        if ceiling is not None:
            limit = min(limit, ceiling)
        return floor_step(min(balance * percent / 100, limit), CENT)

    def late_trend_sizing(self, base_budget, confidence, threshold, enabled):
        fraction = D(1)
        if enabled:
            if confidence is None or confidence <= threshold:
                fraction = D(0)
            elif confidence < LATE_TREND_FULL_SIZE_CONFIDENCE:
                progress = (confidence - threshold) / (
                    LATE_TREND_FULL_SIZE_CONFIDENCE - threshold
                )
                fraction = LATE_TREND_MIN_SIZE_FRACTION + progress * (1 - LATE_TREND_MIN_SIZE_FRACTION)
        return {"enabled": enabled, "confidence": confidence, "fraction": fraction,
                "base_budget": base_budget, "budget": floor_step(base_budget * fraction, CENT)}

    def paper_late_trend_sizing(self, confidence, threshold):
        percent = self.paper_late_trend_percent()
        base = self.late_trend_budget("paper", percent)
        sizing = self.late_trend_sizing(self.off_hours("paper").budget(base, self.clock()),
                                        confidence, threshold, self.paper_late_trend_dynamic_sizing())
        return {**sizing, "percent": str(percent)}

    def funded_late_trend_budget(self, session, market, confidence, now):
        base = self.late_trend_budget("live", session.late_trend_percent, session.budget)
        return self.late_trend_sizing(session.off_hours.budget(base, now), confidence,
                                      late_trend_threshold(market["end"] - now),
                                      session.late_trend_dynamic_sizing)["budget"]

    def active_orders(self, mode, slug=None):
        return [
            o for o in self.state(mode)["orders"].values()
            if o["state"] in ACTIVE and (slug is None or o["slug"] == slug)
        ]

    def acknowledged_uncertain(self, order):
        return (order.get("state") == "uncertain" and order.get("action") == "buy"
                and order.get("id") == os.getenv("ROUNDLINE_ACKNOWLEDGE_UNCERTAIN_ORDER")
                and order.get("kind") == "immediate" and self.clock() > order.get("expiry", float("inf")))

    def funded_attempts(self, session):
        return sum(o.get("automation_id") == session.id for o in self.state("live")["orders"].values())

    def funded_entry_waiting(self, slug=None):
        return any((not order.get("lookup_missing") and not self.acknowledged_uncertain(order)) or order["slug"] == slug
                   for order in self.active_orders("live"))

    def funded_round_attempted(self, slug, strategy=None):
        attempts = [o for o in self.state("live")["orders"].values()
                    if o["slug"] == slug and o.get("automation_id")]
        if len(attempts) != 1:
            return bool(attempts)
        [previous] = attempts
        if not unfilled_ioc(previous):
            return True
        if strategy == LATE_TREND and previous["source"] == LATE_TREND:
            # Dispatch can use a newer book than the original decision. Older
            # journals only have the local time of the last validation.
            estimate = previous.get("late_trend_estimate") or {}
            last_book = estimate.get("book_time", estimate.get("time", previous["created"]))
            book = self.books.get(slug)
            return not book or book["time"] <= last_book
        return False

    def funded_automation_status(self):
        session = self.automation
        if session is None:
            return {"active": False, "reason": self.automation_reason}
        return {
            **{name: name in session.tests for name in FUNDED_TESTS},
            "active": True, "tests": sorted(session.tests), "knn_margin": session.knn_margin,
            "reason": self.automation_reason, "markets": sorted(session.markets),
            "schedule": session.schedule, "scheduled": scheduled_strategy(session.schedule, self.clock()),
            "off_hours": session.off_hours.model_dump(), "off_hours_percent": session.off_hours.percent_at(self.clock()),
            "strategies": sorted(session.strategies), "budget": min(session.budget, self.per_buy_limit("live")),
            "max_orders": session.max_orders,
            "attempts": self.funded_attempts(session), "expires": session.expires,
            "revision": session.revision,
            "duration_minutes": None if session.expires is None else round((session.expires - session.started) / 60),
            "late_trend_percent": session.late_trend_percent,
            "late_trend_rug_test": session.late_trend_rug_test,
            "late_trend_slow_reversal": session.late_trend_slow_reversal,
            "late_trend_dynamic_sizing": session.late_trend_dynamic_sizing,
            "max_spread": session.max_spread, "late_trend_edge_filter": session.late_trend_edge_filter,
            "late_trend_start_after": self.late_trend_start_after("live"),
            "late_trend_start_auto": session.late_trend_start_auto, "hypervisor_cap": session.hypervisor_cap,
            "hypervisor_reference_balance": session.hypervisor_reference_balance,
        }

    async def arm_funded_automation(self, *, markets, strategies, budget=None, max_orders, duration_minutes,
                                    late_trend_percent=DEFAULT_FUNDED_LATE_TREND_PERCENT, late_trend_rug_test=True,
                                    late_trend_start_after=None, late_trend_start_auto=None, late_trend_slow_reversal=True,
                                    late_trend_dynamic_sizing=True, hypervisor_cap=None,
                                    hypervisor_reference_balance=None, max_spread=None,
                                    late_trend_edge_filter=False, schedule=None, off_hours=None, tests=None, knn_margin=None,
                                    revision=None):
        off_hours = self.off_hours("live") if off_hours is None else OffHours.model_validate(off_hours)
        late_only = strategies == {LATE_TREND}
        if budget is None:
            budget = min(DEFAULT_FUNDED_LATE_TREND_BUDGET, self.per_buy_limit("live")) if late_only else PER_ORDER
        if max_spread is None:
            max_spread = DEFAULT_LATE_TREND_SPREAD if late_only else DEFAULT_STRATEGY_SPREAD
        if hypervisor_cap is None:
            hypervisor_cap = late_only
        if tests is None:
            tests = ("late_trend_momentum", "late_trend_offer_band") if late_only else ()
        tests = frozenset(tests)
        if tests - FUNDED_TESTS or any(
                not any(t.startswith(name + "_") for name in strategies) for t in tests - {"loss_recovery"}):
            raise TradeError("Select the matching strategy for each funded test")
        if len(tests & SIZING_TESTS) > 1:
            raise TradeError("Choose only one Snipe sizing test or loss recovery")
        generation = self.disarm_generation
        validate_schedule(schedule, strategies)
        if hypervisor_reference_balance is not None and (
                not hypervisor_cap or not hypervisor_reference_balance.is_finite() or hypervisor_reference_balance <= 0):
            raise TradeError("A positive reference balance requires the funded hypervisor cap")
        previous = self.automation
        if revision is not None:
            if previous is None or previous.revision != revision:
                raise TradeError("Funded session changed or stopped. Reopen settings to review it.")
            self.check_funded_session(previous)
        elif previous is not None:
            raise TradeError("Funded automation is already running. Edit the active session instead.")
        if (self.demo or self.venue.signer is None or not self.state("live")["account"]
            or not self.live_armed or self.state("live")["halt"]):
            raise TradeError("Connect the account and arm funded entries before starting automation")
        if (not markets or not set(markets) <= set(FUNDED_MARKET_KEYS)
                or not strategies or not set(strategies) <= set(FUNDED_STRATEGIES)):
            raise TradeError("Select funded markets and strategies")
        if not max_spread.is_finite() or not CENT <= max_spread <= MAX_STRATEGY_SPREAD or max_spread % CENT:
            raise TradeError("Maximum spread must be between 1¢ and 5¢ in whole cents")
        if late_trend_edge_filter and (LATE_TREND not in strategies or late_trend.MARKET not in markets):
            raise TradeError("The edge check requires BTC 15m and Late Trend")
        if not D(0) < budget <= self.per_buy_limit("live") \
                or (max_orders is not None and (type(max_orders) is not int or not 1 <= max_orders <= 500)) \
                or (duration_minutes is not None and (type(duration_minutes) is not int or not 1 <= duration_minutes <= 1440)) \
                or not CENT <= late_trend_percent <= 100:
            raise TradeError("Invalid funded automation limits")
        if self.funded_entry_waiting():
            raise TradeError("Resolve working funded orders before starting or updating automation")
        starts_after = self.late_trend_manual_start("live")
        automatic = late_trend_start_auto
        if automatic is None:
            automatic = late_trend_start_after is None and self.late_trend_start_auto("live")
        if LATE_TREND in strategies and late_trend_start_after is not None:
            validate_late_trend_start(late_trend_start_after)
            starts_after = late_trend_start_after
        totals = self.metrics("live")
        if reason := totals["loss_limit_reason"]:
            raise TradeError(reason)
        try:
            await self.check_buying_power()
        except TradeError:
            raise
        except (VenueError, ValueError, KeyError, ArithmeticError, TypeError) as exc:
            raise TradeError("Could not verify exchange buying power for funded automation") from exc
        if (generation != self.disarm_generation or self.automation is not previous
                or not self.live_armed or self.state("live")["halt"]):
            raise TradeError("Funded automation stopped during the balance check")
        required = CENT if late_only else budget
        totals = self.metrics("live")
        if reason := totals["loss_limit_reason"]:
            raise TradeError(reason)
        available = self.buying_headroom("live", totals)
        if late_only:
            available = min(available, self.late_trend_budget("live", late_trend_percent, budget))
        if available < required:
            raise TradeError("Buying power or exposure headroom is below the selected order budget")
        # Keep the order journal identity and elapsed time across settings revisions.
        started = previous.started if previous else self.clock()
        expires = None if duration_minutes is None else started + duration_minutes * 60
        if previous:
            self.check_funded_session(previous)
            if expires is not None and expires <= self.clock():
                raise TradeError("Session minutes must exceed the time already elapsed")
            if max_orders is not None and max_orders <= self.funded_attempts(previous):
                raise TradeError("Order limit must exceed the attempts already used")
        session = FundedAutomation(
            previous.id if previous else str(uuid.uuid4()), frozenset(markets), frozenset(strategies), budget,
            max_orders, started, expires,
            late_trend_percent, late_trend_rug_test, starts_after,
            LATE_TREND in strategies and late_trend_slow_reversal,
            LATE_TREND in strategies and late_trend_dynamic_sizing, hypervisor_cap, hypervisor_reference_balance,
            late_trend_start_auto=LATE_TREND in strategies and automatic,
            max_spread=max_spread, late_trend_edge_filter=late_trend_edge_filter,
            schedule=dict(schedule) if schedule else None, off_hours=off_hours, tests=tests, knn_margin=knn_margin,
        )
        model = self.live_knn
        if knn_margin is not None and (not previous or previous.knn_margin != knn_margin):
            model = knn_exit.Model(self.ledger.conn, knn_margin, funded=True)
        if LATE_TREND in strategies:
            self.state("live")["late_trend_start_after"] = starts_after
            self.state("live")["late_trend_start_auto"] = automatic
        duration = "unlimited time" if duration_minutes is None else f"{duration_minutes} min"
        action = "updated" if previous else "armed"
        self.event("live", f"Funded automation {action} for {duration} · {', '.join(sorted(markets))}"
                   f" · {', '.join(sorted(strategies))} · up to ${budget} per order · {max_orders or 'unlimited'} attempts"
                   f" · {max_spread * 100:.0f}¢ max spread"
                   + (" · BTC 15m edge check enabled" if late_trend_edge_filter else "")
                   + (" · Loss recovery sizing enabled" if "loss_recovery" in tests else "")
                   + (f" · {off_hours.percent}% budget {off_hours.start}–{off_hours.end} ET" if off_hours.enabled else ""))
        self.ledger.save("live")
        self.live_knn = model
        if (not previous or previous.late_trend_start_after != starts_after
                or previous.late_trend_start_auto != session.late_trend_start_auto
                or previous.markets != session.markets or previous.strategies != session.strategies):
            self.live_trend_streaks.clear()
        self.next_funded_scan.clear()
        self.funded_signals.clear()
        self.automation, self.automation_reason = session, "Armed"

    def stop_funded_automation(self, reason, *, persist=True):
        self.disarm_generation += 1
        if self.automation is None:
            return
        self.automation, self.automation_reason = None, reason
        self.event("live", f"Funded automation stopped · {reason}")
        if persist:
            self.ledger.save("live")

    def check_funded_session(self, session):
        if session is None or self.automation is not session:
            raise TradeError("Funded automation is off")
        if session.expires is not None and self.clock() >= session.expires:
            self.stop_funded_automation("Session time expired")
            raise TradeError("Funded automation expired")
        if session.max_orders is not None and self.funded_attempts(session) >= session.max_orders:
            if not any(o.get("automation_id") == session.id for o in self.active_orders("live")):
                self.stop_funded_automation("Session order limit reached")
            raise TradeError("Funded automation reached its order limit")
        if self.state("live")["halt"] or not self.live_armed or self.venue.signer is None:
            self.stop_funded_automation("Funded entries paused or account disconnected")
            raise TradeError("Funded entries are paused")
        if reason := self.metrics("live")["loss_limit_reason"]:
            self.stop_funded_automation(reason)
            raise TradeError(reason)

    def market_orderable(self, slug):
        market = self.markets.get(slug)
        book = self.books.get(slug)
        now = self.clock()
        if (not market or self.active.get(market_key(market)) != slug
            or not market["start"] <= now < market["end"] or not usable_book(book, now)):
            raise TradeError("Waiting for a fresh, open order book for this round")
        return market, book

    def position_exit_bid(self, position):
        try:
            _, book = self.market_orderable(position["slug"])
        except TradeError:
            return None
        bids = levels_for(book, position["side"], "sell")
        return bids[0][0] if bids else None

    def mark(self, position):
        book = self.books.get(position["slug"])
        if position["end"] <= self.clock() or not usable_book(book, self.clock()):
            return None
        proceeds = D(0)
        left = num(position["qty"])
        for px, depth in levels_for(book, position["side"], "sell"):
            sold = min(left, depth)
            proceeds += sold * px - fee(sold, px)
            left -= sold
            if left == 0:
                break
        return proceeds if left == 0 else None

    def snipe_risk_limit(self, mode, loss_limit):
        return min(loss_limit, SNIPE_SCALE_LOSS_LIMIT) if self.strategy_test(mode, "snipe_scale") else loss_limit

    def metrics(self, mode, *, exclude=None):
        state = self.state(mode)
        positions = state["positions"].values()
        # Rechecking a submitting buy uses its pre-reservation headroom. All other
        # reservations, including missing or unresolved orders, still count.
        active_orders = self.active_orders(mode)
        if exclude is not None and exclude["state"] == "submitting" and exclude["action"] == "buy":
            active_orders = [o for o in active_orders if o is not exclude]
        caps = reserved_buys(active_orders)
        basis = sum((num(p["basis"]) for p in positions), D(0))
        marks = [self.mark(p) for p in positions]
        pending = any(mark is None for mark in marks)
        rows = state["blotter"]
        pnl = reported_day = D(0)
        now = self.clock()
        today = et_date(now)
        midnight, tomorrow = et_day_bounds(today)
        recent = []
        cutoff = now - 72 * 3600
        reset = state.get("daily_pnl_reset")
        reset_at = None
        report_from = len(rows)
        if reset and et_date(reset["time"]) == today:
            reset_at = reset["time"]
            report_from = slice(reset["closed_trades"], None).indices(len(rows))[0]
        for index, row in enumerate(rows):
            trade_pnl = num(row["pnl"])
            pnl += trade_pnl
            stamp = row["time"]
            if cutoff < stamp < tomorrow:
                recent.append((stamp, trade_pnl))
                # Display resets follow journal insertion order, even for late settlements.
                if index >= report_from and stamp >= midnight:
                    reported_day += trade_pnl
        daily, drawdown, declines = realized_drawdowns(recent, now, midnight)
        # Value unavailable open positions at zero for the entry risk check.
        loss_check = daily + sum((min(D(0), (mark or D(0)) - num(p["basis"]))
                                  for p, mark in zip(positions, marks)), D(0))
        if mode == "live":
            loss_check -= sum((remaining_reserve(o) for o in active_orders if o["action"] == "buy"
                               and (o.get("lookup_missing") or self.acknowledged_uncertain(o))), D(0))
        ceiling = loss_limit = num(state.get("daily_loss_limit", DEFAULT_DAILY_LOSS_LIMIT))
        percent = state.get("daily_loss_percent")
        base = self.daily_loss_base(mode, today)
        waiting = percent is not None and base is None
        if percent is not None:
            loss_limit = min(ceiling, floor_step((base or D(0)) * num(percent) / 100, CENT))
        # Await today's first balance without terminating an overnight session.
        reached = not waiting and (loss_check <= -loss_limit or (percent is not None and drawdown >= loss_limit))
        # Reserve the full downside of every holding and working buy once.
        # The display reset must not erase losses or the day's high-water mark.
        snipe_limit = self.snipe_risk_limit(mode, loss_limit)
        committed = drawdown + basis + caps
        headroom = loss_limit - committed
        daily_remaining = floor_step(max(D(0), headroom), CENT)
        window = "daily"
        reason = "Daily loss limit reached" if reached else None
        rolling = {}
        limits = state.get("rolling_limits", {})
        for name, decline in declines.items():
            cap = limits.get(name)
            left = None
            if cap is not None:
                cap = num(cap)
                free = cap - decline - (basis + caps)
                left = floor_step(max(D(0), free), CENT)
                if free < headroom:
                    headroom, window = free, name
                # Open risk can block buys without ending the session while exits are pending.
                if decline >= cap and reason is None:
                    reason = f"{name} rolling drawdown limit reached"
            rolling[name] = {"drawdown": decline, "limit": cap, "remaining": left}
        remaining = floor_step(max(D(0), headroom), CENT)
        late_cap = (floor_step(remaining * LATE_TREND_RISK_FRACTION, CENT)
                    if self.strategy_test(mode, "late_trend_risk_cap") else None)
        snipe_remaining = min(remaining, floor_step(max(D(0), snipe_limit - committed), CENT))
        allocation = self.funded_allocation() if mode == "live" else None
        cash = num(state["cash"]) if allocation is None else allocation + pnl - basis
        equity = None if pending else cash + sum(marks, D(0))
        budget_free = max(D(0), cash - caps)
        if allocation is not None:
            budget_free = max(D(0), min(budget_free, self.account or D(0), allocation - caps - basis))
        return {"cash": cash, "available": budget_free, "equity": equity, "exposure": basis + caps, "reserved": caps,
                "realized": pnl, "day": daily if reset_at is None else reported_day,
                "day_pnl_reset_at": reset_at, "loss_check": loss_check,
                "daily_risk_committed": committed, "daily_risk_remaining": daily_remaining,
                "rolling_risk": rolling, "risk_window": window, "risk_headroom": headroom,
                "risk_remaining": remaining, "loss_limit_reason": reason,
                "snipe_risk_remaining": snipe_remaining, "late_trend_buy_cap": late_cap,
                "daily_loss_ceiling": ceiling, "daily_loss_percent": percent, "daily_loss_base": base,
                "daily_drawdown": drawdown, "daily_loss_limit": loss_limit, "daily_loss_reached": reached}

    def validate_test_exit(self, order, market, book):
        mode, now = order["mode"], self.clock()
        position = self.state(mode)["positions"].get(order["slug"])
        quantity, limit = num(order["qty"]), num(order["limit"])
        deadline = min(order["expiry"], book["time"] + 5, book.get("observed", book["time"]) + 5)
        if not position or order["kind"] != "immediate" or now >= deadline or book["time"] > now + 1:
            raise TradeError("Experimental exit requires a holding and fresh depth")
        if order["source"] == LATE_TREND_HEDGE:
            if (limit, quantity) != self.late_trend_hedge_plan(position, market, book, mode):
                raise TradeError("Late Trend partial hedge conditions changed")
        elif mode == "live":
            session = self.automation
            chunks = self.cross(order, levels_for(book, position["side"], "sell"), quantity)
            if (not session or session.knn_margin is None or position.get("knn_session") != session.id
                    or session.expires is not None and now >= session.expires
                    or quantity != num(position["qty"]) or sum(q for q, _ in chunks) != quantity
                    or sum(q * px for q, px in chunks) - fee_total(chunks) <= num(position["basis"])):
                raise TradeError("KNN profitable exit is no longer available")
        order["send_by"] = deadline

    def validate_late_trend_entry(self, order, market, book, now):
        mode, slug = order["mode"], order["slug"]
        self.sample_late_trend_confidence(slug, now=now)
        starts_after = self.late_trend_start_after(mode, market)
        require_late_trend_window(market, now, starts_after=starts_after)
        if num(order["limit"]) > LATE_TREND_MAX_PRICE:
            raise TradeError("Late Trend requires an offer of 98¢ or less")
        history = self.reference[market["asset"]]
        end = max(history, default=0)
        if late_trend_signal(market, history, now, end, starts_after=starts_after) != order["side"]:
            raise TradeError("Late Trend entry needs a fresh aligned trend")
        session = self.automation if mode == "live" else None
        spread = self.spread if mode == "paper" else session.max_spread if session else DEFAULT_STRATEGY_SPREAD
        confidence = self.entry_confidence(mode, market, book, order["side"], now)
        self.late_trend_quote(market, book, order["side"], spread, confidence=confidence,
                              now=now, limit=num(order["limit"]), starts_after=starts_after, mode=mode)
        quantity, price = num(order["qty"]), num(order["limit"])
        depth = self.late_trend_entry_depth(order, book)
        if depth < num(market["minimum"]):
            raise TradeError("Executable offer depth at the entry limit is below the market minimum")
        if quantity > 0:
            if session and reserve(quantity, price) > self.funded_late_trend_budget(session, market, confidence, now):
                raise TradeError("Late Trend order exceeds the current session sizing budget")
            preview_fee = num(order.get("funded_preview_fee", 0))
            break_even = late_trend_break_even(quantity, price, depth, preview_fee)
            if confidence <= break_even:
                raise TradeError(f"Estimated win chance must exceed {break_even:.2%} after entry fees")
            edge = confidence - break_even
            filtered = self.paper_late_trend_filter() if mode == "paper" else session and session.late_trend_edge_filter
            if filtered and market_key(market) == late_trend.MARKET:
                if depth < quantity:
                    raise TradeError("Insufficient depth at the entry limit for the checked size")
                if edge < late_trend.MIN_EDGE:
                    raise TradeError("After-fee edge is below 1¢ per contract")
                if "decision" in order:
                    order["decision"]["edge_check"] = {"confidence": confidence, "break_even": break_even, "edge": edge}
            # Refresh at each validation, including the final pre-submit check.
            order["late_trend_estimate"] = {
                "time": now, "book_time": book["time"], "start_after": starts_after, "confidence": str(confidence),
                "break_even": str(break_even), "edge": str(edge), "depth": str(depth),
            }

    def validate_sell(self, order, position, market, book, now):
        mode = order["mode"]
        quantity, limit = num(order["qty"]), num(order["limit"])
        if not position or position["side"] != order["side"] or quantity > num(position["qty"]):
            raise TradeError("Sell quantity exceeds the app-managed holding")
        if position["source"] == MANUAL_DESK and order["source"] in {"Take profit", "Stop loss"}:
            bids = levels_for(book, order["side"], "sell")
            trigger = exit_trigger(position["exits"], bids[0][0] if bids else D(0),
                                   num(position["high"]), market["end"] - now)
            if not bids or trigger != order["source"]:
                raise TradeError("Manual exit trigger changed during order checks")
            if order["source"] == "Take profit" and limit < num(position["exits"]["take"]):
                raise TradeError("Manual cashout cannot sell below its target")
            order["send_by"] = min(order["expiry"], book["time"] + 5, book.get("observed", book["time"]) + 5)
        if order["source"] in {AUTO_CASH_OUT, RUG_CASH_OUT}:
            rug = order["source"] == RUG_CASH_OUT
            if rug and (position["source"] != LATE_TREND or not position.get("late_trend_rug_test")
                        or "rug_cashout_at" not in position):
                raise TradeError("Rug cash-out requires a triggered Late Trend holding")
            depth = self.cash_out_depth(mode, position, book, now, limit)
            if order["kind"] != "immediate" or (not rug and limit < AUTO_CASH_OUT_PRICE) or not depth:
                raise TradeError(f"The {order['source']} needs a fresh executable bid at the sell limit")
            deadline = min(order["expiry"], book["time"] + 5, book.get("observed", book["time"]) + 5)
            if rug and now >= deadline:
                raise TradeError("Rug cash-out quote expired")
            order["trigger_book_time"] = book["time"]
            order["cash_out_depth"] = str(depth)
            order["send_by"] = deadline
        elif order["source"] == LATE_TREND_CASH_OUT:
            if (position["source"] != LATE_TREND or not position.get("late_trend_cash_out_triggered")
                    or order["kind"] != "immediate"):
                raise TradeError("Late Trend cash-out requires a triggered holding")
            bids = (self.paper_depth({"slug": position["slug"], "side": position["side"], "action": "sell"}, book)
                    if mode == "paper" else levels_for(book, position["side"], "sell"))
            bid = next((px for px, size in bids if size > 0), None)
            deadline = min(order["expiry"], book["time"] + 5, book.get("observed", book["time"]) + 5)
            if (bid is None or now >= deadline or not self.cash_out_depth(mode, position, book, now, limit)
                    or limit < bid - 2 * num(market["tick"])):
                raise TradeError("Late Trend cash-out needs a fresh executable bid")
            order.update(trigger_book_time=book["time"], send_by=deadline,
                         cash_out_depth=str(self.cash_out_depth(mode, position, book, now, limit)))
        elif order["source"] == SLOW_REVERSAL_EXIT:
            plan = self.slow_reversal_plan(mode, position, market, book, now)
            if order["kind"] != "immediate" or not plan or plan[:2] != (limit, quantity):
                raise ExitSignalChanged("Slow-reversal signal or executable depth changed")
            order["trigger_book_time"] = book["time"]
            order["send_by"] = min(order["expiry"], plan[2])
        elif order["source"] in SNIPE_EXIT_SOURCES:
            order["send_by"] = self.snipe_exit_deadline(order, market, book, now)
        elif order["source"] in {knn_exit.SOURCE, LATE_TREND_HEDGE}:
            self.validate_test_exit(order, market, book)
        elif order["source"] == volatility.SOURCE:
            self.validate_volatility_exit(order, position, market, book)

    def validate(self, order):
        mode, slug = order["mode"], order["slug"]
        if order["action"] == "buy" and self.upgrade_pending:
            raise TradeError("New entries are paused while the upgrade is pending")
        market, book = self.market_orderable(slug)
        now = self.clock()
        if order["action"] == "buy" and (market_key(market) not in MARKET_KEYS
                                           or order["source"] in {"reversal", HOURLY_LATE_TREND}
                                           or mode == "live" and order["source"] in STRATEGY_PROFILES):
            raise TradeError("This market or strategy is retired for new entries")
        if order["source"] == HOURLY_CASH_OUT and (
            mode != "paper" or market_key(market) not in RETIRED_HOURLY_KEYS or now - book["time"] > 5
        ):
            raise TradeError("1h Late Trend requires a fresh hourly paper order book")
        if order["action"] == "buy" and order["source"] == LATE_TREND:
            self.validate_late_trend_entry(order, market, book, now)
        elif order["action"] == "buy" and order["source"] == SNIPE:
            self.validate_snipe_entry(order, market, book)
        if order["expiry"] <= now or order["expiry"] > market["end"]:
            raise TradeError("The order has expired")
        quantity, limit = num(order["qty"]), num(order["limit"])
        step, tick = num(market["step"]), num(market["tick"])
        if not 0 < limit < 1 or limit % tick or quantity < num(market["minimum"]) or quantity % step:
            raise TradeError("Price or size does not match the market increments")
        if mode == "live" and (self.demo or self.venue.signer is None or not self.state("live")["account"]):
            raise TradeError("Connect a verified funded account first")
        if mode == "live" and any(
            o["state"] in {"uncertain", "submitting"} and (order["action"] == "buy" or o["slug"] == slug)
            and not (self.acknowledged_uncertain(o) and o["slug"] != slug)
            for o in self.active_orders(mode)
        ):
            raise TradeError("Reconcile the unresolved funded order first")
        active = self.active_orders(mode, slug)
        if active:
            raise TradeError("Resolve the existing working order for this round first")
        position = self.state(mode)["positions"].get(slug)
        if order["action"] == "sell":
            self.validate_sell(order, position, market, book, now)
            return
        plan = order.get("hypervisor")
        if mode == "paper" and order["source"] == SNIPE and (
            self.paper_snipe_scale(SNIPE) != bool(plan and plan.get("snipe_scale"))
        ):
            raise TradeError("Snipe scale-in setting changed")
        if plan and mode == "paper":
            if (order["source"] not in STRATEGIES or not (
                    self.state("paper").get("hypervisor_enabled") or self.paper_snipe_scale(order["source"]))):
                raise TradeError("Paper hypervisor is off")
            current = self.hypervisor_plan(market, order["source"], order["side"], num(plan["round_budget"]), limit)
            if current["stage"] != plan["stage"] or reserve(quantity, limit) > num(current["budget"]):
                raise TradeError("Hypervisor risk allowance changed")
        live_scale = mode == "live" and order["source"] == SNIPE and self.strategy_test(mode, "snipe_scale")
        if live_scale:
            self.validate_funded_scale(order, market)
        if position and not ((mode == "paper" or live_scale) and plan and plan["stage"] == "scale"
                             and position["side"] == order["side"]):
            raise TradeError("Close the current position before opening another entry in this round")
        self.validate_buy_limits(order, market, book)

    def validate_buy_limits(self, order, market, book):
        mode = order["mode"]
        if self.state(mode)["halt"] or mode == "live" and not self.live_armed:
            raise TradeError("Entries are paused")
        if market["end"] - self.clock() <= 10:
            raise TradeError("This round is too close to expiry for a new entry")
        limit = num(order["limit"])
        needed = reserve(num(order["qty"]), limit)
        totals = self.metrics(mode, exclude=order)
        if totals["daily_loss_percent"] is not None and totals["daily_loss_base"] is None:
            raise TradeError("Waiting for today's funded buying power")
        if reason := totals["loss_limit_reason"]:
            raise TradeError(reason)
        # Compare exact reserves, including fractional cents, before every buy.
        remaining = totals["risk_headroom"]
        if order["source"] == SNIPE:
            remaining = totals["snipe_risk_remaining"]
            if order["state"] == "submitting":
                # Preserve exact fractional-cent boundaries on an already sized order.
                remaining = min(totals["risk_headroom"],
                                self.snipe_risk_limit(mode, totals["daily_loss_limit"]) - totals["daily_risk_committed"])
        if needed > remaining:
            label = {SNIPE: "Snipe order", LATE_TREND: "Late Trend order"}.get(order["source"], "Order")
            raise TradeError(f"{label} exceeds remaining {totals['risk_window']} risk budget")
        if order["source"] == LATE_TREND and totals["late_trend_buy_cap"] is not None:
            if needed > totals["late_trend_buy_cap"]:
                raise TradeError(f"Late Trend order exceeds 10% of remaining {totals['risk_window']} risk")
        headroom = self.buying_headroom(mode, totals)
        execution = order.get("late_trend_execution")
        if execution and reserve(num(execution["budget_quantity"]), limit) > headroom:
            raise TradeError("Buying power or exposure headroom is below the Late Trend entry size")
        if needed > self.per_buy_limit(mode) or needed > headroom:
            raise TradeError("Order exceeds available buying power or a configured limit")
        if order["kind"] == "immediate":
            levels = levels_for(book, order["side"], "buy")
            if not levels or levels[0][0] > limit:
                raise TradeError("Current offer is outside the approved price limit")

    def draft(self, body, *, source="manual", scalp_profile=False, sell_quantity=None, buy_depth=None, risk_plan=None):
        mode, slug = body["mode"], body["slug"]
        market, book = self.market_orderable(slug)
        action, side, kind = body["action"], body["side"], body["kind"]
        step, tick = num(market["step"]), num(market["tick"])
        resting = kind == "limit"
        levels = levels_for(book, side, action)
        if body.get("limit") is not None:
            limit = num(body["limit"])
        elif not levels:
            raise TradeError("No executable depth on this side")
        elif action == "buy":
            limit = min(1 - tick, levels[0][0] + tick)
        else:
            limit = max(tick, levels[0][0] - 2 * tick)
        if not 0 < limit < 1 or limit % tick:
            raise TradeError(f"Price must be between 0 and 1 on the {tick} tick")
        if action == "buy":
            budget = num(body["budget"])
            per_buy = self.per_buy_limit(mode)
            if not 0 < budget <= per_buy:
                raise TradeError(f"Enter a trade budget up to ${per_buy:.2f}")
            quantity = estimate_size(budget, limit, step)
            if buy_depth is not None:
                quantity = min(quantity, floor_step(buy_depth, step))
        else:
            position = self.state(mode)["positions"].get(slug)
            if not position:
                raise TradeError("There is no app-managed position to sell")
            quantity = (floor_step(num(position["qty"]) * num(body.get("fraction", 1)), step)
                        if sell_quantity is None else sell_quantity)
        now = self.clock()
        order = {
            "id": str(uuid.uuid4()), "slug": slug, "mode": mode, "key": market_key(market), "side": side,
            "action": action, "kind": kind, "limit": str(limit), "qty": str(quantity), "created": now,
            "expiry": int(market["end"] - 2) if resting else min(int(market["end"]), int(now + 18)),
            "end": market["end"], "source": source, "exits": body.get("exits") or {},
            "state": "draft", "filled": "0", "gross": "0", "fees": "0", "message": "",
        }
        if risk_plan is not None:
            order["hypervisor"] = risk_plan
        if scalp_profile:
            profile = STRATEGY_PROFILES[source]
            order["post_only"] = True
            order["scalp_profile"] = True
            order["entry_min"] = str(profile.min_price)
            order["entry_max"] = str(profile.max_price)
            order["expiry"] = min(order["expiry"], int(now + profile.order_lifetime))
        self.validate(order)
        return order

    async def check_account(self, order, *, balance_checked=False):
        expected = self.state("live")["positions"].get(order["slug"])
        expected_net = num(expected["qty"]) * (1 if expected["side"] == "UP" else -1) if expected else D(0)
        try:
            if order["action"] == "buy" and not balance_checked:
                await self.check_buying_power()
            remote_net = await self.venue.net(order["slug"])
            remote_orders = await self.venue.open_ids(order["slug"])
        except TradeError:
            raise
        except (ValueError, KeyError, ArithmeticError, TypeError, AttributeError):
            raise TradeError("Could not verify the exchange account response for this round") from None
        if remote_net != expected_net or remote_orders:
            raise TradeError("Exchange holdings or orders differ from the local journal for this round")
        self.validate(order)

    async def manual_preview(self, body):
        """Dollar presets share the normal approval, risk, and reconciliation path."""
        market, book = self.market_orderable(body["slug"])
        if market_key(market) not in MARKET_KEYS:
            raise TradeError("Manual desk supports active BTC and ETH 15-minute rounds")
        amount = num(body["amount"])
        if amount not in {D(2), D(5), D(10)}:
            raise TradeError("Choose a $2, $5, or $10 preset")
        exits = {}
        if body.get("cashout") is not None:
            target = num(body["cashout"])
            if target not in {D(".80"), D(".85"), D(".90"), D(".95"), D(".99")} or target % num(market["tick"]):
                raise TradeError("Cashout target must match a preset and the market tick")
            exits["take"] = str(target)
        if body.get("rug_guard"):
            exits["stop"] = "0.20"
        quantity = None
        if body["action"] == "sell":
            position = self.state(body["mode"])["positions"].get(body["slug"])
            if not position or position["source"] != MANUAL_DESK or position["side"] != body["side"]:
                raise TradeError("Select the side of an open manual-desk holding to sell")
            levels = levels_for(book, body["side"], "sell")
            price = num(body["limit"]) if body.get("limit") is not None else levels[0][0] if levels else None
            if price is None or not 0 < price < 1:
                raise TradeError("No executable bid on this side")
            quantity = floor_step(min(num(position["qty"]), amount / price), num(market["step"]))
        draft = {**body, "budget": str(amount), "exits": exits}
        return await self.preview(draft, source=MANUAL_DESK, sell_quantity=quantity)

    async def preview(self, body, *, source="manual", sell_quantity=None):
        order = self.draft(body, source=source, sell_quantity=sell_quantity)
        venue_fee = None
        if order["mode"] == "live":
            await self.check_account(order)
            venue_fee = await self.preview_funded(order, manual=True)
        deadline = min(order["expiry"], int(self.clock()) + 12)
        if deadline - self.clock() < 2:
            raise TradeError("Preview became stale. Refresh your order")
        token = secrets.token_urlsafe(24)
        self.previews = {k: v for k, v in self.previews.items() if v[0] > self.clock()}
        self.previews[token] = (deadline, order)
        qty = num(order["qty"])
        book = self.books[order["slug"]]
        levels = self.paper_depth(order, book) if order["mode"] == "paper" else levels_for(book, order["side"], order["action"])
        chunks = self.cross(order, levels, qty)
        estimated_gross = sum((q * px for q, px in chunks), D(0))
        estimated_fee = fee_total(chunks)
        return {
            "token": token, "deadline": deadline, "order": order, "estimated_gross": estimated_gross,
            "estimated_qty": sum((q for q, _ in chunks), D(0)), "estimated_fee": estimated_fee,
            "venue_fee": venue_fee, "max_cost": reserve(qty, num(order["limit"])),
            "available": self.metrics(order["mode"])["available"],
        }

    async def confirm(self, token):
        item = self.previews.pop(token, None)
        if not item or self.clock() >= item[0]:
            raise TradeError("Preview expired or was already used. Review a new order")
        deadline, order = item
        self.validate(order)
        if order["mode"] == "live":
            await self.check_account(order)
            if self.clock() >= deadline:
                raise TradeError("Account check outlasted the approval. Review a new order")
            order["send_by"] = deadline
        return await self.submit(order, approved=True)

    async def preview_funded(self, order, *, manual):
        venue_fee = await self.venue.preview(order, manual=manual)
        if venue_fee is not None and not manual and order["source"] in {LATE_TREND, SNIPE}:
            order["funded_preview_fee"] = str(venue_fee)
        self.validate(order)
        if venue_fee is not None and order["action"] == "buy":
            quantity, price = num(order["qty"]), num(order["limit"])
            if quantity * price + max(D(0), num(venue_fee)) > reserve(quantity, price):
                raise TradeError("The venue fee exceeds the local allowance")
        return venue_fee

    async def submit(self, order, *, approved=False, session=None):
        mode = order["mode"]
        if order["state"] != "draft" or order["id"] in self.state(mode)["orders"]:
            raise TradeError("This order intent has already been submitted")
        if session is not None:
            self.validate_funded_entry(order, session)
            order["automation_id"] = session.id
            if session.knn_margin is not None:
                order["knn_session"] = session.id
        elif mode == "live" and order["action"] == "buy" and not approved:
            raise TradeError("Funded buys require an unexpired user approval")
        self.validate(order)
        if order["source"] == SLOW_REVERSAL_EXIT:
            # Commit the target and intent together before placement. A separate
            # synchronous save here consumes part of the two-second signal.
            position = self.state(mode)["positions"][order["slug"]]
            filled = position.setdefault("slow_trim_filled", "0")
            position["slow_trim_target"] = str(num(filled) + num(order["qty"]))
        elif order["source"] == RUG_CASH_OUT:
            # Keep the final checked book with the order, including across restarts.
            self.state(mode)["positions"][order["slug"]]["rug_order_id"] = order["id"]
        self.state(mode)["orders"][order["id"]] = order
        order["state"] = "working" if mode == "paper" else "submitting"
        order["submitted_at"] = self.clock()
        label = order.get("trigger", order["source"])
        self.event(mode, f"{label} · {order['action']} {order['side']} {order['key']}" if "trigger" in order
                   else f"{label} {order['action']} {order['side']} {order['key']}")
        try:
            self.ledger.save(mode)
        except JOURNAL_ERRORS:
            # No venue call took place. Never leave an unsent intent stuck in 'submitting'.
            order.update(state="rejected", message="Journal write failed before submission")
            raise
        if mode == "paper":
            self.paper_match(order, immediate_only=True)
        else:
            # Persist with the outcome. A second synchronous save here would consume signal time.
            order["journaled_at"] = self.clock()
            try:
                placement = await self.venue.place(order, before_send=lambda: self.check_dispatch(order, session))
                self.require_unique_venue_id(order, placement.id)
                order["acknowledged_at"] = self.clock()
                order["venue_id"] = placement.id
                order["state"] = "submitted"
            except (asyncio.CancelledError, Exception) as exc:
                if not isinstance(exc, VenueError) or not exc.definite_rejection:
                    self.mark_uncertain(order)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    log.warning("Funded submission requires reconciliation (%s)", type(exc).__name__)
                    return order
                order.update(state="rejected", message=str(exc))
                if isinstance(exc, SendBlocked):
                    # Export only bounded local causes, never free-form venue messages.
                    if exc.status == 429:
                        order["dispatch_block"] = "rate_limit"
                    elif "LOCAL_DEADLINE_PASSED" in exc.reasons:
                        order["dispatch_block"] = "deadline"
                    elif "SNIPE_QUOTE_CHANGED" in exc.reasons:
                        order["dispatch_block"] = "snipe_quote"
                    else:
                        order["dispatch_block"] = "local_check"
                elif session is not None and "POST_ONLY_WOULD_CROSS" not in exc.reasons:
                    self.stop_funded_automation("Exchange rejected an automated order")
            self.ledger.save(mode)
            if order["state"] == "submitted" and placement.final_report is not None:
                try:
                    self.apply_order_report(order, placement.id, placement.final_report)
                except (ValueError, KeyError, ArithmeticError, TypeError):
                    self.event(mode, "Order receipt needs confirmation from the exchange status endpoint")
                    self.ledger.save(mode)
        return order

    def check_dispatch(self, order, session):
        """Runs synchronously after venue throttling, immediately before signing."""
        if self.restarting:
            raise SendBlocked("Worker restarting before submission")
        deadline = order.get("send_by", order["expiry"])
        if self.clock() >= deadline:
            raise SendBlocked("Order deadline passed before sending", reasons={"LOCAL_DEADLINE_PASSED"})
        try:
            market, book = self.market_orderable(order["slug"])
            if order["action"] == "sell":
                position = self.state("live")["positions"].get(order["slug"])
                self.validate_sell(order, position, market, book, self.clock())
            else:
                if not self.live_armed or self.state("live")["halt"] or self.upgrade_pending:
                    raise SendBlocked("Funded entries paused before submission")
                if session is not None:
                    if (self.automation is not session
                            or scheduled_strategy(session.schedule, self.clock()) not in (None, order["source"])):
                        raise SendBlocked("Funded session changed before submission")
                    if order["source"] == LATE_TREND:
                        self.validate_late_trend_entry(order, market, book, self.clock())
                    elif order["source"] == SNIPE:
                        try:
                            self.validate_snipe_entry(order, market, book)
                        except TradeError as exc:
                            raise SendBlocked(str(exc), reasons={"SNIPE_QUOTE_CHANGED"}) from None
                self.validate_buy_limits(order, market, book)
                if session is not None:
                    self.validate_funded_market(order, session, market, book)
        except SnipeExitChanged as exc:
            raise SendBlocked(str(exc), reasons={"SNIPE_QUOTE_CHANGED"}) from None
        except TradeError as exc:
            raise SendBlocked(str(exc)) from None
        except (ValueError, KeyError, IndexError, ArithmeticError, TypeError):
            # No request has left the worker. Do not turn invalid local data into an uncertain fill.
            raise SendBlocked("Invalid data during final order checks") from None
        # A fresh quote can shorten a journaled deadline, never extend it.
        if "send_by" in order:
            order["send_by"] = min(deadline, order["send_by"])
            if self.clock() >= order["send_by"]:
                raise SendBlocked("Order deadline passed before sending", reasons={"LOCAL_DEADLINE_PASSED"})

    def mark_uncertain(self, order):
        message = "Funded order outcome uncertain. Entries paused pending reconciliation"
        order.update(state="uncertain", message=message)
        self.event("live", message)
        self.pause_funded_entries("Uncertain exchange order")

    def require_unique_venue_id(self, order, venue_id):
        if not venue_id or any(o is not order and o.get("venue_id") == venue_id
                              for o in self.state("live")["orders"].values()):
            raise TradeError("Missing or duplicate exchange order ID")

    @staticmethod
    def cross(order, levels, quantity, *, strict=False):
        limit = num(order["limit"])
        direction = 1 if order["action"] == "buy" else -1
        result = []
        for price, size in levels:
            difference = (price - limit) * direction
            if difference > 0 or strict and difference == 0:
                break
            used = min(size, quantity)
            if used > 0:
                result.append((used, price))
                quantity -= used
            if quantity <= 0:
                break
        return result

    def working_buy_limit_reason(self, order, totals):
        # This order is already in exposure and daily risk. For the per-buy
        # ceiling, combine its actual fills with only the unfilled reserve.
        mode = order["mode"]
        if totals["loss_limit_reason"] or totals["risk_headroom"] < 0:
            return f"Remaining order exceeds {totals['risk_window']} risk budget"
        if num(order["gross"]) + num(order["fees"]) + remaining_reserve(order) > self.per_buy_limit(mode):
            return "Order exceeds current per-buy limit"
        if totals["exposure"] > self.exposure_limit(mode):
            return "Order exceeds current exposure limit"
        if mode == "live" and (totals["exposure"] > self.funded_allocation() or totals["reserved"] > totals["cash"]):
            return "Order exceeds remaining funded allocation"
        return None

    def paper_match(self, order, *, immediate_only=False):
        if order["state"] not in {"working", "partial"}:
            return
        now = self.clock()
        if order["kind"] == "immediate" and not immediate_only:
            order["state"], order["message"] = "canceled", "Interrupted IOC canceled; conditions will be rechecked"
            self.ledger.save("paper")
            return
        if not immediate_only and self.retired_entry(order):
            order["state"], order["message"] = "canceled", "Entry feature retired"
            self.ledger.save("paper")
            return
        if now >= order["expiry"]:
            order["state"] = "expired"
            self.ledger.save("paper")
            return
        try:
            market, book = self.market_orderable(order["slug"])
            if immediate_only and order["source"] == LATE_TREND and order["action"] == "buy":
                # The synchronous intent write can outlast the confirmation streak.
                self.validate_late_trend_entry(order, market, book, now)
            elif immediate_only and order["action"] == "sell" and "send_by" in order:
                position = self.state("paper")["positions"].get(order["slug"])
                if position and position["source"] == LATE_TREND:
                    if now >= order["send_by"]:
                        raise TradeError("Late Trend exit deadline passed before matching")
                    if order["source"] in {AUTO_CASH_OUT, RUG_CASH_OUT, LATE_TREND_CASH_OUT}:
                        self.validate_sell(order, position, market, book, now)
        except TradeError as exc:
            if order["kind"] == "immediate":
                order["state"], order["message"] = "canceled", str(exc)
                self.ledger.save("paper")
            return
        state = self.state("paper")
        if order["action"] == "buy" and order["source"] in STRATEGIES:
            if scheduled_strategy(state.get("schedule"), now) not in (None, order["source"]):
                order["state"], order["message"] = "canceled", "Outside scheduled entry window"
            elif self.off_hours("paper").percent_at(now) < num(order.get("off_hours_percent", 100)):
                order["state"], order["message"] = "canceled", "Off-hours entry budget decreased"
            if order["state"] == "canceled":
                self.ledger.save("paper")
                return
        if not immediate_only and order["action"] == "buy":
            totals = self.metrics("paper")
            reason = self.working_buy_limit_reason(order, totals)
            if reason:
                order["state"], order["message"] = "canceled", reason
                self.ledger.save("paper")
                return
        if not immediate_only and order["action"] == "buy" and order.get("hypervisor"):
            plan = order["hypervisor"]
            fraction, reason = hypervisor.entry(self.hypervisor_sample(market), order["side"], plan["stage"])
            remaining = remaining_reserve(order)
            cancel = None
            if not state.get("hypervisor_enabled") or not self.running[order["source"]] or state["halt"]:
                cancel = "Strategy or managed entries paused"
            elif remaining > totals["daily_loss_limit"] + totals["loss_check"]:
                cancel = "Remaining order exceeds current risk headroom"
            elif (reference := self.paper_hypervisor_reference_balance()) is not None and (
                    remaining > self.off_hours("paper").budget(reference, now) * fraction):
                cancel = "Reference balance allowance decreased"
            elif plan.get("reference_balance") is not None and reference is None and (
                    remaining > num(plan["round_budget"]) * fraction):
                cancel = "Reference balance cleared"
            elif fraction < num(plan["fraction"]):
                cancel = reason if not fraction else "Size allowance decreased"
            elif plan["stage"] == "scale":
                held = state["positions"].get(order["slug"])
                bids = self.paper_depth({**order, "action": "sell"}, book)
                bid = next((px for px, depth in bids if depth > 0), D(0))
                if not held or bid <= num(held["basis"]) / num(held["qty"]):
                    cancel = "Position is no longer profitable at the bid"
            if cancel:
                order["state"], order["message"] = "canceled", f"Hypervisor canceled remaining entry: {cancel}"
                self.ledger.save("paper")
                return
        if (not immediate_only and self.paper_scalp_guard and order.get("scalp_profile")
                and order["source"] == "scalp" and order["action"] == "buy"):
            history = self.reference[market["asset"]]
            latest = max(history, default=0)
            previous = history.get(latest - 5)
            if previous is None or not -1 <= now - latest <= 5:
                if book["time"] > order.get("last_book_time", 0):
                    order["last_book_time"] = book["time"]
                    self.ledger.save("paper")
                return
            move = history[latest]["close"] - previous["close"]
            if move * (1 if order["side"] == "UP" else -1) < 0:
                order["state"] = "canceled"
                order["message"] = "Five-second index momentum reversed before the maker fill"
                self.event("paper", f"{order['key']} scalp {order['side']} · {order['message']}")
                self.ledger.save("paper")
                return
        if immediate_only:
            order["submitted_book_time"] = book["time"]
            if order.get("post_only"):
                offers = levels_for(book, order["side"], "buy")
                if offers and offers[0][0] <= num(order["limit"]):
                    order["state"], order["message"] = "rejected", "Maker order would cross"
                self.ledger.save("paper")
                return
        elif order["kind"] == "limit" and book["time"] <= max(
            order.get("submitted_book_time", 0), order.get("submitted_at", order["created"])
        ) or order.get("last_book_time") == book["time"]:
            return
        depth_store = state["spent_depth"]
        slug = order["slug"]
        current = depth_store.get(slug)
        if not current or current["time"] != book["time"]:
            current = depth_store[slug] = {"time": book["time"], "levels": {}}
        if len(depth_store) > 24:
            oldest = min(depth_store, key=lambda key: depth_store[key]["time"])
            if oldest != slug:
                depth_store.pop(oldest)
        available = self.paper_depth(order, book)
        left = num(order["qty"]) - num(order["filled"])
        maker = not immediate_only and order["kind"] == "limit"
        chunks = self.cross(order, available, left, strict=maker)
        qty = sum((q for q, _ in chunks), D(0))
        if qty:
            for amount, px in chunks:
                key = paper_liquidity_key(order, px)
                current["levels"][key] = str(num(current["levels"].get(key, "0")) + amount)
            gross = qty * num(order["limit"]) if maker else sum((q * px for q, px in chunks), D(0))
            fees = D(0) if maker else fee_total(chunks)
            self.apply_fill(order, qty, gross, fees)
        order["last_book_time"] = book["time"]
        filled = num(order["filled"])
        if filled == num(order["qty"]):
            order["state"] = "filled"
        elif order["kind"] == "immediate":
            order["state"] = "canceled"
            order["message"] = "IOC remainder canceled" if filled else "No fill at the approved price"
        elif filled:
            order["state"] = "partial"
        self.ledger.save("paper")

    def paper_depth(self, order, book):
        current = self.state("paper")["spent_depth"].get(order["slug"])
        spent = current["levels"] if current and current["time"] == book["time"] else {}
        return [(px, max(D(0), size - num(spent.get(paper_liquidity_key(order, px), "0"))))
                for px, size in levels_for(book, order["side"], order["action"])]

    def apply_fill(self, order, quantity, gross, fees):
        mode, slug = order["mode"], order["slug"]
        state = self.state(mode)
        position = state["positions"].get(slug)
        if order["action"] == "buy":
            if position and position["side"] != order["side"]:
                raise TradeError("Fill would cross the local position")
            if not position:
                position = state["positions"][slug] = {
                    "slug": slug, "key": order["key"], "side": order["side"], "end": order["end"],
                    "qty": "0", "basis": "0", "entry_gross": "0", "source": order["source"], "high": "0",
                    "exits": order["exits"], "opened_at": self.clock(),
                }
                if order.get("loss_recovery"):
                    position["loss_recovery"] = True
                if order.get("knn_session"):
                    position["knn_session"] = order["knn_session"]
                # A cap-only buy uses the full entry checks without enrolling the holding in stops.
                if order.get("hypervisor") and order.get("late_trend_hypervisor") != "cap_only":
                    position["hypervisor"] = True
                if order.get("snipe_runner") or (mode == "paper" and order["source"] == SNIPE and state.get("snipe_runner")):
                    position["snipe_runner"] = True
                if order.get("scalp_profile"):
                    position["scalp_opened_at"] = self.clock()
                if order.get("late_trend_rug_test"):
                    position["late_trend_rug_test"] = True
                if order.get("late_trend_slow_reversal"):
                    position["late_trend_slow_reversal"] = True
                if order.get("late_trend_hedge"):
                    position["late_trend_hedge"] = True
            position["qty"] = str(num(position["qty"]) + quantity)
            position["basis"] = str(num(position["basis"]) + gross + fees)
            position["entry_gross"] = str(num(position["entry_gross"]) + gross)
            self.change_cash(mode, num(state["cash"]) - gross - fees)
        else:
            if position and quantity > 0 and position.pop("snipe_runner", False):
                # A short fill or any other sale leaves the ordinary exit plan in place.
                if order["source"] == SNIPE_RECOVER and gross - fees >= num(position["basis"]):
                    position["exits"] = {**position["exits"], "take": str(AUTO_CASH_OUT_PRICE)}
            if order["source"] in SNIPE_TRIMS and position and quantity > 0:
                left = num(position.get("snipe_trim_left", order["qty"]))
                position["snipe_trim_left"] = str(max(D(0), left - quantity))
                position.setdefault("snipe_first_exit", str(gross / quantity))
            if order["source"] in {"Slow-reversal trim", SLOW_REVERSAL_EXIT}:
                if (not position or quantity > num(position["qty"])
                    or num(position.get("slow_trim_filled", "0")) + quantity > num(position.get("slow_trim_target", "0"))):
                    raise TradeError("Slow-reversal fill exceeds its recorded target")
                position["slow_trim_filled"] = str(num(position.get("slow_trim_filled", "0")) + quantity)
            if order["source"] == LATE_TREND_HEDGE:
                position["late_trend_hedged"] = True
            if order["source"] in {AUTO_CASH_OUT, LATE_TREND_CASH_OUT} and position and position["source"] == LATE_TREND:
                # A partial receipt can precede the terminal order report.
                if num(order["filled"]) + quantity < num(order["qty"]) and "trigger_book_time" in order:
                    position["partial_cash_out_id"] = order["id"]
                else:
                    position.pop("partial_cash_out_id", None)
            self.dispose(mode, slug, quantity, gross, fees, order["source"])
        for key, value in (("filled", quantity), ("gross", gross), ("fees", fees)):
            order[key] = str(num(order[key]) + value)

    def dispose(self, mode, slug, quantity, gross, fees, reason, *, closed_at=None):
        state = self.state(mode)
        position = state["positions"].get(slug)
        if not position or not 0 < quantity <= num(position["qty"]):
            raise TradeError("Exit exceeds the app-managed holding")
        old_qty = num(position["qty"])
        basis = num(position["basis"]) * quantity / old_qty
        entry = num(position["entry_gross"]) / old_qty
        if closed_at is None:
            closed_at = self.clock()
        opened_at = position.get("opened_at")
        state["blotter"].append({
            "time": closed_at, "slug": slug, "key": position["key"], "side": position["side"],
            "qty": str(quantity), "entry": str(entry), "exit": str(gross / quantity),
            "fees": str(basis - entry * quantity + fees), "pnl": str(gross - fees - basis),
            "source": position["source"], "reason": reason,
            "held_seconds": round(max(0, closed_at - opened_at), 2) if opened_at is not None else None,
        })
        if position.get("loss_recovery"):
            state["blotter"][-1]["loss_recovery"] = True
        if position["source"] == LATE_TREND:
            # Follow-up buys can have different settings. Record the rules on the holding.
            state["blotter"][-1].update(
                late_trend_rug_test=bool(position.get("late_trend_rug_test")),
                late_trend_slow_reversal=bool(position.get("late_trend_slow_reversal")),
            )
        self.change_cash(mode, num(state["cash"]) + gross - fees)
        if quantity == old_qty:
            del state["positions"][slug]
        else:
            position["qty"] = str(old_qty - quantity)
            position["basis"] = str(num(position["basis"]) - basis)
            position["entry_gross"] = str(num(position["entry_gross"]) - entry * quantity)

    async def reconcile(self, order, candidate=None):
        known_id = order.get("venue_id")
        if known_id and candidate and known_id != candidate:
            raise TradeError("This order already has a different exchange ID")
        venue_id = candidate or known_id
        if not venue_id and order["state"] == "uncertain":
            venue_id = await self.venue.find_order_id(order)
        if not venue_id:
            return
        prior = (order["state"], order["filled"])
        try:
            self.require_unique_venue_id(order, venue_id)
            report = await self.venue.get(order, venue_id)
            self.apply_order_report(order, venue_id, report, recovered=not known_id)
        except (ValueError, KeyError, ArithmeticError, TypeError, AttributeError):
            if known_id and order["state"] != "uncertain":
                self.mark_uncertain(order)
            raise TradeError("Exchange report conflicts with the journal. Reconciliation required") from None
        if not known_id:
            self.order_recovery_poll.pop(order["id"], None)
            self.event("live", f"{order['key']} {order['action']} {order['side']} recovered from exchange · {order['state']}")
            self.ledger.save("live")
        if order["source"] == volatility.SOURCE and prior != (order["state"], order["filled"]):
            self.event("live", f"{order['key']} {order['side']} · {volatility.SOURCE} · reconciled {order['state']}, "
                       f"filled {order['filled']} of {order['qty']}")
            self.ledger.save("live")

    def apply_order_report(self, order, venue_id, report, *, recovered=False):
        status, filled, price, fees = report
        quantity = num(order["qty"])
        if order.get("venue_id", venue_id) != venue_id or order["state"] not in ACTIVE:
            raise TradeError("Exchange report does not belong to an active order")
        if (not 0 <= filled <= quantity or (status == "filled" and filled != quantity)
                or (status == "partial" and not 0 < filled < quantity)
                or (status == "rejected" and filled) or fees < num(order["fees"])):
            raise TradeError("Venue reported inconsistent cumulative fills or fees")
        delta = filled - num(order["filled"])
        total = filled * price
        if delta < 0:
            raise TradeError("Venue fill quantity regressed")
        if delta == 0 and (total != num(order["gross"]) or fees != num(order["fees"])):
            raise TradeError("Venue changed a previously journaled fill")
        if delta:
            gross = total - num(order["gross"])
            floor = num(order["limit"])
            if not 0 < gross < delta or (order["action"] == "buy" and gross > delta * floor
                                          or order["action"] == "sell" and gross < delta * floor):
                raise TradeError("Venue fill is inconsistent with the approved price")
            if order["action"] == "sell":
                holding = self.state("live")["positions"].get(order["slug"])
                if not holding or holding["side"] != order["side"] or delta > num(holding["qty"]):
                    raise TradeError("Exit exceeds the app-managed holding")
            self.apply_fill(order, delta, gross, fees - num(order["fees"]))
        order["venue_id"], order["state"], order["message"] = venue_id, status, ""
        if recovered:
            order["recovered"] = True
        order.pop("lookup_missing", None)
        if status not in ACTIVE:
            order.pop("cancel_pending", None)
        if (order["source"] == SLOW_REVERSAL_EXIT and status in {"expired", "canceled"}
                and filled < quantity and "trigger_book_time" in order and not order.get("slow_retry")):
            position = self.state("live")["positions"].get(order["slug"])
            if position:
                position["slow_retry_id"] = order["id"]
        if delta and order.get("scalp_profile"):
            minimum = num(order.get("entry_min", ".91"))
            maximum = num(order.get("entry_max", ".97"))
            if not minimum <= gross / delta <= maximum:
                self.state("live")["halt"] = True
                order["message"] = "Automated entry filled outside its price band"
                self.event("live", order["message"])
                self.stop_funded_automation(order["message"])
        if order.get("automation_id"):
            signal = self.funded_signals.get((order["key"], order["source"]))
            if signal and signal["slug"] == order["slug"]:
                signal["status"] = f"Funded {status}"
            if status == "rejected" and self.automation and self.automation.id == order["automation_id"]:
                self.stop_funded_automation("Exchange rejected an automated order")
        self.ledger.save("live")

    def save_suspension(self):
        # A failed write latches the entry block in Ledger.save. Still try to cancel
        # known working buys even if the disk is full or has become read-only.
        try:
            self.ledger.save("live")
        except JOURNAL_ERRORS:
            if not self.ledger.funded_save_failed:
                raise

    async def cancel(self, mode, order_id):
        order = self.state(mode)["orders"].get(order_id)
        if not order or order["state"] not in ACTIVE:
            raise TradeError("That order is no longer working")
        if mode == "paper":
            order["state"] = "canceled"
            self.ledger.save(mode)
        elif order.get("venue_id") and order["state"] != "uncertain":
            self.require_unique_venue_id(order, order["venue_id"])
            order["cancel_requested_at"] = self.clock()
            if order["action"] == "buy":
                order["cancel_pending"] = True
                self.save_suspension()
            try:
                async with asyncio.timeout(3):
                    await self.venue.cancel(order)
            except TimeoutError:
                raise VenueError("Cancellation confirmation timed out") from None
            order["message"] = "Cancel requested, awaiting exchange confirmation"
            self.save_suspension()
        else:
            raise TradeError("An unknown exchange order cannot be canceled from the terminal")

    def pause_funded_entries(self, reason="Funded entries paused"):
        # This synchronous veto may run while the engine lock owner awaits network I/O.
        # Reconciliation and cancellation still run under the regular single-writer lock.
        self.pause_generation += 1
        self.live_armed = False
        self.state("live")["halt"] = True
        for order in self.active_orders("live"):
            if order["action"] == "buy":
                order["cancel_pending"] = True
        self.previews = {token: item for token, item in self.previews.items()
                         if item[1]["mode"] != "live" or item[1]["action"] != "buy"}
        self.event("live", "Entries paused. Open exits remain enabled")
        self.stop_funded_automation(reason, persist=False)
        self.save_suspension()

    async def halt(self, mode, value):
        if value:
            if mode == "live":
                self.pause_funded_entries()
                await self.cancel_paused_funded_entries()
                return
            self.state(mode)["halt"] = True
            self.event(mode, "Entries paused. Open exits remain enabled")
            self.ledger.save(mode)
            for order in self.active_orders(mode):
                if order["action"] == "buy":
                    try:
                        await self.cancel(mode, order["id"])
                    except (TradeError, VenueError) as exc:
                        self.event(mode, f"Cancellation pending: {exc}")
        else:
            if mode == "live":
                generation = self.pause_generation
                if self.ledger.funded_save_failed:
                    raise TradeError("Funded journal write failed. Restart and reconcile first")
                if self.demo or self.venue.signer is None or not self.state(mode)["account"]:
                    raise TradeError("Connect a verified funded account first")
                if any(o["state"] in {"uncertain", "submitting"} and not self.acknowledged_uncertain(o)
                       for o in self.active_orders(mode)):
                    raise TradeError("Reconcile the unresolved funded order first")
                await self.check_buying_power()
                if generation != self.pause_generation:
                    raise TradeError("Funded entries paused during the balance check")
                self.live_armed = True
            self.state(mode)["halt"] = False
            self.event(mode, "Entries enabled")
        self.ledger.save(mode)

    def update_book(self, book):
        slug = book["slug"]
        now = self.clock()
        if book["time"] > now + 1 or quote_age(book, now) < -1:
            # Do not let one impossible timestamp suppress later valid snapshots.
            return
        old = self.books.get(slug)
        if old and (old["time"] > book["time"]
                    or old["time"] == book["time"] and old == book):
            return
        if old and old["time"] == book["time"]:
            same_snapshot = old["open"] == book["open"] and old["bid"] == book["bid"] and old["ask"] == book["ask"]
            if same_snapshot and quote_age(old, self.clock()) < quote_age(book, self.clock()):
                return
        self.books[slug] = book
        if book["bid"] and book["ask"]:
            bid, ask = book["bid"][0][0], book["ask"][0][0]
            point = (book["time"], (bid + ask) / 2)
            if not old or old["time"] != book["time"]:
                self.midpoints[slug].append(point)
            if book["open"] and bid < ask:
                recent = self.range_midpoints[slug]
                if recent and int(recent[-1][0]) == int(point[0]):
                    recent[-1] = point
                else:
                    recent.append(point)
        self.record("book", book)
        self.sample_late_trend_confidence(slug)

    def update_reference(self, series):
        now = self.clock()
        for asset, points in series.items():
            history = self.reference[asset]
            for point in points:
                stamp = point["time"]
                if stamp > now + 1:
                    continue
                if history.get(stamp) != point:
                    history[stamp] = point
                    self.record("reference", {"asset": asset, **point})
            if history:
                cutoff = max(history) - (2410 if asset == "BTC" else 1800)
                for stamp in list(history):
                    if stamp < cutoff:
                        del history[stamp]
            self.sample_late_trend_confidence(self.active.get(f"{asset}-15"))

    def record(self, kind, data):
        if kind == "settlement":
            now = self.clock()
            self.ledger.prices.settle(data["slug"], data["payout"], now)
            self.ledger.late_trend_timing.finish(now, LATE_TREND_CLOSE_BUFFER)
            self.ledger.late_trend_timing.settle(data["slug"], data["payout"], now)
        if self.live_knn and kind == "settlement":
            self.live_knn.settle(data["slug"], data["payout"], self.clock())
        if self.knn and kind == "settlement":
            self.knn.settle(data["slug"], data["payout"], self.clock())
        if self.late_trend_journal and kind == "settlement":
            self.ledger.late_trend.settle(data["slug"], data["payout"])
        if not self.recording:
            return
        if kind == "settlement" and data["slug"] in self.recorded_settlements:
            return
        try:
            with self.recording.open("a", encoding="utf-8") as stream:
                stream.write(jsonify({"received": self.clock(), "kind": kind, "data": data}) + "\n")
        except OSError as exc:
            if not self.recording_failed:
                log.warning("Market recording unavailable: %s", exc)
                self.recording_failed = True
            return
        self.recording_failed = False
        if kind == "settlement":
            self.recorded_settlements.add(data["slug"])

    def snipe_enabled(self, key=None):
        session = self.automation
        return self.running[SNIPE] or bool(session and SNIPE in session.strategies
                                           and (key is None or key in session.markets))

    async def maintain(self):
        async with self.lock:
            if self.restarting:
                return
            self.ledger.late_trend_timing.finish(self.clock(), LATE_TREND_CLOSE_BUFFER)
            if self.venue.signer is not None:
                for order in self.active_orders("live"):
                    discovery = not order.get("venue_id")
                    if discovery and order["state"] != "uncertain":
                        continue
                    polls, delay = (self.order_recovery_poll, 60) if discovery else (self.order_poll, 1 if order["source"] == SNIPE else 3)
                    if self.clock() < polls.get(order["id"], 0):
                        continue
                    polls[order["id"]] = self.clock() + delay
                    try:
                        if discovery:
                            async with asyncio.timeout(5):
                                await self.reconcile(order)
                        else:
                            await self.reconcile(order)
                    except (TimeoutError, ValueError, VenueError, KeyError, ArithmeticError, TypeError, AttributeError) as exc:
                        missing = isinstance(exc, VenueError) and exc.status == 404 and order["state"] in {"submitted", "partial", "working"}
                        if missing:
                            if order.get("lookup_missing"):
                                self.order_poll[order["id"]] = self.clock() + 15
                            order["lookup_missing"] = True
                        message = (f"{order['key']} order lookup returned HTTP 404; retrying status and reserving exposure."
                                   if missing else "Order recovery lookup timed out; retrying."
                                   if isinstance(exc, TimeoutError) else f"Order reconciliation waiting: {exc}")
                        if order.get("message") != message:
                            order["message"] = message
                            self.event("live", message)
                            self.ledger.save("live")
            for order in self.active_orders("paper"):
                self.paper_match(order)
            # Settlement lookups can take longer than a live exit signal lasts.
            now = self.clock()
            holdings = [(mode, p) for mode in ("live", "paper") for p in self.state(mode)["positions"].values()]
            for mode, position in sorted(holdings, key=lambda item: item[1]["end"] <= now):
                await self.manage_position(mode, position)
            for mode, slug in list(self.volatility_positions):
                if slug not in self.state(mode)["positions"]:
                    del self.volatility_positions[mode, slug]
                    self.volatility_next_attempt.pop((mode, slug), None)
            for slug in list(self.active.values()):
                self.sample_late_trend_confidence(slug)
                await self.evaluate(slug)
            self.observe_late_trend()
            await self.evaluate_funded()
            await self.cancel_paused_funded_entries()

    def late_trend_confidence(self, market, book, side, now, *, market_weight=late_trend.BASE_MARKET_WEIGHT):
        history = self.reference[market["asset"]]
        index_up = late_trend.up_probability(history, market["target"], market["end"], now)
        forecast = late_trend.market_adjusted_probability(index_up, late_trend.market_midpoint(book),
                                                         market_weight=market_weight)
        return late_trend.side_probability(forecast, side)

    def momentum_enabled(self, mode, market):
        return (mode is not None and market_key(market) in {"BTC-15", "ETH-15"}
                and self.strategy_test(mode, "late_trend_momentum"))

    def entry_confidence(self, mode, market, book, side, now):
        if self.momentum_enabled(mode, market):
            history = self.reference[market["asset"]]
            if not late_trend.confirms_direction(history, side, now):
                return None
            if market_key(market) == late_trend.MARKET:
                return self.late_trend_confidence(market, book, side, now, market_weight=late_trend.PAPER_MARKET_WEIGHT)
        return self.late_trend_confidence(market, book, side, now)

    def sample_late_trend_confidence(self, slug, *, now=None):
        market = self.markets.get(slug)
        if not market or market["minutes"] != LATE_TREND_MINUTES:
            return
        key = market_key(market)
        if self.active.get(key) != slug:
            return
        now = self.clock() if now is None else now
        timing = self.ledger.late_trend_timing
        history = self.reference.get(market["asset"], {})
        if hypervisor.supported(market):
            timing.start(market, history, now)
        book = self.books.get(slug)
        if (not late_trend_window_open(market, now, starts_after=0) or not usable_book(book, now)
                or now - book["time"] > 5):
            self.late_trend_streaks.pop(key, None)
            self.paper_trend_streaks.pop(key, None)
            self.live_trend_streaks.pop(key, None)
            return
        latest = max(history, default=0)
        previous = self.late_trend_streaks.get(key)
        if (previous and previous.slug == slug and 0 <= now - previous.latest <= CONFIDENCE_SAMPLE_GAP
                and 0 <= previous.latest - previous.source_times[0] <= 5 and 0 <= now - latest <= 5):
            # One poll can contain several closes. Check each with the book at receipt,
            # without backdating the streak or recording intermediate quotes as entries.
            for stamp in range(previous.source_times[0] + 1, latest):
                self.sample_late_trend_close(market, book, history, stamp, now)
        side, confidence = self.sample_late_trend_close(market, book, history, latest, now)
        if slug in timing.observations and (0 <= now - latest <= 5 and 0 <= now - book["time"] <= 5
                and 0 <= now - book.get("observed", book["time"]) <= 5 and reference_window(history, latest)
                and late_trend.market_midpoint(book) is not None):
            self.observe_late_trend_timing(market, book, side, confidence, now)

    def sample_late_trend_close(self, market, book, history, stamp, now):
        key, slug = market_key(market), market["slug"]
        side = late_trend_signal(market, history, now, stamp, starts_after=0)
        confidence = self.late_trend_confidence(market, book, side, stamp) if side else None
        source_times = stamp, book["time"]
        threshold = late_trend_threshold(market["end"] - now)
        self.update_confidence_streak(self.late_trend_streaks, key, slug, side,
                                      confidence is not None and confidence > threshold, now, source_times)
        for mode, streaks in (("live", self.live_trend_streaks), ("paper", self.paper_trend_streaks)):
            if self.momentum_enabled(mode, market):
                adjusted = self.entry_confidence(mode, market, book, side, stamp) if side else None
                self.update_confidence_streak(streaks, key, slug, side, adjusted is not None and adjusted > threshold,
                                              now, source_times)
        return side, confidence

    def observe_late_trend_timing(self, market, book, side, confidence, now):
        candidate = None
        earliest = late_trend_timing.STARTS[0]
        if side and confidence is not None and confidence > late_trend_threshold(market["end"] - now):
            try:
                # Shared timing history always uses the baseline forecast and streak.
                price = self.late_trend_quote(market, book, side, DEFAULT_STRATEGY_SPREAD,
                                              confidence=confidence, now=now, starts_after=earliest, mode=None)
            except TradeError:
                pass
            else:
                minimum = num(market["minimum"])
                available = sum((size for level, size in levels_for(book, side, "buy") if level <= price), D(0))
                cost = price + max(FEE * price * (1 - price), fee(minimum, price) / minimum)
                if available >= minimum and confidence > cost:
                    streak = self.late_trend_streaks[market_key(market)]
                    eligible_through = streak.latest - LATE_TREND_STABLE_SECONDS - market["start"]
                    candidate = (side, float(cost), eligible_through)
        self.ledger.late_trend_timing.observe(market["slug"], now - market["start"], candidate=candidate)

    @staticmethod
    def update_confidence_streak(streaks, key, slug, side, qualified, now, source_times):
        if not qualified:
            streaks[key] = ConfidenceStreak(slug, side, None, now, source_times)
            return
        previous = streaks.get(key)
        same_round = previous and previous.slug == slug
        # Reusing cached inputs cannot start or extend a streak as the threshold falls.
        if same_round and previous.source_times == source_times:
            if previous.side != side and previous.started is not None:
                streaks[key] = ConfidenceStreak(slug, side, None, now, source_times)
            return
        continuous = (same_round and previous.side == side and previous.started is not None
                      and 0 <= now - previous.latest <= CONFIDENCE_SAMPLE_GAP)
        started = previous.started if continuous else now
        streaks[key] = ConfidenceStreak(slug, side, started, now, source_times)

    def late_trend_stable_seconds(self, market, side, now, *, starts_after=DEFAULT_LATE_TREND_START, mode="live"):
        streaks = self.late_trend_streaks
        if self.momentum_enabled(mode, market):
            streaks = self.paper_trend_streaks if mode == "paper" else self.live_trend_streaks
        streak = streaks.get(market_key(market))
        if (streak and streak.started is not None and streak.slug == market["slug"] and streak.side == side
                and 0 <= now - streak.latest <= CONFIDENCE_SAMPLE_GAP):
            return max(0, streak.latest - max(streak.started, market["start"] + starts_after))
        return 0

    def late_trend_loss_pause(self, mode, market, now):
        """Use completed rounds only. Delayed settlements can arrive out of order."""
        state = self.state(mode)
        key = market_key(market)
        cutoff = market["start"] - LATE_TREND_MINUTES * 60
        rows = state["blotter"]
        candidates = {row["slug"] for row in rows
                      if cutoff <= row["time"] <= now and row.get("source") == LATE_TREND
                      and row["key"] == key and row["slug"] not in state["positions"]}
        if not candidates:
            return False
        # Include earlier partial exits when computing each round's net after fees.
        totals = dict.fromkeys(candidates, D(0))
        for row in rows:
            if row.get("slug") in candidates and row.get("source") == LATE_TREND and row["time"] <= now:
                totals[row["slug"]] += num(row["pnl"])
        return any(net < 0 for net in totals.values())

    def late_trend_quote(self, market, book, side, spread, *, confidence, now=None, limit=None,
                         starts_after=DEFAULT_LATE_TREND_START, mode="live"):
        now = self.clock() if now is None else now
        require_late_trend_window(market, now, starts_after=starts_after)
        if not usable_book(book, now):
            raise TradeError("Waiting for a fresh, open order book for this round")
        if now - book["time"] > 5:
            raise TradeError("No recent exchange book update for this signal")
        asks, bids = (levels_for(book, side, action) for action in ("buy", "sell"))
        if not asks:
            raise TradeError("No offer for the Late Trend side")
        price = asks[0][0]
        if not bids or not 0 < price - bids[0][0] <= min(spread, MAX_STRATEGY_SPREAD):
            raise TradeError("No two-sided quote within the strategy spread limit")
        if price > LATE_TREND_MAX_PRICE:
            raise TradeError("Late Trend requires an offer of 98¢ or less")
        if limit is not None and price > limit:
            raise TradeError("Entry offer rose above the checked limit")
        worst_price = price if limit is None else limit
        # The shared timing study (mode=None) always samples the baseline policy.
        if (mode is not None and self.strategy_test(mode, "late_trend_offer_band")
                and not LATE_TREND_OFFER_LOW <= price <= worst_price <= LATE_TREND_OFFER_HIGH):
            raise TradeError("Late Trend offer test requires an offer and buy limit from 80¢ to 90¢")
        if self.momentum_enabled(mode, market) and not late_trend.confirms_direction(
                self.reference[market["asset"]], side, now):
            raise TradeError("Waiting for the 10-second index move to confirm the trend")
        if confidence is None:
            raise TradeError("Waiting for enough fresh index data to estimate win probability")
        threshold = late_trend_threshold(market["end"] - now)
        if confidence <= threshold:
            raise TradeError("Estimated win chance is at or below the current threshold")
        required = worst_price + FEE * worst_price * (1 - worst_price)
        if confidence <= required:
            raise TradeError(f"Estimated win chance must exceed {required:.2%} at the entry limit")
        if self.late_trend_stable_seconds(market, side, now, starts_after=starts_after, mode=mode) < LATE_TREND_STABLE_SECONDS:
            raise TradeError(f"Waiting for {LATE_TREND_STABLE_SECONDS} continuous seconds above the threshold")
        if (mode is not None and self.strategy_test(mode, "late_trend_loss_pause")
                and self.late_trend_loss_pause(mode, market, now)):
            raise TradeError(f"Late Trend loss pause: skipping {market['asset']} this round after a net loss")
        return price

    def strategy_quote(self, market, book, side, spread, *, strategy):
        now = self.clock()
        if now >= strategy_deadline(market, strategy):
            raise TradeError("Round is near close")
        if not -1 <= now - book["time"] <= 5:
            raise TradeError("No recent exchange book update for this signal")
        asks, bids = (levels_for(book, side, action) for action in ("buy", "sell"))
        profile = STRATEGY_PROFILES[strategy]
        if not asks or not bids or bids[0][1] < 4 or asks[0][0] - bids[0][0] > min(spread, MAX_STRATEGY_SPREAD):
            raise TradeError("Spread or displayed depth outside strategy limits")
        tick = num(market["tick"])
        price = min(bids[0][0] + tick, asks[0][0] - tick)
        if not profile.min_price <= price <= profile.max_price:
            raise EntryPriceOutsideBand(price, profile)
        if strategy == "range_scalp":
            prices = range_prices(self.range_midpoints[market["slug"]], now, side)
            if len(prices) < 8:
                raise TradeError("Too few recent range quotes")
            target = floor_step(min(RANGE_MAX_TARGET, median(prices[:-3]) - tick), tick)
            if target - price < RANGE_MIN_MOVE:
                raise TradeError("Range target is less than 8¢ above the maker bid")
        else:
            target = D(".98") if price <= D(".95") else D(".99")
        if target % tick or target - price - FEE * (price * (1 - price) + target * (1 - target)) < SCALP_MIN_NET:
            raise TradeError("Target leaves less than 1¢ estimated net per contract")
        stop = floor_step(price - D(".05"), tick)
        return price, {"stop": str(stop), "take": str(target), "timed": RANGE_CLOSE_BUFFER if strategy == "range_scalp" else 25}

    def sample_snipe_confidence(self, slug):
        market = self.markets.get(slug)
        if not market:
            return None, None
        key = market_key(market)
        if key not in MARKET_KEYS or self.active.get(key) != slug:
            return None, None
        book = self.books.get(slug)
        now = self.clock()
        if (not usable_book(book, now) or not -1 <= now - book["time"] <= CONFIDENCE_SAMPLE_GAP
                or not market["start"] <= book["time"] < market["end"]):
            return None, None
        midpoint = late_trend.market_midpoint(book)
        side, confidence = None, None
        if midpoint is not None:
            confidence = max(midpoint, 1 - midpoint)
            if confidence >= SNIPE_MIN_CHANCE:
                side = "UP" if midpoint > D(".5") else "DOWN"
        return side, confidence

    def validate_snipe_entry(self, order, market, book):
        mode = order["mode"]
        session = self.automation if mode == "live" else None
        spread = self.spread if mode == "paper" else session.max_spread if session else DEFAULT_STRATEGY_SPREAD
        price, exits = self.snipe_quote(market, book, order["side"], spread, mode=mode, order=order)
        if (order["kind"] != "immediate" or not price <= num(order["limit"]) < num(exits["take"])
                or order["exits"] != exits):
            raise TradeError("Snipe entry no longer matches the approved price or exit")
        price, target = num(order["limit"]), num(exits["take"])
        quantity = num(order["qty"])
        if quantity > 0:
            entry_fee = max(fee(quantity, price), num(order.get("funded_preview_fee", 0)))
            if (target - price) * quantity - entry_fee - fee(quantity, target) < SNIPE_MIN_NET * quantity:
                raise TradeError("Snipe target leaves less than 5¢ estimated net per contract")
        depth = self.paper_depth(order, book) if mode == "paper" else levels_for(book, order["side"], "buy")
        if sum(size for px, size in depth if px <= num(order["limit"])) < num(market["minimum"]):
            raise TradeError("Executable offer depth at the Snipe limit is below the market minimum")
        if self.strategy_test(mode, "snipe_edge_filter"):
            # A settlement estimate screens buys only. It does not predict an 85¢ sale.
            win = self.late_trend_confidence(market, book, order["side"], self.clock())
            check = self.late_trend_edge(book, order, win)
            if check["reason"]:
                raise TradeError(check["reason"])
            order["snipe_edge"] = {key: str(check[key]) for key in ("probability", "break_even", "edge")}

    def snipe_range_check(self, market, side, now):
        # Include pre-open history so early entries have the same lookback as later ones.
        history = self.reference.get(market["asset"], {})
        end = max(history, default=0)
        prices = reference_window(history, end, SNIPE_RANGE_SECONDS)
        if (not 0 <= now - end <= 5 or not prices
                or any(not isinstance(p, (int, float)) or not math.isfinite(p) or p <= 0 for p in prices)):
            raise TradeError("Snipe needs two minutes of consecutive fresh index prices")
        regime = reference_regime(prices)
        mean = math.fsum(prices) / len(prices)
        deviation = math.sqrt(math.fsum((p - mean) ** 2 for p in prices) / len(prices))
        target = float(market["target"])
        if regime["regime"] == "RANGE":
            gap = mean - target if side == "UP" else target - mean
            if gap <= deviation:
                raise TradeError("Snipe range: price to beat is too close to the average or favors the other side")
        return {**regime, "end": end, "mean": mean, "deviation": deviation, "target": target}

    def snipe_quote(self, market, book, side, spread, *, mode, order=None):
        now = self.clock()
        if not market.get("target") or num(market["target"]) <= 0:
            raise TradeError("Snipe needs the price to beat for reversal protection")
        if now < market["start"] + SNIPE_ENTRY_DELAY:
            raise TradeError("Waiting for 20 seconds of the round to elapse")
        if now >= strategy_deadline(market, SNIPE):
            raise TradeError("Round is near close")
        current, _ = self.sample_snipe_confidence(market["slug"])
        if current is None or current != side:
            raise TradeError("Snipe needs a fresh book showing at least 65% on the chosen side")
        price = levels_for(book, side, "buy")[0][0]
        bid = levels_for(book, side, "sell")[0][0]
        if price - bid > min(spread, MAX_STRATEGY_SPREAD):
            raise TradeError("Spread outside the Snipe limit")
        tick = num(market["tick"])
        target = ceil_step(SNIPE_TAKE_PRICE, tick)
        if target - price - FEE * (price * (1 - price) + target * (1 - target)) < SNIPE_MIN_NET:
            raise TradeError("Snipe target leaves less than 5¢ estimated net per contract")
        if self.strategy_test(mode, "snipe_trend"):
            history = self.reference[market["asset"]]
            latest = max(history, default=0)
            if (not market.get("target") or not 0 <= now - latest <= 5
                    or aligned_late_trend(market, history, latest) != side):
                raise TradeError("Snipe needs a fresh 30-second in-round index trend aligned with the quote")
        context = self.snipe_range_check(market, side, now)
        if order is not None and context is not None:
            order["snipe_range"] = context
        exits = {"take": str(target)}
        if self.strategy_test(mode, "snipe_recovery"):
            stop = ceil_step(price - SNIPE_STOP_DISTANCE, tick)
            if bid <= stop:
                raise TradeError("Snipe recovery stop would trigger immediately")
            exits["stop"] = str(stop)
        return price, exits

    def recovery_deficits(self, mode, key):
        # One recovery entry per round. Net partial exits before applying the
        # zero floor so a profitable trim can offset a later settlement loss.
        realized = defaultdict(Decimal)
        for row in self.state(mode)["blotter"]:
            if row.get("loss_recovery") and row["key"] == key:
                realized[row["source"], row["slug"]] += num(row["pnl"])
        deficits = {}
        for (name, _), pnl in realized.items():
            deficits[name] = max(D(0), deficits.get(name, D(0)) - pnl)
        return deficits

    def loss_recovery_plan(self, mode, market, name, cap, price, exits, *, exclude=None):
        key = market_key(market)
        if any(o is not exclude and o.get("loss_recovery") and o["key"] == key and o["source"] == name
               for o in self.active_orders(mode)):
            raise TradeError("Waiting for the previous loss recovery order to reconcile")
        if any(p.get("loss_recovery") and p["key"] == key and p["source"] == name
               for p in self.state(mode)["positions"].values()):
            raise TradeError("Waiting for the previous loss recovery position to close")
        deficit = self.recovery_deficits(mode, key).get(name, D(0))
        target = AUTO_CASH_OUT_PRICE if name == LATE_TREND else num(exits["take"])
        budget = recovery_budget(market, cap, price, target, deficit, maker=name in STRATEGY_PROFILES)
        return {"base": str(floor_step(cap / 2, CENT)), "cap": str(cap), "deficit": str(deficit),
                "budget": str(budget), "target": str(target)}

    def snipe_recovery_deficit(self, key, mode="paper"):
        midnight, tomorrow = et_day_bounds(et_date(self.clock()))
        exits = [row for row in self.state(mode)["blotter"]
                 if row.get("source") == SNIPE and row.get("key") == key and midnight <= row["time"] < tomorrow]
        exits.sort(key=lambda row: row["time"])
        deficit = D(0)
        for row in exits:
            deficit = max(D(0), deficit - num(row["pnl"]))
        return deficit

    def snipe_recovery_budget(self, market, cap, price, exits, mode="paper"):
        base = floor_step(cap / 2, CENT)
        step = num(market["step"])
        deficit = self.snipe_recovery_deficit(market_key(market), mode)
        target = num(exits["take"])
        budget = recovery_budget(market, cap, price, target, deficit)
        size = estimate_size(budget, price, step)
        cost = size * price + fee(size, price)
        reward = size * target - fee(size, target) - cost
        # Model the ordinary immediate sell limit two ticks below the stop.
        tick = num(market["tick"])
        stressed = max(tick, num(exits["stop"]) - 2 * tick)
        loss = cost - size * stressed + fee(size, stressed)
        if reward < SNIPE_MIN_REWARD_RATIO * loss:
            raise TradeError("Snipe net target gain is below 1.5 times modeled stop loss")
        return budget, {"base": str(base), "deficit": str(deficit), "target_gain": str(reward),
                        "stressed_loss": str(loss), "stop": exits["stop"]}

    def late_trend_edge(self, book, order, win):
        requested = num(order["qty"])
        levels = levels_for(book, order["side"], "buy") if order.get("mode") == "live" else self.paper_depth(order, book)
        chunks = self.cross(order, levels, requested) if requested > 0 else []
        quantity = sum((q for q, _ in chunks), D(0))
        gross = sum((q * px for q, px in chunks), D(0))
        entry_fee = max(fee_total(chunks), num(order.get("funded_preview_fee", 0)))
        break_even = (gross + entry_fee) / quantity if quantity else None
        edge = win - break_even if win is not None and break_even is not None else None
        if win is None:
            reason = "Waiting for enough fresh index data to estimate probability"
        elif requested <= 0:
            reason = "Order size is below the market minimum"
        elif quantity < requested:
            reason = "Insufficient depth at the current order limit for the full order"
        elif edge < late_trend.MIN_EDGE:
            reason = "After-fee edge is below 1¢ per contract"
        else:
            reason = None
        return {"probability": win, "break_even": break_even, "edge": edge, "requested": requested,
                "available": quantity, "reason": reason}

    def late_trend_entry_depth(self, order, book):
        levels = (self.paper_depth(order, book) if order["mode"] == "paper"
                  else levels_for(book, order["side"], "buy"))
        return sum((size for price, size in levels if price <= num(order["limit"])), D(0))

    def late_trend_decision(self, market, *, totals=None):
        now, slug = self.clock(), market["slug"]
        starts_after = self.late_trend_start_after("paper", market)
        history = self.reference.get("BTC", {})
        index_up = late_trend.up_probability(history, market.get("target"), market["end"], now)
        latest = max(history, default=0)
        signal = late_trend_signal(market, history, now, latest, starts_after=starts_after)
        side = signal or (None if index_up is None else "UP" if index_up >= .5 else "DOWN")
        book = self.books.get(slug)
        fresh = usable_book(book, now) and now - book["time"] <= 5
        market_mid = late_trend.market_midpoint(book) if fresh else None
        momentum_test = self.momentum_enabled("paper", market)
        weight = late_trend.PAPER_MARKET_WEIGHT if momentum_test else late_trend.BASE_MARKET_WEIGHT
        forecast = late_trend.market_adjusted_probability(index_up, market_mid, market_weight=weight)
        confidence = late_trend.side_probability(forecast, side)
        price, estimate = None, {}
        sizing = self.paper_late_trend_sizing(confidence, late_trend_threshold(market["end"] - now))
        budget = sizing["budget"]
        sizing_skip = None
        risk_capped = self.strategy_test("paper", "late_trend_risk_cap")
        if risk_capped:
            cap = (totals or self.metrics("paper"))["late_trend_buy_cap"]
            budget = min(budget, cap)
            if not cap:
                sizing_skip = "Late Trend risk cap is below 1¢"
        if fresh:
            offers = levels_for(book, side, "buy") if side else []
            if offers:
                price = offers[0][0]
                if self.strategy_test("paper", "loss_recovery"):
                    try:
                        plan = self.loss_recovery_plan("paper", market, LATE_TREND, budget, price, {})
                        budget = num(plan["budget"])
                    except TradeError as exc:
                        sizing_skip = str(exc)
                        budget = D(0)
                requested = estimate_size(budget, price, num(market["step"]))
                order = {"slug": slug, "side": side, "qty": requested, "limit": price, "action": "buy"}
                estimate = self.late_trend_edge(book, order, confidence)
                if requested < num(market["minimum"]):
                    estimate["reason"] = ("Dynamic paper size is below the market minimum"
                                          if sizing["enabled"] else "Paper size is below the market minimum")
                    if risk_capped and not sizing_skip:
                        sizing_skip = "Late Trend risk-capped size is below the market minimum"
                    elif sizing["enabled"] and not sizing_skip:
                        sizing_skip = estimate["reason"]
                elif estimate["available"] < num(market["minimum"]):
                    sizing_skip = "Executable offer depth at the entry limit is below the market minimum"
                elif confidence is not None:
                    cost = late_trend_break_even(requested, price, estimate["available"])
                    estimate.update(break_even=cost, edge=confidence - cost)
                    if confidence <= cost:
                        sizing_skip = f"Estimated win chance must exceed {cost:.2%} after entry fees"
        if not late_trend_window_open(market, now, starts_after=starts_after):
            remaining = market["end"] - now
            reason = ("Entry window has closed" if remaining <= LATE_TREND_CLOSE_BUFFER else
                      f"Entry window opens {elapsed_label(starts_after)} into the round")
        elif not fresh:
            reason = "Waiting for a fresh, open order book for this round"
        elif not 0 <= now - latest <= 5:
            reason = "Waiting for a fresh index reading"
        elif not signal:
            reason = "Waiting for the required trend to align with the price to beat"
        else:
            try:
                self.late_trend_quote(market, book, side, self.spread, confidence=confidence, now=now,
                                      starts_after=starts_after, mode="paper")
                reason = None
            except TradeError as exc:
                reason = str(exc)
        filtered = self.paper_late_trend_filter()
        return {"time": now, "model": late_trend.PAPER_TREND_MODEL if momentum_test else late_trend.MODEL,
                "filter_enabled": filtered, "budget": budget,
                "late_trend_sizing": sizing,
                "side": side, "price": price, "index_probability_up": index_up,
                "probability_up": float(forecast) if forecast is not None else None, "probability": confidence,
                "market_mid": market_mid, **estimate,
                "reason": reason or sizing_skip or (estimate.get("reason") if filtered else None),
                "baseline_ready": reason is None}

    def observe_late_trend(self):
        if not self.late_trend_journal or not (slug := self.active.get(late_trend.MARKET)):
            return
        market = self.markets[slug]
        if market["end"] - market["start"] != 900:
            return
        if slug != self.checkpoint_slug:
            self.checkpoint_slug = slug
            self.saved_checkpoints = self.ledger.late_trend.checkpoints(slug)
        now = self.clock()
        left = market["end"] - now
        for checkpoint in late_trend.CHECKPOINTS:
            if checkpoint in self.saved_checkpoints or left > checkpoint:
                continue
            if left <= checkpoint - late_trend.CHECKPOINT_GRACE:
                row = {"time": None, "model": late_trend.MODEL, "reason": "Checkpoint missed"}
            else:
                row = self.late_trend_decision(market)
                book = self.books.get(slug)
                row["book"] = {**book, "bid": book["bid"][:8], "ask": book["ask"][:8]} if book else None
                row["target"] = market.get("target")
            self.ledger.late_trend.save(slug, market["end"], checkpoint, row)
            self.saved_checkpoints.add(checkpoint)

    def draft_strategy_entry(self, mode, slug, name, side, budget, price, exits, *, risk_plan=None):
        late = name == LATE_TREND
        maker = name in STRATEGY_PROFILES
        if late and budget < CENT:
            raise TradeError("Balance-based order budget is under 1¢")
        market = self.markets[slug]
        depth = requested = recovery = None
        reduced = False
        risk = None
        if late:
            totals = self.metrics(mode)
            cap = totals["late_trend_buy_cap"]
            if cap is not None:
                risk = {"remaining": str(totals["risk_remaining"]), "cap": str(cap),
                        "before_cap": str(budget)}
                budget = min(budget, cap)
                if estimate_size(budget, price, num(market["step"])) < num(market["minimum"]):
                    raise TradeError("Late Trend risk-capped size is below the market minimum")
        if name == SNIPE:
            totals = self.metrics(mode)
            remaining = totals["snipe_risk_remaining"]
            reduced = remaining < budget
            budget = min(remaining, budget)
            if self.strategy_test(mode, "snipe_recovery"):
                budget, recovery = self.snipe_recovery_budget(market, budget, price, exits, mode)
        loss_plan = None
        if self.strategy_test(mode, "loss_recovery"):
            loss_plan = self.loss_recovery_plan(mode, market, name, budget, price, exits)
            budget = num(loss_plan["budget"])
        # Check the final size, including any further reduction for recovery.
        if reduced and estimate_size(budget, price, num(market["step"])) < max(D(1), num(market["minimum"])):
            raise TradeError(f"Snipe {totals['risk_window']} risk budget cannot cover a full contract")
        if late:
            market, book = self.market_orderable(slug)
            requested = estimate_size(budget, price, num(market["step"]))
            needed = reserve(requested, price)
            if needed > self.buying_headroom(mode, totals):
                raise TradeError("Buying power or exposure headroom is below the Late Trend entry size")
            probe = {"mode": mode, "slug": slug, "side": side, "action": "buy", "limit": price}
            depth = self.late_trend_entry_depth(probe, book)
        order = self.draft({
            "mode": mode, "slug": slug, "side": side, "action": "buy", "kind": "limit" if maker else "immediate",
            "budget": budget, "limit": price, "exits": exits,
        }, source=name, scalp_profile=maker, buy_depth=depth if mode == "live" else None, risk_plan=risk_plan)
        if loss_plan:
            order["loss_recovery"] = loss_plan
            self.check_recovery_gain(order)
        schedule = self.state("paper").get("schedule") if mode == "paper" else (
            self.automation.schedule if self.automation else None)
        now = self.clock()
        hours = self.off_hours(mode)
        percent = hours.percent_at(now)
        if hours.enabled:
            order["off_hours_percent"] = str(percent)
        if scheduled_strategy(schedule, now) not in (None, name):
            raise TradeError("Outside scheduled entry window")
        # A strategy order lives less than one minute. Expire it before a tighter
        # budget or a different strategy takes over, including across DST changes.
        boundary = (int(now) // 60 + 1) * 60
        if scheduled_strategy(schedule, boundary) not in (None, name) or hours.percent_at(boundary) < percent:
            order["expiry"] = min(order["expiry"], boundary)
        if name == SNIPE:
            order["snipe_budget"] = str(budget)
            if self.strategy_test(mode, "snipe_runner"):
                order["snipe_runner"] = True
            if recovery:
                order["snipe_recovery"] = recovery
            order["snipe_trend"] = self.strategy_test(mode, "snipe_trend")
            order["snipe_book_time"] = self.books[slug]["time"]
            if risk_plan and risk_plan.get("snipe_scale"):
                order["snipe_stage"] = risk_plan["stage"]
        if late:
            order["late_trend_risk_cap"] = risk is not None
            if risk:
                order["late_trend_risk"] = {**risk, "budget": str(budget)}
            order["late_trend_offer_band"] = self.strategy_test(mode, "late_trend_offer_band")
            order["late_trend_loss_pause"] = self.strategy_test(mode, "late_trend_loss_pause")
            order["late_trend_execution"] = {"displayed_depth": str(depth),
                                             "budget_quantity": str(requested)}
            if mode == "paper":
                order["expiry"] = min(order["expiry"], strategy_deadline(self.markets[slug], name))
                # Follow-ups belong to an existing full-management round.
                order["late_trend_hypervisor"] = "full" if risk_plan else "off"
                if risk_plan and risk_plan["stage"] == "entry" and self.state(mode).get("late_trend_cap_only"):
                    order["late_trend_hypervisor"] = "cap_only"
            if self.momentum_enabled(mode, market):
                order["late_trend_model"] = late_trend.PAPER_TREND_MODEL
            if self.strategy_test(mode, "late_trend_hedge"):
                order["late_trend_hedge"] = True
            if self.late_trend_rug_test(mode):
                order["late_trend_rug_test"] = True
            if ((mode == "paper" and self.paper_slow_reversal()) or
                (mode == "live" and self.automation and self.automation.late_trend_slow_reversal)):
                order["late_trend_slow_reversal"] = True
        return order

    @staticmethod
    def check_recovery_gain(order):
        plan = order["loss_recovery"]
        size, price, target = num(order["qty"]), num(order["limit"]), num(plan["target"])
        entry_fee = 0 if order.get("post_only") else max(fee(size, price), num(order.get("funded_preview_fee", 0)))
        gain = size * (target - price) - entry_fee - fee(size, target)
        if gain <= 0:
            raise TradeError("Loss recovery needs a positive target gain after fees")
        plan["target_gain"] = str(gain)

    def funded_strategy_budget(self, session, market, book, strategy, side):
        budget = min(session.budget, self.per_buy_limit("live"))
        if strategy == SNIPE and "snipe_runner" in session.tests:
            budget = min(budget, SNIPE_TEST_BUDGET)
        if strategy == LATE_TREND:
            now = self.clock()
            confidence = self.entry_confidence("live", market, book, side, now)
            return self.funded_late_trend_budget(session, market, confidence, now)
        return session.off_hours.budget(budget, self.clock())

    def validate_funded_scale(self, order, market):
        plan = order.get("hypervisor")
        limit = num(order["limit"])
        budget = self.funded_strategy_budget(self.automation, market, self.books[order["slug"]], SNIPE, order["side"])
        current = self.hypervisor_plan(market, SNIPE, order["side"], budget, limit, mode="live", exclude=order)
        if (not plan or not plan.get("snipe_scale") or plan["stage"] != current["stage"]
                or reserve(num(order["qty"]), limit) > min(num(plan["budget"]), num(current["budget"]))):
            raise TradeError("Funded scale-in allowance changed")
        return current

    def validate_funded_entry(self, order, session):
        self.check_funded_session(session)
        slug, strategy = order["slug"], order["source"]
        checked_at = self.clock()
        if scheduled_strategy(session.schedule, checked_at) not in (None, strategy):
            raise TradeError("Outside scheduled entry window")
        late = strategy == LATE_TREND
        if (order["mode"] != "live" or order["action"] != "buy" or order["kind"] != "immediate"
            or order.get("post_only") or order.get("scalp_profile") or strategy not in FUNDED_STRATEGIES
            or bool(order.get("late_trend_rug_test")) != (late and session.late_trend_rug_test)
            or bool(order.get("late_trend_slow_reversal")) != (late and session.late_trend_slow_reversal)
            or order["key"] not in session.markets or strategy not in session.strategies):
            raise TradeError("Order is outside the armed funded strategy settings")
        scale = strategy == SNIPE and "snipe_scale" in session.tests
        if not scale and self.funded_round_attempted(slug, strategy):
            raise TradeError("Funded automation already attempted an entry in this round")
        if self.funded_entry_waiting(slug):
            raise TradeError("Wait for the previous funded order to finish reconciling")
        market, book = self.market_orderable(order["slug"])
        self.validate_funded_market(order, session, market, book)

    def validate_funded_market(self, order, session, market, book):
        """Recheck mutable inputs without counting this attempt against itself."""
        strategy = order["source"]
        late = strategy == LATE_TREND
        scale = strategy == SNIPE and "snipe_scale" in session.tests
        if strategy not in FUNDED_STRATEGIES or strategy not in session.strategies:
            raise TradeError("Order is outside the armed funded strategy settings")
        base = self.funded_strategy_budget(session, market, book, strategy, order["side"])
        if reserve(num(order["qty"]), num(order["limit"])) > base:
            raise TradeError("Order is outside the armed funded strategy sizing budget")
        plan = order.get("hypervisor")
        if bool(plan) != (session.hypervisor_cap or scale):
            raise TradeError("Order differs from the armed hypervisor setting")
        if scale:
            current = self.validate_funded_scale(order, market)
        elif session.hypervisor_cap:
            current = self.hypervisor_allowance("live", market, order["side"], "entry", base, num(order["limit"]),
                                                reference=session.hypervisor_reference_balance, require_full_size=late,
                                                exclude=order)
            if reserve(num(order["qty"]), num(order["limit"])) > min(num(current["budget"]), num(plan["budget"])):
                raise TradeError("Funded hypervisor cap decreased during order checks")
        if bool(order.get("loss_recovery")) != ("loss_recovery" in session.tests):
            raise TradeError("Order differs from the armed loss recovery setting")
        if "loss_recovery" in session.tests:
            cap = min(base, num(order["loss_recovery"]["cap"]))
            if session.hypervisor_cap:
                cap = min(cap, num(current["budget"]), num(plan["budget"]))
            if strategy == SNIPE:
                cap = min(cap, self.metrics("live", exclude=order)["snipe_risk_remaining"])
            elif late and "late_trend_risk_cap" in session.tests:
                cap = min(cap, self.metrics("live", exclude=order)["late_trend_buy_cap"])
            price = num(order["limit"])
            checked = self.loss_recovery_plan("live", market, strategy, cap, price, order["exits"], exclude=order)
            if num(order["qty"]) > estimate_size(num(checked["budget"]), price, num(market["step"])):
                raise TradeError("Funded loss recovery budget decreased during order checks")
            self.check_recovery_gain(order)
        history = self.reference[market["asset"]]
        if late and order["exits"]:
            raise TradeError("Late Trend entries cannot include maker exits")
        if session.expires is not None and order["expiry"] > session.expires:
            raise TradeError("Order would outlast the authorized session")
        signal_expires = (book["time"] + CONFIDENCE_SAMPLE_GAP if strategy == SNIPE
                          else min(book["time"] + 5, max(history) + 5))
        order["send_by"] = min(order["expiry"], strategy_deadline(market, strategy),
                               book.get("observed", book["time"]) + 5, signal_expires)
        if session.hypervisor_cap or scale:
            # Price freshness and clock-based multipliers can change before the signed request leaves.
            checked = current["sample"]
            order["send_by"] = min(order["send_by"], checked["reference_time"] + 5, market["end"] - 30,
                                   (int(checked["time"]) // 60 + 1) * 60)

    @staticmethod
    def retired_entry(order):
        return order["action"] == "buy" and (
            order["key"] in RETIRED_MARKET_KEYS or order["source"] in {"manual", "reversal", HOURLY_LATE_TREND}
            or order["mode"] == "live" and order["source"] in STRATEGY_PROFILES
        )

    async def cancel_paused_funded_entries(self):
        if self.venue.signer is None:
            return
        session = self.automation
        for order in self.active_orders("live"):
            if order["action"] != "buy" or not order.get("venue_id") or order["state"] == "uncertain":
                continue
            entry_session = order.get("automation_id")
            now = self.clock()
            retired = self.retired_entry(order) and order["kind"] == "limit"
            pending = self.state("live")["halt"] or order.get("cancel_pending")
            if now >= order["expiry"] or now - order.get("cancel_requested_at", -float("inf")) < 3:
                continue
            if pending:
                reason = "Entry cancellation pending"
            elif retired:
                reason = "Entry feature retired"
            elif order["kind"] != "limit":
                continue
            elif (reason := self.working_buy_limit_reason(order, self.metrics("live"))):
                self.event("live", f"{order['key']} · Canceling buy · {reason}")
            elif not (entry_session and order.get("post_only")):
                continue
            elif session and session.id == entry_session and (session.expires is None or now < session.expires):
                continue
            else:
                reason = "Automation stopped"
            try:
                await self.cancel("live", order["id"])
            except (TradeError, VenueError) as exc:
                order["message"] = f"{reason}. Cancellation awaiting exchange: {exc}"
                self.save_suspension()

    async def evaluate_funded(self):
        session = self.automation
        if session is None:
            return
        try:
            self.check_funded_session(session)
        except TradeError:
            return
        if self.upgrade_pending or self.funded_entry_waiting():
            return
        for key in sorted(session.markets):
            slug = self.active.get(key)
            market = self.markets.get(slug)
            if not market:
                continue
            starts_after = self.late_trend_start_after("live", market)
            history = self.reference[market["asset"]]
            signals = {LATE_TREND: late_trend_signal(market, history, self.clock(), max(history, default=0),
                                                      starts_after=starts_after)}
            signals[SNIPE], snipe_confidence = self.sample_snipe_confidence(slug)
            for name in FUNDED_STRATEGIES:
                if name not in session.strategies or scheduled_strategy(session.schedule, self.clock()) not in (None, name):
                    continue
                side = signals.get(name)
                if side is None:
                    previous = self.funded_signals.get((key, name))
                    if previous and previous["slug"] == slug and previous["status"].startswith(("Skipped", "Waiting")):
                        previous["status"] = "Signal cooled"
                        previous.pop("confidence", None)
                    continue
                scale = name == SNIPE and "snipe_scale" in session.tests
                if not scale and self.funded_round_attempted(slug, name):
                    continue
                scan = (key, name)
                if self.clock() < self.next_funded_scan.get(scan, 0):
                    continue
                candidate = {"slug": slug, "side": side, "name": name, "key": key, "time": self.clock()}
                checking_quote = name == SNIPE
                try:
                    _, book = self.market_orderable(slug)
                    if name == LATE_TREND:
                        now = self.clock()
                        confidence = candidate["confidence"] = self.entry_confidence("live", market, book, side, now)
                        price = self.late_trend_quote(market, book, side, session.max_spread, confidence=confidence,
                                                      now=now, starts_after=starts_after)
                        exits = {}
                    else:
                        candidate["confidence"] = snipe_confidence
                        price, exits = self.snipe_quote(market, book, side, session.max_spread, mode="live")
                    checking_quote = False
                    self.next_funded_scan[scan] = self.clock() + (1 if name == SNIPE else 6)
                    async with asyncio.timeout(5):
                        # A new ET day needs a signed reading before sizing even a fixed-budget Snipe.
                        refresh = name == LATE_TREND or self.state("live").get("daily_loss_percent") is not None
                        if refresh:
                            await self.check_buying_power()
                            market, book = self.market_orderable(slug)
                            now = candidate["time"] = self.clock()
                        if name == LATE_TREND:
                            confidence = candidate["confidence"] = self.entry_confidence("live", market, book, side, now)
                            price = self.late_trend_quote(
                                market, book, side, session.max_spread, confidence=confidence, now=now,
                                starts_after=starts_after,
                            )
                        elif refresh:
                            price, exits = self.snipe_quote(market, book, side, session.max_spread, mode="live")
                        budget = self.funded_strategy_budget(session, market, book, name, side)
                        plan = None
                        if scale:
                            plan = self.hypervisor_plan(market, name, side, budget, price, mode="live")
                            budget = num(plan["budget"])
                        elif session.hypervisor_cap:
                            plan = self.hypervisor_allowance("live", market, side, "entry", budget, price,
                                                            reference=session.hypervisor_reference_balance,
                                                            require_full_size=name == LATE_TREND)
                            budget = num(plan["budget"])
                        order = self.draft_strategy_entry("live", slug, name, side, budget, price, exits, risk_plan=plan)
                        if name == LATE_TREND:
                            order["late_trend_percent"] = str(session.late_trend_percent)
                        order["decision"] = {
                            "time": candidate["time"], "book_time": book["time"],
                            "book_observed": book.get("observed"), "confidence": candidate.get("confidence"),
                            "budget": (order.get("loss_recovery") or order.get("late_trend_risk") or {}).get(
                                "budget", order.get("snipe_budget", str(budget))),
                            "session_budget": str(session.budget),
                            "start_after": starts_after, "fee_coefficient": str(FEE),
                            "max_spread": str(session.max_spread),
                        }
                        if session.expires is not None:
                            order["expiry"] = min(order["expiry"], int(session.expires))
                        self.validate_funded_entry(order, session)
                        await self.check_account(order, balance_checked=refresh)
                        if session.hypervisor_cap:
                            self.validate_funded_entry(order, session)
                        await self.preview_funded(order, manual=False)
                    order = await self.submit(order, session=session)
                    candidate["status"] = f"Funded {order['state']}"
                except VenueError as exc:
                    if exc.status in {401, 403}:
                        self.stop_funded_automation("Exchange denied automated account access")
                    candidate["status"] = f"Skipped · {exc}"
                except TimeoutError:
                    candidate["status"] = "Skipped · signed order checks timed out"
                except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
                    candidate["status"] = f"Skipped · {exc}"
                previous = self.funded_signals.get(scan, {})
                self.funded_signals[scan] = candidate
                if not checking_quote and (previous.get("slug"), previous.get("side"), previous.get("status")) != (
                        slug, side, candidate["status"]):
                    self.event("live", f"{key} {name} {side} · {candidate['status']}",
                               key=key, slug=slug, end=market["end"], session=session.id,
                               decision="skipped" if candidate["status"].startswith("Skipped") else "order")
                    self.ledger.save("live")
                if self.automation is not session or self.funded_entry_waiting():
                    return

    def volatility_bid(self, mode, position, market, book, limit):
        if not -1 <= self.clock() - book["time"] <= volatility.FRESH_SECONDS:
            raise TradeError("Waiting for a fresh executable bid")
        probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
        levels = self.paper_depth(probe, book) if mode == "paper" else levels_for(book, position["side"], "sell")
        available = [(px, size) for px, size in levels if px >= limit and size > 0]
        if not available or sum((size for _, size in available), D(0)) < num(market["minimum"]):
            raise TradeError("Insufficient executable bid depth at the sell limit")
        return available[0][0]

    def validate_volatility_exit(self, order, position, market, book):
        mode = order["mode"]
        if mode == "live":
            self.require_funded_volatility_armed()
        settings = self.volatility_settings[mode]
        reading = self.volatility_reading(mode, position)
        if (not settings.enabled or position["key"] not in (*MARKET_KEYS, *RETIRED_SHORT_KEYS) or order["kind"] != "immediate"
                or reading.count < settings.confirmation):
            raise TradeError("Volatility cash-out needs a current confirmed adverse spike")
        if any(previous is not order and previous["source"] == volatility.SOURCE and previous["slug"] == order["slug"]
               and previous["volatility"]["book_time"] >= book["time"]
               for previous in self.state(mode)["orders"].values()):
            raise TradeError("Waiting for a new book after the previous volatility cash-out")
        limit = num(order["limit"])
        bid = self.volatility_bid(mode, position, market, book, limit)
        if limit < bid - 2 * num(market["tick"]):
            raise TradeError("Volatility cash-out limit is more than two ticks below the executable bid")
        if mode == "live":
            now = self.clock()
            rug_test = position["source"] == LATE_TREND and position.get("late_trend_rug_test")
            competing, _ = self.primary_exit(mode, position, market, book, bid, now,
                                             self.late_trend_cash_out_ready(position, market, bid, now)
                                             if position["source"] == LATE_TREND else bid >= AUTO_CASH_OUT_PRICE,
                                             rug_test)
            if competing:
                raise TradeError(f"{competing} has priority")
        order["volatility"] = {"stamp": reading.stamp, "ratio": reading.ratio, "adverse_bps": reading.adverse_bps,
                               "count": reading.count, "bid": str(bid), "quantity": order["qty"],
                               "book_time": book["time"]}
        order["send_by"] = min(order["expiry"], book["time"] + volatility.FRESH_SECONDS,
                               book.get("observed", book["time"]) + volatility.FRESH_SECONDS,
                               reading.stamp + volatility.FRESH_SECONDS)
        if self.clock() >= order["send_by"]:
            raise TradeError("Volatility cash-out quote or reference signal expired")

    def cash_out_depth(self, mode, position, book, now, limit=AUTO_CASH_OUT_PRICE):
        if not -1 <= now - book["time"] <= 5:
            return D(0)
        if mode == "paper":
            probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
            bids = self.paper_depth(probe, book)
        else:
            bids = levels_for(book, position["side"], "sell")
        return sum((size for price, size in bids if price >= limit and size > 0), D(0))

    def late_trend_hold(self, position, market, now):
        threshold = {"BTC": D("150"), "ETH": D("6")}.get(market["asset"])
        if position["source"] != LATE_TREND or threshold is None:
            return False
        history = self.reference[market["asset"]]
        stamp = max(history, default=0)
        if not 0 <= now - stamp <= 5:
            return False
        try:
            distance = num(history[stamp]["close"]) - num(market["target"])
            return (distance * (1 if position["side"] == "UP" else -1) > threshold
                    and late_trend.confirms_direction(history, position["side"], now))
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return False

    def late_trend_cash_out_ready(self, position, market, bid, now):
        if position.get("late_trend_cash_out_triggered"):
            return True
        if bid >= AUTO_CASH_OUT_PRICE:
            return True
        armed = position.get("late_trend_cash_out_armed") or bid >= LATE_TREND_CASH_OUT_PRICE
        return bool(armed and (market["end"] - now <= LATE_TREND_CASH_OUT_CLOSE_BUFFER
                               or not self.late_trend_hold(position, market, now)))

    def slow_reversal_plan(self, mode, position, market, book, now):
        if position["source"] != LATE_TREND or not position.get("late_trend_slow_reversal"):
            return None
        history = self.reference[market["asset"]]
        deadline = min(book["time"] + 5, book.get("observed", book["time"]) + 5, max(history, default=0) + 2)
        if now - book["time"] > 5 or (mode == "live" and now >= deadline):
            return None
        probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
        bids = self.paper_depth(probe, book) if mode == "paper" else levels_for(book, position["side"], "sell")
        bid = next((px for px, size in bids if size > 0), None)
        if bid is None or not late_trend_slow_detected(market, position, history, now, bid):
            return None
        if position.get("late_trend_rug_test") and (
                "rug_cashout_at" in position or late_trend_rug_detected(market, position, history, now, bid)):
            return None
        limit = ceil_step(D(".20"), num(market["tick"]))
        remaining = floor_step(num(position["qty"]), num(market["step"]))
        depth = sum((size for px, size in bids if px >= limit), D(0))
        if remaining >= num(market["minimum"]) and depth >= remaining:
            return limit, remaining, deadline
        return None

    def late_trend_hedge_plan(self, position, market, book, mode="paper"):
        if (not position.get("late_trend_hedge") or position.get("late_trend_hedged")
            or position["source"] != LATE_TREND or market_key(market) not in {"BTC-15", "ETH-15"}
            or not hypervisor.supported(market)):
            return None
        sample = self.hypervisor_sample(market)
        direction = 1 if position["side"] == "UP" else -1
        if sample["issue"] or any(direction * sample[key] >= 0 for key in (
            "distance_bps", "index_bps_s", "contract_cents_s",
        )):
            return None
        probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
        levels = self.paper_depth(probe, book) if mode == "paper" else levels_for(book, position["side"], "sell")
        bids = [(price, size) for price, size in levels if size > 0]
        holding = num(position["qty"])
        if not bids or num(position["entry_gross"]) / holding - bids[0][0] < LATE_TREND_HEDGE_DROP:
            return None
        tick, step = num(market["tick"]), num(market["step"])
        floor = (LATE_TREND_HEDGE_FLOOR / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        limit = max(floor, bids[0][0] - 2 * tick)
        depth = sum((size for price, size in bids if price >= limit), D(0))
        quantity = floor_step(min(holding / 2, depth), step)
        if quantity >= num(market["minimum"]):
            return limit, quantity
        return None

    def primary_exit(self, mode, position, market, book, bid, now, cash_out, rug_test):
        high = max(bid, num(position["high"]))
        if high != num(position["high"]):
            position["high"] = str(high)
            self.ledger.save(mode)
        cash_out = cash_out and position["source"] != MANUAL_DESK
        exits = position["exits"]
        if position["source"] == SNIPE:
            exits = {rule: value for rule, value in exits.items() if rule != "take"}
        trigger = (LATE_TREND_CASH_OUT if position["source"] == LATE_TREND and bid < AUTO_CASH_OUT_PRICE
                   else AUTO_CASH_OUT) if cash_out else exit_trigger(exits, bid, high, position["end"] - now)
        if not trigger and position["source"] == SNIPE:
            plan = self.snipe_exit_plan(mode, position, market, book, now)
            if plan:
                return plan[0], plan[1]
        if "scalp_opened_at" in position:
            trigger = self.scalp_exit(position, book, bid, trigger)
        if (not trigger and position["source"] == "range_scalp"
                and now - position["scalp_opened_at"] >= RANGE_MAX_HOLD):
            trigger = "Max hold"
        if not trigger and rug_test and -1 <= now - book["time"] <= 5:
            if "rug_cashout_at" not in position and late_trend_rug_detected(
                market, position, self.reference[market["asset"]], now, bid,
            ):
                position["rug_cashout_at"] = now
                self.event(mode, f"{position['key']} {position['side']} · Rug cash-out triggered")
                self.ledger.save(mode)
            if "rug_cashout_at" in position:
                trigger = RUG_CASH_OUT
        return trigger, None

    def position_exits(self, position):
        exits = position["exits"]
        if position["source"] == SNIPE and exits.get("take") and not position.get("snipe_custom_exits"):
            market = self.markets.get(position["slug"])
            tick = num(market["tick"]) if market else CENT
            if num(exits["take"]) == ceil_step(D(".75"), tick):
                return {**exits, "take": str(ceil_step(SNIPE_TAKE_PRICE, tick))}
        return exits

    snipe_reversal_size = staticmethod(snipe_trim_size)

    def snipe_exit_deadline(self, order, market, book, now):
        mode, source = order["mode"], order["source"]
        position = self.state(mode)["positions"].get(order["slug"])
        quantity, limit = num(order["qty"]), num(order["limit"])
        if not position or position["side"] != order["side"] or quantity > num(position["qty"]):
            raise SnipeExitChanged("Snipe holding changed")
        plan = self.snipe_exit_plan(mode, position, market, book, now)
        if order["kind"] != "immediate" or not plan or plan[:2] != (source, limit):
            raise SnipeExitChanged("Snipe exit needs a fresh qualifying signal and executable bid at the sell limit")
        if source in SNIPE_TRIMS and quantity != self.snipe_reversal_size(position, market):
            raise SnipeExitChanged("Snipe reversal size changed")
        if source == SNIPE_CONTINUE and quantity != floor_step(num(position["qty"]), num(market["step"])):
            raise SnipeExitChanged("Snipe remaining size changed")
        if source == SNIPE_RECOVER and quantity != snipe_recovery_size(position, market, limit):
            raise SnipeExitChanged("Snipe cost recovery size changed")
        return min(order["expiry"], plan[2])

    def snipe_exit_plan(self, mode, position, market, book, now):
        if position["source"] != SNIPE or not -1 <= now - book["time"] < 5:
            return None
        probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
        bids = self.paper_depth(probe, book) if mode == "paper" else levels_for(book, position["side"], "sell")
        tick, minimum = num(market["tick"]), num(market["minimum"])
        deadline = min(book["time"], book.get("observed", book["time"])) + 5
        if now >= deadline:
            return None

        def executable(price):
            return sum(size for px, size in bids if px >= price) >= minimum

        target = self.position_exits(position).get("take")
        if target:
            limit = ceil_step(num(target), tick)
            if executable(limit):
                if (position.get("snipe_runner") and not position.get("snipe_custom_exits")
                        and limit == ceil_step(SNIPE_TAKE_PRICE, tick)
                        and (size := snipe_recovery_size(position, market, limit))
                        and sum(q for px, q in bids if px >= limit) >= size
                        and hypervisor.entry(self.hypervisor_sample(market), position["side"], "entry")[0]):
                    return SNIPE_RECOVER, limit, deadline
                return SNIPE_TAKE_PROFIT, limit, deadline
        first = position.get("snipe_first_exit")
        # The first fill anchors continued declines, but only a completed trim enables a retest.
        if first is not None and num(position.get("snipe_trim_left", "0")) == 0:
            qty, basis = num(position["qty"]), num(position["basis"])
            limit = ceil_step(basis / qty, tick)
            while limit < 1 and qty * limit - fee(qty, limit) < basis:
                limit += tick
            if limit < 1 and executable(limit):
                return SNIPE_RETEST, limit, deadline
        if not market.get("target"):
            return None
        history = self.reference[market["asset"]]
        latest = max(history, default=0)
        if not 0 <= int(now) - latest <= 1:
            return None
        deadline = min(deadline, latest + 2)
        bid = next((price for price, size in bids if size > 0), D(0))
        if first is not None:
            floor = ceil_step(SNIPE_REVERSAL_PRICE, tick)
            if (bid < num(first) and bid <= max(floor, num(first) - SNIPE_CONTINUATION_DROP)
                    and executable(floor)
                    and (late_trend_slow_detected(market, position, history, now, bid)
                         or late_trend_rug_detected(market, position, history, now, bid))):
                return SNIPE_CONTINUE, floor, deadline
            if not self.snipe_reversal_size(position, market):
                return None
        limit = ceil_step(SNIPE_FAST_PRICE, tick)
        if executable(limit) and late_trend_rug_detected(market, position, history, now, bid):
            return SNIPE_FAST_REVERSAL, limit, deadline
        midpoint = late_trend.side_probability(late_trend.market_midpoint(book), position["side"])
        limit = ceil_step(SNIPE_REVERSAL_PRICE, tick)
        if (midpoint is not None and midpoint < D(".50") and executable(limit)
                and latest - 9 >= position.get("opened_at", market["start"])
                and late_trend_slow_detected(market, position, history, now, bid)):
            return SNIPE_REVERSAL, limit, deadline
        return None

    async def try_volatility_exit(self, mode, position, reading, market, book, levels):
        slug, now = position["slug"], self.clock()
        active = self.active_orders(mode, slug)
        if active:
            status = "Awaiting reconciliation" if mode == "live" else "Blocked"
            self.update_volatility_status(mode, position, reading, status, "An order already owns this round")
            return True
        if now < max(self.last_exit.get((mode, slug), 0), self.volatility_next_attempt.get((mode, slug), 0)):
            if self.volatility_positions.get((mode, slug), {}).get("status") != "Triggered":
                self.update_volatility_status(mode, position, reading, "Blocked", "Waiting after an exit attempt")
            return True
        tick = num(market["tick"])
        limit = max(tick, levels[0][0] - 2 * tick)
        quantity = floor_step(num(position["qty"]), num(market["step"]))
        bid = None
        try:
            bid = self.volatility_bid(mode, position, market, book, limit)
            order = self.draft({"mode": mode, "slug": slug, "side": position["side"], "action": "sell",
                                "kind": "immediate", "limit": limit}, source=volatility.SOURCE)
        except (ValueError, ArithmeticError, TypeError, KeyError) as exc:
            self.update_volatility_status(mode, position, reading, "Blocked", str(exc), bid=bid, quantity=quantity)
            return False
        self.volatility_next_attempt[mode, slug] = now + 5
        self.update_volatility_status(mode, position, reading, "Triggered", "Executable bid available",
                                      bid=bid, quantity=quantity)
        try:
            if mode == "live":
                await self.check_account(order)
            await self.submit(order)
        except (ValueError, VenueError, ArithmeticError, TypeError, KeyError) as exc:
            self.update_volatility_status(mode, position, reading, "Blocked", str(exc), bid=bid, quantity=quantity)
            return True
        status = ("Awaiting reconciliation" if order["state"] in ACTIVE else
                  "Blocked" if order["state"] == "rejected" else "Triggered")
        outcome = f"{order['state'].capitalize()}, filled {order['filled']} of {order['qty']}"
        self.update_volatility_status(mode, position, reading, status, outcome,
                                      bid=num(order["volatility"]["bid"]), quantity=quantity)
        return True

    def position_settlement(self, mode, position, *, now, has_active_order):
        if now < position["end"]:
            return None
        if has_active_order:
            return {"status": "Awaiting order reconciliation", "detail": "An order for this round is still unresolved."}
        if mode == "live" and position.get("settlement_pending"):
            detail = ("Connect the funded account to verify settlement." if self.venue.signer is None
                      else position.get("settlement_issue", ResolutionCheck.UNAVAILABLE))
            return {"status": "Awaiting account reconciliation", "detail": detail}
        return {"status": "Awaiting settlement", "detail": "PolySniper15m is waiting to verify the exchange payout."}

    def retry_expired_positions(self, mode):
        now = self.clock()
        expired = [slug for slug, p in self.state(mode)["positions"].items() if now >= p["end"]]
        for slug in expired:
            self.settlement_attempts.pop((mode, slug), None)
        return len(expired)

    async def manage_position(self, mode, position):
        slug, now = position["slug"], self.clock()
        if now >= position["end"]:
            if self.active_orders(mode, slug) or now < self.settlement_attempts.get((mode, slug), 0):
                return
            self.settlement_attempts[mode, slug] = now + 20
            try:
                async with asyncio.timeout(3):
                    payout = await self.venue.settlement(slug)
            except (TimeoutError, VenueError, ValueError, ArithmeticError, TypeError, KeyError):
                return
            if payout is None:
                return
            quantity = num(position["qty"])
            held_payout = payout if position["side"] == "UP" else 1 - payout
            recovered_entry = False
            adjustment = None
            if mode == "live":
                check = ResolutionCheck.UNAVAILABLE
                if self.venue.signer is not None:
                    turnover = {"BID": D(0), "ASK": D(0)}
                    market_orders = []
                    for order in self.state(mode)["orders"].values():
                        if order["slug"] == slug:
                            market_orders.append(order)
                            filled = num(order["filled"])
                            turnover[yes_side(order)] += filled
                            if filled and order["action"] == "buy" and order.get("recovered"):
                                recovered_entry = True
                    try:
                        async with asyncio.timeout(3):
                            check = await self.venue.check_resolution(
                                slug, quantity if position["side"] == "UP" else -quantity,
                                turnover["BID"], turnover["ASK"], held_payout, recovered_entry=recovered_entry,
                            )
                            if (check in (ResolutionCheck.MISSING, ResolutionCheck.POSITION_MISMATCH)
                                    and all(o.get("venue_id") for o in market_orders if num(o["filled"]))):
                                adjustment = await self.venue.reconcile_outside(
                                    position, market_orders, held_payout, check)
                                if adjustment:
                                    check = ResolutionCheck.CONFIRMED
                    except (TimeoutError, VenueError, ValueError, ArithmeticError, TypeError, KeyError, AttributeError):
                        check = ResolutionCheck.UNAVAILABLE
                if check != ResolutionCheck.CONFIRMED:
                    self.settlement_attempts[mode, slug] = now + 120
                    pending = position.get("settlement_pending", False)
                    if not pending:
                        self.event(mode, f"{position['key']} settlement awaiting account reconciliation",
                                   key=position["key"], slug=slug)
                    if not pending or position.get("settlement_issue") != check:
                        position["settlement_pending"] = True
                        position["settlement_issue"] = check.value
                        self.ledger.save(mode)
                    return
            settlement_time = {"closed_at": position["end"]} if recovered_entry else {}
            if adjustment:
                reduced, gross, fees, execution_ids = adjustment
                if reduced:
                    self.dispose(mode, slug, reduced, gross, fees, "External sale")
                    quantity -= reduced
                self.event(mode, f"{position['key']} reconciled signed outside trades · {reduced} sold",
                           key=position["key"], slug=slug)
            if quantity:
                self.dispose(mode, slug, quantity, quantity * held_payout, D(0), "Settlement", **settlement_time)
            if adjustment:
                self.state(mode)["blotter"][-1]["outside_execution_ids"] = execution_ids
            self.ledger.save(mode)
            self.record("settlement", {"slug": slug, "payout": payout})
            return
        if (mode == "paper" and position["source"] == HOURLY_LATE_TREND
                and await self.manage_hourly_cash_out(position)):
            return
        rug_test = position["source"] == LATE_TREND and position.get("late_trend_rug_test")
        slow_test = position["source"] == LATE_TREND and position.get("late_trend_slow_reversal")
        hedge_test = position.get("late_trend_hedge") and not position.get("late_trend_hedged")
        reading = None
        settings = self.volatility_settings[mode]
        if settings.enabled and position["source"] != MANUAL_DESK and position["key"] in (*MARKET_KEYS, *RETIRED_SHORT_KEYS):
            sample = self.volatility_reading(mode, position)
            if sample.count >= settings.confirmation:
                reading = sample
            else:
                self.update_volatility_status(mode, position, sample, "Monitoring", sample.reason)
        if mode == "live" and self.venue.signer is None:
            if reading:
                self.update_volatility_status(mode, position, reading, "Blocked", "Funded account is disconnected")
            return
        order = None
        try:
            market, book = self.market_orderable(slug)
            if mode == "paper" and position["source"] == LATE_TREND:
                probe = {"slug": slug, "side": position["side"], "action": "sell"}
                levels = [(px, size) for px, size in self.paper_depth(probe, book) if size > 0]
            else:
                levels = levels_for(book, position["side"], "sell")
            if not levels:
                if reading:
                    self.update_volatility_status(mode, position, reading, "Blocked", "No bid on the held side")
                return
            bid = levels[0][0]
            if position["source"] == LATE_TREND:
                cash_out = False
                if self.cash_out_depth(mode, position, book, now, bid) > 0:
                    changed = False
                    if bid >= LATE_TREND_CASH_OUT_PRICE and not position.get("late_trend_cash_out_armed"):
                        position["late_trend_cash_out_armed"] = True
                        changed = True
                    cash_out = self.late_trend_cash_out_ready(position, market, bid, now)
                    if cash_out and not position.get("late_trend_cash_out_triggered"):
                        position["late_trend_cash_out_triggered"] = True
                        changed = True
                    if changed:
                        self.ledger.save(mode)
            else:
                cash_out = bid >= AUTO_CASH_OUT_PRICE and self.cash_out_depth(mode, position, book, now) > 0
            risk_stop = None
            if mode == "paper" and position.get("hypervisor") and self.state(mode).get("hypervisor_enabled"):
                average = num(position["entry_gross"]) / num(position["qty"])
                available = levels if rug_test else self.paper_depth({"slug": slug, "action": "sell", "side": position["side"]}, book)
                risk_bid = next((px for px, depth in available if depth > 0), None)
                if risk_bid is not None:
                    risk_stop = hypervisor.stop_reason(self.hypervisor_sample(market), position["side"], risk_bid, average)
            use_knn = self.paper_knn_enabled if mode == "paper" else bool(
                self.automation and self.automation.knn_margin is not None
                and position.get("knn_session") == self.automation.id)
            if (not risk_stop and not cash_out and not position["exits"] and not rug_test and not slow_test
                and position["source"] != SNIPE and not hedge_test and not reading
                and not use_knn):
                return
            trigger, snipe_limit = self.primary_exit(mode, position, market, book, bid, now, cash_out, rug_test)
            if risk_stop and not trigger:
                trigger = hypervisor.STOP
            if reading:
                if trigger:
                    self.update_volatility_status(mode, position, reading, "Blocked", f"{trigger} has priority")
                elif await self.try_volatility_exit(mode, position, reading, market, book, levels):
                    return
            slow = self.slow_reversal_plan(mode, position, market, book, now) if slow_test and not trigger else None
            if slow:
                trigger = SLOW_REVERSAL_EXIT
            knn_limit = None
            if (not trigger and position["source"] != MANUAL_DESK and use_knn and position["key"] in (*MARKET_KEYS, *RETIRED_MARKET_KEYS)
                    and 0 <= now - book["time"] <= 5 and not self.active_orders(mode, slug)):
                knn_limit = self.knn_exit_limit(position, market, book, now, mode)
                if knn_limit is not None:
                    trigger = knn_exit.SOURCE
            hedge = self.late_trend_hedge_plan(position, market, book, mode) if hedge_test and not trigger else None
            if hedge:
                trigger = LATE_TREND_HEDGE
            if not trigger:
                return
            if trigger == RUG_CASH_OUT and "rug_order_id" in position:
                previous = self.state(mode)["orders"][position["rug_order_id"]]
                if book["time"] <= previous["trigger_book_time"]:
                    return
            slow_retry = False
            if slow and "slow_retry_id" in position:
                previous = self.state(mode)["orders"][position["slow_retry_id"]]
                if now < previous["submitted_at"] + 5:
                    if (now < previous["submitted_at"] + 1 or book["time"] <= previous["trigger_book_time"]
                            or self.active_orders(mode, slug)):
                        return
                    slow_retry = True
            if trigger in {AUTO_CASH_OUT, LATE_TREND_CASH_OUT} and "partial_cash_out_id" in position:
                previous = self.state(mode)["orders"][position["partial_cash_out_id"]]
                if (previous["state"] not in {"expired", "canceled"} or now < previous["submitted_at"] + 1
                        or book["time"] <= previous["trigger_book_time"]):
                    return
            elif not slow_retry and now < self.last_exit.get((mode, slug), 0) and trigger != RUG_CASH_OUT:
                return
            # A failed check or a second miss restores normal backoff.
            position.pop("slow_retry_id", None)
            position.pop("partial_cash_out_id", None)
            self.last_exit[mode, slug] = now + 5
            active = self.active_orders(mode, slug)
            if active:
                for order in active:
                    # The funded maintenance loop owns retries for pending entry cancellations.
                    if mode == "live" and order["action"] == "buy" and order.get("cancel_pending"):
                        continue
                    if order["kind"] == "limit" and order["state"] != "uncertain":
                        await self.cancel(mode, order["id"])
                return
            draft = {
                "mode": mode, "slug": slug, "side": position["side"], "action": "sell", "kind": "immediate",
            }
            if trigger == hypervisor.STOP:
                draft["limit"] = str(risk_bid)
            if knn_limit is not None:
                draft["limit"] = str(knn_limit)
            if hedge:
                draft["limit"] = str(hedge[0])
            if slow:
                draft["limit"] = str(slow[0])
            if trigger == AUTO_CASH_OUT:
                tick = num(market["tick"])
                draft["limit"] = str((AUTO_CASH_OUT_PRICE / tick).to_integral_value(rounding=ROUND_CEILING) * tick)
            elif trigger == LATE_TREND_CASH_OUT:
                tick = num(market["tick"])
                draft["limit"] = str(max(tick, bid - 2 * tick))
            elif trigger == RUG_CASH_OUT:
                tick = num(market["tick"])
                draft["limit"] = max(tick, bid - 2 * tick)
            elif snipe_limit is not None:
                draft["limit"] = snipe_limit
            elif trigger == "Take profit" and ("scalp_opened_at" in position or position["source"] == MANUAL_DESK):
                draft["limit"] = position["exits"]["take"]
            sell_qty = hedge[1] if hedge else slow[1] if slow else None
            if trigger in SNIPE_TRIMS:
                sell_qty = self.snipe_reversal_size(position, market)
            elif trigger == SNIPE_RECOVER:
                sell_qty = snipe_recovery_size(position, market, snipe_limit)
            order = self.draft(draft, source=trigger, sell_quantity=sell_qty)
            if slow_retry:
                order["slow_retry"] = True
            if trigger == hypervisor.STOP:
                order.update(trigger=trigger, trigger_bid=risk_bid, hypervisor_reason=risk_stop)
            if position["source"] == HOURLY_LATE_TREND:
                order.update(trigger=trigger, trigger_bid=bid)
            if mode == "live":
                async with asyncio.timeout(3 if snipe_limit is not None else None):
                    await self.check_account(order)
            await self.submit(order)
        except (TimeoutError, TradeError, VenueError, ArithmeticError, TypeError, KeyError) as exc:
            # Check expiry before logging the failure, which can itself take a journal write.
            expired_before_send = (isinstance(exc, ExitSignalChanged) and order is not None
                                   and order["state"] == "draft" and self.clock() >= order["send_by"])
            if reading:
                self.update_volatility_status(mode, position, reading, "Blocked", str(exc))
            if self.clock() < self.last_exit.get((mode, slug), 0):
                message = f"Exit waiting for {position['key']}: {exc}"
                if not self.state(mode)["events"] or self.state(mode)["events"][-1]["message"] != message:
                    self.event(mode, message)
                    self.ledger.save(mode)
        else:
            expired_before_send = order.get("dispatch_block") == "deadline"
        if expired_before_send and mode == "live" and (
                order["source"] in SNIPE_REVERSAL_EXITS or order["source"] == SLOW_REVERSAL_EXIT):
            # Wait out the old signal and allow at most one new attempt per second.
            # The next pass must draft a new sale and verify the account again.
            self.last_exit[mode, slug] = max(order["created"] + 1, order["send_by"])

    def knn_exit_limit(self, position, market, book, now, mode="paper"):
        side = position["side"]
        sample = knn_exit.features(self.reference[market["asset"]], market, now)
        if sample is None:
            return
        order = {"slug": market["slug"], "action": "sell", "side": side, "limit": market["tick"]}
        quantity = num(position["qty"])
        levels = self.paper_depth(order, book) if mode == "paper" else levels_for(book, side, "sell")
        chunks = self.cross(order, levels, quantity)
        if not chunks or sum(q for q, _ in chunks) != quantity:
            return
        net = sum(q * price for q, price in chunks) - fee_total(chunks)
        minute, vector = sample
        model = self.knn if mode == "paper" else self.live_knn
        if model.observe(market, side, minute, vector, float(net / quantity), now) and net > num(position["basis"]):
            return chunks[-1][1]

    def scalp_exit(self, position, book, bid, trigger):
        if trigger != "Stop loss":
            position.pop("scalp_adverse", None)
            return trigger
        stop, stamp = num(position["exits"]["stop"]), book["time"]
        if bid <= stop - SCALP_HARD_STOP_GAP:
            return trigger
        adverse = position.get("scalp_adverse")
        if not adverse or stamp - adverse["last"] > 5:
            adverse = position["scalp_adverse"] = {"first": stamp, "last": stamp}
        adverse["last"] = max(adverse["last"], stamp)
        if (stamp - adverse["first"] >= SCALP_STOP_CONFIRM and
            stamp - position["scalp_opened_at"] >= SCALP_STOP_GRACE):
            return trigger
        return exit_trigger({k: v for k, v in position["exits"].items() if k != "stop"},
                            bid, num(position["high"]), position["end"] - self.clock())

    async def manage_hourly_cash_out(self, position):
        slug, side = position["slug"], position["side"]
        triggered = "hourly_cash_out_bid" in position
        try:
            market, book = self.market_orderable(slug)
        except TradeError:
            return triggered
        if self.clock() - book["time"] > 5:
            return triggered
        probe = {"slug": slug, "side": side, "action": "sell"}
        bids = [(px, size) for px, size in self.paper_depth(probe, book) if size > 0]
        if not bids or (not triggered and bids[0][0] > HOURLY_EXIT_BID):
            return triggered
        if not triggered:
            position["hourly_cash_out_bid"] = str(bids[0][0])
            self.ledger.save("paper")
        active = self.active_orders("paper", slug)
        for order in active:
            if order["kind"] == "limit" and order["state"] in {"working", "partial"}:
                await self.cancel("paper", order["id"])
        if self.active_orders("paper", slug):
            return True
        # Scope retries to the held side for journals with an older opposite-side entry.
        prior = [o for o in self.state("paper")["orders"].values()
                 if o["slug"] == slug and o["side"] == side and o["source"] == HOURLY_CASH_OUT]
        if prior and book["time"] <= prior[-1]["trigger_book_time"]:
            return True
        quantity = num(position["qty"])
        remaining = quantity
        limit = bids[-1][0]
        for price, depth in bids:
            limit = price
            remaining -= depth
            if remaining <= 0:
                break
        if quantity < num(market["minimum"]) or quantity % num(market["step"]):
            return True
        try:
            order = self.draft({"mode": "paper", **probe, "kind": "immediate", "limit": limit},
                               source=HOURLY_CASH_OUT, sell_quantity=quantity)
            order.update(trigger=HOURLY_CASH_OUT if not prior else "1h Late Trend 45¢ cash-out retry",
                         trigger_book_time=book["time"], trigger_bid=bids[0][0] if prior else position["hourly_cash_out_bid"])
            await self.submit(order)
        except TradeError:
            # If the quote expired while drafting, recheck on the next tick.
            pass
        return True

    async def evaluate(self, slug):
        if self.upgrade_pending:
            return
        try:
            market, book = self.market_orderable(slug)
        except TradeError:
            return
        if market_key(market) not in MARKET_KEYS:
            return
        starts_after = self.late_trend_start_after("paper", market)
        signals = strategy_signals(market, self.reference[market["asset"]], self.midpoints[slug], self.clock(),
                                   range_midpoints=self.range_midpoints[slug], late_trend_start_after=starts_after)
        signals[SNIPE], snipe_confidence = self.sample_snipe_confidence(slug)
        for name in PAPER_SCAN_ORDER:
            side = signals.get(name)
            key = market_key(market)
            if name == LATE_TREND and self.late_trend_comparison_market and key != self.late_trend_comparison_market:
                continue
            ident = (slug, name)
            previous = self.signals.get((key, name))
            if side is None:
                if previous and previous["slug"] == slug and (
                    previous["status"].startswith(("Candidate", "Skipped", "Waiting"))
                ):
                    previous["status"] = "Signal cooled"
                    previous.pop("maker_bid", None)
                    previous.pop("confidence", None)
                    previous.pop("late_trend_sizing", None)
                continue
            candidate = {"slug": slug, "side": side, "name": name, "key": key, "time": self.clock(), "status": "Candidate"}
            if name == SNIPE:
                candidate["confidence"] = snipe_confidence
            if scheduled_strategy(self.state("paper").get("schedule"), self.clock()) not in (None, name):
                candidate["status"] = "Outside schedule"
                self.signals[key, name] = candidate
                continue
            if not self.running[name] and name != LATE_TREND:
                self.signals[key, name] = candidate
                continue
            scale_test = self.paper_snipe_scale(name)
            managed = scale_test or (self.state("paper").get("hypervisor_enabled", False) and hypervisor.supported(market))
            checking_quote = name == SNIPE
            if ident in self.signal_keys and not managed:
                continue
            try:
                if name == LATE_TREND:
                    now = self.clock()
                    confidence = candidate["confidence"] = self.entry_confidence("paper", market, book, side, now)
                    price = self.late_trend_quote(market, book, side, self.spread, confidence=confidence,
                                                  now=now, starts_after=starts_after, mode="paper")
                    threshold = late_trend_threshold(market["end"] - now)
                    sizing = self.paper_late_trend_sizing(confidence, threshold)
                    if sizing["enabled"]:
                        candidate["late_trend_sizing"] = sizing
                    exits = {}
                    if not self.running[name]:
                        self.signals[key, name] = candidate
                        continue
                if not managed:
                    orders = [o for o in self.state("paper")["orders"].values()
                              if o["slug"] == slug and o["source"] in STRATEGIES]
                    if orders and not (name == SNIPE and retry_snipe_entry(orders, book)):
                        if name == SNIPE and len(orders) == 1 and orders[0]["source"] == SNIPE and unfilled_ioc(orders[0]):
                            raise TradeError("Waiting for a new quote to retry the unfilled Snipe entry")
                        raise TradeError("A strategy already entered this round")
                if name == SNIPE:
                    price, exits = self.snipe_quote(market, book, side, self.spread, mode="paper")
                    checking_quote = False
                elif name != LATE_TREND:
                    price, exits = self.strategy_quote(market, book, side, self.spread, strategy=name)
                if name == LATE_TREND and self.late_trend_eligible is not None:
                    self.late_trend_eligible.add(slug)
                if name == "scalp" and self.paper_scalp_guard:
                    tick = num(market["tick"])
                    target = num(exits["take"])
                    stress_exit = max(tick, num(exits["stop"]) - SCALP_HARD_STOP_GAP - tick)
                    net_reward = target - price - FEE * target * (1 - target)
                    stressed_loss = price - stress_exit + FEE * stress_exit * (1 - stress_exit)
                    if net_reward < stressed_loss:
                        raise TradeError("Net target gain is smaller than the stressed stop loss")
                if name == LATE_TREND:
                    budget = sizing["budget"]
                    if sizing["enabled"] and estimate_size(budget, price, num(market["step"])) < num(market["minimum"]):
                        raise TradeError("Dynamic paper size is below the market minimum")
                elif scale_test:
                    budget = min(SNIPE_TEST_BUDGET, self.per_buy_limit("paper")) * D("1.5")
                elif name == SNIPE and self.state("paper").get("snipe_runner"):
                    budget = min(SNIPE_TEST_BUDGET, self.per_buy_limit("paper"))
                else:
                    budget = min(D(3), self.per_buy_limit("paper"))
                if name != LATE_TREND:
                    budget = self.off_hours("paper").budget(budget, self.clock())
                plan = self.hypervisor_plan(market, name, side, budget, price) if managed else None
                if plan:
                    budget = num(plan["budget"])
                order = self.draft_strategy_entry("paper", slug, name, side, budget, price, exits, risk_plan=plan)
                if name == LATE_TREND:
                    order["late_trend_sizing"] = sizing
                    # A fixed-dollar replay has no percentage to attribute to its fills.
                    if "percent" in sizing:
                        order["late_trend_percent"] = sizing["percent"]
                    if self.paper_eth15_entry_guard and key == "ETH-15":
                        entry_reserve = reserve(num(order["qty"]), num(order["limit"]))
                        if entry_reserve > ETH_15_PAPER_ENTRY_CAP:
                            candidate.update(limit=order["limit"], quantity=order["qty"], entry_reserve=entry_reserve)
                            raise TradeError(f"ETH-15 paper entry reserve exceeds ${ETH_15_PAPER_ENTRY_CAP:.2f}")
                await self.submit(order)
                if name != SNIPE or not unfilled_ioc(order):
                    self.signal_keys.add(ident)
                candidate["status"] = f"Paper {order['state']}"
                if scale_test and plan["stage"] == "scale":
                    candidate["status"] = f"Paper scale-in {order['state']}"
            except EntryPriceOutsideBand as exc:
                candidate.update(status=str(exc), maker_bid=str(exc.price))
            except TradeError as exc:
                candidate["status"] = f"Skipped · {exc}"
            self.signals[key, name] = candidate
            if checking_quote:
                continue
            if self.running[name] and (not previous or (previous["slug"], previous["side"], previous["status"])
                                       != (slug, side, candidate["status"])):
                self.event("paper", f"{key} {name} {side} · {candidate['status']}")
                self.ledger.save("paper")
        self.signal_keys = {k for k in self.signal_keys if k[0] in self.active.values()}


def paper_liquidity_key(order, price):
    # Opposing outcome actions consume the same underlying YES side.
    yes_price = price if order["side"] == "UP" else 1 - price
    return f"{yes_side(order)}:{yes_price.normalize()}"


def fee_total(chunks):
    gross_fees = sum((FEE * q * px * (1 - px) for q, px in chunks), D(0))
    rounded = sum((fee(q, px) for q, px in chunks), D(0))
    return min(rounded, gross_fees.quantize(CENT, rounding=ROUND_HALF_EVEN))


def exit_trigger(exits, bid, high, seconds_left):
    if exits.get("stop") and bid <= num(exits["stop"]):
        return "Stop loss"
    if exits.get("trail") and high - bid >= num(exits["trail"]):
        return "Trailing stop"
    if exits.get("take") and bid >= num(exits["take"]):
        return "Take profit"
    if exits.get("timed") and seconds_left <= exits["timed"]:
        return "Timed exit"
    return None


def range_prices(midpoints, now, side):
    return [price if side == "UP" else 1 - price
            for stamp, price in midpoints if now - RANGE_LOOKBACK <= stamp <= now + 1]


def reference_window(history, end, seconds=RANGE_LOOKBACK):
    try:
        return [history[t]["close"] for t in range(end - seconds, end + 1)]
    except KeyError:
        return []


def late_trend_slow_detected(market, position, history, now, bid):
    if market["asset"] not in {"BTC", "ETH"} or market["end"] - market["start"] != 900:
        return False
    if num(position["entry_gross"]) / num(position["qty"]) - bid < RUG_BID_DROP:
        return False
    end = max(history, default=0)
    if not 0 <= int(now) - end <= 1 or end - 9 < market["start"]:
        return False
    direction = 1 if position["side"] == "UP" else -1
    try:
        return all(direction * (history[t]["close"] - float(market["target"])) < 0
                   for t in range(end - 9, end + 1))
    except (KeyError, TypeError):
        return False


def late_trend_rug_detected(market, position, history, now, bid):
    entry = num(position["entry_gross"]) / num(position["qty"])
    if entry - bid < RUG_BID_DROP:
        return False
    end = max(history, default=0)
    if not -1 <= now - end <= 5:
        return False
    prices = reference_window(history, end)
    if not prices or end - RANGE_LOOKBACK < market["start"]:
        return False
    strike = float(market["target"])
    direction = 1 if position["side"] == "UP" else -1
    if any(direction * (price - strike) >= 0 for price in prices[-RUG_CONFIRM:]):
        return False
    baseline = prices[:-RUG_LOOKBACK]
    noise = median(abs(b - a) for a, b in pairwise(baseline))
    adverse_move = direction * (prices[-RUG_LOOKBACK - 1] - prices[-1])
    return adverse_move >= max(RUG_MIN_INDEX_MOVE * strike, RUG_NOISE_MULTIPLE * noise)


def reference_regime(prices):
    change = prices[-1] - prices[0]
    movement = sum(abs(b - a) for a, b in pairwise(prices))
    efficiency = min(1.0, abs(change) / movement) if movement else 0.0
    if efficiency <= .25:
        regime = "RANGE"
    elif efficiency >= .55:
        regime = "UPWARD TREND" if change > 0 else "DOWNWARD TREND"
    else:
        regime = "TRANSITION"
    return {"regime": regime, "efficiency": efficiency}


def range_signal(market, history, midpoints, now, end):
    stamps = [stamp for stamp, _ in midpoints if now - RANGE_LOOKBACK <= stamp <= now + 1]
    if (len(stamps) < 8 or stamps[-1] - stamps[0] < 12 or now - stamps[-3] > 7 or now - stamps[-1] > 5
        or stamps[-1] - stamps[-3] < 1.5 or end - RANGE_LOOKBACK < market["start"]):
        return None
    prices = reference_window(history, end)
    if not prices or reference_regime(prices)["regime"] != "RANGE":
        return None
    low, high, strike = min(prices), max(prices), float(market["target"])
    width = high - low
    if not low < strike < high or abs(prices[-1] - strike) > width / 2:
        return None
    recent_move = prices[-1] - prices[-4]
    for side, direction in (("UP", 1), ("DOWN", -1)):
        quotes = range_prices(midpoints, now, side)
        trough, turn, current = quotes[-3:]
        if (trough < turn <= current and current - trough >= D(".015")
            and trough <= min(quotes) + D(".02") and current < median(quotes[:-3])
            and recent_move * direction >= -0.10 * width):
            return side
    return None


def late_trend_signal(market, history, now, end, *, starts_after=DEFAULT_LATE_TREND_START):
    # The forecast and momentum check cannot use a future-dated reference close.
    if not 0 <= now - end <= 5 or not late_trend_window_open(market, now, starts_after=starts_after):
        return None
    return aligned_late_trend(market, history, end)


def aligned_late_trend(market, history, end):
    prices = reference_window(history, end)
    if not prices or end - RANGE_LOOKBACK < market["start"] or market.get("target") is None:
        return None
    trend = reference_regime(prices)
    strike = float(market["target"])
    if trend["regime"] == "UPWARD TREND" and prices[-1] > strike:
        return "UP"
    if trend["regime"] == "DOWNWARD TREND" and prices[-1] < strike:
        return "DOWN"
    return None


def strategy_signals(market, history, midpoints, now, *, range_midpoints=(), late_trend_start_after=DEFAULT_LATE_TREND_START):
    if not history or market.get("target") is None:
        return {}
    end = max(history)
    if not -1 <= now - end <= 5:
        return {}
    result = {}
    if side := late_trend_signal(market, history, now, end, starts_after=late_trend_start_after):
        result[LATE_TREND] = side
    if not midpoints:
        return result
    try:
        recent = [history[t]["close"] for t in range(end - 15, end + 1)]
    except KeyError:
        return result
    price = recent[-1]
    target = float(market["target"])
    noise = max(target * 0.00001, sum(abs(b - a) for a, b in pairwise(recent)) / 15)
    recent_books = [float(v) for t, v in midpoints if now - 7 <= t <= now + 1][-3:]
    fast, slow = price - recent[-6], price - recent[0]
    if len(recent_books) == 3 and abs(fast) >= 3 * noise and abs(slow) >= 5 * noise:
        trend = 1 if fast > 0 else -1
        if (slow * trend > 0 and all((b - a) * trend >= 0 for a, b in pairwise(recent_books))
                and (recent_books[-1] - recent_books[0]) * trend >= 0.005):
            result["scalp"] = "UP" if trend > 0 else "DOWN"
    if "scalp" not in result and (side := range_signal(market, history, range_midpoints, now, end)):
        result["range_scalp"] = side
    return result
