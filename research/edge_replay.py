"""Replay the current paper Late Trend strategy with conservative execution."""
import heapq
import json
import math
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass
from datetime import datetime, time
from decimal import Decimal
from itertools import groupby
from zoneinfo import ZoneInfo

from research.score_funded_guard import drawdown, lower_bound
from terminal import knn_exit
from terminal.engine import (
    LATE_TREND,
    D,
    Engine,
    Ledger,
    TradeError,
    et_date,
    fee_total,
    floor_step,
    jsonify,
    late_trend_window_open,
    paper_liquidity_key,
    quote_age,
    reserve,
    usable_book,
)
from terminal.venue import levels_for, num

ARMS = ("baseline", "risk", "liquidity", "spot", "combined")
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


def frames(path):
    """Accept unversioned Roundline recordings and dated ETH-15 audit ticks."""
    last = -math.inf
    with path.open(encoding="utf-8") as stream:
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


class StudyEngine(Engine):
    def __init__(self, clock, payouts, spot, log, partition, scenario, arm, limits):
        super().__init__(Ledger(":memory:"), ReplayVenue(payouts), clock=clock,
                         late_trend_journal=False)
        self.running[LATE_TREND] = True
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
        self.paused = set()
        self.loss_date = None
        self.loss_net = D(0)

    def log(self, kind, slug, **data):
        self.events.write(kind, self.clock(), partition=self.partition, scenario=self.scenario,
                          arm=self.arm, market_id=slug, **data)

    def decision_id(self, slug):
        self.sequence += 1
        ident = f"{self.partition}/{self.scenario}/{self.arm}/{self.sequence}"
        self.decisions[slug] = ident
        return ident

    async def evaluate(self, slug):
        key = (f"{self.markets[slug]['asset']}-15", LATE_TREND)
        previous = self.signals.get(key, {}).copy()
        await super().evaluate(slug)
        signal = self.signals.get(key, {})
        status = signal.get("status", "")
        if (signal.get("time") == self.clock() and status.startswith(("Skipped", "Waiting"))
                and (signal.get("slug"), status) != (previous.get("slug"), previous.get("status"))
                and not status.startswith("Skipped · research:")):
            self.log("skip", slug, decision_id=self.decision_id(slug), reason="strategy_gate",
                     detail=status, side=signal.get("side"), confidence=signal.get("confidence"))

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
            history = self.reference[self.markets[slug]["asset"]]
            self.log("risk_decision", slug, decision_id=ident, reason=reason, side=order["side"],
                     price=order["limit"], quantity=order["qty"], worst_cost=spend,
                     projected_market=local + spend, projected_total=total + spend,
                     projected_session_loss=projected_loss, decision_book_age=now - book["time"],
                     book_receipt_age=quote_age(book, now), spot_age=spot_age, spot_return=move,
                     reference_age=now - max(history) if history else None)
            if reason != "accepted":
                raise TradeError(f"research: {reason}")
        try:
            await super().submit(order, **kwargs)
        except TradeError as exc:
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

    def dispose(self, mode, slug, quantity, gross, fees, reason):
        super().dispose(mode, slug, quantity, gross, fees, reason)
        row = self.state(mode)["blotter"][-1]
        today = et_date(self.clock())
        if self.loss_date != today:
            self.loss_date, self.loss_net = today, D(0)
        self.loss_net += num(row["pnl"])
        self.log("settlement" if reason == "Settlement" else "position_close", slug,
                 decision_id=self.decisions.get(slug), quantity=quantity, pnl=row["pnl"], fees=row["fees"],
                 reason=reason)


class ExitFollower(StudyEngine):
    async def evaluate(self, slug):
        pass  # Entry fills come exclusively from the baseline.

    def late_trend_hold(self, position, market, now):
        return self.arm != "cashout_99" and super().late_trend_hold(position, market, now)


class Study:
    def __init__(self, cutoff, limits, events, stack, compare_exits=False):
        self.now = 0
        self.cutoff = cutoff
        self.events = events
        self.markets = {}
        self.payouts = {}
        self.spot = {asset: deque() for asset in ("BTC", "ETH")}
        self.gaps = Counter()
        self.observed = set()
        self.engines = {}
        for partition in ("development", "holdout"):
            for scenario in SCENARIOS:
                for arm in ARMS:
                    engine = StudyEngine(lambda: self.now, self.payouts, self.spot, events,
                                         partition, scenario, arm, limits)
                    stack.callback(engine.ledger.conn.close)
                    self.engines[partition, scenario, arm] = engine

        if compare_exits:
            boundary = datetime.combine(cutoff, time.min, ZoneInfo("America/New_York")).timestamp()
            for scenario in SCENARIOS:
                model = None
                for partition in ("development", "holdout"):
                    baseline = self.engines[partition, scenario, "baseline"]
                    for arm in ("cashout_99", "knn"):
                        follower = ExitFollower(lambda: self.now, self.payouts, self.spot, events,
                                                partition, scenario, arm, limits)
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
            if max(data["time"], data.get("observed", data["time"])) > now:
                return False
            book = {**data, **{side: [(num(p), num(q)) for p, q in data[side]] for side in ("bid", "ask")}}
            if depth_ready(book, now) and late_trend_window_open(market, now):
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
        for engine in self.engines.values():
            engine.check_probes()
            for key, slug in list(engine.active.items()):
                if engine.markets[slug]["end"] <= self.now:
                    del engine.active[key]
            await engine.maintain()

    def report(self, limits):
        report = dict(
            version=1, run_id=self.events.run, holdout_start=self.cutoff.isoformat(),
            limits=asdict(limits), execution={k: dict(latency_seconds=v[0], displayed_depth_fraction=v[1])
                                             for k, v in SCENARIOS.items()},
            gaps=[dict(source=s, reason=r, count=n) for (s, r), n in sorted(self.gaps.items())],
            partitions={part: self.partition_report(part) for part in ("development", "holdout")},
            reconciliation_scope="simulated ledger and public settlements",
        )

        if self.engines["holdout", "ordinary", "baseline"].exit_followers:
            report["exit_comparison"] = {scenario: self.exit_report(scenario) for scenario in SCENARIOS}
        return report

    def exit_report(self, scenario):
        baseline = self.engines["holdout", scenario, "baseline"]
        buys = [o for o in baseline.state("paper")["orders"].values()
                if o["action"] == "buy" and num(o["filled"])]
        entered = {o["slug"] for o in buys}
        paired = entered & self.payouts.keys()
        days = sorted({et_date(self.markets[s]["start"]).isoformat() for s in paired})
        arms = {}
        for engine in (baseline, *baseline.exit_followers):
            metrics = self.arm_report(engine, paired, days)
            sells = [o for o in engine.state("paper")["orders"].values() if o["action"] == "sell"]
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

    def partition_report(self, partition):
        markets = {slug for slug, market in self.markets.items() if self.partition(market) == partition}
        engines = [e for e in self.engines.values() if e.partition == partition and e.arm in ARMS]
        eligible = set.union(*(e.eligible for e in engines))
        paired = eligible & self.payouts.keys()
        days = sorted({et_date(self.markets[slug]["start"]).isoformat() for slug in paired})
        scenarios = {}
        for scenario in SCENARIOS:
            arms = {arm: self.arm_report(self.engines[partition, scenario, arm], paired, days) for arm in ARMS}
            arms["no_trade"] = dict(net=D(0), net_per_eligible_round=D(0) if paired else None,
                                    fees=D(0), max_realized_drawdown=D(0), worst_session=D(0) if days else None)
            comparisons = {}
            for arm in ARMS[1:]:
                pair = [self.engines[partition, scenario, k] for k in ("baseline", arm)]
                missing = set.union(*(e.missing | {slug for slug, _, _ in e.probes} for e in pair))
                pair_eligible = pair[0].eligible | pair[1].eligible
                coverage = len(pair_eligible - missing) / len(pair_eligible) if pair_eligible else 0
                spot_coverage = len(pair[0].spot_observed & pair[0].eligible) / max(1, len(pair[0].eligible))
                comparisons[arm] = compare(arms["baseline"], arms[arm], coverage, len(days),
                                           bool(eligible) and eligible == paired,
                                           len(markets & self.observed) / max(1, len(markets)),
                                           spot_coverage if arm in {"spot", "combined"} else None)
            scenarios[scenario] = dict(arms=arms, comparisons=comparisons)
        status = {}
        for arm in ARMS[1:]:
            gates = [s["comparisons"][arm]["gates"] for s in scenarios.values()]
            evidence = ("depth_coverage", "decision_windows_observed", "minimum_dates",
                        "settlement_coverage", "simulated_reconciliation", "spot_coverage")
            if any(not group[k] for group in gates for k in evidence):
                status[arm] = "insufficient_evidence"
            elif all(all(group.values()) for group in gates):
                status[arm] = "qualified_for_review" if partition == "holdout" else "development_only"
            else:
                status[arm] = "did_not_pass"
        return dict(observed_rounds=len(markets), eligible_rounds=len(eligible), scored_rounds=len(paired),
                    missing_settlements=sorted(eligible - paired),
                    missing_decision_window_depth=sorted(markets - self.observed),
                    session_dates=days, scenarios=scenarios, status=status)

    def arm_report(self, engine, paired, days):
        state = engine.state("paper")
        closed = [row for row in state["blotter"] if row["slug"] in paired]
        net_round = defaultdict(lambda: D(0))
        net_session = {day: D(0) for day in days}
        net_asset = {"BTC": D(0), "ETH": D(0)}
        for row in closed:
            market = self.markets[row["slug"]]
            pnl = num(row["pnl"])
            net_round[row["slug"]] += pnl
            net_session[et_date(market["start"]).isoformat()] += pnl
            net_asset[market["asset"]] += pnl
        orders = [o for o in state["orders"].values() if o["slug"] in paired and o["action"] == "buy"]
        fills = sum(num(o["filled"]) > 0 for o in orders)
        net = sum(net_round.values(), D(0))
        all_net = sum((num(row["pnl"]) for row in state["blotter"]), D(0))
        cash_difference = num(state["cash"]) - START_CASH - all_net
        reconciled = not state["positions"] and not engine.active_orders("paper") and abs(cash_difference) <= D(".01")
        return dict(net=net, net_per_eligible_round=net / len(paired) if paired else None,
                    fees=sum((num(row["fees"]) for row in closed), D(0)), entry_orders=len(orders),
                    filled_entries=fills, fill_rate=fills / len(orders) if orders else None,
                    max_realized_drawdown=drawdown([(r["slug"], num(r["pnl"])) for r in closed]),
                    worst_session=min(net_session.values(), default=None), net_by_market=dict(net_round),
                    net_by_asset=net_asset, net_by_session=net_session,
                    open_positions=len(state["positions"]), working_orders=len(engine.active_orders("paper")),
                    cash_difference=cash_difference, reconciled=reconciled)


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
                           positive_lower_bound=bound is not None and bound > 0, concentration=trimmed > 0,
                           drawdown=candidate["max_realized_drawdown"] <= base["max_realized_drawdown"],
                           worst_session=bool(dates) and candidate["worst_session"] >= base["worst_session"]))


async def replay(paths, cutoff, limits, output, run_id, compare_exits=False):
    paths = sorted({path.resolve() for path in paths})
    with ExitStack() as stack:
        inputs = [stack.enter_context(closing(frames(path))) for path in paths]
        events = Events(output, run_id)
        study = Study(cutoff, limits, events, stack, compare_exits)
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
