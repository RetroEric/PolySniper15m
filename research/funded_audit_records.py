"""Verify the frozen account extracts and print exposure-weighted breakdowns."""
import asyncio
import collections
import json
import sys
from pathlib import Path

from terminal.engine import reserve
from terminal.venue import Venue, num, yes_side


async def main(root):
    def load(name):
        return json.loads((root / f"{name}.json").read_text())

    ledger = load("ledger")
    orders = ledger["orders"]
    rows = [r for r in load("reconstructed") if r["verified"]] + load("external-verified")
    activities = load("activities")
    fills = collections.defaultdict(list)
    resolutions = collections.defaultdict(list)
    transfers = collections.defaultdict(int)
    seen = set()
    for activity in activities:
        if "trade" in activity:
            trade = activity["trade"]
            fill = trade["aggressorExecution" if trade["isAggressor"] else "passiveExecution"]
            assert fill["id"] not in seen
            seen.add(fill["id"])
            fills[fill["order"]["id"]].append(fill)
        elif "positionResolution" in activity:
            resolutions[activity["positionResolution"]["marketSlug"]].append(activity)
        elif "accountBalanceChange" in activity:
            change = activity["accountBalanceChange"]
            transfers[activity["type"], change["status"]] += num(change["amount"])
    fees = collections.Counter()
    different = matched = 0
    turnover = collections.defaultdict(collections.Counter)
    for o in orders.values():
        executions = fills[o.get("venue_id")]
        q = gross = fee = 0
        for e in executions:
            assert e["order"]["marketSlug"] == o["slug"]
            assert e["order"]["side"] == ("ORDER_SIDE_BUY" if yes_side(o) == "BID" else "ORDER_SIDE_SELL")
            qty, px = num(e["lastShares"]), num(e["lastPx"])
            q += qty
            gross += qty * (px if o["side"] == "UP" else 1 - px)
            fee += num(e["commissionNotionalCollected"])
            fees[str(e["order"].get("commissionsBasisPoints")), str(e["order"].get("makerCommissionsBasisPoints"))] += 1
        assert q == num(o["filled"]) and fee == num(o["fees"])
        matched += len(executions)
        different += gross != num(o["gross"])
        turnover[o["slug"]][yes_side(o)] += q
    print("execution rows, gross exceptions, fee bps fields", matched, different, fees)
    print("account cash activities", dict(transfers))
    def timing(r):
        order = orders[r["entry_id"]]
        elapsed = order["created"] - (order["end"] - int(order["key"].split("-")[1]) * 60)
        return "under 5m" if elapsed < 300 else "5 to <10m" if elapsed < 600 else "10m+"
    for label, group in [("strategy", lambda r:r["source"]), ("market", lambda r:r["key"]),
                         ("side", lambda r:r["side"]), ("entry elapsed", timing), ("exit", lambda r:r["reason"])]:
        groups = collections.defaultdict(list)
        for row in rows:
            groups[group(row)].append(row)
        for key, rr in sorted(groups.items()):
            print(label, key, len({(r["slug"], r["episode"]) for r in rr}),
                  *(f"{sum(num(r[k]) for r in rr):.2f}" for k in ["basis","fees","pnl"]))
    # Previously inspected subset, grouped by the session that originated each holding.
    attempts = {o["id"]: o for o in orders.values() if o["source"] == "late_trend"
                and o["key"] == "ETH-15" and o["action"] == "buy" and o.get("automation_id")
                and o["end"] - 900 >= 1796446800}  # Dec 5 midnight ET
    managed = [r for r in load("reconstructed") if r["verified"] and r["entry_id"] in attempts]
    for guarded in [False, True]:
        kept = {i:o for i,o in attempts.items() if not guarded or reserve(num(o["qty"]), num(o["limit"])) <= 5}
        sessions = dict.fromkeys((o["automation_id"] for o in attempts.values()), 0)
        for r in managed:
            if r["entry_id"] in kept:
                sessions[kept[r["entry_id"]]["automation_id"]] += num(r["pnl"])
        print("historical guard", guarded, "sessions", len(sessions), "worst attributed session", min(sessions.values()))
    venue = object.__new__(Venue)
    async def request(method, path, *, signed, params):
        return {"activities": resolutions[params["marketSlug"]], "eof": True}
    venue.request = request
    confirmed = 0
    for r in ledger["blotter"]:
        if r["reason"] == "Settlement":
            qty = num(r["qty"]) * (1 if r["side"] == "UP" else -1)
            t = turnover[r["slug"]]
            confirmed += await venue.confirmed_resolution(r["slug"], qty, t["BID"], t["ASK"], num(r["exit"]))
    print("settlement gate confirmed", confirmed)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
