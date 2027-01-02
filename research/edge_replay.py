"""Replay strategies against receipt-ordered market data with delayed execution."""
import gzip
import heapq
import json
import math
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, closing
from dataclasses import InitVar, asdict, dataclass, field
from datetime import datetime, time
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo

from research import mini_llm
from research.score_funded_guard import drawdown, lower_bound
from terminal import knn_exit, late_trend
from terminal.engine import (
    ACTIVE,
    DEFAULT_STRATEGY_SPREAD,
    LATE_TREND,
    LATE_TREND_CLOSE_BUFFER,
    LATE_TREND_RISK_FRACTION,
    RANGE_LOOKBACK,
    REPLAY_PAPER_SETTINGS,
    SNIPE,
    SNIPE_CLOSE_BUFFER,
    SNIPE_ENTRY_DELAY,
    SNIPE_FAST_PRICE,
    SNIPE_RANGE_SECONDS,
    SNIPE_TEST_BUDGET,
    SNIPE_REVERSAL_PRICE,
    SNIPE_SCALE_LOSS_LIMIT,
    SNIPE_SCALE_SPREAD,
    D,
    Engine,
    Ledger,
    TradeError,
    ceil_step,
    et_date,
    fee_total,
    floor_step,
    jsonify,
    late_trend_window_open,
    paper_liquidity_key,
    quote_age,
    reference_window,
    reserve,
    usable_book,
)
from terminal.trade_context import LATE_TREND_LIMIT_SPLIT, round_payoffs
from terminal.venue import levels_for, num

ARMS = ("baseline", "risk", "liquidity", "spot", "combined")
RISK_ARMS = ("baseline", "fixed_cap", "risk_cap")
NARROW_ARMS = ("narrow", "narrow_fixed_cap", "narrow_risk_cap")
CAP_STUDIES = {"late-trend-risk-cap", "late-trend-price-size", "late-trend-loss-pause"}
PROFILES = {
    "late-trend": ARMS,
    "late-trend-edge": ("baseline", "fee_edge"),
    "late-trend-markets": ("baseline", "btc_only"),
    "late-trend-offer-band": ("baseline", "offer_band"),
    "late-trend-hypervisor": ("baseline", "cap_only"),
    "late-trend-loss-pause": ("baseline", "loss_pause"),
    "late-trend-risk-cap": RISK_ARMS,
    "late-trend-price-size": RISK_ARMS + NARROW_ARMS,
    mini_llm.STUDY: ("baseline", "contract_momentum", "smollm"),
    "snipe": ("baseline", "no_target", "settlement_only"),
    "snipe-reversal": ("baseline", "full_reversal"),
    "snipe-runner": ("baseline", "runner"),
    "snipe-scale": ("baseline", "larger_entry", "scale_in"),
    "snipe-recovery": ("baseline", "fixed_stop", "recovery"),
    "snipe-range": ("baseline", "range_filter"),
    "snipe-chop": ("baseline", "trend_filter"),
    "snipe-edge": ("baseline", "fee_edge"),
    "snipe-hypervisor": ("baseline", "hypervisor_stop"),
    "schedule": ("baseline", LATE_TREND, SNIPE),
}
DAILY_SCHEDULE = {LATE_TREND: "08:15", SNIPE: "16:30"}
SCENARIOS = {"ordinary": (1, D(1)), "stress": (3, D(".5"))}
ARRIVAL_WAIT = 5
START_CASH = D(100)


@dataclass(frozen=True)
class Limits:
    market: Decimal
    combined: Decimal
    session: Decimal
    spread: Decimal = D(".03")
    depth_multiple: Decimal = D(2)
    spot_return: Decimal = D(".0002")


@dataclass(frozen=True)
class Profile:
    name: str = "late-trend"
    budget: Decimal = D(3)
    spread: Decimal = DEFAULT_STRATEGY_SPREAD
    late_start: int = REPLAY_PAPER_SETTINGS["late_trend_start_after"]
    rug: bool = False
    slow: bool = False
    smollm_model: InitVar[Path | None] = None
    smollm: dict | None = field(init=False, default=None)

    def __post_init__(self, smollm_model):
        if self.name == mini_llm.STUDY:
            object.__setattr__(self, "smollm", mini_llm.policy(smollm_model))
        elif smollm_model is not None:
            raise ValueError(f"--smollm-model requires --study {mini_llm.STUDY}")

    def settings(self):
        return {k: v for k, v in asdict(self).items() if v is not None}

    @property
    def strategies(self):
        if self.name == "schedule":
            return LATE_TREND, SNIPE
        return (SNIPE,) if self.name.startswith("snipe") else (LATE_TREND,)

    def window(self, strategy):
        if strategy == SNIPE:
            return SNIPE_ENTRY_DELAY, 900 - SNIPE_CLOSE_BUFFER
        return self.late_start, 900 - LATE_TREND_CLOSE_BUFFER


def frames(path):
    """Accept unversioned Roundline recordings and dated ETH-15 audit ticks."""
    last = -math.inf
    reader = gzip.open(path, "rt", encoding="utf-8") if path.suffix == ".gz" else path.open(encoding="utf-8")
    with reader as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                legacy = "kind" not in row
                receipt = float(row["time"] if legacy else row["received"])
                if not math.isfinite(receipt) or receipt < last or row.get("version", 1) != 1:
                    raise ValueError("Invalid receipt order or schema version")
                last = receipt
                if not legacy:
                    yield receipt, row["kind"], row["data"]
                    continue
                if row.get("market"):
                    yield receipt, "market", row["market"]
                for point in row["reference"]:
                    yield receipt, "reference", {"asset": "ETH", **point}
                if row.get("book"):
                    yield receipt, "book", row["book"]
                for slug, payout in row["settlements"].items():
                    yield receipt, "settlement", dict(slug=slug, payout=payout)
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{path}:{index}: invalid capture: {exc}") from exc


def depth_ready(book, now):
    return bool(usable_book(book, now) and book["bid"] and book["ask"]
                and 0 <= quote_age(book, now) <= 5 and 0 <= now - book["time"] <= 5)


class Events:
    def __init__(self, stream, run):
        self.stream = stream
        self.run = run
        self.count = 0

    def write(self, kind, now, **data):
        self.count += 1
        row = dict(version=1, event_id=f"{self.run}:{self.count}", run_id=self.run,
                   time=now, kind=kind, **data)
        self.stream.write(jsonify(row) + "\n")


class ReplayVenue:
    signer = None

    def __init__(self, payouts):
        self.payouts = payouts

    async def settlement(self, slug):
        return self.payouts.get(slug)


class ReplayLedger(Ledger):
    def save(self, mode):
        # The engine reads the in-memory journal. The audit stream records the replay results.
        pass


class StudyEngine(Engine):
    def __init__(self, clock, payouts, spot, log, partition, scenario, arm, limits, profile=Profile()):
        super().__init__(ReplayLedger(":memory:", paper_defaults=REPLAY_PAPER_SETTINGS), ReplayVenue(payouts), clock=clock,
                         late_trend_journal=False)
        self.profile = profile
        strategies = (arm,) if profile.name == "schedule" and arm != "baseline" else profile.strategies
        self.running.update(dict.fromkeys(strategies, True))
        if profile.name != "late-trend":
            self.spread = profile.spread
            self.state("paper").update(late_trend_start_after=profile.late_start, late_trend_rug_test=profile.rug,
                                       late_trend_slow_reversal=profile.slow,
                                       per_buy_limit=profile.budget, daily_loss_limit=limits.session)
        if profile.name == "schedule" and arm == "baseline":
            self.state("paper")["schedule"] = DAILY_SCHEDULE
        if arm in ("fixed_stop", "recovery"):
            self.state("paper")["snipe_recovery"] = True
        if arm == "trend_filter":
            self.state("paper")["snipe_trend"] = True
        if profile.name == "snipe-edge" and arm == "fee_edge":
            self.state("paper")["snipe_edge_filter"] = True
        if arm == "offer_band":
            self.state("paper")["late_trend_offer_band"] = True
        if profile.name == "late-trend-hypervisor" or profile.name in CAP_STUDIES:
            self.state("paper").update(hypervisor_enabled=True, hypervisor_reference_balance=str(START_CASH),
                                       late_trend_momentum=True, late_trend_offer_band=True,
                                       late_trend_cap_only=arm == "cap_only" or profile.name in CAP_STUDIES,
                                       late_trend_loss_pause=arm == "loss_pause",
                                       late_trend_risk_cap=arm in {"risk_cap", "narrow_risk_cap"})
        if arm == "runner":
            # A retained position consumes risk capacity. Let each arm size its own entries.
            self.state("paper")["snipe_runner"] = True
        if profile.name == "snipe-scale":
            # The larger single entry and staged buys have the same maximum round cost.
            first = min(profile.budget, SNIPE_TEST_BUDGET)
            self.spread = min(profile.spread, SNIPE_SCALE_SPREAD)
            self.state("paper").update(snipe_scale=arm == "scale_in",
                                       per_buy_limit=first * D("1.5") if arm == "larger_entry" else first,
                                       daily_loss_limit=min(limits.session, SNIPE_SCALE_LOSS_LIMIT))
        self.spot = spot
        self.events = log
        self.partition = partition
        self.scenario = scenario
        self.arm = arm
        self.limits = limits
        self.delay, self.fraction = SCENARIOS[scenario]
        self.sequence = 0
        self.decisions = {}
        self.probes = []
        self.eligible = set()
        self.missing = set()
        self.spot_observed = set()
        self.exit_followers = []
        self.forecasts = {}
        self.smollm_differences = {}
        self.floor_seen = set()
        self.floor_crossings = set()
        self.skip_counts = Counter()
        self.paused = set()
        self.loss_date = None
        self.loss_net = D(0)
        self.archived_orders = []
        self.archived_exits = []
        self.archive_day = None
        self.next_archive = 0

    def sample_late_trend_confidence(self, slug, *, now=None):
        if self.running[LATE_TREND]:
            super().sample_late_trend_confidence(slug, now=now)

    def archive(self):
        now = self.clock()
        if now < self.next_archive:
            return
        self.next_archive = now + 60
        state = self.state("paper")
        expired_books = [slug for slug in self.books if self.markets[slug]["end"] <= now]
        for slug in expired_books:
            self.books.pop(slug, None)
            self.midpoints.pop(slug, None)
            self.range_midpoints.pop(slug, None)
            self.signal_keys.difference_update((slug, name) for name in self.running)
            state["spent_depth"].pop(slug, None)
        orders = state["orders"]
        expired = [key for key, o in orders.items() if o["end"] <= now and o["state"] not in ACTIVE]
        self.archived_orders.extend(orders.pop(key) for key in expired)
        day = et_date(now)
        if self.archive_day != day:
            rows = state["blotter"]
            self.archived_exits.extend(r for r in rows if et_date(r["time"]) < day)
            state["blotter"] = [r for r in rows if et_date(r["time"]) >= day]
            self.archive_day = day

    def report_rows(self):
        state = self.state("paper")
        return self.archived_orders + list(state["orders"].values()), self.archived_exits + state["blotter"]

    def log(self, kind, slug, **data):
        self.events.write(kind, self.clock(), partition=self.partition, scenario=self.scenario,
                          arm=self.arm, market_id=slug, **data)

    def decision_id(self, slug):
        self.sequence += 1
        ident = f"{self.partition}/{self.scenario}/{self.arm}/{self.sequence}"
        self.decisions[slug] = ident
        return ident

    async def evaluate(self, slug):
        # Exclude before sizing and session checks so ETH cannot pause BTC entries.
        if self.arm == "btc_only" and self.markets[slug]["asset"] != "BTC":
            return
        key = f"{self.markets[slug]['asset']}-15"
        strategies = [name for name in self.profile.strategies if self.running[name]]
        previous = {name: self.signals.get((key, name), {}).copy() for name in strategies}
        await super().evaluate(slug)
        for name in strategies:
            signal = self.signals.get((key, name), {})
            status = signal.get("status", "")
            old = previous[name]
            if (signal.get("time") == self.clock() and status.startswith(("Skipped", "Waiting", "Outside schedule"))
                    and (signal.get("slug"), status) != (old.get("slug"), old.get("status"))
                    and not status.startswith("Skipped · research:")):
                self.skip_counts[slug, "strategy_gate"] += 1
                self.log("skip", slug, decision_id=self.decision_id(slug), reason="strategy_gate",
                         strategy=name, detail=status, side=signal.get("side"), confidence=signal.get("confidence"))

    def late_trend_quote(self, *args, limit=None, mode="live", **kwargs):
        price = super().late_trend_quote(*args, limit=limit, mode=mode, **kwargs)
        # Gate during scanning so a later qualifying quote can still trigger the first buy.
        worst = price if limit is None else limit  # The engine already checked price <= limit.
        if self.arm in NARROW_ARMS and mode == "paper" and worst > LATE_TREND_LIMIT_SPLIT:
            raise TradeError("Replay requires an offer and buy limit from 80¢ to 85¢")
        return price

    def paper_late_trend_sizing(self, confidence, threshold):
        if self.profile.name == "late-trend":
            return super().paper_late_trend_sizing(confidence, threshold)
        budget = self.profile.budget
        if self.arm in {"fixed_cap", "narrow_fixed_cap"}:
            budget = min(budget, floor_step(self.limits.session * LATE_TREND_RISK_FRACTION, D(".01")))
        return self.late_trend_sizing(budget, confidence, threshold, False)

    def exposure_limit(self, mode):
        if mode == "paper" and self.profile.name != "late-trend":
            return self.limits.combined
        return super().exposure_limit(mode)

    def snipe_range_check(self, market, side, now):
        if self.profile.name == "snipe-range" and self.arm == "baseline":
            return None
        return super().snipe_range_check(market, side, now)

    def snipe_recovery_deficit(self, key, mode="paper"):
        return D(0) if self.arm == "fixed_stop" else super().snipe_recovery_deficit(key, mode)

    def draft_strategy_entry(self, mode, slug, name, side, budget, price, exits, *, risk_plan=None):
        if self.profile.name != "late-trend" and name == SNIPE and risk_plan is None:
            budget = self.profile.budget
            if self.profile.name == "snipe-scale":
                # The single-entry controls use the same alignment gate without enabling
                # the general Paper hypervisor's stop, follow-up buys or re-entries.
                cap = self.hypervisor_allowance(mode, self.markets[slug], side, "entry",
                                                self.per_buy_limit(mode), price, reference=START_CASH)
                budget = num(cap["budget"])
        return super().draft_strategy_entry(mode, slug, name, side, budget, price, exits, risk_plan=risk_plan)

    def primary_exit(self, mode, position, market, book, bid, now, cash_out, rug_test):
        if position["source"] == SNIPE:
            probe = {"slug": position["slug"], "side": position["side"], "action": "sell"}
            depth = self.paper_depth(probe, book)
            for floor in (SNIPE_FAST_PRICE, SNIPE_REVERSAL_PRICE):
                limit = ceil_step(floor, num(market["tick"]))
                key = position["slug"], floor
                if bid >= limit:
                    self.floor_seen.add(key)
                elif key in self.floor_seen and key not in self.floor_crossings and not any(
                    price >= limit and size > 0 for price, size in depth
                ):
                    self.floor_crossings.add(key)
                    self.log("bid_crossed_exit_floor", position["slug"], floor=limit, bid=bid, side=position["side"])
        return super().primary_exit(mode, position, market, book, bid, now, cash_out, rug_test)

    def exposure(self, slug):
        state = self.state("paper")
        amounts = defaultdict(lambda: D(0))
        for position in state["positions"].values():
            amounts[position["slug"]] += num(position["basis"])
        for order in self.active_orders("paper"):
            if order["action"] == "buy":
                remaining = num(order["qty"]) - num(order["filled"])
                if remaining > 0:
                    amounts[order["slug"]] += reserve(remaining, num(order["limit"]))
        return amounts[slug], sum(amounts.values(), D(0))

    def check_entry(self, order, book, projected_market, projected_total, projected_loss, spot_move):
        if self.arm in {"risk", "combined"}:
            if not depth_ready(book, self.clock()):
                return "stale_decision_depth"
            if projected_market > self.limits.market:
                return "market_exposure_limit"
            if projected_total > self.limits.combined:
                return "combined_exposure_limit"
            today = et_date(self.clock())
            if today in self.paused or projected_loss > self.limits.session:
                self.paused.add(today)
                return "session_loss_pause"
        if self.arm in {"liquidity", "combined"}:
            bids = levels_for(book, order["side"], "sell")
            asks = levels_for(book, order["side"], "buy")
            depth = sum((qty for px, qty in asks if px <= num(order["limit"])), D(0))
            if asks[0][0] - bids[0][0] > self.limits.spread:
                return "spread_limit"
            if depth < self.limits.depth_multiple * num(order["qty"]):
                return "displayed_depth_limit"
        if self.arm in {"spot", "combined"}:
            if spot_move is None:
                return "missing_spot_confirmation"
            if spot_move * (1 if order["side"] == "UP" else -1) < self.limits.spot_return:
                return "spot_disagrees"
        return "accepted"

    def spot_context(self, asset):
        now = self.clock()
        rows = self.spot[asset]
        latest = rows[-1] if rows else None
        prior = next((point for point in reversed(rows) if point[0] <= now - 30), None)
        age = now - latest[0] if latest else None
        if latest and prior and 0 <= age <= 5 and prior[0] >= now - 35:
            return age, latest[1] / prior[1] - 1
        return age, None

    def smollm_entry(self, order, ident, market, history):
        sample = self.hypervisor_sample(market)
        state = mini_llm.features(sample, history, order["side"], market["start"])
        if state is None:
            return "missing_momentum_inputs"
        # Consume the first complete opportunity in every arm, even on a veto.
        # Repeated polling until a Yes would change the experiment.
        slug = order["slug"]
        self.signal_keys.add((slug, LATE_TREND))
        if self.arm == "smollm":
            decision = mini_llm.classify(self.profile.smollm["votes"], state)
            self.smollm_differences[slug] = decision["allow"] != (state[2] > 0)
        else:
            decision = dict(signals=mini_llm.describe(state), allow=self.arm == "baseline" or state[2] > 0)
        self.log("momentum_decision", slug, decision_id=ident, side=order["side"],
                 reference_time=sample["reference_time"], book_time=sample["book_time"], **decision)
        return "accepted" if decision["allow"] else f"{self.arm}_veto"

    async def submit(self, order, **kwargs):
        slug, now = order["slug"], self.clock()
        if order["mode"] != "paper" or order["kind"] != "immediate":
            raise RuntimeError("Edge study supports paper IOC orders only")
        ident = self.decision_id(slug)
        order["study_id"] = ident
        book = self.books[slug]
        if order["action"] == "buy":
            self.eligible.add(slug)
            if not depth_ready(book, now):
                self.missing.add(slug)
            local, total = self.exposure(slug)
            spend = reserve(num(order["qty"]), num(order["limit"]))
            spot_age, move = self.spot_context(self.markets[slug]["asset"])
            if move is not None:
                self.spot_observed.add(slug)
            today = et_date(now)
            realized = self.loss_net if self.loss_date == today else D(0)
            projected_loss = max(D(0), -realized) + total + spend
            reason = self.check_entry(order, book, local + spend, total + spend, projected_loss, move)
            if self.profile.name != "late-trend":
                if local + spend > self.limits.market:
                    reason = "market_exposure_limit"
                elif total + spend > self.limits.combined:
                    reason = "combined_exposure_limit"
                elif projected_loss > self.limits.session or today in self.paused:
                    self.paused.add(today)
                    reason = "session_loss_pause"
            history = self.reference[self.markets[slug]["asset"]]
            edge = order.get("snipe_edge")
            if self.profile.name in ("late-trend-edge", mini_llm.STUDY):
                market = self.markets[slug]
                forecast = self.late_trend_confidence(market, book, "UP", now)
                midpoint = late_trend.market_midpoint(book)
                if self.profile.name == "late-trend-edge" and forecast is not None and midpoint is not None:
                    self.forecasts.setdefault(slug, (forecast, midpoint))
                if reason == "accepted" and (self.arm == "fee_edge" or self.profile.name == mini_llm.STUDY):
                    edge = self.late_trend_edge(book, order, late_trend.side_probability(forecast, order["side"]))
                    if edge["reason"]:
                        reason = "fee_or_depth_edge"
                    elif self.profile.name == mini_llm.STUDY:
                        reason = self.smollm_entry(order, ident, market, history)
            self.log("risk_decision", slug, decision_id=ident, reason=reason, side=order["side"],
                     price=order["limit"], quantity=order["qty"], worst_cost=spend,
                     late_trend_risk=order.get("late_trend_risk"),
                     projected_market=local + spend, projected_total=total + spend,
                     projected_session_loss=projected_loss, decision_book_age=now - book["time"],
                     book_receipt_age=quote_age(book, now), spot_age=spot_age, spot_return=move,
                     reference_age=now - max(history) if history else None, fee_edge=edge,
                     strategy=order["source"], stage=order.get("hypervisor", {}).get("stage", "entry"))
            if reason != "accepted":
                self.skip_counts[slug, reason] += 1
                raise TradeError(f"research: {reason}")
        try:
            await super().submit(order, **kwargs)
        except TradeError as exc:
            self.skip_counts[slug, "order_validation"] += 1
            self.log("skip", slug, decision_id=ident, reason="order_validation", detail=str(exc))
            raise
        self.probes.append((slug, now + self.delay, min(order["expiry"], order["end"])))
        self.log("submitted", slug, decision_id=ident, action=order["action"], side=order["side"],
                 limit=order["limit"], quantity=order["qty"])

    @staticmethod
    def at_arrival(book, now, arrival):
        return depth_ready(book, now) and min(book["time"], book.get("observed", book["time"])) >= arrival

    def check_probes(self):
        now = self.clock()
        remaining = []
        for slug, arrival, expires in self.probes:
            if now >= expires or now > arrival + ARRIVAL_WAIT:
                self.missing.add(slug)
            elif not self.at_arrival(self.books.get(slug), now, arrival):
                remaining.append((slug, arrival, expires))
        self.probes = remaining

    def paper_match(self, order, *, immediate_only=False):
        if immediate_only:
            return
        slug, now = order["slug"], self.clock()
        arrival = order["submitted_at"] + self.delay
        if now < arrival:
            return
        book = self.books.get(slug)
        ready = now < min(order["end"], order["expiry"]) and now <= arrival + ARRIVAL_WAIT
        if ready and not self.at_arrival(book, now, arrival):
            return
        chunks = []
        if ready:
            state = self.state("paper")
            left = num(order["qty"]) - num(order["filled"])
            spent = state["spent_depth"].get(slug)
            if not spent or spent["time"] != book["time"]:
                spent = state["spent_depth"][slug] = {"time": book["time"], "levels": {}}
            levels = []
            step = num(self.markets[slug]["step"])
            for price, size in levels_for(book, order["side"], order["action"]):
                depth_key = paper_liquidity_key(order, price)
                available = floor_step(size * self.fraction, step) - spent["levels"].get(depth_key, D(0))
                levels.append((price, max(D(0), available)))
            chunks = self.cross(order, levels, left)
            for quantity, price in chunks:
                key = paper_liquidity_key(order, price)
                spent["levels"][key] = spent["levels"].get(key, D(0)) + quantity
        quantity = sum((q for q, _ in chunks), D(0))
        if chunks:
            gross = sum((q * px for q, px in chunks), D(0))
            fees = fee_total(chunks)
            self.apply_fill(order, quantity, gross, fees)
            self.log("fill", slug, decision_id=order["study_id"], action=order["action"],
                     quantity=quantity, gross=gross, fees=fees, book_time=book["time"], arrival_time=arrival)
        order["state"] = "filled" if num(order["filled"]) == num(order["qty"]) else "canceled"
        if order["action"] == "buy" and order["source"] == SNIPE and not num(order["filled"]):
            self.signal_keys.discard((slug, SNIPE))
        self.log("order_terminal", slug, decision_id=order["study_id"], action=order["action"],
                 state=order["state"], reason="depth_matched" if ready else "missing_arrival_depth",
                 filled=order["filled"])

    def apply_fill(self, order, quantity, gross, fees):
        super().apply_fill(order, quantity, gross, fees)
        if order["action"] == "buy":
            for follower in self.exit_followers:
                mirrored = dict(order, filled="0", gross="0", fees="0", state="filled")
                follower.state("paper")["orders"][order["id"]] = mirrored
                follower.apply_fill(mirrored, quantity, gross, fees)
                follower.decisions[order["slug"]] = order["study_id"]
                follower.log("shared_entry", order["slug"], decision_id=order["study_id"],
                             quantity=quantity, gross=gross, fees=fees, side=order["side"])

    def dispose(self, mode, slug, quantity, gross, fees, reason, *, closed_at=None):
        super().dispose(mode, slug, quantity, gross, fees, reason, closed_at=closed_at)
        row = self.state(mode)["blotter"][-1]
        today = et_date(self.clock())
        if self.loss_date != today:
            self.loss_date, self.loss_net = today, D(0)
        self.loss_net += num(row["pnl"])
        self.log("settlement" if reason == "Settlement" else "position_close", slug,
                 decision_id=self.decisions.get(slug), quantity=quantity, pnl=row["pnl"], fees=row["fees"],
                 reason=reason)


class ExitFollower(StudyEngine):
    def snipe_reversal_size(self, position, market):
        if self.arm == "full_reversal":
            return floor_step(num(position["qty"]), num(market["step"]))
        return super().snipe_reversal_size(position, market)

    async def evaluate(self, slug):
        pass  # Entry fills come exclusively from the baseline.

    def late_trend_hold(self, position, market, now):
        return self.arm != "cashout_99" and super().late_trend_hold(position, market, now)

    def position_exits(self, position):
        exits = super().position_exits(position)
        return {k: v for k, v in exits.items() if k != "take"} if self.arm == "no_target" else exits

    async def manage_position(self, mode, position):
        if self.arm != "settlement_only" or self.clock() >= position["end"]:
            await super().manage_position(mode, position)

    def apply_fill(self, order, quantity, gross, fees):
        super().apply_fill(order, quantity, gross, fees)
        if self.arm == "hypervisor_stop" and order["action"] == "buy":
            state = self.state("paper")
            state["hypervisor_enabled"] = True
            state["positions"][order["slug"]]["hypervisor"] = True


class Study:
    def __init__(self, cutoff, limits, events, stack, compare_exits=False, profile=Profile(), end_date=None):
        self.now = 0
        self.cutoff = cutoff
        self.end_date = end_date
        self.events = events
        self.markets = {}
        self.payouts = {}
        self.spot = {asset: deque() for asset in ("BTC", "ETH")}
        self.gaps = Counter()
        self.observed = set()
        self.window_seconds = {}
        self.profile = profile
        self.arms = PROFILES[profile.name]
        self.engines = {}
        follower_arms = {
            "snipe": ("no_target", "settlement_only"),
            "snipe-reversal": ("full_reversal",),
            "snipe-hypervisor": ("hypervisor_stop",),
        }.get(profile.name, ())
        for partition in ("development", "holdout"):
            for scenario in SCENARIOS:
                for arm in self.arms:
                    if arm in follower_arms:
                        continue
                    engine = StudyEngine(lambda: self.now, self.payouts, self.spot, events,
                                         partition, scenario, arm, limits, profile)
                    stack.callback(engine.ledger.conn.close)
                    self.engines[partition, scenario, arm] = engine

        if compare_exits or follower_arms:
            boundary = datetime.combine(cutoff, time.min, ZoneInfo("America/New_York")).timestamp()
            for scenario in SCENARIOS:
                model = None
                for partition in ("development", "holdout"):
                    baseline = self.engines[partition, scenario, "baseline"]
                    for arm in follower_arms or ("cashout_99", "knn"):
                        follower = ExitFollower(lambda: self.now, self.payouts, self.spot, events,
                                                partition, scenario, arm, limits, profile)
                        stack.callback(follower.ledger.conn.close)
                        if arm == "knn":
                            if model is None:
                                model = knn_exit.Model(follower.ledger.conn, .01)
                                model.training_cutoff = model.trade_from = boundary
                            follower.knn = model
                        self.engines[partition, scenario, arm] = follower
                        baseline.exit_followers.append(follower)

    def partition(self, market):
        return "development" if et_date(market["start"]) < self.cutoff else "holdout"

    def ingest(self, kind, data):
        now = self.now
        if kind == "gap":
            source = data["source"]
            self.gaps[source, data["reason"]] += 1
            if source == "coinbase":
                for rows in self.spot.values():
                    rows.clear()
            self.events.write("data_gap", now, **data)
            return False
        if kind == "spot":
            if data["asset"] in self.spot and 0 <= now - data["time"] <= 5:
                rows = self.spot[data["asset"]]
                if not rows or data["time"] > rows[-1][0]:
                    rows.append((data["time"], num(data["price"])))
                while rows and rows[0][0] < now - 35:
                    rows.popleft()
            return False
        if kind == "reference":
            if data["asset"] not in self.spot or data["time"] > now:
                return False
            for engine in self.engines.values():
                engine.update_reference({data["asset"]: [data]})
            return True
        slug = data.get("slug")
        if kind == "market":
            if data["asset"] not in self.spot or data["minutes"] != 15 or data["end"] - data["start"] != 900:
                return False
            if self.end_date is not None and et_date(data["start"]) >= self.end_date:
                return False
            old = self.markets.get(slug)
            if old:
                if data != old:
                    raise ValueError(f"Conflicting market metadata for {slug}")
                return False
            self.markets[slug] = data
        if slug not in self.markets:
            return False
        market = self.markets[slug]
        partition = self.partition(market)
        engines = [e for e in self.engines.values() if e.partition == partition]
        if kind == "market":
            for engine in engines:
                engine.markets[slug] = market
                key = f"{market['asset']}-15"
                active = engine.markets.get(engine.active.get(key))
                if not active or active["start"] < market["start"]:
                    engine.active[key] = slug
            return True
        if kind == "book":
            if data["time"] >= market["end"] or now >= market["end"]:
                return False
            if max(data["time"], data.get("observed", data["time"])) > now:
                return False
            book = {**data, **{side: [(num(p), num(q)) for p, q in data[side]] for side in ("bid", "ask")}}
            if depth_ready(book, now) and late_trend_window_open(market, now, starts_after=self.profile.late_start):
                self.observed.add(slug)
            for engine in engines:
                engine.update_book(book)
            return True
        if kind == "settlement":
            payout = num(data["payout"])
            if now < market["end"] or not 0 <= payout <= 1:
                raise ValueError(f"Invalid published settlement for {slug}")
            if slug in self.payouts:
                if payout != self.payouts[slug]:
                    raise ValueError(f"Conflicting published settlement for {slug}")
                return False
            self.payouts[slug] = payout
            for engine in engines:
                if isinstance(engine, ExitFollower) and engine.knn:
                    engine.knn.settle(slug, payout, now)
                engine.settlement_attempts.pop(("paper", slug), None)
            self.events.write("published_settlement", now, market_id=slug, payout=payout)
            return True
        return False

    async def tick(self):
        if self.profile.name != "late-trend":
            for partition in ("development", "holdout"):
                engine = self.engines[partition, "ordinary", "baseline"]
                for slug in engine.active.values():
                    market = self.markets[slug]
                    history = engine.reference[market["asset"]]
                    # Historical candles seeded at startup count only after their actual receipt.
                    if not depth_ready(engine.books.get(slug), self.now) or not history:
                        continue
                    second = int(self.now)
                    latest = max(history)
                    if second - latest > 2:
                        continue
                    if (self.profile.name == "snipe-chop" and second >= market["start"] + RANGE_LOOKBACK
                            and (latest - RANGE_LOOKBACK < market["start"] or not reference_window(history, latest))):
                        continue
                    for strategy in self.profile.strategies:
                        if strategy == SNIPE and not reference_window(history, latest, SNIPE_RANGE_SECONDS):
                            continue
                        start, end = self.profile.window(strategy)
                        if market["start"] + start <= second < market["start"] + end:
                            key = slug, strategy
                            last, count = self.window_seconds.get(key, (None, 0))
                            if last != second:
                                if self.profile.name == mini_llm.STUDY and mini_llm.features(
                                        engine.hypervisor_sample(market), history, "UP", market["start"]) is None:
                                    continue
                                self.window_seconds[key] = second, count + 1
        for engine in self.engines.values():
            engine.check_probes()
            for key, slug in list(engine.active.items()):
                if engine.markets[slug]["end"] <= self.now:
                    del engine.active[key]
            await engine.maintain()
            engine.archive()

    def window_coverage(self, markets, expected=None):
        if self.profile.name == "late-trend":
            return len(markets & self.observed) / max(1, len(markets))
        covered = set()
        for slug in markets:
            for strategy in self.profile.strategies:
                start, end = self.profile.window(strategy)
                if self.window_seconds.get((slug, strategy), (None, 0))[1] < .95 * (end - start):
                    break
            else:
                covered.add(slug)
        return len(covered) / max(1, len(markets), expected or 0)

    def report(self, limits):
        report = dict(
            version=1, run_id=self.events.run, holdout_start=self.cutoff.isoformat(),
            limits=asdict(limits), execution={k: dict(latency_seconds=v[0], displayed_depth_fraction=v[1])
                                             for k, v in SCENARIOS.items()},
            gaps=[dict(source=s, reason=r, count=n) for (s, r), n in sorted(self.gaps.items())],
            partitions={part: self.partition_report(part) for part in ("development", "holdout")},
            reconciliation_scope="simulated ledger and public settlements",
        )

        if self.profile.name == "late-trend" and self.engines["holdout", "ordinary", "baseline"].exit_followers:
            report["exit_comparison"] = {scenario: self.exit_report(scenario) for scenario in SCENARIOS}
        report["profile"] = self.profile.settings()
        report["holdout_end_exclusive"] = self.end_date.isoformat() if self.end_date else None
        report["fees"] = "API taker fees with no rebates"
        if self.profile.name == "schedule":
            report["schedule_et"] = DAILY_SCHEDULE
        return report

    def exit_report(self, scenario):
        baseline = self.engines["holdout", scenario, "baseline"]
        buys = [o for o in baseline.report_rows()[0]
                if o["action"] == "buy" and num(o["filled"])]
        entered = {o["slug"] for o in buys}
        paired = entered & self.payouts.keys()
        days = sorted({et_date(self.markets[s]["start"]).isoformat() for s in paired})
        arms = {}
        for engine in (baseline, *baseline.exit_followers):
            metrics = self.arm_report(engine, paired, days)
            sells = [o for o in engine.report_rows()[0] if o["action"] == "sell"]
            filled = [o for o in sells if o["slug"] in paired and num(o["filled"])]
            advantage = D(0)
            for order in filled:
                payout = self.payouts[order["slug"]]
                held = payout if order["side"] == "UP" else 1 - payout
                advantage += num(order["gross"]) - num(order["fees"]) - held * num(order["filled"])
            metrics.update(early_sale_minus_settlement=advantage,
                           exit_counts=dict(Counter(o["source"] for o in filled)),
                           unmatched_exits=[o["study_id"] for o in sells if num(o["filled"]) < num(o["qty"])])
            arms[engine.arm] = metrics
            metrics["delta_vs_baseline"] = metrics["net"] - arms["baseline"]["net"]
        model = baseline.exit_followers[-1].knn
        trained = model.conn.execute("SELECT COUNT(DISTINCT slug) FROM knn_examples WHERE settled<?",
                                     (model.training_cutoff,)).fetchone()[0]
        groups = model.conn.execute(
            "SELECT market,side,COUNT(DISTINCT slug) FROM knn_examples WHERE settled<? GROUP BY market,side",
            (model.training_cutoff,),
        )
        training = {f"{market}/{side}": count for market, side, count in groups}
        return {
            "arms": arms, "shared_entry_fills": len(buys), "missing_settlements": sorted(entered - paired),
            "settled_by_asset": dict(Counter(self.markets[s]["asset"] for s in paired)),
            "entered_by_asset": dict(Counter(self.markets[s]["asset"] for s in entered)),
            "training_rounds": trained, "training_rounds_by_market_side": training,
            "minimum_training_rounds": knn_exit.K, "session_dates": days,
            "minimum_dates": 30, "date_gate_passed": len(days) >= 30,
        }

    def partition_report(self, partition, asset=None):
        markets = {slug for slug, market in self.markets.items()
                   if self.partition(market) == partition and (asset is None or market["asset"] == asset)}
        engines = [e for e in self.engines.values() if e.partition == partition and e.arm in self.arms]
        eligible = set.union(*(e.eligible for e in engines)) & markets
        paired = eligible & self.payouts.keys()
        expected = None
        if partition == "holdout" and self.end_date is not None:
            et = ZoneInfo("America/New_York")
            start = datetime.combine(self.cutoff, time.min, et).timestamp()
            end = datetime.combine(self.end_date, time.min, et).timestamp()
            expected = int((end - start) / 900) * (1 if asset else len(self.spot))
        window_coverage = self.window_coverage(markets, expected)
        days = sorted({et_date(self.markets[slug]["start"]).isoformat() for slug in paired})
        scenarios = {}
        controls = {
            "smollm": ("contract_momentum",),
            "risk_cap": ("fixed_cap",),
            "narrow_fixed_cap": ("narrow", "fixed_cap"),
            "narrow_risk_cap": ("narrow", "fixed_cap", "risk_cap", "narrow_fixed_cap"),
        }
        for scenario in SCENARIOS:
            arms = {arm: self.arm_report(self.engines[partition, scenario, arm], paired, days, markets)
                    for arm in self.arms}
            arms["no_trade"] = dict(net=D(0), net_per_eligible_round=D(0) if paired else None,
                                    fees=D(0), max_realized_drawdown=D(0), worst_session=D(0) if days else None)

            def compare_arms(control, candidate):
                pair = [self.engines[partition, scenario, k] for k in (control, candidate)]
                missing = set.union(*(e.missing | {slug for slug, _, _ in e.probes} for e in pair))
                pair_eligible = (pair[0].eligible | pair[1].eligible) & markets
                coverage = len(pair_eligible - missing) / len(pair_eligible) if pair_eligible else 0
                spot_coverage = len(pair[0].spot_observed & pair[0].eligible) / max(1, len(pair[0].eligible))
                return compare(arms[control], arms[candidate], coverage, len(days),
                               bool(eligible) and eligible == paired, window_coverage,
                               spot_coverage if candidate in {"spot", "combined"} else None)

            comparisons = {}
            for arm in self.arms[1:]:
                comparisons[arm] = compare_arms("baseline", arm)
                if self.profile.name == "late-trend-offer-band":
                    rounds = arms[arm]["closed_rounds"]
                    comparisons[arm]["gates"]["win_rate_target"] = (
                        rounds > 0 and arms[arm]["winning_rounds"] / rounds >= .75)
                for control in controls.get(arm, ()):
                    # Check whether a simpler rule explains the improvement.
                    versus = compare_arms(control, arm)
                    comparisons[arm][f"vs_{control}"] = versus
                    comparisons[arm]["gates"][f"beats_{control}"] = all(versus["gates"].values())
            scenarios[scenario] = dict(arms=arms, comparisons=comparisons)
        status = {}
        for arm in self.arms[1:]:
            gates = [s["comparisons"][arm]["gates"] for s in scenarios.values()]
            for control in controls.get(arm, ()):
                gates.extend(s["comparisons"][arm][f"vs_{control}"]["gates"] for s in scenarios.values())
            evidence = ("depth_coverage", "decision_windows_observed", "minimum_dates",
                        "settlement_coverage", "simulated_reconciliation", "spot_coverage")
            if any(not group[k] for group in gates for k in evidence):
                status[arm] = "insufficient_evidence"
            elif all(all(group.values()) for group in gates):
                status[arm] = "qualified_for_review" if partition == "holdout" else "development_only"
            else:
                status[arm] = "did_not_pass"
        result = dict(observed_rounds=len(markets), eligible_rounds=len(eligible), scored_rounds=len(paired),
                    missing_settlements=sorted(eligible - paired),
                    expected_rounds=expected, decision_window_coverage=window_coverage,
                    session_dates=days, scenarios=scenarios, status=status)
        if self.profile.name == "late-trend":
            result["missing_decision_window_depth"] = sorted(markets - self.observed)
        elif asset is None:
            result["by_asset"] = {name: self.partition_report(partition, name) for name in ("BTC", "ETH")}
        return result

    def arm_report(self, engine, paired, days, markets=None):
        state = engine.state("paper")
        all_orders, all_exits = engine.report_rows()
        closed = [row for row in all_exits if row["slug"] in paired]
        net_round = defaultdict(lambda: D(0))
        net_session = {day: D(0) for day in days}
        net_asset = {"BTC": D(0), "ETH": D(0)}
        for row in closed:
            market = self.markets[row["slug"]]
            pnl = num(row["pnl"])
            net_round[row["slug"]] += pnl
            net_session[et_date(market["start"]).isoformat()] += pnl
            net_asset[market["asset"]] += pnl
        orders = [o for o in all_orders if o["slug"] in paired and o["action"] == "buy"]
        fills = sum(num(o["filled"]) > 0 for o in orders)
        deployed = sum((num(o["gross"]) + num(o["fees"]) for o in orders), D(0))
        net = sum(net_round.values(), D(0))
        all_net = sum((num(row["pnl"]) for row in all_exits), D(0))
        cash_difference = num(state["cash"]) - START_CASH - all_net
        reconciled = not state["positions"] and not engine.active_orders("paper") and abs(cash_difference) <= D(".01")
        positions = [p for slug, p in state["positions"].items() if markets is None or slug in markets]
        arm = dict(net=net, net_per_eligible_round=net / len(paired) if paired else None,
                    deployed_usd=deployed, net_per_dollar_deployed=net / deployed if deployed else None,
                    fees=sum((num(row["fees"]) for row in closed), D(0)), entry_orders=len(orders),
                    filled_entries=fills, fill_rate=fills / len(orders) if orders else None,
                    max_realized_drawdown=drawdown([(r["slug"], num(r["pnl"])) for r in closed]),
                    worst_session=min(net_session.values(), default=None), net_by_market=dict(net_round),
                    net_by_asset=net_asset, net_by_session=net_session,
                    open_positions=len(positions), unresolved_basis_usd=sum((num(p["basis"]) for p in positions), D(0)),
                    working_orders=len(engine.active_orders("paper")),
                    cash_difference=cash_difference, reconciled=reconciled)
        if self.profile.name in CAP_STUDIES or self.profile.name in {"late-trend-offer-band", "late-trend-hypervisor"}:
            completed = net_round.keys() - state["positions"].keys()
            wins = sum(net_round[slug] > 0 for slug in completed)
            arm.update(winning_rounds=wins, closed_rounds=len(completed),
                       win_pct=round(100 * wins / len(completed), 2) if completed else None,
                       **round_payoffs(net_round[slug] for slug in completed))
        if markets is not None:
            skips = Counter()
            for (slug, reason), count in engine.skip_counts.items():
                if slug in markets:
                    skips[reason] += count
            arm["entry_skip_events"] = dict(skips)
            if engine.arm == "smollm":
                differences = [v for slug, v in engine.smollm_differences.items() if slug in markets]
                arm.update(momentum_decisions=len(differences), differences_from_contract_rule=sum(differences))
        if self.profile.name.startswith("snipe"):
            if self.profile.name == "snipe-scale":
                adds = [o for o in orders if o.get("hypervisor", {}).get("stage") == "scale"]
                arm.update(scale_orders=len(adds), filled_scale_orders=sum(num(o["filled"]) > 0 for o in adds),
                           scale_cost_usd=sum((num(o["gross"]) + num(o["fees"]) for o in adds), D(0)))
            arm["round_floor_crossings_without_bid"] = dict(Counter(
                str(floor) for slug, floor in engine.floor_crossings if markets is None or slug in markets))
            filled_by_exit = Counter()
            short_by_exit = Counter()
            advantage = D(0)
            for order in all_orders:
                if order["slug"] not in paired or order["action"] != "sell":
                    continue
                filled = num(order["filled"])
                if filled < num(order["qty"]):
                    short_by_exit[order["source"]] += 1
                if filled:
                    filled_by_exit[order["source"]] += 1
                    payout = self.payouts[order["slug"]]
                    held = payout if order["side"] == "UP" else 1 - payout
                    advantage += num(order["gross"]) - num(order["fees"]) - held * filled
            arm.update(filled_sell_orders_by_exit=dict(filled_by_exit), short_sell_orders_by_exit=dict(short_by_exit),
                       early_sale_minus_settlement_usd=advantage)
        if markets is not None and self.profile.name == "late-trend-edge":
            samples = [(win, mid, self.payouts[slug]) for slug, (win, mid) in engine.forecasts.items()
                       if slug in markets and self.payouts.get(slug) in (0, 1)]
            arm["calibration"] = dict(samples=len(samples),
                                      forecast_brier=sum((p - y)**2 for p, _, y in samples) / len(samples) if samples else None,
                                      midpoint_brier=sum((p - y)**2 for _, p, y in samples) / len(samples) if samples else None)
        return arm


def compare(base, candidate, coverage, dates, settled, windows_observed, spot_coverage):
    daily = [pnl - base["net_by_session"][day] for day, pnl in candidate["net_by_session"].items()]
    bound = lower_bound(daily) if dates >= 30 else None
    rounds = candidate["net_by_market"].keys() | base["net_by_market"].keys()
    deltas = [candidate["net_by_market"].get(slug, D(0)) - base["net_by_market"].get(slug, D(0))
              for slug in rounds]
    trimmed = sum(sorted(deltas, reverse=True)[2:], D(0))
    return dict(net_improvement=candidate["net"] - base["net"], lower_95_mean_session_delta=bound,
                delta_without_best_two_rounds=trimmed, aligned_depth_coverage=coverage,
                aligned_spot_coverage=spot_coverage, observed_round_window_coverage=windows_observed,
                gates=dict(depth_coverage=coverage >= .95, minimum_dates=dates >= 30,
                           spot_coverage=spot_coverage is None or spot_coverage >= .95,
                           decision_windows_observed=windows_observed >= .95, settlement_coverage=settled,
                           simulated_reconciliation=base["reconciled"] and candidate["reconciled"],
                           positive_net=candidate["net"] > 0,
                           positive_lower_bound=bound is not None and bound > 0, concentration=trimmed > 0,
                           drawdown=candidate["max_realized_drawdown"] <= base["max_realized_drawdown"],
                           worst_session=bool(dates) and candidate["worst_session"] >= base["worst_session"]))


async def replay(paths, cutoff, limits, output, run_id, compare_exits=False, profile=Profile(), end_date=None):
    paths = sorted({path.resolve() for path in paths})
    with ExitStack() as stack:
        inputs = [stack.enter_context(closing(frames(path))) for path in paths]
        events = Events(output, run_id)
        study = Study(cutoff, limits, events, stack, compare_exits, profile, end_date)
        for receipt, group in groupby(heapq.merge(*inputs, key=lambda row: row[0]), key=lambda row: row[0]):
            study.now = receipt
            changed = False
            seen = set()
            for _, kind, data in group:
                if len(inputs) > 1:
                    identity = (kind, json.dumps(data, sort_keys=True))
                    if identity in seen:
                        continue
                    seen.add(identity)
                changed = study.ingest(kind, data) or changed
            if changed:
                await study.tick()
        return study.report(limits)
