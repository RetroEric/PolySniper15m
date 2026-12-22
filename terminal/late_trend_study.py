"""Collect public ETH-15 snapshots and run matched, isolated paper arms."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from collections import Counter
from pathlib import Path

from .engine import D, EXPOSURE, LATE_TREND, REPLAY_PAPER_SETTINGS, Engine, Ledger, TradeError, jsonify, validate_late_trend_start
from .venue import Venue, VenueError, num


class PaperSettlements:
    signer = None

    def __init__(self):
        self.payouts = {}

    async def settlement(self, slug):
        return self.payouts.get(slug)


def make_arm(path, settlements, clock, *, budget, starts_after, guard=False):
    engine = Engine(Ledger(path, paper_defaults=REPLAY_PAPER_SETTINGS), settlements, demo=True, clock=clock, late_trend_journal=False,
                    paper_eth15_entry_guard=guard)
    engine.running[LATE_TREND] = True
    engine.state("paper").update(
        cash="200", per_buy_limit=str(budget), late_trend_percent="10",
        late_trend_start_after=starts_after, late_trend_rug_test=True, late_trend_slow_reversal=True,
    )
    engine.ledger.save("paper")
    return engine


async def apply_tick(arms, settlements, tick):
    market, book = tick["market"], tick["book"]
    if book:
        book = {**book, **{side: [(num(px), num(qty)) for px, qty in book[side]] for side in ("bid", "ask")}}
    for slug, value in tick["settlements"].items():
        settlements.payouts[slug] = num(value)
    for arm in arms.values():
        if market:
            arm.active["ETH-15"] = market["slug"]
            arm.markets[market["slug"]] = market
        if tick["reference"]:
            arm.update_reference({"ETH": tick["reference"]})
        if book:
            arm.update_book(book)
        # The official payout supersedes an earlier pending-settlement retry.
        for slug in tick["settlements"]:
            arm.settlement_attempts.pop(("paper", slug), None)
        await arm.maintain()


async def collect_ticks(venue, deadline):
    market = None
    next_discovery = 0
    pending = {}
    latest = {}
    while (start := time.time()) < deadline:
        errors = {}
        request_times = {}

        async def read(label, lookup):
            requested = time.time()
            try:
                return await lookup()
            except (VenueError, ValueError, KeyError, ArithmeticError, TypeError) as exc:
                errors[label] = str(exc)
                return None
            finally:
                request_times[label] = [requested, time.time()]

        if market and start >= market["end"]:
            pending[market["slug"]] = start
            market = None
        if market is None and start >= next_discovery:
            market = await read("discover", lambda: venue.discover("ETH", 15))
            next_discovery = time.time() + 3
        raw_reference, book = await asyncio.gather(
            read("reference", lambda: venue.reference(18 if latest else 930)),
            read("book", lambda: venue.book(market["slug"], fresh=True)) if market else asyncio.sleep(0),
        )
        reference = [point for point in (raw_reference or {}).get("ETH", []) if latest.get(point["time"]) != point]
        latest.update((point["time"], point) for point in reference)
        latest = {stamp: point for stamp, point in latest.items() if stamp >= start - 1800}
        payouts = {}
        for slug, retry_at in list(pending.items()):
            if time.time() >= retry_at:
                payout = await read(f"settlement:{slug}", lambda: venue.settlement(slug))
                if payout is None:
                    pending[slug] = time.time() + 20
                else:
                    payouts[slug] = payout
                    del pending[slug]
                break
        yield {"time": time.time(), "market": market, "book": book, "reference": reference,
               "settlements": payouts, "errors": errors, "request_times": request_times}
        await asyncio.sleep(max(0, 1 - (time.time() - start)))


async def replay_ticks(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


async def run(args):
    args.directory.mkdir(mode=0o700)
    now = [0.]
    settlements = PaperSettlements()
    arms = {}
    venue = None if args.replay else Venue()
    try:
        for name in ("baseline", "guarded") if args.compare else ("baseline",):
            arms[name] = make_arm(args.directory / f"{name}.sqlite", settlements, lambda: now[0],
                                  budget=args.budget, starts_after=args.start_after, guard=name == "guarded")
        (args.directory / "settings.json").write_text(jsonify({
            "market": "ETH-15", "arms": list(arms), "per_buy_limit": args.budget, "start_after": args.start_after,
            "rug_cash_out": True, "slow_reversal": True, "minutes": args.minutes,
            "replay": str(args.replay) if args.replay else None,
        }) + "\n")
        ticks = replay_ticks(args.replay) if args.replay else collect_ticks(venue, time.time() + 60 * args.minutes)
        prior_signals = {}
        print(f"Running {' and '.join(arms)} in {args.directory}", flush=True)
        with (args.directory / "market-ticks.jsonl").open("w", buffering=1) as capture, (
            args.directory / "decisions.jsonl"
        ).open("w", buffering=1) as decisions:
            async for tick in ticks:
                if tick["time"] < now[0]:
                    raise ValueError("Study ticks must be in receipt order")
                now[0] = tick["time"]
                capture.write(jsonify(tick) + "\n")
                await apply_tick(arms, settlements, tick)
                for name, arm in arms.items():
                    signal = arm.signals.get(("ETH-15", LATE_TREND))
                    if not signal:
                        continue
                    key = (signal["slug"], signal["side"], signal["status"])
                    if prior_signals.get(name) != key:
                        prior_signals[name] = key
                        decisions.write(jsonify({"arm": name, **signal}) + "\n")
        for name, arm in arms.items():
            paper = arm.state("paper")
            orders = Counter((order["action"], order["state"]) for order in paper["orders"].values())
            print(f"{name} · {dict(orders)} · {len(paper['blotter'])} closes · "
                  f"${sum((num(row['pnl']) for row in paper['blotter']), D(0)):.2f} realized", flush=True)
    finally:
        for arm in arms.values():
            arm.ledger.conn.close()
        if venue:
            await venue.http.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory for isolated paper ledgers and frames")
    parser.add_argument("--compare", action="store_true", help="Run the default-off $5 guard beside the baseline")
    parser.add_argument("--budget", type=num, default=D("10"), help="Paper per-buy budget ceiling")
    parser.add_argument("--start-after", type=int, default=510, help="Seconds into the window")
    parser.add_argument("--minutes", type=float, default=1440, help="Duration for public capture")
    parser.add_argument("--replay", type=Path, help="Replay a saved market-ticks.jsonl file instead of polling")
    args = parser.parse_args()
    if not D(".01") <= args.budget <= EXPOSURE or not 0 < args.minutes <= 1440:
        parser.error(f"Use a positive duration of at most 1440 minutes and a budget from $0.01 to ${EXPOSURE}")
    try:
        validate_late_trend_start(args.start_after)
    except TradeError as exc:
        parser.error(str(exc))
    os.umask(0o077)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
