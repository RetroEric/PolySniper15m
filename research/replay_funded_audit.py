"""Offline current-funded-path replay of the frozen ETH-15 capture protocol."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from terminal.engine import D, Engine, Ledger, TradeError, fee_total, reserve
from terminal.venue import (
    AccountBalance,
    OrderPlacement,
    ResolutionCheck,
    levels_for,
    num,
)


class ReplayEngine(Engine):
    def validate_funded_entry(self, order, session):
        super().validate_funded_entry(order, session)
        now = self.clock()
        slug = order["slug"]
        book = self.books[slug]
        self.eligible_rounds.add(slug)
        if book["bid"] and book["ask"]:
            self.depth_checks.add((slug, now + self.venue.delay, min(order["expiry"], order["end"])))
        else:
            self.missing_depth.add(slug)
        if self.guard and reserve(num(order["qty"]), num(order["limit"])) > 5:
            raise TradeError("Study guard skipped an entry above $5")


class OfflineExchange:
    signer = object()  # Sentinel for the engine. No network client or credentials.

    def __init__(self, delay, fraction):
        self.delay = delay
        self.fraction = fraction
        self.pending = {}
        self.reports = {}
        self.payouts = {}
        self.arrivals = 0

    async def balance(self):
        return AccountBalance(num(self.engine.state("live")["cash"]))

    async def net(self, slug):
        pos = self.engine.state("live")["positions"].get(slug)
        return num(pos["qty"]) * (1 if pos["side"] == "UP" else -1) if pos else D(0)

    async def open_ids(self, slug):
        return {key for key, o in self.pending.items() if o["slug"] == slug}

    async def preview(self, order, *, manual):
        return None

    async def place(self, order, *, before_send):
        before_send()
        assert order["kind"] == "immediate"
        key = order["id"]
        self.pending[key] = order.copy()
        self.reports[key] = ("working", D(0), D(0), D(0))
        return OrderPlacement(key)

    async def get(self, order, venue_id):
        return self.reports[venue_id]

    async def settlement(self, slug):
        return self.payouts.get(slug)

    async def check_resolution(self, slug, signed_qty, bought, sold, payout, *, recovered_entry=False):
        # Single simulated owner, with settlement supplied only on its receipt tick.
        if slug not in self.payouts:
            return ResolutionCheck.MISSING
        if bought - sold != signed_qty:
            return ResolutionCheck.POSITION_MISMATCH
        return ResolutionCheck.CONFIRMED

    def arrive(self, now, book):
        for key, order in list(self.pending.items()):
            arrival = order["submitted_at"] + self.delay
            if now < arrival:
                continue
            chunks = []
            if now < min(order["expiry"], order["end"]) and now <= arrival + 5:
                if (not book or book["slug"] != order["slug"] or not book["open"]
                        or min(book["time"], book["observed"]) < arrival
                        or max(book["time"], book["observed"]) > now):
                    continue
                self.arrivals += 1
                levels = [(px, q * self.fraction) for px, q in levels_for(book, order["side"], order["action"])]
                chunks = self.engine.cross(order, levels, num(order["qty"]))
            qty = sum((q for q, _ in chunks), D(0))
            gross = sum((q * px for q, px in chunks), D(0))
            status = "filled" if qty == num(order["qty"]) else "canceled"
            self.reports[key] = status, qty, gross / qty if qty else D(0), fee_total(chunks)
            del self.pending[key]


async def run(path, *, display=True):
    with tempfile.TemporaryDirectory() as tmp, path.open() as stream:
        clock = [0.]
        arms = {}
        peaks = {}
        slugs = set()
        start = None
        for line in stream:
            tick = json.loads(line)
            now = tick["time"]
            if start is None:
                start = clock[0] = now
                for delay, fraction in [(1, D(1)), (3, D(".5"))]:
                    for guard in [False, True]:
                        name = f"{delay}s-{'guard' if guard else 'base'}"
                        venue = OfflineExchange(delay, fraction)
                        engine = ReplayEngine(Ledger(Path(tmp) / name), venue, clock=lambda: clock[0],
                                              late_trend_journal=False)
                        venue.engine = engine
                        engine.guard = guard
                        engine.eligible_rounds = set()
                        engine.missing_depth = set()
                        engine.depth_checks = set()
                        engine.state("live").update(account="offline", cash="200", allocation="200")
                        await engine.halt("live", False)
                        await engine.arm_funded_automation(markets={"ETH-15"}, strategies={"late_trend"},
                            budget=D(10), max_orders=500, duration_minutes=60, late_trend_percent=D(10),
                            late_trend_start_after=510, late_trend_rug_test=True, late_trend_slow_reversal=True,
                            late_trend_dynamic_sizing=False, hypervisor_cap=False, max_spread=D(".02"))
                        arms[name] = engine
                        peaks[name] = D(0)
            if now > start + 2400:
                break
            assert now >= clock[0]
            clock[0] = now
            market, book = tick["market"], tick["book"]
            if book:
                book = {**book, **{k: [(num(px), num(q)) for px, q in book[k]] for k in ("bid", "ask")}}
            for name, engine in arms.items():
                if market:
                    slugs.add(market["slug"])
                    engine.active["ETH-15"] = market["slug"]
                    engine.markets[market["slug"]] = market
                if tick["reference"]:
                    engine.update_reference({"ETH": tick["reference"]})
                if book:
                    engine.update_book(book)
                for slug, payout in tick["settlements"].items():
                    engine.venue.payouts[slug] = num(payout)
                    engine.settlement_attempts.pop(("live", slug), None)
                for check in tuple(engine.depth_checks):
                    slug, arrival, expiry = check
                    if now >= expiry or now > arrival + 5:
                        engine.missing_depth.add(slug)
                    elif (book and book["slug"] == slug and book["open"] and book["bid"] and book["ask"]
                          and arrival <= min(book["time"], book["observed"])
                          and max(book["time"], book["observed"]) <= now):
                        pass
                    else:
                        continue
                    engine.depth_checks.remove(check)
                engine.venue.arrive(now, book)
                await engine.maintain()
                peaks[name] = max(peaks[name], engine.metrics("live")["exposure"])
        if start is None:
            raise ValueError(f"Empty capture: {path}")
        results = {}
        if display:
            print("Observed rounds", len(slugs), "first/last receipt", start, clock[0])
        for name, engine in arms.items():
            state = engine.state("live")
            buys = [o for o in state["orders"].values() if o["action"] == "buy"]
            peak = net = dd = D(0)
            for row in state["blotter"]:
                net += num(row["pnl"])
                peak = max(peak, net)
                dd = max(dd, peak - net)
            results[name] = {
                "closes": [(row["slug"], num(row["pnl"])) for row in state["blotter"]],
                "flat": not state["positions"] and not engine.venue.pending
                        and engine.metrics("live")["exposure"] == 0,
                "cash_difference": num(state["cash"]) - D(200) - net,
                "attempts": len(buys), "fills": sum(num(o["filled"]) > 0 for o in buys),
                "peak_exposure": peaks[name],
                "eligible": engine.eligible_rounds,
                "missing_depth": engine.missing_depth | {slug for slug, _, _ in engine.depth_checks},
            }
            if display:
                print(name, "net/dd", net, dd, "filled/attempted", sum(num(o["filled"]) > 0 for o in buys),
                  len(buys), "peak exposure", peaks[name], "ending exposure", engine.metrics("live")["exposure"],
                  "arrival books/orders", engine.venue.arrivals, len(state["orders"]))
            engine.ledger.conn.close()
        return start, slugs, results


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
