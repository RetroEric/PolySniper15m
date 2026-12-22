"""Compare paper strategy exits on a chronological Roundline venue recording."""
import argparse
import asyncio
import json
from decimal import Decimal
from pathlib import Path

from terminal import feeds, knn_exit
from terminal.late_trend_study import PaperSettlements, apply_tick, replay_ticks
from terminal.engine import Engine, Ledger, REPLAY_PAPER_SETTINGS, STRATEGIES


async def replay_capture(path, engine, venue, clock):
    async for tick in replay_ticks(path):
        clock[0] = tick["time"]
        await apply_tick({"paper": engine}, venue, tick)
        for slug, payout in tick["settlements"].items():
            engine.record("settlement", {"slug": slug, "payout": payout})
    return venue.payouts


def compare(path, cutoff, strategy, margin):
    markets = {}
    last = 0
    capture = False
    with path.open() as stream:
        for line in stream:
            frame = json.loads(line)
            capture = "received" not in frame
            timestamp = frame["time"] if capture else frame["received"]
            if timestamp < last:
                raise ValueError("Recording must be ordered by receipt time")
            last = timestamp
            market = frame.get("market") if capture else frame["data"] if frame["kind"] == "market" else None
            if market:
                markets[market["slug"]] = market
    results = {}
    for arm in ("baseline", "knn"):
        clock = [0.]
        ledger = Ledger(":memory:", paper_defaults=REPLAY_PAPER_SETTINGS)
        try:
            venue = PaperSettlements() if capture else feeds.DemoVenue()
            engine = Engine(ledger, venue, demo=True, clock=lambda: clock[0],
                            knn_margin=margin if arm == "knn" else None)
            engine.running[strategy] = True
            if engine.knn:
                engine.knn.training_cutoff = engine.knn.trade_from = cutoff
            payouts = asyncio.run(replay_capture(path, engine, venue, clock) if capture else
                                 feeds.replay(path, engine, lambda t: clock.__setitem__(0, t)))
            heldout = {s for s in payouts if s in markets and markets[s]["start"] >= cutoff}
            rows = [r for r in engine.state("paper")["blotter"] if r["slug"] in heldout]
            pnl = peak = drawdown = upside = Decimal(0)
            fires = 0
            for row in rows:
                pnl += Decimal(row["pnl"])
                peak = max(peak, pnl)
                drawdown = max(drawdown, peak - pnl)
            orders = engine.state("paper")["orders"].values()
            for order in orders:
                if order["source"] != knn_exit.SOURCE or order["slug"] not in heldout or not Decimal(order["filled"]):
                    continue
                fires += 1
                payout = payouts[order["slug"]]
                held = payout if order["side"] == "UP" else 1 - payout
                upside += max(0, held * Decimal(order["filled"]) - Decimal(order["gross"]) + Decimal(order["fees"]))
            positions = {row["slug"] for row in rows}
            results[arm] = dict(settled_holdout_rounds=len(heldout), traded_holdout_rounds=len(positions),
                                net_pnl=str(pnl), max_realized_drawdown=str(drawdown),
                                filled_knn_exits=fires, upside_forgone=str(upside))
            if engine.knn:
                results[arm]["training_rounds"] = ledger.conn.execute(
                    "SELECT COUNT(DISTINCT slug) FROM knn_examples WHERE settled<?", (cutoff,)).fetchone()[0]
        finally:
            ledger.conn.close()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path)
    parser.add_argument("--cutoff", type=float, required=True, help="First test round start, Unix seconds")
    parser.add_argument("--strategy", choices=STRATEGIES, default="late_trend")
    parser.add_argument("--margin", type=float, default=.01)
    args = parser.parse_args()
    print(json.dumps(compare(args.recording, args.cutoff, args.strategy, args.margin), indent=2))
