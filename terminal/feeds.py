from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from bisect import bisect_left
from collections import Counter, defaultdict

from .engine import LATE_TREND_MINUTES, MARKET_KEYS, RETIRED_MARKET_KEYS, D, quote_age
from .venue import VenueError, epoch, num, parse_account_balance, parse_book

log = logging.getLogger("roundline")


async def cycle(engine, lookup, label, every, *, error_interval=None):
    interval = every if callable(every) else lambda: every
    delay = interval()
    while True:
        try:
            await lookup()
            delay = interval()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if label == "Trade worker":
                log.error("Trade worker cycle failed (%s). Retrying.", type(exc).__name__)
            else:
                log.debug("%s waiting (%s)", label, type(exc).__name__)
            if error_interval:
                engine.feed_note = f"{label} delayed"
            delay = min(error_interval or 20, max(interval(), delay * 2))
        await asyncio.sleep(delay)


async def discover(engine, key, *, expected_slug=None):
    now = engine.clock()
    slug = engine.active.get(key)
    old = engine.markets.get(slug)
    if old and now < old["end"] and (expected_slug is None or slug == expected_slug):
        return
    engine.active.pop(key, None)
    asset, minutes = key.split("-")
    market = await engine.venue.discover(asset, int(minutes))
    if market and (expected_slug is None or market["slug"] == expected_slug):
        engine.active[key] = market["slug"]
        engine.markets[market["slug"]] = market
        engine.record("market", market)
        engine.feed_note = "Polymarket US"
        if len(engine.markets) > 30:
            held = {p["slug"] for state in engine.ledger.data.values() for p in state["positions"].values()}
            keep = set(engine.active.values()) | held
            for item in list(engine.markets):
                if item not in keep and engine.markets[item]["end"] < now - 1800:
                    engine.markets.pop(item, None)
                    engine.books.pop(item, None)
                    engine.tape.pop(item, None)
                    engine.midpoints.pop(item, None)
                    engine.range_midpoints.pop(item, None)


async def book(engine, key):
    slug = engine.active.get(key)
    if not slug:
        return
    current = engine.books.get(slug)
    now = engine.clock()
    if (current and current["source"] == "WebSocket" and -1 <= quote_age(current, now) < 3
            and -1 <= now - current["time"] <= 5):
        return
    snapshot = await engine.venue.book(slug, fresh=True)
    if engine.active.get(key) == slug:
        engine.update_book(snapshot)
        engine.feed_note = "Polymarket US"


def retired_rounds(engine):
    now = engine.clock()
    held = {p["key"]: p["slug"] for state in engine.ledger.data.values() for p in state["positions"].values()
            if p["key"] in RETIRED_MARKET_KEYS and p["end"] > now}
    for key in RETIRED_MARKET_KEYS:
        if key not in held:
            engine.active.pop(key, None)
    return held


async def retired_books(engine):
    async def refresh(key, slug):
        if engine.active.get(key) != slug:
            await discover(engine, key, expected_slug=slug)
        if engine.active.get(key) == slug:
            await book(engine, key)

    results = await asyncio.gather(
        *(refresh(key, slug) for key, slug in retired_rounds(engine).items()), return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def references(engine):
    history = await engine.venue.reference(930 if not engine.reference else 18)
    engine.update_reference(history)


def record_trade(engine, data):
    slug = data["marketSlug"]
    if slug not in engine.active.values():
        return
    row = {
        "time": epoch(data["tradeTime"]), "price": str(num(data["price"])), "size": str(num(data["quantity"])),
        "tone": "up" if (data.get("taker") or {}).get("intent") in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT") else "down",
    }
    if not engine.tape[slug] or engine.tape[slug][0] != row:
        engine.tape[slug].appendleft(row)


async def market_stream(engine):
    while True:
        slugs = sorted(engine.active.values())
        if not slugs or engine.venue.signer is None:
            await asyncio.sleep(1)
            continue
        stream = engine.venue.stream("markets", [("MARKET_DATA", slugs), ("TRADE", slugs)])
        task = asyncio.create_task(anext(stream))
        try:
            while slugs == sorted(engine.active.values()) and engine.venue.signer is not None:
                await asyncio.wait({task}, timeout=1)
                if not task.done():
                    continue
                message = task.result()
                task = asyncio.create_task(anext(stream))
                if "marketData" in message:
                    raw = message["marketData"]
                    if raw.get("marketSlug") in slugs:
                        engine.update_book(parse_book(raw, raw["marketSlug"], source="WebSocket"))
                if "trade" in message:
                    record_trade(engine, message["trade"])
        except Exception as exc:
            log.debug("Market stream reconnecting (%s)", type(exc).__name__)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await stream.aclose()
        await asyncio.sleep(1)


async def private_stream(engine):
    while True:
        if engine.venue.signer is None:
            await asyncio.sleep(1)
            continue
        try:
            subscriptions = [("ORDER", []), ("POSITION", []), ("ACCOUNT_BALANCE", [])]
            async for data in engine.venue.stream("private", subscriptions):
                engine.private_online = True
                if "orderSubscriptionUpdate" in data or "orderSubscriptionSnapshot" in data:
                    engine.order_poll.clear()
                balance = data.get("accountBalancesSnapshot", {}).get("balances", [])
                after = data.get("accountBalancesUpdate", {}).get("balanceChange", {}).get("afterBalance")
                if after:
                    balance = [after]
                for row in balance:
                    if row.get("currency") == "USD":
                        engine.update_account_balance(parse_account_balance(row))
        except Exception as exc:
            log.debug("Private stream reconnecting (%s)", type(exc).__name__)
        finally:
            engine.private_online = False
        await asyncio.sleep(2)


async def record_settlements(engine, *, research_venue=None):
    now = engine.clock()
    journal = engine.ledger.late_trend
    research_due = journal.due(now) if engine.late_trend_journal else []
    for model in (engine.knn, engine.live_knn):
        if not model:
            continue
        for slug in model.pending(now):
            if now >= engine.settlement_attempts.get(("knn", slug), 0):
                research_due.append(slug)
                engine.settlement_attempts["knn", slug] = now + 60
    prices = engine.ledger.prices
    price_due = set(prices.due(now))
    research_due.extend(sorted(price_due))
    timing = engine.ledger.late_trend_timing
    timing_due = timing.due(now)
    research_due.extend(sorted(timing_due))
    venue = research_venue or engine.venue
    for slug in dict.fromkeys(research_due):
        journal.tried(slug, now)
        if slug in price_due:
            prices.tried(slug, now)
        if slug in timing_due:
            timing.tried(slug, now)
        try:
            payout = await venue.settlement(slug)
        except (VenueError, ValueError, ArithmeticError, TypeError, KeyError):
            continue
        if payout is not None:
            engine.record("settlement", {"slug": slug, "payout": payout})
    if not engine.recording:
        return
    for market in list(engine.markets.values()):
        slug = market["slug"]
        key = ("recording", slug)
        if (market["end"] > now or slug in research_due or slug in engine.recorded_settlements
                or now < engine.settlement_attempts.get(key, 0)):
            continue
        engine.settlement_attempts[key] = now + 30
        payout = await engine.venue.settlement(slug)
        if payout is not None:
            engine.record("settlement", {"slug": slug, "payout": payout})


async def relay_pull(engine):
    from .webhooks import message_adapter
    url, token = os.getenv("ROUNDLINE_RELAY_URL"), os.getenv("ROUNDLINE_RELAY_TOKEN")
    if not url or not token:
        return
    if not url.startswith("https://"):
        engine.relay_status = "Relay requires HTTPS"
        return
    try:
        response = await engine.venue.http.get(url.rstrip("/") + "/queue",
                                                headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        batch = [message_adapter.validate_python(row).model_dump() for row in response.json()["alerts"]]
        if batch:
            engine.ledger.import_alerts(batch)
            ack = await engine.venue.http.post(url.rstrip("/") + "/ack",
                    headers={"Authorization": f"Bearer {token}"}, json={"ids": [row["id"] for row in batch]})
            ack.raise_for_status()
        engine.relay_status = "Relay connected"
    except Exception:
        engine.relay_status = "Relay unreachable"
        raise


class DemoVenue:
    """Synthetic quotes and index values for an isolated, offline walkthrough."""
    signer = None

    async def settlement(self, slug):
        asset, minutes, start = slug.split("-")[-3:]
        return D(int(demo_price(asset, int(start) + int(minutes) * 60) >= demo_price(asset, int(start))))


def demo_price(asset, t):
    anchor, amplitude = (59480, 62) if asset == "BTC" else (1825, 6)
    return round(anchor + amplitude * (0.8 * math.sin(t / 24) + 0.65 * math.sin(t / 9) + 0.6 * math.cos(t / 76)), 2)


async def demo_tick(engine):
    now = int(engine.clock())
    series = {}
    for asset in ("BTC", "ETH"):
        length = 900 if not engine.reference[asset] else 1
        rows = []
        for stamp in range(now - length, now + 1):
            before, after = demo_price(asset, stamp - 1), demo_price(asset, stamp)
            rows.append({"time": stamp, "open": before, "high": max(before, after),
                         "low": min(before, after), "close": after})
        series[asset] = rows
    engine.update_reference(series)
    retired = retired_rounds(engine)
    for key in (*MARKET_KEYS, *retired):
        asset, minutes = key.split("-")
        length = int(minutes) * 60
        start = now // length * length
        slug = f"demo-{key}-{start}"
        if key in retired and retired[key] != slug:
            continue
        target = demo_price(asset, start)
        if engine.active.get(key) != slug:
            engine.active[key] = slug
            market = {"slug": slug, "asset": asset, "minutes": int(minutes), "start": start, "end": start + length,
                      "index": "Synthetic", "target": str(target), "tick": "0.01", "step": "0.01", "minimum": "0.01"}
            engine.markets[slug] = market
            engine.record("market", market)
        relative = (demo_price(asset, now) - target) / (67 if asset == "BTC" else 6.5)
        mid = min(85, max(15, round(50 + relative * 25)))
        buy = [(D(mid - 1 - i) / 100, D(12 + (now + 13 * i) % 77)) for i in range(8)]
        sell = [(D(mid + 1 + i) / 100, D(12 + (now + 17 * i) % 91)) for i in range(8)]
        engine.update_book({"slug": slug, "bid": buy, "ask": sell, "open": True, "time": now,
                            "source": "Synthetic", "volume": str(600 + now % 600)})
        for stamp in range(now if engine.tape[slug] else now - 15, now + 1):
            engine.tape[slug].appendleft({"time": stamp, "price": str(D(mid + stamp % 5 - 2) / 100),
                                          "size": str(2 + stamp % 37), "tone": "up" if stamp % 3 else "down"})
    engine.feed_note = "Synthetic walkthrough"


class ReplayCoverage:
    def __init__(self):
        self.frames = 0
        self.two_sided = set()
        self.references = defaultdict(set)

    def observe(self, kind, data):
        self.frames += 1
        if kind == "book" and data["bid"] and data["ask"]:
            self.two_sided.add(data["slug"])
        elif kind == "reference":
            self.references[data["asset"]].add(data["time"])

    def report(self, engine, payouts):
        orders = Counter(order["slug"] for order in engine.state("paper")["orders"].values())
        references = {asset: sorted(times) for asset, times in self.references.items()}
        groups = {}
        for slug, market in engine.markets.items():
            asset = market["asset"]
            key = f"{asset}-{market['minutes']}"
            group = groups.setdefault(key, {
                "rounds": 0, "two_sided_book": 0, "in_round_reference": 0,
                "both_inputs": 0, "official_payout": 0, "order_attempts": 0,
            })
            times = references.get(asset, ())
            index = bisect_left(times, market["start"])
            has_reference = index < len(times) and times[index] < market["end"]
            has_book = slug in self.two_sided
            group["rounds"] += 1
            group["two_sided_book"] += has_book
            group["in_round_reference"] += has_reference
            group["both_inputs"] += has_book and has_reference
            group["official_payout"] += slug in payouts
            group["order_attempts"] += orders[slug]

        relevant = [group for key, group in groups.items() if key in MARKET_KEYS]
        if not self.frames:
            status = "empty_input"
        elif not groups:
            status = "no_market_rounds"
        elif not relevant:
            status = "wrong_interval"
        elif not any(group["two_sided_book"] for group in relevant):
            status = "missing_two_sided_books"
        elif not any(group["both_inputs"] for group in relevant):
            status = "missing_in_round_reference_for_booked_rounds"
        elif not any(group["order_attempts"] for group in relevant):
            status = "observed_inputs_zero_orders"
        else:
            status = "orders_attempted"
        return {"status": status, "strategy_intervals_minutes": [LATE_TREND_MINUTES], "by_market": groups}


async def replay(path, engine, set_clock, *, coverage=None):
    """Replay quote, reference and settlement frames through the paper engine."""
    payouts = {}

    async def settle(slug):
        return payouts.get(slug)

    engine.venue.settlement = settle
    with path.open() as stream:
        for line in stream:
            if not line.strip():
                continue
            frame = json.loads(line)
            set_clock(frame["received"])
            kind, data = frame["kind"], frame["data"]
            if kind == "market":
                key = f"{data['asset']}-{data['minutes']}"
                engine.active[key], engine.markets[data["slug"]] = data["slug"], data
            elif kind == "reference":
                engine.update_reference({data["asset"]: [data]})
            elif kind == "book":
                for side in ("bid", "ask"):
                    data[side] = [(num(p), num(q)) for p, q in data[side]]
                engine.update_book(data)
            elif kind == "settlement":
                payouts[data["slug"]] = num(data["payout"])
                engine.settlement_attempts.pop(("paper", data["slug"]), None)
            if coverage is not None:
                coverage.observe(kind, data)
            await engine.maintain()
            if kind == "settlement":
                engine.record(kind, data)
    return payouts
