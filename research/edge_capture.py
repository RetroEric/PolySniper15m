"""Public-only inputs for the Roundline edge study."""
import asyncio
import json
import time
from datetime import UTC, datetime

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from terminal.engine import jsonify
from terminal.venue import Venue, VenueError, epoch, num

COINBASE = "wss://advanced-trade-ws.coinbase.com"
ASSETS = ("BTC", "ETH")
INPUT_ERRORS = (VenueError, ValueError, TypeError, KeyError, ArithmeticError, OSError)


class Capture:
    def __init__(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.session = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        self.day = self.stream = None
        self.counts = {}

    def write(self, kind, data):
        receipt = time.time()
        day = datetime.fromtimestamp(receipt, UTC).date()
        if self.day != day:
            self.close()
            self.stream = (self.folder / f"{day}-{self.session}.jsonl").open("x", encoding="utf-8")
            self.day = day
        self.stream.write(jsonify(dict(version=1, received=receipt, kind=kind, data=data)) + "\n")
        self.stream.flush()
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def close(self):
        if self.stream:
            self.stream.close()
            self.stream = None


async def poll_market(venue, capture, asset, pending):
    current = None
    while True:
        try:
            if current is None or time.time() >= current["end"]:
                current = await venue.discover(asset, 15)
                if current:
                    capture.write("market", current)
                    pending[current["slug"]] = current["end"]
                else:
                    capture.write("gap", dict(source="polymarket", asset=asset, reason="round_unavailable"))
            if current:
                snapshot = await venue.book(current["slug"], fresh=True)
                capture.write("book", snapshot)
        except INPUT_ERRORS as exc:
            capture.write("gap", dict(source="polymarket", asset=asset, reason=type(exc).__name__))
        await asyncio.sleep(1)


async def poll_reference(venue, capture):
    latest = {}
    while True:
        try:
            series = await venue.reference(18 if latest else 930)
            for asset in ASSETS:
                points = sorted(series.get(asset, ()), key=lambda row: row["time"])
                if not points or time.time() - points[-1]["time"] > 5:
                    capture.write("gap", dict(source="polymarket_index", asset=asset, reason="stale_index"))
                for point in points:
                    if point["time"] > latest.get(asset, 0) and point["time"] <= time.time():
                        capture.write("reference", {"asset": asset, **point})
                        latest[asset] = point["time"]
        except INPUT_ERRORS as exc:
            capture.write("gap", dict(source="polymarket_index", reason=type(exc).__name__))
        await asyncio.sleep(1)


async def poll_settlements(venue, capture, pending):
    while True:
        for slug, end in list(pending.items()):
            if end > time.time():
                continue
            try:
                payout = await venue.settlement(slug)
                if payout is not None:
                    capture.write("settlement", dict(slug=slug, payout=payout))
                    del pending[slug]
            except INPUT_ERRORS as exc:
                capture.write("gap", dict(source="polymarket_settlement", slug=slug, reason=type(exc).__name__))
        await asyncio.sleep(15)


def coinbase_rows(message):
    if message.get("channel") != "ticker":
        return
    for event in message["events"]:
        for ticker in event["tickers"]:
            asset, _, currency = ticker["product_id"].partition("-")
            if asset in ASSETS and currency == "USD":
                price = num(ticker["price"])
                if price > 0:
                    yield dict(source="coinbase", asset=asset, time=epoch(ticker["time"] if ticker.get("time") else message["timestamp"]), price=price)


async def spot_stream(capture):
    delay = 1
    while True:
        try:
            async with connect(COINBASE, open_timeout=8, close_timeout=2) as socket:
                for channel in ("ticker", "heartbeats"):
                    await socket.send(json.dumps(dict(type="subscribe", channel=channel,
                                                      product_ids=[f"{asset}-USD" for asset in ASSETS])))
                while True:
                    message = json.loads(await asyncio.wait_for(socket.recv(), timeout=8))
                    if message.get("type") == "error":
                        raise ValueError("Coinbase subscription error")
                    for row in coinbase_rows(message):
                        capture.write("spot", row)
                    delay = 1
        except (*INPUT_ERRORS, WebSocketException, TimeoutError) as exc:
            capture.write("gap", dict(source="coinbase", reason=type(exc).__name__))
        await asyncio.sleep(delay)
        delay = min(30, delay * 2)


async def capture_public(folder, seconds):
    capture = Capture(folder)
    venue = Venue()
    pending = {}
    tasks = [
        *(asyncio.create_task(poll_market(venue, capture, asset, pending)) for asset in ASSETS),
        asyncio.create_task(poll_reference(venue, capture)),
        asyncio.create_task(poll_settlements(venue, capture, pending)),
        asyncio.create_task(spot_stream(capture)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await venue.http.aclose()
        capture.close()
    return capture.counts
