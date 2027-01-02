import asyncio
import base64
import json
import time
from datetime import datetime
from decimal import Decimal as D

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from relay import app as relay
from terminal import feeds, late_trend, late_trend_timing, stock_sessions, volatility
from terminal.app import (
    compare_late_trend,
    create_app,
    replay_late_trend_arm,
    run_replay,
    snapshot,
)
from terminal.engine import (
    HOURLY_CASH_OUT,
    HOURLY_LATE_TREND,
    LATE_TREND_HEDGE,
    MARKET_KEYS,
    REPLAY_PAPER_SETTINGS,
    Engine,
    Ledger,
    OffHours,
    TradeError,
    scheduled_strategy,
    validate_schedule,
    estimate_size,
    exit_trigger,
    fee_total,
    jsonify,
    late_trend_threshold,
    reserve,
    strategy_signals,
)
from terminal.late_trend_study import PaperSettlements, apply_tick, make_arm
from terminal.venue import (
    TIF,
    AccountBalance,
    OrderPlacement,
    ResolutionCheck,
    SendBlocked,
    Signer,
    Venue,
    VenueError,
    levels_for,
    utc,
)

START = 1_796_274_300
OFF_MARKET_START = int(datetime.fromisoformat("2026-12-12T16:45:00+00:00").timestamp())


class MockVenue:
    preview_fee = "0.03"
    signer = object()
    payout = None
    unknown = False
    remote_net = D(0)
    working = None

    def __init__(self):
        self.sent = []
        self.canceled = []
        self.previews = []
        self.report = ("working", D(0), D(0), D(0))

    async def balance(self):
        return AccountBalance(D(75), D(80))

    async def net(self, slug):
        return self.remote_net

    async def open_ids(self, slug):
        return self.working or set()

    async def preview(self, order, *, manual=True):
        self.previews.append((order["id"], manual))
        return self.preview_fee

    async def place(self, order, *, before_send):
        before_send()
        self.sent.append(order["id"])
        if self.unknown:
            raise VenueError("Connection was lost")
        return OrderPlacement("mock-order" if len(self.sent) == 1 else f"mock-order-{len(self.sent)}")

    async def get(self, order, order_id):
        return self.report

    async def find_order_id(self, order):
        return None

    async def settlement(self, slug):
        return self.payout

    async def cancel(self, order):
        self.canceled.append(order["venue_id"])


@pytest.fixture
def rig(tmp_path, request):
    now = [START if getattr(request, "param", None) == "round_open" else START + 30]
    sdk = MockVenue()
    # Test individual signals without the optional Hypervisor, momentum or exit rules.
    ledger = (Ledger(tmp_path / "engine.sqlite") if getattr(request, "param", None) == "new_setup"
              else Ledger(tmp_path / "engine.sqlite", paper_defaults={"late_trend_percent": "1"}))
    engine = Engine(ledger, sdk, clock=lambda: now[0])
    market = {
        "slug": "btc-15-test", "asset": "BTC", "minutes": 15, "index": "BRTI", "target": "60000",
        "start": START, "end": START + 900, "tick": ".01", "step": ".01", "minimum": ".01",
    }
    engine.active["BTC-15"] = market["slug"]
    engine.markets[market["slug"]] = market
    book(engine)
    yield engine, sdk, now
    engine.ledger.conn.close()


def book(engine, *, bid=".47", ask=".50", size="20", stamp=None, observed=None, slug="btc-15-test"):
    data = {
        "slug": slug, "bid": [(D(bid), D(size))], "ask": [(D(ask), D(size))], "open": True,
        "time": engine.clock() if stamp is None else stamp, "source": "REST", "volume": "1",
    }
    if observed is not None:
        data["observed"] = observed
    engine.update_book(data)
    return data


def order_payload(**overrides):
    return {
        "mode": "paper", "slug": "btc-15-test", "side": "UP", "action": "buy",
        "kind": "immediate", "budget": "3.00", **overrides,
    }


async def accept(engine, payload):
    preview = await engine.preview(payload)
    return await engine.confirm(preview["token"])


def test_fill_size_preserves_ten_dollar_cap():
    for hundredth in range(1, 100):
        price = D(hundredth) / 100
        qty = estimate_size(D(10), price, D(".01"))
        assert reserve(qty, price) <= 10
    assert fee_total([(D(100), D("0.50"))]) == D("1.74")


def test_paper_partial_ioc_half_cashout_and_delayed_settlement(rig):
    engine, sdk, now = rig
    book(engine, size="2")

    async def workflow():
        buy = await accept(engine, order_payload())
        assert buy["state"] == "canceled" and D(buy["filled"]) == 2
        assert not engine.state("live")["orders"]
        now[0] += 1
        book(engine, bid=".54", ask=".57")
        sell = await accept(engine, order_payload(action="sell", fraction="0.5"))
        assert sell["state"] == "filled" and D(sell["filled"]) == 1
        assert D(engine.state("paper")["positions"]["btc-15-test"]["qty"]) == 1
        assert len(engine.state("paper")["blotter"]) == 1
        now[0] = START + 900
        await engine.maintain()
        assert engine.state("paper")["positions"]
        assert engine.metrics("paper")["equity"] is None
        settlement = snapshot(engine, "paper", "BTC-15")["positions"][0]["settlement"]
        assert settlement["status"] == "Awaiting settlement"
        sdk.payout = D(1)
        now[0] += 21
        await engine.maintain()
        assert not engine.state("paper")["positions"]
        assert engine.state("paper")["blotter"][-1]["reason"] == "Settlement"
        assert engine.metrics("paper")["equity"] > 100

    asyncio.run(workflow())


@pytest.mark.parametrize("filled", [D(0), D(1)])
def test_paper_restarts_cancel_interrupted_ioc(rig, tmp_path, filled):
    engine, sdk, now = rig
    order = engine.draft(order_payload())
    order["state"] = "partial" if filled else "working"
    if filled:
        engine.apply_fill(order, filled, D(".50"), D(0))
    engine.state("paper")["orders"][order["id"]] = order
    engine.ledger.save("paper")

    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.active.update(engine.active)
        restored.markets.update(engine.markets)
        now[0] += 1
        book(restored)
        asyncio.run(restored.maintain())

        stored = restored.state("paper")["orders"][order["id"]]
        assert stored["state"] == "canceled"
        assert D(stored["filled"]) == filled
        assert restored.state("paper")["positions"] == engine.state("paper")["positions"]
        assert restored.state("paper")["cash"] == engine.state("paper")["cash"]
    finally:
        restored.ledger.conn.close()


def test_paper_preview_excludes_depth_already_consumed(rig):
    engine, _, _ = rig
    book(engine, size="2")

    async def workflow():
        buy = await accept(engine, order_payload())
        assert D(buy["filled"]) == 2
        await accept(engine, order_payload(action="sell"))

        preview = await engine.preview(order_payload())
        assert preview["estimated_qty"] == preview["estimated_gross"] == preview["estimated_fee"] == 0
        order = await engine.confirm(preview["token"])
        assert D(order["filled"]) == 0

    asyncio.run(workflow())


def test_recording_failure_does_not_lose_a_settlement(rig, tmp_path, caplog):
    engine, sdk, now = rig
    engine.recording = tmp_path / "missing" / "market.ndjson"

    async def workflow():
        await accept(engine, order_payload())
        now[0] = START + 900
        sdk.payout = D(1)
        await engine.maintain()

        restored = Ledger(tmp_path / "engine.sqlite")
        try:
            assert not restored.data["paper"]["positions"]
            assert [row["reason"] for row in restored.data["paper"]["blotter"]] == ["Settlement"]
        finally:
            restored.conn.close()

        engine.record("settlement", {"slug": "btc-15-test", "payout": sdk.payout})
        assert caplog.text.count("Market recording unavailable") == 1
        engine.recording.parent.mkdir()
        await feeds.record_settlements(engine)
        [line] = engine.recording.read_text().splitlines()
        assert json.loads(line)["kind"] == "settlement"

    asyncio.run(workflow())


def test_resting_limit_requires_later_trade_through_and_cancels_remainder(rig):
    engine, _, now = rig

    async def workflow():
        order = engine.draft(order_payload(kind="limit", limit=".48"), source="scalp")
        await engine.submit(order)
        assert order["state"] == "working"
        now[0] += 1
        book(engine, ask=".48", size="1")
        await engine.maintain()
        assert D(order["filled"]) == 0
        now[0] += 1
        book(engine, bid=".45", ask=".46", size="1")
        await engine.maintain()
        await engine.maintain()
        assert D(order["filled"]) == 1 and order["state"] == "partial"
        assert D(order["gross"]) == D(".48")
        await engine.halt("paper", True)
        assert order["state"] == "canceled"
        assert engine.state("paper")["positions"]

    asyncio.run(workflow())


def test_snapshot_age_preserves_current_uncrossed_book_and_blocks_cached(rig):
    engine, _, now = rig
    now[0] += 30
    book(engine, stamp=now[0] - 29, observed=now[0] - 28)
    with pytest.raises(TradeError, match="fresh"):
        engine.draft(order_payload())
    book(engine, stamp=now[0] - 29, observed=now[0] - 1)
    assert engine.draft(order_payload())["kind"] == "immediate"


def test_quote_is_one_time_and_cannot_roll_into_next_round(rig):
    engine, _, now = rig

    async def workflow():
        preview = await engine.preview(order_payload())
        now[0] += 13
        book(engine)
        with pytest.raises(TradeError, match="expired"):
            await engine.confirm(preview["token"])
        next_preview = await engine.preview(order_payload())
        engine.active.pop("BTC-15")
        with pytest.raises(TradeError, match="fresh"):
            await engine.confirm(next_preview["token"])
        assert not engine.state("paper")["orders"]

    asyncio.run(workflow())


@pytest.mark.parametrize("kind", ["immediate", "limit"])
def test_funded_approval_expires_waiting_for_exchange_throttle(rig, monkeypatch, kind):
    engine, sdk, now = rig
    monkeypatch.setattr(time, "time", lambda: now[0])
    signer = Signer("mock-key", base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode())
    requests = []

    def exchange(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "mock-exchange-order"})

    async def workflow():
        await connect_and_arm_manual(engine)
        preview = await engine.preview(order_payload(mode="live", kind=kind))
        now[0] = preview["deadline"] - 0.25
        book(engine)

        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
            venue = Venue(signer, client)
            monkeypatch.setattr(sdk, "place", venue.place)
            venue.blocked_until = time.monotonic() + 0.5
            order = await engine.confirm(preview["token"])

        assert not requests
        assert order["state"] == "rejected"
        assert "deadline" in order["message"]
        assert order["dispatch_block"] == "rate_limit"
        assert not engine.state("live")["halt"]

    asyncio.run(workflow())


@pytest.mark.parametrize("exits,bid,reason", [
    ({"stop": ".40"}, ".38", "Stop loss"),
    ({"trail": ".08"}, ".54", "Trailing stop"),
    ({"take": ".55"}, ".59", "Take profit"),
    ({"timed": 95}, ".48", "Timed exit"),
])
def test_each_position_exit_uses_bid_and_logs_reason(rig, exits, bid, reason):
    engine, _, now = rig

    async def workflow():
        await accept(engine, order_payload(exits=exits))
        engine.state("paper")["positions"]["btc-15-test"]["high"] = ".63"
        now[0] = START + 810
        book(engine, bid=bid, ask=".65")
        await engine.maintain()
        assert not engine.state("paper")["positions"]
        assert engine.state("paper")["blotter"][-1]["reason"] == reason

    asyncio.run(workflow())


def cash_out_book(engine, side, price, *, size="20", stamp=None):
    price = D(price)
    engine.update_book({
        "slug": "btc-15-test", "open": True, "time": engine.clock() if stamp is None else stamp,
        "observed": engine.clock(), "source": "REST", "volume": "1",
        "bid": [(price, D(size))] if side == "UP" else [],
        "ask": [] if side == "UP" else [(1 - price, D(size))],
    })


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_99_cent_cash_out_applies_to_manual_holdings_with_entries_paused(rig, mode, side):
    from terminal.venue import yes_price, yes_side

    engine, sdk, now = rig

    async def workflow():
        if mode == "live":
            await connect_and_arm_manual(engine)
        entry = await accept(engine, order_payload(mode=mode, side=side))
        quantity = D(entry["qty"])
        if mode == "live":
            sdk.report = ("filled", quantity, D(".50"), D(".03"))
            sdk.remote_net = quantity if side == "UP" else -quantity
            await engine.maintain()
        await engine.halt(mode, True)
        assert engine.state(mode)["positions"]["btc-15-test"]["exits"] == {}

        now[0] += 7
        cash_out_book(engine, side, ".99", stamp=now[0] - 6)
        await engine.maintain()
        now[0] += 1
        cash_out_book(engine, side, ".98")
        await engine.maintain()
        assert len(engine.state(mode)["orders"]) == 1

        now[0] += 1
        cash_out_book(engine, side, ".99")
        await engine.maintain()
        [sell] = [order for order in engine.state(mode)["orders"].values() if order["action"] == "sell"]
        assert sell["source"] == "99¢ cash-out" and sell["kind"] == "immediate"
        assert sell["limit"] == "0.99" and D(sell["qty"]) == quantity and sell["side"] == side
        assert yes_price(sell) == (D(".99") if side == "UP" else D(".01"))
        assert yes_side(sell) == ("ASK" if side == "UP" else "BID")
        if mode == "live":
            assert sdk.sent == [entry["id"], sell["id"]]
            sdk.report = ("filled", quantity, D(".99"), D(0))
            await engine.maintain()
        assert not engine.state(mode)["positions"]
        assert engine.state(mode)["blotter"][-1]["reason"] == "99¢ cash-out"

    asyncio.run(workflow())


def test_99_cent_cash_out_keeps_the_remainder_for_another_qualifying_bid(rig):
    engine, _, now = rig

    async def workflow():
        entry = await accept(engine, order_payload())
        quantity = D(entry["filled"])
        slug = entry["slug"]
        now[0] += 1
        cash_out_book(engine, "UP", ".99", size="1")
        engine.update_book({**engine.books[slug], "bid": [(D(".99"), D(1)), (D(".98"), D(50))]})
        await engine.maintain()
        [first_sale] = [order for order in engine.state("paper")["orders"].values() if order["action"] == "sell"]
        assert first_sale["state"] == "canceled" and D(first_sale["filled"]) == 1
        assert D(engine.state("paper")["positions"][slug]["qty"]) == quantity - 1

        now[0] += 5
        cash_out_book(engine, "UP", ".98")
        await engine.maintain()
        assert len(engine.state("paper")["orders"]) == 2
        now[0] += 1
        cash_out_book(engine, "UP", ".99")
        await engine.maintain()
        assert not engine.state("paper")["positions"]
        exits = engine.state("paper")["blotter"]
        assert [D(item["exit"]) for item in exits] == [D(".99"), D(".99")]

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_late_trend_partial_cash_out_uses_new_depth_only_and_survives_restart(rig, tmp_path, side):
    import io
    from zipfile import ZipFile

    from terminal.trade_context import build

    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    position = slow_position(engine, market, now[0], side, qty="12.22")
    cash_out_book(engine, side, ".99", size=".78")
    asyncio.run(engine.maintain())
    [first] = engine.state("paper")["orders"].values()
    assert first["state"] == "canceled" and D(position["qty"]) == D("11.44")

    # Even a second pass on the same quote must not create a zero-fill IOC.
    with pytest.raises(TradeError, match="executable bid"):
        engine.draft(order_payload(action="sell", side=side, limit=".99"), source="99¢ cash-out")
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.active["BTC-15"] = slug
        restored.markets[slug] = market
        now[0] += .5
        cash_out_book(restored, side, ".99")
        asyncio.run(restored.maintain())
        state = restored.state("paper")
        assert len(state["orders"]) == 1
        now[0] += .5
        cash_out_book(restored, side, ".98")
        asyncio.run(restored.maintain())
        assert not state["positions"]
        assert [D(row["qty"]) for row in state["blotter"]] == [D(".78"), D("11.44")]
        assert [D(row["exit"]) for row in state["blotter"]] == [D(".99"), D(".98")]
    finally:
        restored.ledger.conn.close()

    with ZipFile(io.BytesIO(build(tmp_path / "engine.sqlite", now[0], False, None))) as archive:
        first, retry = map(json.loads, archive.read("paper/orders.ndjson").splitlines())
        assert D(first["cash_out_depth"]) == D(".78") and D(retry["cash_out_depth"]) == 20
        assert retry["trigger_book_time"] > first["trigger_book_time"]
        for row in map(json.loads, archive.read("paper/exits.ndjson").splitlines()):
            assert row["late_trend_slow_reversal"] is True and row["late_trend_rug_test"] is False


def test_paper_late_trend_partial_cash_out_can_use_the_next_qualifying_snapshot(rig):
    engine, _, now = rig
    position = slow_position(engine, late_trend_market(engine), now[0])
    for size in ("2", "1", "10"):
        cash_out_book(engine, "UP", ".99", size=size)
        asyncio.run(engine.maintain())
        now[0] += 1
    state = engine.state("paper")
    assert [D(order["qty"]) for order in state["orders"].values()] == [10, 8, 7]
    assert position["slug"] not in state["positions"]


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_funded_late_trend_partial_cash_out_waits_for_terminal_report_and_new_book(rig, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    position = slow_position(engine, market, now[0], side)
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    direction = 1 if side == "UP" else -1
    sdk.remote_net = D(10) * direction

    async def workflow():
        cash_out_book(engine, side, ".99", size="2")
        await engine.maintain()
        [first] = live["orders"].values()
        sdk.remote_net = D(8) * direction
        sdk.report = ("partial", D(2), D(".99"), D(0))
        now[0] += 1
        await engine.maintain()
        assert D(position["qty"]) == 8
        engine.apply_order_report(first, first["venue_id"], ("expired", *sdk.report[1:]))
        await engine.maintain()
        assert sdk.sent == [first["id"]]
        now[0] += 1
        cash_out_book(engine, side, ".99")
        await engine.maintain()
        first, retry = live["orders"].values()
        assert sdk.sent == [first["id"], retry["id"]]
        assert D(retry["qty"]) == 8 and D(retry["limit"]) == D(".99")
        sdk.report = ("filled", D(8), D(".99"), D(0))
        await engine.maintain()
        assert not live["positions"] and sum(D(row["qty"]) for row in live["blotter"]) == 10

    asyncio.run(workflow())


@pytest.mark.parametrize("block", ["working", "net", "hold", "bid", "zero fill", "no report"])
def test_funded_late_trend_fast_cash_out_retry_keeps_safeguards(rig, block):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    slow_position(engine, market, now[0])
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    sdk.remote_net = D(10)
    filled = D(0) if block == "zero fill" else D(2)
    place = sdk.place

    async def receipt(order, *, before_send):
        if sdk.sent:
            if block == "bid":
                cash_out_book(engine, "UP", ".98")
            return await place(order, before_send=before_send)
        result = await place(order, before_send=before_send)
        report = ("canceled", filled, D(".99"), D(0))
        return result if block == "no report" else OrderPlacement(result.id, report)

    async def workflow():
        sdk.place = receipt
        cash_out_book(engine, "UP", ".99", size="2")
        await engine.maintain()
        [first] = live["orders"].values()
        now[0] += 2
        cash_out_book(engine, "UP", ".99")
        if block == "working":
            sdk.working = {"outside-order"}
        if block == "hold":
            engine.reference["BTC"] = {now[0]: {"close": 60200}}
        if block == "no report":
            sdk.report = ("partial", filled, D(".99"), D(0))
        if block != "net":
            sdk.remote_net -= filled
        await engine.maintain()
        assert D(live["positions"][slug]["qty"]) == 10 - filled
        if block == "hold":
            assert len(sdk.sent) == 2 and len(live["orders"]) == 2
            return
        assert sdk.sent == [first["id"]]
        if block == "bid":
            _, retry = live["orders"].values()
            assert retry["dispatch_block"] == "local_check"
        else:
            assert len(live["orders"]) == 1

    asyncio.run(workflow())


def test_funded_99_cent_cash_out_rechecks_bid_after_account_verification(rig, monkeypatch):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        entry = await accept(engine, order_payload(mode="live"))
        quantity = D(entry["qty"])
        sdk.report = ("filled", quantity, D(".50"), D(0))
        sdk.remote_net = quantity
        await engine.maintain()

        async def lower_bid(_slug):
            cash_out_book(engine, "UP", ".98")
            return quantity

        now[0] += 1
        cash_out_book(engine, "UP", ".99")
        monkeypatch.setattr(sdk, "net", lower_bid)
        await engine.maintain()
        assert sdk.sent == [entry["id"]]
        assert engine.state("live")["positions"] and len(engine.state("live")["orders"]) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("change", ["bid", "hold"])
def test_funded_99_cent_cash_out_rechecks_after_throttle(rig, change):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    position = slow_position(engine, market, now[0])
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][market["slug"]] = engine.state("paper")["positions"].pop(market["slug"])
    sdk.remote_net = D(10)
    place = sdk.place

    async def delayed_place(order, *, before_send):
        now[0] += 1
        if change == "bid":
            cash_out_book(engine, "UP", ".98")
        else:
            engine.reference["BTC"] = {now[0]: {"close": 60200}}
        return await place(order, before_send=before_send)

    sdk.place = delayed_place
    cash_out_book(engine, "UP", ".99")
    asyncio.run(engine.maintain())
    [sale] = live["orders"].values()
    assert sale["source"] == "99¢ cash-out"
    if change == "bid":
        assert not sdk.sent and sale["state"] == "rejected" and sale["dispatch_block"] == "local_check"
    else:
        assert sdk.sent == [sale["id"]] and sale["state"] == "submitted"
    assert D(position["qty"]) == 10 and not live["blotter"]


def test_resting_sell_exit_canceled_then_enabled_stop_runs(rig):
    engine, _, now = rig

    async def workflow():
        await accept(engine, order_payload(exits={"stop": ".40"}))
        order = await accept(engine, order_payload(action="sell", kind="limit", limit=".72"))
        assert order["state"] == "working"
        now[0] += 1
        book(engine, bid=".36", ask=".42")
        await engine.maintain()
        assert order["state"] == "canceled"
        now[0] += 6
        book(engine, bid=".36", ask=".42")
        await engine.maintain()
        assert engine.state("paper")["blotter"][-1]["reason"] == "Stop loss"

    asyncio.run(workflow())


def test_paper_signal_uses_direction_and_does_not_place_funded_order(rig):
    engine, sdk, now = rig
    scalp_signal(engine, bid=".84", ask=".86")
    engine.running["scalp"] = True
    asyncio.run(engine.maintain())
    assert engine.signals["BTC-15", "scalp"]["status"] == "Paper working"
    now[0] += 1
    book(engine, bid=".82", ask=".84")
    asyncio.run(engine.maintain())
    assert engine.state("paper")["positions"]["btc-15-test"]["entry_gross"] != "0"
    assert not sdk.sent and not engine.state("live")["orders"]
    [order] = engine.state("paper")["orders"].values()
    assert order["source"] == "scalp" and D(order["limit"]) == D(".85")
    assert exit_trigger({"take": ".70"}, D(".60"), D(".65"), 20) is None


def test_live_permission_risk_and_duplicate_approval(rig):
    engine, sdk, _ = rig
    engine.state("live")["account"] = "account"

    async def workflow():
        with pytest.raises(TradeError, match="paused"):
            await engine.preview(order_payload(mode="live"))
        await engine.halt("live", False)
        sdk.remote_net = D(1)
        with pytest.raises(TradeError, match="differ"):
            await engine.preview(order_payload(mode="live"))
        sdk.remote_net = D(0)
        result = await engine.preview(order_payload(mode="live", side="DOWN"))
        assert not sdk.sent
        order = await engine.confirm(result["token"])
        assert order["state"] == "submitted" and len(sdk.sent) == 1
        with pytest.raises(TradeError, match="already used"):
            await engine.confirm(result["token"])
        sdk.report = ("partial", D(2), D(".53"), D(".03"))
        await engine.reconcile(order)
        await engine.reconcile(order)
        assert D(engine.state("live")["positions"]["btc-15-test"]["qty"]) == D(2)
        await engine.halt("live", True)
        assert sdk.canceled == ["mock-order"]
        assert order["state"] == "partial" and not engine.live_armed

    asyncio.run(workflow())


def test_uncertain_live_order_keeps_entries_paused_after_restart(rig, tmp_path):
    engine, sdk, now = rig
    engine.state("live")["account"] = "account"
    sdk.unknown = True

    async def workflow():
        await engine.halt("live", False)
        order = await accept(engine, order_payload(mode="live"))
        assert order["state"] == "uncertain" and len(sdk.sent) == 1
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            assert restored.state("live")["orders"][order["id"]]["state"] == "uncertain"
            with pytest.raises(TradeError, match="Reconcile"):
                await restored.halt("live", False)
            assert restored.state("live")["halt"]
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_acknowledged_expired_uncertain_order_stays_reserved(rig, monkeypatch):
    engine, sdk, now = rig
    engine.state("live")["account"] = "account"
    sdk.unknown = True

    async def workflow():
        await engine.halt("live", False)
        order = await accept(engine, order_payload(mode="live"))
        monkeypatch.setenv("ROUNDLINE_ACKNOWLEDGE_UNCERTAIN_ORDER", order["id"])
        with pytest.raises(TradeError, match="Reconcile"):
            await engine.halt("live", False)
        now[0] = order["expiry"] + 1
        await engine.halt("live", False)
        assert order["state"] == "uncertain"
        assert engine.metrics("live")["reserved"] > 0
        assert engine.metrics("live")["loss_check"] < 0
        assert engine.funded_entry_waiting(order["slug"])
        assert not engine.funded_entry_waiting("another-round")
        monkeypatch.setenv("ROUNDLINE_ACKNOWLEDGE_UNCERTAIN_ORDER", "different-order")
        with pytest.raises(TradeError, match="Reconcile"):
            await engine.halt("live", False)

    asyncio.run(workflow())


def test_http_approval_and_csv_security(rig, tmp_path):
    engine, _, _ = rig
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            assert (await client.get("/api/state")).json()["stats"]["equity"] == "100"
            assert (await client.post("/api/preview", json=order_payload())).status_code == 403
            token = (await client.get("/api/session")).json()["token"]
            session = {"Origin": base, "X-Roundline-Token": token}
            assert (await client.post("/api/preview", headers={**session, "Origin": "http://other.test"},
                               json=order_payload())).status_code == 403
            for mode in ("paper", "live"):
                response = await client.post("/api/preview", headers=session, json=order_payload(mode=mode))
                assert response.status_code == 422
            assert not engine.state("paper")["orders"] and not engine.state("live")["orders"]
            legacy = await accept(engine, order_payload())
            assert legacy["state"] == "filled"
            sell_body = {"mode": "paper", "slug": legacy["slug"], "side": "UP", "action": "sell"}
            sell = (await client.post("/api/preview", headers=session, json=sell_body)).json()
            confirmed = await client.post("/api/confirm", headers=session, json={"token": sell["token"]})
            assert confirmed.status_code == 200 and confirmed.json()["state"] == "filled"
            state = (await client.get("/api/state")).json()
            assert state["key"] == "BTC-15" and set(state["markets"]) == {"BTC-15", "ETH-15"}
            for key in ("BTC-5", "ETH-5", "BTC-60", "ETH-60"):
                assert (await client.get("/api/state", params={"key": key})).status_code == 422
                arm = await client.post("/api/funded-automation/arm", headers=session,
                                        json={"markets": [key], "strategies": ["scalp"]})
                assert arm.status_code == 422
            assert (await client.post("/api/strategy", headers=session,
                                      json={"name": "reversal", "enabled": True})).status_code == 422
            assert (await client.post("/api/paper-hourly-late-trend", headers=session, json={})).status_code == 404
            assert "BTC-15,UP" in (await client.get("/api/blotter.csv")).text
            assert "BTC-15,UP" not in (await client.get("/api/blotter.csv?mode=live")).text

    asyncio.run(workflow())


def test_daily_loss_limit_api_persists_by_mode_and_rechecks_buy_approvals(rig, tmp_path):
    engine, _, now = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"
    path = "/api/daily-loss-limit"
    engine.state("paper")["blotter"].append({"time": now[0], "key": "BTC-15", "source": "manual", "pnl": "-3", "fees": "0"})

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            stats = (await client.get("/api/state")).json()["stats"]
            assert D(stats["daily_loss_limit"]) == 10 and not stats["daily_loss_reached"]
            assert D(stats["daily_risk_remaining"]) == 7
            assert (await client.post(path, json={"mode": "paper", "amount": "3"})).status_code == 403
            for amount in ("0", "-1", "2.001", "NaN"):
                invalid = await client.post(path, headers=headers, json={"mode": "paper", "amount": amount})
                assert invalid.status_code == 422

            preview = await engine.preview(order_payload())
            assert (await client.post(path, headers=headers, json={"mode": "paper", "amount": "3"})).status_code == 200
            stats = (await client.get("/api/state")).json()["stats"]
            assert D(stats["daily_loss_limit"]) == 3 and stats["daily_loss_reached"]
            confirm = await client.post("/api/confirm", headers=headers, json={"token": preview["token"]})
            assert confirm.status_code == 409 and confirm.json()["error"] == "Daily loss limit reached"
            assert not engine.state("paper")["orders"]
            assert D((await client.get("/api/state?mode=live")).json()["stats"]["daily_loss_limit"]) == 10

            await client.post(path, headers=headers, json={"mode": "paper", "amount": "3.01"})
            with pytest.raises(TradeError, match="remaining daily risk budget"):
                await engine.preview(order_payload())
            assert not engine.metrics("paper")["daily_loss_reached"]
            await client.post(path, headers=headers, json={"mode": "paper", "amount": "6"})
            assert (await accept(engine, order_payload()))["state"] == "filled"
            await client.post(path, headers=headers, json={"mode": "paper", "amount": "3.01"})
            assert engine.metrics("paper")["daily_loss_reached"]
            assert (await accept(engine, order_payload(action="sell")))["state"] == "filled"
            await client.post(path, headers=headers, json={"mode": "live", "amount": "7.50"})

        restored = Engine(Ledger(tmp_path / "engine.sqlite"), engine.venue, clock=lambda: now[0])
        try:
            assert restored.metrics("paper")["daily_loss_limit"] == D("3.01")
            assert restored.metrics("live")["daily_loss_limit"] == D("7.50")
            assert restored.metrics("paper")["daily_loss_reached"]
            now[0] += 86400
            assert not restored.metrics("paper")["daily_loss_reached"]
            assert restored.metrics("paper")["daily_loss_limit"] == D("3.01")
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_rolling_limits_api_legacy_journal_mode_isolation_and_explicit_clear(rig, tmp_path):
    engine, sdk, now = rig
    paper = engine.state("paper")
    paper["blotter"].append(dict(time=now[0] - 90000, pnl="-4", key="ETH-15", source="manual", fees="0"))
    engine.ledger.save("paper")
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"

    async def workflow():
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}

            async def save(**changes):
                return await client.post("/api/daily-loss-limit", headers=headers,
                                         json={"mode": "paper", "amount": "10", **changes})

            initial = (await client.get("/api/state")).json()["stats"]
            assert D(initial["risk_remaining"]) == 10 and initial["risk_window"] == "daily"
            assert initial["rolling_risk"]["72h"]["limit"] is None
            for invalid in ("0", "-1", "2.001", "NaN", "Infinity", "10000000000"):
                assert (await save(rolling_24h="1", rolling_72h=invalid)).status_code == 422
            assert "rolling_limits" not in paper
            assert (await save(percent="5", rolling_24h="3", rolling_72h="6")).status_code == 200
            assert (await save(amount="9")).status_code == 200
            stats = (await client.get("/api/state")).json()["stats"]
            assert D(stats["daily_risk_remaining"]) == 5 and D(stats["risk_remaining"]) == 2
            assert stats["risk_window"] == "72h" and D(stats["rolling_risk"]["24h"]["limit"]) == 3
            assert (await save(rolling_72h=None)).status_code == 200

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        stats = restored.metrics("paper")
        assert stats["rolling_risk"]["72h"] == {"drawdown": D(4), "limit": None, "remaining": None}
        assert stats["risk_window"] == "24h" and stats["risk_remaining"] == 3
        assert restored.metrics("live")["risk_remaining"] == 10 and not restored.live_armed
        assert restored.state("paper")["blotter"] == paper["blotter"]
    finally:
        restored.ledger.conn.close()


def test_late_settlement_restores_daily_peak_and_stops_funded_session(rig, tmp_path):
    engine, sdk, now = rig
    state = engine.state("live")

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), percent=D(8))  # $6 on $75 buying power
        await arm_auto(engine)
        state["blotter"].append(dict(time=now[0], pnl="-6"))
        engine.reset_funded_daily_pnl()
        # A recovered entry settles at its original round end, before the recorded loss.
        state["positions"]["older"] = dict(key="BTC-15", side="UP", source="snipe",
                                           qty="10", basis="2", entry_gross="2")
        engine.dispose("live", "older", D(10), D(10), D(0), "Settlement", closed_at=now[0] - 60)
        stats = engine.metrics("live")
        assert stats["daily_drawdown"] == stats["rolling_risk"]["24h"]["drawdown"] == 6
        assert stats["day"] == 8 and stats["realized"] == stats["loss_check"] == 2
        assert stats["risk_remaining"] == 0 and stats["daily_loss_reached"]
        assert [row["pnl"] for row in state["blotter"]] == ["-6", "8"]
        await engine.evaluate_funded()
        assert engine.automation is None and engine.automation_reason == "Daily loss limit reached"
        assert not sdk.sent

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        stats = restored.metrics("live")
        assert stats["daily_drawdown"] == 6 and stats["day"] == 8
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("midnight, hours", [
    ("2026-03-08T00:00:00-05:00", 23),
    ("2026-11-01T00:00:00-04:00", 25),
])
def test_daily_drawdown_uses_et_midnight_and_stable_exit_order(rig, midnight, hours):
    engine, _, now = rig
    start = datetime.fromisoformat(midnight).timestamp()
    now[0] = start + hours * 3600 - 1
    state = engine.state("paper")
    state["blotter"] = [dict(time=stamp, pnl=pnl, key="BTC-15", source="snipe") for stamp, pnl in (
        (start - 1, "-20"), (now[0], "1"), (now[0], "-6"), (start, "8"))]
    stats = engine.metrics("paper")
    assert stats["daily_drawdown"] == engine.snipe_recovery_deficit("BTC-15") == 6
    assert stats["day"] == 3 and stats["daily_risk_remaining"] == 4
    now[0] += 1
    assert engine.metrics("paper")["daily_drawdown"] == engine.snipe_recovery_deficit("BTC-15") == 0


def test_rolling_drawdown_uses_exit_times_and_survives_midnight_and_display_reset(rig):
    engine, _, now = rig
    # Midnight in New York, after the 25-hour day at the end of daylight saving.
    midnight = int(datetime.fromisoformat("2026-11-02T00:00:00-05:00").timestamp())
    now[0] = midnight - 1
    state = engine.state("live")
    state["blotter"] = [{"time": midnight - age, "pnl": pnl} for age, pnl in (
        (72 * 3600, "-15"), (86400, "-3"), (10, "-4"), (3, "1"), (12, "2"))]
    engine.set_daily_loss_limit("live", D(20), rolling={"24h": D(8), "72h": D(8)})
    assert engine.metrics("live")["rolling_risk"]["24h"]["drawdown"] == 4
    now[0] = midnight
    engine.reset_funded_daily_pnl()
    stats = engine.metrics("live")
    assert stats["day"] == 0 and stats["daily_risk_remaining"] == 20
    assert stats["rolling_risk"]["24h"]["drawdown"] == 3
    assert stats["rolling_risk"]["72h"]["drawdown"] == 4
    assert stats["risk_remaining"] == 4
    now[0] += 86400
    assert engine.metrics("live")["rolling_risk"]["24h"]["drawdown"] == 0
    assert engine.metrics("live")["risk_remaining"] == 4
    now[0] += 2 * 86400
    assert engine.metrics("live")["risk_remaining"] == 8


def test_rolling_budget_counts_unresolved_exposure_and_fees_once_before_sizing(rig):
    engine, _, now = rig
    state = engine.state("paper")
    state["late_trend_risk_cap"] = True
    state["blotter"] = [dict(time=now[0] - 90000, pnl="-2.001")]
    state["positions"]["old"] = dict(slug="old", end=now[0] - 1, basis="1.25", hidden_pending=True)
    state["orders"]["buy"] = dict(slug="other", action="buy", qty="5", filled="2", limit=".66",
                                  state="uncertain", lookup_missing=True)
    engine.set_daily_loss_limit("paper", D(20), rolling={"72h": D(8)})
    stats = engine.metrics("paper")
    assert stats["risk_headroom"] == 8 - D("2.001") - D("1.25") - reserve(D(3), D(".66"))
    assert stats["risk_remaining"] == stats["snipe_risk_remaining"] == D("2.70")
    assert stats["late_trend_buy_cap"] == D(".27")
    assert stats["loss_limit_reason"] is None
    with pytest.raises(TradeError, match="remaining 72h risk budget"):
        engine.draft(order_payload())


def test_rolling_limit_blocks_pending_approval_but_permits_exits(rig):
    engine, _, now = rig

    async def workflow():
        preview = await engine.preview(order_payload())
        engine.state("paper")["blotter"].append(dict(time=now[0] - 90000, pnl="-3"))
        engine.set_daily_loss_limit("paper", D(10), rolling={"72h": D(3)})
        with pytest.raises(TradeError, match="72h rolling drawdown limit reached"):
            await engine.confirm(preview["token"])
        engine.set_daily_loss_limit("paper", D(10), rolling={"72h": D(6)})
        assert (await accept(engine, order_payload()))["state"] == "filled"
        engine.set_daily_loss_limit("paper", D(10), rolling={"72h": D(3)})
        assert (await accept(engine, order_payload(action="sell")))["state"] == "filled"

    asyncio.run(workflow())


@pytest.mark.parametrize("excess", [D(0), D(".0001")])
def test_funded_dispatch_rechecks_exact_rolling_reserve_after_late_settlement(rig, excess):
    engine, sdk, now = rig
    place = sdk.place

    async def delayed(order, *, before_send):
        cost = reserve(D(order["qty"]), D(order["limit"]))
        engine.state("live")["blotter"].append(dict(time=now[0] - 90000, pnl=str(cost - 3 - excess)))
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), rolling={"72h": D(3)})
        sdk.place = delayed
        order = await manual_accept(engine, mode="live", kind="limit", limit=".45")
        if excess:
            assert not sdk.sent and "remaining 72h risk budget" in order["message"]
            assert engine.metrics("live")["reserved"] == 0
        else:
            assert sdk.sent == [order["id"]] and engine.metrics("live")["risk_headroom"] == 0

    asyncio.run(workflow())


def test_rolling_loss_stops_funded_session_and_never_rearms_it(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), rolling={"72h": D(3)})
        await arm_auto(engine, duration_minutes=None, max_orders=None)
        engine.state("live")["blotter"].append(dict(time=now[0] - 90000, pnl="-3"))
        await engine.evaluate_funded()
        assert engine.automation is None and engine.automation_reason == "72h rolling drawdown limit reached"
        with pytest.raises(TradeError, match="72h rolling"):
            await arm_auto(engine)
        now[0] += 72 * 3600
        await engine.evaluate_funded()
        assert engine.metrics("live")["risk_remaining"] == 3 and engine.automation is None and not sdk.sent

    asyncio.run(workflow())


def test_daily_percentage_api_keeps_separate_dollar_ceiling_and_legacy_clients(rig, tmp_path):
    engine, _, _ = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"

    async def workflow():
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}

            async def save(**params):
                return await client.post("/api/daily-loss-limit", headers=headers, json={"mode": "paper", **params})

            assert (await save(amount="10", percent="2.25")).status_code == 200
            stats = (await client.get("/api/state")).json()["stats"]
            assert D(stats["daily_loss_ceiling"]) == 10 and D(stats["daily_loss_limit"]) == D("2.25")
            assert D(stats["daily_loss_percent"]) == D("2.25") and D(stats["daily_loss_base"]) == 100
            for bad in ("0", "-1", "1.001", "100.01", "NaN", "Infinity", True):
                assert (await save(amount="99", percent=bad)).status_code == 422
            assert engine.metrics("paper")["daily_loss_ceiling"] == 10
            assert (await save(amount="1")).status_code == 200
            assert engine.metrics("paper")["daily_loss_limit"] == 1
            assert (await save(amount="8")).status_code == 200
            assert engine.metrics("paper")["daily_loss_limit"] == D("2.25")
            assert (await save(amount="8", percent=None)).status_code == 200
            assert engine.metrics("paper")["daily_loss_limit"] == 8
            assert engine.metrics("paper")["daily_loss_percent"] is None
            assert engine.metrics("live")["daily_loss_limit"] == 10

    asyncio.run(workflow())


def test_paper_daily_percentage_tracks_cash_changes_without_resetting_drawdown(rig, tmp_path):
    engine, sdk, now = rig
    now[0] = datetime.fromisoformat("2026-12-31T23:59:59-05:00").timestamp()
    state = engine.state("paper")
    state["blotter"] = [{"time": now[0] - 3, "pnl": "5"}, {"time": now[0] - 2, "pnl": "-2"}]
    state["late_trend_risk_cap"] = True
    engine.set_daily_loss_limit("paper", D(12), percent=D(10))
    engine.set_paper_equity(D("50.09"))
    engine.set_paper_equity(D(150))
    stats = engine.metrics("paper")
    assert stats["daily_loss_limit"] == 5 and stats["daily_drawdown"] == 2
    assert stats["day"] == 3 and stats["daily_risk_remaining"] == 3
    assert stats["late_trend_buy_cap"] == D(".30") and stats["snipe_risk_remaining"] == 3
    assert engine.late_trend_budget("paper", D(4)) == 2
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.metrics("paper") == stats
        now[0] += 1
        restored.set_paper_equity(D(200))
        current = restored.metrics("paper")
        assert current["daily_loss_base"] == 150 and current["daily_risk_remaining"] == 12
        assert current["day"] == current["daily_drawdown"] == 0
    finally:
        restored.ledger.conn.close()


def test_paper_daily_percentage_honors_fills_and_keeps_exits_open(rig):
    engine, _, _ = rig

    async def workflow():
        engine.set_daily_loss_limit("paper", D(10), percent=D(3))
        buy = await manual_accept(engine)
        totals = engine.metrics("paper")
        assert totals["daily_loss_base"] == totals["cash"] < 100
        assert totals["daily_risk_committed"] == D(buy["gross"]) + D(buy["fees"])
        engine.set_paper_equity(D(3))
        assert engine.metrics("paper")["daily_risk_remaining"] == 0
        assert (await accept(engine, order_payload(action="sell")))["state"] == "filled"
        stats = engine.metrics("paper")
        assert stats["daily_loss_base"] < stats["cash"] and stats["daily_loss_reached"]
        with pytest.raises(TradeError, match="Daily loss limit reached"):
            await accept(engine, order_payload())

    asyncio.run(workflow())


def test_funded_daily_percentage_persists_low_and_waits_for_current_day_balance(rig, tmp_path):
    engine, sdk, now = rig
    now[0] = datetime.fromisoformat("2026-12-31T23:59:59-05:00").timestamp()
    engine.set_daily_loss_limit("live", D(12), percent=D(10))
    assert engine.metrics("live")["daily_risk_remaining"] == 0
    engine.update_account_balance(AccountBalance(D(100), D(140)))
    live = engine.state("live")
    live["blotter"] = [{"time": now[0] - 1, "pnl": "-2"}]
    live["positions"]["pending"] = dict(slug="pending", end=now[0] - 1, basis=".45", hidden_pending=True)
    engine.reset_funded_daily_pnl()
    engine.update_account_balance(AccountBalance(D(40)))
    engine.update_account_balance(AccountBalance(D(150)))
    stats = engine.metrics("live")
    assert stats["daily_loss_base"] == 40 and stats["daily_loss_limit"] == 4
    assert stats["day"] == 0 and stats["realized"] == -2
    assert stats["daily_risk_remaining"] == D("1.55")
    assert engine.late_trend_budget("live", D(4)) == D("1.60")
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert not restored.live_armed and restored.metrics("live")["daily_risk_remaining"] == 0
        restored.update_account_balance(AccountBalance(D(150)))
        assert restored.metrics("live")["daily_risk_remaining"] == D("1.55")
        now[0] += 1
        waiting = restored.metrics("live")
        assert not waiting["daily_loss_reached"] and waiting["daily_loss_base"] is None
        assert waiting["daily_risk_remaining"] == 0 and restored.late_trend_budget("live", D(4)) == 0
        restored.update_account_balance(AccountBalance(D(150)))
        assert restored.metrics("live")["daily_risk_remaining"] == D("11.55")
        assert restored.late_trend_budget("live", D(4)) == 6
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("stage", ["approval", "dispatch", "working"])
def test_funded_daily_percentage_withdrawal_blocks_buys_despite_subsequent_deposit(rig, stage):
    engine, sdk, _ = rig
    place = sdk.place

    def transfer():
        engine.update_account_balance(AccountBalance(D("19.99")))
        engine.update_account_balance(AccountBalance(D(100)))

    async def delayed(order, *, before_send):
        if stage == "dispatch":
            transfer()
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), percent=D(5))
        sdk.place = delayed
        preview = await engine.manual_preview(manual_payload(mode="live", kind="limit", limit=".45"))
        if stage == "approval":
            transfer()
            with pytest.raises(TradeError, match="remaining daily risk budget"):
                await engine.confirm(preview["token"])
            assert not sdk.sent
        else:
            order = await engine.confirm(preview["token"])
            if stage == "dispatch":
                assert not sdk.sent and order["dispatch_block"] == "local_check"
                assert "remaining daily risk budget" in order["message"]
            else:
                transfer()
                await engine.cancel_paused_funded_entries()
                assert sdk.canceled == [order["venue_id"]] and order["cancel_pending"]
                assert engine.metrics("live")["reserved"] == preview["max_cost"]
        assert engine.metrics("live")["daily_loss_limit"] == D(".99")

    asyncio.run(workflow())


def test_funded_daily_percentage_rechecks_drawdown_after_arming_balance_read(rig):
    engine, sdk, now = rig

    async def reduced():
        return AccountBalance(D(30))

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), percent=D(10))
        engine.state("live")["blotter"] = [{"time": now[0] - 2, "pnl": "5"}, {"time": now[0], "pnl": "-3"}]
        assert not engine.metrics("live")["daily_loss_reached"]
        sdk.balance = reduced
        with pytest.raises(TradeError, match="Daily loss limit reached"):
            await arm_auto(engine)
        assert not engine.automation and not sdk.sent

    asyncio.run(workflow())


def test_funded_daily_percentage_overnight_snipe_uses_one_new_balance_before_sizing(rig):
    engine, sdk, now = rig
    midnight = datetime.fromisoformat("2027-01-01T00:00:00-05:00").timestamp()
    reads = []

    async def reduced():
        reads.append(now[0])
        return AccountBalance(D(42))

    async def workflow():
        now[0] = midnight - 1
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), percent=D(5))
        await arm_auto(engine)
        sdk.balance = reduced
        now[0] = midnight + 30
        engine.markets["btc-15-test"].update(start=midnight, end=midnight + 900)
        snipe_book(engine)
        assert not engine.metrics("live")["daily_risk_remaining"]
        await engine.maintain()
        [entry] = engine.active_orders("live")
        assert reads == [now[0]] and sdk.sent == [entry["id"]]
        assert D(entry["snipe_budget"]) == D("2.10")
        assert engine.metrics("live")["daily_risk_committed"] <= D("2.10")

    asyncio.run(workflow())


def test_funded_daily_percentage_stops_on_zero_and_does_not_restart_on_deposit(rig):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_daily_loss_limit("live", D(10), percent=D(3))
        await arm_auto(engine)
        engine.update_account_balance(AccountBalance(D(0)))
        engine.update_account_balance(AccountBalance(D(75)))
        await engine.maintain()
        assert engine.automation is None and not sdk.sent
        assert engine.metrics("live")["daily_loss_reached"]
        with pytest.raises(TradeError, match="Daily loss limit reached"):
            await arm_auto(engine)

    asyncio.run(workflow())


def test_paper_equity_api_adjusts_cash_and_preserves_positions_pnl_and_funded_ledger(rig, tmp_path):
    engine, _, now = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"
    path = "/api/paper-equity"

    async def workflow():
        await accept(engine, order_payload())
        paper = engine.state("paper")
        paper["blotter"].append({"time": now[0], "key": "BTC-15", "source": "manual", "pnl": "-2", "fees": "0"})
        before = json.loads(json.dumps(paper))
        funded = json.loads(json.dumps(engine.state("live")))
        mark = engine.mark(paper["positions"]["btc-15-test"])
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            assert (await client.post(path, json={"amount": "122"})).status_code == 403
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            for payload in ({"amount": "-1"}, {"amount": "0.001"}, {"amount": "122", "mode": "live"}):
                assert (await client.post(path, headers=headers, json=payload)).status_code == 422
            assert (await client.post(path, headers=headers, json={"amount": "122.00"})).status_code == 200
            state = (await client.get("/api/state?mode=paper")).json()
            assert state["can_edit_paper_equity"] and D(state["stats"]["equity"]) == D(122)
            assert D(state["stats"]["cash"]) == D(122) - mark
            assert D(state["stats"]["day"]) == -2
            assert not (await client.get("/api/state?mode=live")).json()["can_edit_paper_equity"]
        assert paper["orders"] == before["orders"] and paper["positions"] == before["positions"]
        assert paper["blotter"] == before["blotter"] and engine.state("live") == funded
        restored = Ledger(tmp_path / "engine.sqlite")
        try:
            assert restored.data["paper"]["cash"] == paper["cash"]
        finally:
            restored.conn.close()

    asyncio.run(workflow())


def test_paper_equity_respects_reserved_cash_and_open_position_value(rig):
    engine, _, _ = rig

    async def workflow():
        resting = await accept(engine, order_payload(kind="limit", limit=".45"))
        with pytest.raises(TradeError, match="cash reserved"):
            engine.set_paper_equity(D(0))
        await engine.cancel("paper", resting["id"])
        await accept(engine, order_payload())
        with pytest.raises(TradeError, match="value of open paper positions"):
            engine.set_paper_equity(D(0))
        engine.books.clear()
        with pytest.raises(TradeError, match="current value or settlement"):
            engine.set_paper_equity(D(122))

    asyncio.run(workflow())


def test_funded_daily_pnl_reset_preserves_trade_history_and_loss_check(rig, tmp_path):
    engine, _, now = rig
    live = engine.state("live")
    loss = {"time": now[0], "key": "BTC-15", "source": "manual", "pnl": "-9", "fees": "0"}
    live["blotter"].append(loss)
    engine.state("paper")["blotter"].append({**loss, "pnl": "-3"})
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"
    path = "/api/funded-daily-pnl/reset"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            assert (await client.post(path, json={})).status_code == 403
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            assert (await client.post(path, headers=headers, json={})).status_code == 200
            stats = (await client.get("/api/state?mode=live")).json()["stats"]
            assert D(stats["day"]) == 0 and D(stats["realized"]) == D(stats["loss_check"]) == -9
            assert stats["day_pnl_reset_at"] == now[0]
            assert live["blotter"] == [loss] and engine.metrics("paper")["day"] == -3

        live["blotter"].append({**loss, "pnl": "-1"})
        engine.ledger.save("live")
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), engine.venue, clock=lambda: now[0])
        try:
            assert restored.metrics("live")["day"] == -1 and restored.metrics("live")["daily_loss_reached"]
            now[0] += 86400
            assert restored.metrics("live")["day"] == 0 and restored.metrics("live")["day_pnl_reset_at"] is None
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_signed_venue_adapter_maps_down_prices_and_stable_idempotency(rig, monkeypatch):
    engine, _, now = rig
    monkeypatch.setattr(time, "time", lambda: now[0])
    key = Ed25519PrivateKey.generate()
    signer = Signer("test-key", base64.b64encode(key.private_bytes_raw()).decode())
    order = engine.draft(order_payload(side="DOWN", kind="limit", limit=".50"))
    order["submitted_at"] = order["created"]
    request_paths = []

    def route(request):
        path = request.url.path
        stamp = request.headers["X-PM-Timestamp"]
        key.public_key().verify(base64.b64decode(request.headers["X-PM-Signature"]),
                                f"{stamp}{request.method}{path}".encode())
        request_paths.append(path)
        if path == "/v1/order/preview":
            payload = json.loads(request.content)["request"]
            assert payload["intent"] == "ORDER_INTENT_BUY_SHORT"
            assert payload["manualOrderIndicator"] == "MANUAL_ORDER_INDICATOR_MANUAL"
            return httpx.Response(200, json={"order": {**payload, "state": "ORDER_STATE_NEW"}})
        if path == "/v2/orders":
            payload = json.loads(request.content)
            assert payload["side"] == "ASK" and D(payload["price"]["value"]) == D(".50")
            assert request.headers["Idempotency-Key"] == order["id"]
            return httpx.Response(200, json={"id": "test-order"})
        if path == "/v2/order/test-order":
            return httpx.Response(200, json={"order": {
                "id": "test-order", "marketSlug": order["slug"], "side": "ASK",
                "price": {"value": ".50"}, "avgPx": {"value": ".52"}, "quantity": order["qty"],
                "cumQuantity": order["qty"], "time_in_force": TIF["limit"],
                "good_till_time_ms": str(int(order["expiry"] * 1000)),
                "create_time_ms": str(int(order["created"] * 1000)), "state": "ORDER_STATE_FILLED",
                "commissionNotionalTotalCollected": {"value": "0.03"},
            }})
        return httpx.Response(404)

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
            venue = Venue(signer, client)
            await venue.preview(order)
            result = await venue.place(order)
            status, quantity, price, fees = await venue.get(order, result.id)
            assert status == "filled" and quantity == D(order["qty"]) and price == D(".48") and fees == D(".03")
            assert request_paths == ["/v1/order/preview", "/v2/orders", "/v2/order/test-order"]
            assert levels_for(engine.books[order["slug"]], "DOWN", "buy")[0][0] == D(".53")

    asyncio.run(workflow())


def test_rate_limit_backoff(rig):
    _, _, _ = rig

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429, json={}))) as client:
            venue = Venue(client=client)
            with pytest.raises(VenueError) as error:
                await venue.request("GET", "/test")
            assert error.value.status == 429
            assert venue.blocked_until >= time.monotonic() + 0.9

    asyncio.run(workflow())


def test_relay_auth_rejects_stale_and_only_acknowledges_delivered(monkeypatch, tmp_path, rig):
    engine, _, _ = rig
    monkeypatch.setattr(relay, "path", tmp_path / "relay.sqlite")
    monkeypatch.setenv("ROUNDLINE_RELAY_TOKEN", "test-key-" + "x" * 27)
    token = {"Authorization": "Bearer test-key-" + "x" * 27}
    trusted = {"X-Roundline-TradingView": "verified"}
    signal = {"id": "alert-1", "asset": "ETH", "minutes": 15, "side": "UP",
              "timestamp": utc(time.time()), "label": "Test"}
    async def workflow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay.app), base_url="http://relay") as client:
            assert (await client.post("/tradingview", json=signal)).status_code == 403
            stale = await client.post("/tradingview", headers=trusted, json={**signal, "timestamp": 100})
            assert stale.status_code == 422
            for _ in range(2):
                assert (await client.post("/tradingview", headers=trusted, json=signal)).status_code == 202
            assert (await client.get("/queue")).status_code == 401
            alerts = (await client.get("/queue", headers=token)).json()["alerts"]
            assert len(alerts) == 1
            engine.ledger.import_alerts(alerts)
            engine.ledger.import_alerts(alerts)
            assert len(engine.ledger.alerts()) == 1
            assert (await client.post("/ack", json={"ids": ["alert-1"]}, headers=token)).status_code == 200
            assert (await client.get("/queue", headers=token)).json()["alerts"] == []
            assert not engine.state("live")["orders"]

    asyncio.run(workflow())


def test_replay_stream_uses_recorded_market_and_realized_fees(tmp_path, capsys):
    async def workflow():
        venue = feeds.DemoVenue()
        clock = [OFF_MARKET_START]
        engine = Engine(Ledger(tmp_path / "capture.sqlite"), venue, demo=True, clock=lambda: clock[0],
                        recording=tmp_path / "capture.ndjson")
        try:
            await feeds.demo_tick(engine)
            slug = engine.active["BTC-15"]
            market = engine.markets[slug]
            for offset in range(16):
                stamp = OFF_MARKET_START + 17 + offset
                price = float(market["target"]) + offset * 3
                clock[0] = stamp
                engine.update_reference({"BTC": [{"time": stamp, "open": price, "high": price,
                                                  "low": price, "close": price}]})
                if offset in (11, 13, 15):
                    quotes = {11: (".80", ".82"), 13: (".82", ".84"), 15: (".85", ".87")}
                    bid, ask = quotes[offset]
                    book(engine, bid=bid, ask=ask, slug=slug)
            clock[0] += 1
            book(engine, bid=".83", ask=".85", slug=slug)
            clock[0] += 1
            book(engine, bid=".98", ask=".99", slug=slug)
        finally:
            engine.ledger.conn.close()
        ledger = Ledger(tmp_path / "replay.sqlite", paper_defaults=REPLAY_PAPER_SETTINGS)
        replay = Engine(ledger, feeds.DemoVenue(), demo=True, clock=lambda: clock[0])
        replay.running.update({"scalp": True, "range_scalp": True})
        try:
            await feeds.replay(tmp_path / "capture.ndjson", replay, lambda stamp: clock.__setitem__(0, stamp))
            assert set(replay.active) == set(MARKET_KEYS)
            assert replay.state("paper")["orders"]
            assert replay.state("paper")["blotter"]
            assert not replay.state("live")["orders"]
            return json.loads(jsonify({
                "metrics": replay.metrics("paper"), "blotter": replay.state("paper")["blotter"],
                "decisions": replay.state("paper")["events"],
            })), len(replay.state("paper")["orders"])
        finally:
            replay.ledger.conn.close()
    expected, attempts = asyncio.run(workflow())
    run_replay(tmp_path / "capture.ndjson")
    result = json.loads(capsys.readouterr().out)
    coverage = result.pop("coverage")
    assert result == expected
    assert coverage["status"] == "orders_attempted"
    assert sum(group["order_attempts"] for group in coverage["by_market"].values()) == attempts


@pytest.mark.parametrize(("minutes", "bid", "reference_offset", "status"), [
    (None, False, None, "empty_input"),
    (5, True, 0, "wrong_interval"),
    (15, False, 0, "missing_two_sided_books"),
    (15, True, 900, "missing_in_round_reference_for_booked_rounds"),
    (15, True, 0, "observed_inputs_zero_orders"),
])
def test_standard_replay_coverage(tmp_path, capsys, minutes, bid, reference_offset, status):
    frames = []
    if minutes:
        market = {"slug": "round", "asset": "BTC", "minutes": minutes, "start": START,
                  "end": START + 60 * minutes, "target": "100", "tick": ".01",
                  "step": ".01", "minimum": ".01"}
        book = {"slug": "round", "open": True, "time": START, "volume": "0",
                "bid": [[".40", "1"]] if bid else [], "ask": [[".60", "1"]]}
        ref = {"asset": "BTC", "time": START + reference_offset, "close": 100.0}
        # Reference history may precede discovery. Duplicate frames describe the same round.
        for kind, data in [("reference", ref), ("market", market), ("book", book),
                           ("settlement", {"slug": "round", "payout": 0})]:
            frames.extend([{"received": market["end"] if kind == "settlement" else START,
                            "kind": kind, "data": data}] * 2)
    path = tmp_path / "coverage.ndjson"
    path.write_text("\n".join(map(jsonify, frames)) + "\n")
    run_replay(path, strategy="late_trend")
    coverage = json.loads(capsys.readouterr().out)["coverage"]
    assert coverage["status"] == status
    assert coverage["strategy_intervals_minutes"] == [15]
    assert coverage["by_market"] == ({
        f"BTC-{minutes}": {"rounds": 1, "two_sided_book": int(bid),
                           "in_round_reference": int(reference_offset == 0),
                           "both_inputs": int(bid and reference_offset == 0),
                           "official_payout": 1, "order_attempts": 0}
    } if minutes else {})


def test_daily_loss_pause_and_funded_buy_require_separate_approval(rig):
    engine, sdk, now = rig
    engine.state("live")["account"] = "account"

    async def workflow():
        await engine.halt("live", False)
        order = engine.draft(order_payload(mode="live"))
        with pytest.raises(TradeError, match="require an unexpired user approval"):
            await engine.submit(order)
        engine.state("live")["blotter"].append({"time": now[0], "pnl": "-10"})
        with pytest.raises(TradeError, match="Daily loss limit"):
            await engine.preview(order_payload(mode="live"))
        assert not sdk.sent

    asyncio.run(workflow())


def test_resting_fill_cannot_use_cached_cross_from_before_order(rig):
    engine, _, now = rig

    async def workflow():
        book(engine, stamp=now[0] - 3, observed=now[0])
        order = engine.draft(order_payload(kind="limit", limit=".48"), source="scalp")
        await engine.submit(order)
        now[0] += 1
        book(engine, ask=".46", bid=".44", stamp=now[0] - 2, observed=now[0])
        await engine.maintain()
        assert order["filled"] == "0"
        now[0] += 1
        book(engine, ask=".46", bid=".44")
        await engine.maintain()
        assert order["state"] == "filled"

    asyncio.run(workflow())


def test_missing_book_does_not_prevent_other_market_refresh(rig):
    engine, sdk, _ = rig
    engine.active["ETH-15"] = "eth-15-test"

    async def remote(slug, *, fresh=False):
        assert fresh
        if slug == "eth-15-test":
            raise VenueError("Book unavailable", status=404)
        return book(engine)

    sdk.book = remote

    async def workflow():
        results = await asyncio.gather(feeds.book(engine, "ETH-15"), feeds.book(engine, "BTC-15"),
                                       return_exceptions=True)
        assert isinstance(results[0], VenueError)
        assert results[1] is None
        assert engine.books["btc-15-test"]["open"]

    asyncio.run(workflow())


def test_terminal_pulls_and_acknowledges_https_relay_alerts(monkeypatch, tmp_path, rig):
    engine, sdk, now = rig
    now[0] = int(time.time())
    token = "relay-test-" + "x" * 24
    monkeypatch.setattr(relay, "path", tmp_path / "pull-relay.sqlite")
    monkeypatch.setenv("ROUNDLINE_RELAY_TOKEN", token)
    monkeypatch.setenv("ROUNDLINE_RELAY_URL", "https://relay.test")
    alert = {"id": "eth-15-qa", "asset": "ETH", "minutes": 15, "side": "DOWN",
             "timestamp": utc(time.time()), "label": "Relay integration"}
    mrea = {"id": "mrea-btc-15-new", "kind": "mrea", "asset": "BTC", "minutes": 15, "timestamp": now[0],
            "symbol": "COINBASE:BTCUSD", "trend_tf": "3D", "range_tf": "60",
            "macro": "NEUTRAL", "regime": "RANGE", "efficiency": .18}

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay.app),
                                     base_url="https://relay.test") as http:
            sdk.http = http
            submitted = await http.post("/tradingview", headers={"X-Roundline-TradingView": "verified"}, json=alert)
            assert submitted.status_code == 202
            for update in (mrea, {**mrea, "id": "mrea-btc-15-old", "timestamp": now[0] - 60, "regime": "TRANSITION"}):
                delivered = await http.post("/tradingview", headers={"X-Roundline-TradingView": "verified"}, json=update)
                assert delivered.status_code == 202
            await feeds.relay_pull(engine)
            await feeds.relay_pull(engine)
            assert engine.relay_status == "Relay connected"
            assert [row["id"] for row in engine.ledger.alerts()] == [alert["id"]]
            queue = await http.get("/queue", headers={"Authorization": f"Bearer {token}"})
            assert queue.json()["alerts"] == []
            app = create_app(tmp_path / "unused.sqlite", supplied_engine=engine)
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787") as client:
                assert (await client.get("/api/state?key=BTC-15")).json()["mrea"] == {**mrea, "stale": False}
                assert (await client.get("/api/state?key=ETH-15")).json()["mrea"] is None
                now[0] += 1801
                assert (await client.get("/api/state?key=BTC-15")).json()["mrea"]["stale"]
            assert not engine.state("paper")["orders"] and not sdk.sent

    asyncio.run(workflow())


def test_account_setup_verifies_before_saving_and_reuses_credentials(monkeypatch, tmp_path, rig):
    from terminal.auth import password_hash

    engine, _, _ = rig
    monkeypatch.delenv("ROUNDLINE_SECRET_KEY", raising=False)
    monkeypatch.delenv("ROUNDLINE_CREDENTIAL_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    key = Ed25519PrivateKey.generate()
    secret = base64.b64encode(key.private_bytes_raw()).decode()
    key_id = "qa-us-key"
    requests = []
    good_pair = [False]
    base = "http://127.0.0.1:8787"
    db = tmp_path / "auth-web.sqlite"
    user_data = tmp_path / "UserData.json"
    password = "test-only passphrase"
    salt = bytes(16)
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    payload = {"key_id": key_id, "secret_key": secret}

    def exchange(request):
        assert request.url.path == "/v1/account/balances"
        assert request.method == "GET"
        assert request.headers["X-PM-Access-Key"] == key_id
        stamp = request.headers["X-PM-Timestamp"]
        key.public_key().verify(base64.b64decode(request.headers["X-PM-Signature"]),
                                f"{stamp}GET/v1/account/balances".encode())
        assert secret not in str(request.headers)
        if not good_pair[0]:
            requests.append("rejected")
            return httpx.Response(401, json={})
        requests.append("authorized")
        return httpx.Response(200, json={"balances": [{"currency": "USD", "buyingPower": 25, "currentBalance": "27.50"}]})

    async def login(client, saved_id):
        form = {"username": "operator", "password": password}
        assert (await client.post("/login", data=form, headers={"Origin": base})).status_code == 303
        session = await client.get("/api/session")
        assert session.headers["cache-control"] == "no-store"
        assert session.json()["saved_key_id"] == saved_id and secret not in session.text
        return {"Origin": base, "X-Roundline-Token": session.json()["token"]}

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as exchange_client:
            engine.venue = Venue(client=exchange_client)
            app = create_app(db, supplied_engine=engine, credentials=credentials)
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
                assert (await client.get("/api/session")).status_code == 401
                assert (await client.post("/api/account", headers={"Origin": base}, json=payload)).status_code == 401
                headers = await login(client, None)
                assert (await client.post("/api/account", headers={"Origin": base}, json=payload)).status_code == 403
                missing = await client.post("/api/account", headers=headers, json={"key_id": key_id})
                assert missing.status_code == 409 and "No secret is saved" in missing.json()["error"]
                malformed = await client.post("/api/account", headers=headers,
                                              json={"key_id": key_id, "secret_key": {key_id: secret}})
                assert malformed.status_code == 422 and secret not in malformed.text
                bad_secret = await client.post("/api/account", headers=headers,
                                               json={"key_id": key_id, "secret_key": "invalid format"})
                assert bad_secret.status_code == 409 and "base64" in bad_secret.json()["error"]
                rejected = await client.post("/api/account", headers=headers, json=payload)
                assert rejected.status_code == 409 and "rejected the key pair" in rejected.json()["error"]
                assert not user_data.exists() and engine.venue.signer is None and engine.state("live")["account"] is None
                assert secret not in rejected.text
                good_pair[0] = True
                connected = await client.post("/api/account", headers=headers, json=payload)
                assert connected.status_code == 200 and connected.json() == {"ok": True, "saved": True}
                assert user_data.stat().st_mode & 0o777 == 0o600
                assert json.loads(user_data.read_text()) == payload
                live = (await client.get("/api/state?mode=live")).json()
                assert live["account"]["buying_power"] == "25" and live["account"]["balance"] == "27.50" and live["halt"]
                assert secret not in json.dumps(live) and secret not in json.dumps(engine.state("live"))
                assert (await client.post("/logout", headers={"Origin": base})).status_code == 303
                assert (await client.get("/api/session")).status_code == 401
                await login(client, key_id)

            new_ledger = Ledger(tmp_path / "engine.sqlite")
            try:
                restored = Engine(new_ledger, Venue(client=exchange_client))
                app = create_app(db, supplied_engine=restored, credentials=credentials)
                async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
                    assert restored.venue.signer is None
                    headers = await login(client, key_id)
                    reuse = await client.post("/api/account", headers=headers, json={"key_id": key_id})
                    assert reuse.status_code == 200 and requests == ["rejected", "authorized", "authorized"]
                    assert restored.venue.signer.key_id == key_id and not restored.live_armed and restored.automation is None
            finally:
                new_ledger.conn.close()

    asyncio.run(workflow())


def test_credentials_private_storage_and_environment(monkeypatch, tmp_path):
    from terminal import venue as venue_module

    monkeypatch.delenv("ROUNDLINE_SECRET_KEY", raising=False)
    monkeypatch.setenv("ROUNDLINE_CREDENTIAL_DIR", str(tmp_path / "credentials"))
    secret = base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode()
    venue_module.save_credentials("qa-us-key", secret)
    path = venue_module.credential_path("qa-us-key")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert venue_module.read_credentials("qa-us-key") == secret
    user_data = venue_module.user_data_path(tmp_path)
    assert user_data == path.parent / "UserData.json"
    assert venue_module.read_credentials("qa-us-key", user_data=user_data) == secret
    other = base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode()
    venue_module.save_credentials("qa-us-key", other, user_data=user_data)
    assert venue_module.read_credentials("qa-us-key", user_data=user_data) == other
    path.chmod(0o644)
    with pytest.raises(venue_module.CredentialError, match="owner-only"):
        venue_module.read_credentials("qa-us-key")
    monkeypatch.setenv("ROUNDLINE_SECRET_KEY", secret)
    monkeypatch.setenv("ROUNDLINE_KEY_ID", "qa-us-key")
    assert venue_module.read_credentials("qa-us-key") == secret
    assert venue_module.read_credentials("qa-us-key", user_data=user_data) == secret
    assert not venue_module.save_credentials("qa-us-key", secret, user_data=user_data)
    assert venue_module.read_user_data(user_data) == ("qa-us-key", other)
    with pytest.raises(venue_module.CredentialError, match="must match"):
        venue_module.read_credentials("another-key")
    with pytest.raises(venue_module.CredentialError, match="environment"):
        venue_module.save_credentials("qa-us-key", other)
    assert not list(path.parent.glob(".credential-*"))


def test_credentials_atomic_replacement_and_symlink_rejection(monkeypatch, tmp_path):
    from terminal import venue as venue_module

    monkeypatch.delenv("ROUNDLINE_SECRET_KEY", raising=False)
    monkeypatch.setenv("ROUNDLINE_CREDENTIAL_DIR", str(tmp_path / "credentials"))
    secret = base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode()
    replacement = base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode()
    venue_module.save_credentials("qa", secret)
    path = venue_module.credential_path("qa")
    original_replace = venue_module.os.replace

    def fail_replace(*args):
        raise OSError("simulated failure")

    monkeypatch.setattr(venue_module.os, "replace", fail_replace)
    with pytest.raises(venue_module.CredentialError, match="could not save"):
        venue_module.save_credentials("qa", replacement)
    assert venue_module.read_credentials("qa") == secret
    assert not list(path.parent.glob(".credential-*"))
    monkeypatch.setattr(venue_module.os, "replace", original_replace)
    venue_module.save_credentials("qa", replacement)
    assert venue_module.read_credentials("qa") == replacement
    path.unlink()
    target = tmp_path / "target"
    target.write_text(secret)
    target.chmod(0o600)
    path.symlink_to(target)
    with pytest.raises(venue_module.CredentialError, match="could not read"):
        venue_module.read_credentials("qa")


def test_unix_data_directory(monkeypatch, tmp_path):
    from terminal import app as terminal_app

    monkeypatch.setattr(terminal_app.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert terminal_app.default_data_dir() == tmp_path / "roundline"
    monkeypatch.setenv("XDG_DATA_HOME", "relative-path")
    assert terminal_app.default_data_dir() == terminal_app.Path.home() / ".local/share/roundline"
    monkeypatch.setattr(terminal_app.sys, "platform", "darwin")
    assert terminal_app.default_data_dir() == terminal_app.Path.home() / "Library/Application Support/Roundline"


def scalp_signal(engine, *, slug="btc-15-test", bid=".94", ask=".96"):
    market = engine.markets[slug]
    book(engine, bid=bid, ask=ask, slug=slug)
    end = int(engine.clock())
    target = float(market["target"])
    engine.reference[market["asset"]] = {
        end - 15 + i: {field: target + i * 3 for field in ("open", "high", "low", "close")}
        for i in range(16)
    }
    engine.midpoints[slug].clear()
    mid = (D(bid) + D(ask)) / 2
    engine.midpoints[slug].extend([(end - 5, mid - D(".04")), (end - 3, mid - D(".02")), (end, mid)])


def test_global_stock_calendar_uses_early_closes_holidays_and_off_market_hours():
    def stamp(value):
        return int(datetime.fromisoformat(value).timestamp())

    events = stock_sessions.session_events(2026, 11)
    assert (stamp("2026-11-27T18:00:00+00:00"), "XNYS", "close") in events
    assert not any(code == "XNYS" and stamp("2026-11-26T00:00:00+00:00") <= when
                   < stamp("2026-11-27T00:00:00+00:00") for when, code, _ in events)
    assert (stamp("2026-11-27T01:30:00+00:00"), "XSHG", "open") in events
    previous, upcoming = stock_sessions.adjacent_events(OFF_MARKET_START)
    assert previous[0] + 45 * 60 < OFF_MARKET_START < upcoming[0]


async def arm_auto(engine, **settings):
    # Isolate the strategy under test at a fixed 1% unless a case requests other controls.
    kwargs = {"markets": {"BTC-15"}, "strategies": {"snipe"}, "budget": D("3.00"),
              "late_trend_percent": D(1), "late_trend_dynamic_sizing": False, "hypervisor_cap": False,
              "late_trend_slow_reversal": False, "max_spread": D(".02"),
              "max_orders": 6, "duration_minutes": 60, "tests": ()}
    await engine.arm_funded_automation(**(kwargs | settings))


async def connect_and_arm_manual(engine):
    engine.state("live")["account"] = "account"
    await engine.halt("live", False)


def snipe_book(engine, side="UP", *, bid=".64", ask=".66", seed=True, **kwargs):
    if seed:
        asset = engine.markets[kwargs.get("slug", "btc-15-test")]["asset"]
        end = int(engine.clock())
        direction = 1 if side == "UP" else -1
        for i in range(121):
            price = 60000 + direction * (121 - i)
            engine.reference[asset].setdefault(end - i, dict(open=price, high=price, low=price, close=price))
    if side == "DOWN":
        bid, ask = 1 - D(ask), 1 - D(bid)
    return book(engine, bid=bid, ask=ask, **kwargs)


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("offset,allowed", [(-3, False), (0, False), (0.5, False), (3, True)])
def test_snipe_range_requires_favorable_price_to_beat(rig, side, offset, allowed):
    engine, _, now = rig
    direction = 1 if side == "UP" else -1
    history = engine.reference["BTC"]
    for i in range(121):
        history[now[0] - i] = {"close": 60000 + direction * offset + (-1) ** i}
    engine.set_paper_strategy("snipe", True)
    snipe_book(engine, side, seed=False)
    asyncio.run(engine.maintain())
    orders = engine.state("paper")["orders"]
    if allowed:
        [order] = orders.values()
        assert order["snipe_range"]["regime"] == "RANGE"
        assert order["snipe_range"]["target"] == 60000
    else:
        assert not orders
        assert "Snipe range" in engine.signals["BTC-15", "snipe"]["status"]


@pytest.mark.parametrize("case", ["gap", "stale", "future", "invalid", "flat", "trend", "transition"])
def test_snipe_range_window(rig, case):
    engine, _, now = rig
    end = now[0] + {"future": 1, "stale": -6}.get(case, 0)
    history = engine.reference["BTC"]
    for i in range(121):
        movement = i - 60 if case == "trend" else (i - 60 + 1.25 * (-1) ** i if case == "transition" else 0)
        history[end - i] = {"close": 60000 + movement}
    if case == "gap":
        del history[end - 80]
    if case == "invalid":
        history[end - 80]["close"] = float("nan")
    market = engine.markets["btc-15-test"]
    if case in ("trend", "transition"):
        result = engine.snipe_range_check(market, "DOWN", now[0])
        assert result["regime"] == ("TRANSITION" if case == "transition" else "DOWNWARD TREND")
    else:
        with pytest.raises(TradeError, match="Snipe range" if case == "flat" else "fresh index"):
            engine.snipe_range_check(market, "UP", now[0])


def test_funded_snipe_rechecks_range_before_send(rig):
    engine, sdk, now = rig
    place = sdk.place

    async def delayed_place(order, *, before_send):
        engine.reference["BTC"] = {now[0] - i: {"close": 60000} for i in range(121)}
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.place = delayed_place
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"})
        snipe_book(engine)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.previews and not sdk.sent and order["dispatch_block"] == "snipe_quote"
        assert not engine.metrics("live")["reserved"]

    asyncio.run(workflow())


def test_snipe_budget_reserves_open_basis_and_remaining_orders_across_resets(rig, tmp_path):
    engine, sdk, now = rig
    live = engine.state("live")
    engine.set_daily_loss_limit("live", D(20))
    live["blotter"] = [{"time": now[0] - 5, "pnl": "12"}, {"time": now[0] - 2, "pnl": "-7"}]
    live["positions"]["expired"] = dict(slug="expired", end=now[0] - 1, basis="2.25", hidden_pending=True)
    live["orders"]["buy"] = dict(slug="other", action="buy", qty="5", filled="2", limit=".66",
                                  state="partial", lookup_missing=True)
    engine.reset_funded_daily_pnl()
    expected = D(20) - 7 - D("2.25") - reserve(D(3), D(".66"))
    assert engine.metrics("live")["day"] == 0
    assert engine.metrics("live")["daily_risk_committed"] == 20 - expected
    assert engine.metrics("live")["daily_risk_remaining"] == expected
    assert engine.metrics("live")["snipe_risk_remaining"] == expected
    assert engine.metrics("paper")["snipe_risk_remaining"] == 10
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.metrics("live")["snipe_risk_remaining"] == expected
        now[0] += 86400
        assert restored.metrics("live")["daily_risk_remaining"] == expected + 7
        assert restored.metrics("live")["snipe_risk_remaining"] == expected + 7
        assert not restored.live_armed and restored.automation is None
    finally:
        restored.ledger.conn.close()


def test_paper_snipe_sizes_second_market_from_shared_downside_and_leaves_exits_open(rig):
    engine, _, now = rig
    state = engine.state("paper")
    engine.set_daily_loss_limit("paper", D(5))
    engine.set_paper_strategy("snipe", True)
    btc, eth = "btc-15-test", "eth-15-test"
    engine.markets[eth] = {**engine.markets[btc], "asset": "ETH", "slug": eth}
    engine.active["ETH-15"] = eth

    async def workflow():
        snipe_book(engine, slug=btc)
        await engine.evaluate(btc)
        first_cost = D(state["positions"][btc]["basis"])
        # Even an unrealized gain must not fund the second entry.
        now[0] += 1
        snipe_book(engine, slug=btc, bid=".81", ask=".82")
        snipe_book(engine, slug=eth)
        await engine.evaluate(eth)
        first, second = state["orders"].values()
        assert D(first["snipe_budget"]) == 3
        assert D(second["snipe_budget"]) == (5 - first_cost).quantize(D(".01"), rounding="ROUND_DOWN")
        assert D(second["qty"]) < D(first["qty"])
        assert first_cost + reserve(D(second["qty"]), D(second["limit"])) <= 5
        assert D("4.90") < engine.metrics("paper")["exposure"] <= 5
        engine.set_daily_loss_limit("paper", D(1))
        assert engine.metrics("paper")["snipe_risk_remaining"] == 0
        snipe_book(engine, slug=btc, bid=".85", ask=".86")
        await engine.maintain()
        assert btc not in state["positions"] and eth in state["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("remaining", ["0.00", "0.60"])
def test_snipe_depleted_budget_skips_dust_orders(rig, remaining):
    engine, _, now = rig
    state = engine.state("paper")
    state["blotter"] = [{"time": now[0], "pnl": "15"}, {"time": now[0], "pnl": str(D(remaining) - 10)}]
    engine.set_paper_strategy("snipe", True)
    snipe_book(engine)
    asyncio.run(engine.maintain())
    assert not state["orders"] and not engine.metrics("paper")["daily_loss_reached"]
    assert "full contract" in engine.signals["BTC-15", "snipe"]["status"]


@pytest.mark.parametrize("change", [False, True])
def test_funded_snipe_rechecks_daily_drawdown_after_preview(rig, change):
    engine, sdk, now = rig
    live = engine.state("live")
    live["blotter"] = [{"time": now[0] - 3, "pnl": "12"}, {"time": now[0] - 2, "pnl": "-8.75"}]

    async def preview(order, *, manual):
        assert not manual
        sdk.previews.append(order["id"])
        assert D(order["decision"]["budget"]) == D("1.25")
        assert reserve(D(order["qty"]), D(order["limit"])) <= D("1.25")
        if change:
            live["blotter"].append({"time": now[0], "pnl": "-0.50"})
        return D(".02")

    async def workflow():
        sdk.preview = preview
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"})
        snipe_book(engine)
        await engine.maintain()
        assert len(sdk.previews) == 1
        if change:
            assert not live["orders"] and not sdk.sent
            assert "risk budget" in engine.funded_signals["BTC-15", "snipe"]["status"]
        else:
            assert len(sdk.sent) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("case", ["aligned", "opposed", "missing", "thin", "custom", "small", "partial"])
def test_paper_snipe_runner_requires_alignment_and_actual_cost_recovery(rig, side, case, monkeypatch):
    engine, sdk, now = rig
    state = engine.state("paper")
    state["snipe_runner"] = True
    slug = "btc-15-test"
    engine.set_paper_strategy("snipe", True)

    async def workflow():
        snipe_book(engine, side)
        await engine.maintain()
        entry = next(iter(state["orders"].values()))
        position = state["positions"][slug]
        cost = D(position["basis"])
        assert position["snipe_runner"] and 4 < cost <= 5
        state["snipe_runner"] = False  # Existing positions retain their entry setting.
        if case == "custom":
            position["snipe_custom_exits"] = True
        if case == "small":
            engine.markets[slug]["minimum"] = "2"
        now[0] += 10
        engine.reference["BTC"].clear()
        if case != "missing":
            direction = 1 if side == "UP" else -1
            move = -5 if case == "opposed" else 5
            engine.reference["BTC"] = {now[0] - 11: {"close": 60000 + 10 * direction},
                                       now[0] - 1: {"close": 60000 + (10 + move) * direction}}
        snipe_book(engine, side, seed=False, bid=".85", ask=".87", size="1" if case == "thin" else "20")
        if case == "partial":
            match = engine.paper_match

            def reduced_depth(order, *, immediate_only=False):
                snipe_book(engine, side, bid=".85", ask=".87", size="1")
                match(order, immediate_only=immediate_only)

            monkeypatch.setattr(engine, "paper_match", reduced_depth)
        await engine.maintain()
        _, sale = state["orders"].values()
        assert D(entry["exits"]["take"]) == D(".85")
        if case in {"aligned", "partial"}:
            assert sale["source"] == "Snipe cost recovery"
            assert 0 < D(sale["qty"]) < D(entry["filled"])
            assert "snipe_runner" not in position
            if case == "partial":
                assert D(sale["filled"]) == 1 and D(position["exits"]["take"]) == D(".85")
                monkeypatch.setattr(engine, "paper_match", match)
            else:
                assert D(sale["gross"]) - D(sale["fees"]) >= cost
                assert D(state["cash"]) >= 100 and D(position["exits"]["take"]) == D(".99")
        else:
            assert sale["source"] == "Snipe take profit" and D(sale["qty"]) == D(entry["filled"])
        now[0] += 6
        snipe_book(engine, side, bid=".87", ask=".88")
        await engine.maintain()
        if case == "aligned":
            assert slug in state["positions"] and len(state["orders"]) == 2
            now[0] += 6
            snipe_book(engine, side, bid=".99", ask=".999")
            await engine.maintain()
            assert state["blotter"][-1]["reason"] == "99¢ cash-out"
        assert not state["positions"] and not sdk.sent
        assert sum(D(row["qty"]) for row in state["blotter"]) == D(entry["filled"])

    asyncio.run(workflow())


@pytest.mark.parametrize("test,other", [("runner", "scale"), ("scale", "runner"), ("trend", "runner"),
                                         ("edge-filter", "trend"),
                                         ("recovery", "scale"), ("recovery", "runner"),
                                         ("scale", "recovery"), ("runner", "recovery")])
def test_snipe_settings_persist_only_in_paper(rig, tmp_path, test, other):
    engine, sdk, now = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"
    path = f"/api/paper-snipe-{test}"
    setting = "snipe_" + test.replace("-", "_")

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            assert (await client.get("/api/state")).json()[f"paper_{setting}"] is False
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            assert (await client.post(path, json={"enabled": True})).status_code == 403
            assert (await client.post(path, headers=headers, json={"enabled": True, "mode": "live"})).status_code == 422
            assert (await client.post(path, headers=headers, json={"enabled": True})).status_code == 200
            assert (await client.get("/api/state")).json()[f"paper_{setting}"] is True
            assert (await client.post(f"/api/paper-snipe-{other}", headers=headers,
                                      json={"enabled": True})).status_code == (200 if test in {"trend", "edge-filter"} else 409)

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.state("paper")[setting] and setting not in restored.state("live")
        assert not any(restored.running.values()) and not restored.live_armed and not sdk.sent
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_recovery_sizing_and_stop_persist_on_new_paper_entries(rig, side):
    engine, sdk, now = rig
    state = engine.state("paper")
    state["snipe_recovery"] = True
    engine.set_paper_strategy("snipe", True)
    snipe_book(engine, side)
    asyncio.run(engine.maintain())
    [order] = state["orders"].values()
    assert D(order["snipe_budget"]) == D("1.50")
    assert order["exits"] == {"stop": "0.61", "take": "0.85"}
    plan = order["snipe_recovery"]
    assert D(plan["target_gain"]) >= D("1.5") * D(plan["stressed_loss"])
    state["snipe_recovery"] = False
    now[0] += 1
    snipe_book(engine, side, bid=".61", ask=".63")
    asyncio.run(engine.maintain())
    assert not state["positions"] and not sdk.sent
    [exit_row] = state["blotter"]
    assert exit_row["reason"] == "Stop loss"
    assert engine.snipe_recovery_deficit("BTC-15") == -D(exit_row["pnl"]) > 0


def test_recovery_scales_only_to_cap_and_resets_after_net_recovery(rig):
    engine, _, now = rig
    state = engine.state("paper")
    state["snipe_recovery"] = True
    market = engine.markets["btc-15-test"]
    snipe_book(engine)
    price, exits = engine.snipe_quote(market, engine.books[market["slug"]], "UP", D(".03"), mode="paper")

    def draft():
        return engine.draft_strategy_entry("paper", market["slug"], "snipe", "UP", D(3), price, exits)

    def record(pnl, key="BTC-15", source="snipe", age=0):
        state["blotter"].append(dict(time=now[0] - age, pnl=pnl, key=key, source=source))

    record("-2", age=86400)
    record("-1", key="ETH-15")
    record("-1", source="manual")
    record("3")
    record("-.25")
    record(".10")
    order = draft()
    assert D(order["snipe_recovery"]["deficit"]) == D(".15")
    assert D("1.50") < D(order["snipe_budget"]) < 3
    record("-2")
    assert D(draft()["snipe_budget"]) == 3
    state["daily_loss_limit"] = "4"
    assert D(draft()["snipe_budget"]) == D("1.85")
    record("2.15")
    assert D(draft()["snipe_budget"]) == D("1.50")
    assert engine.snipe_recovery_deficit("BTC-15") == 0
    state["daily_loss_limit"] = "1"
    with pytest.raises(TradeError, match="full contract"):
        draft()


def test_recovery_skips_poor_payoff_and_leaves_funded_quote_unchanged(rig):
    engine, _, _ = rig
    engine.state("paper")["snipe_recovery"] = True
    engine.set_paper_strategy("snipe", True)
    snipe_book(engine, bid=".73", ask=".75")
    asyncio.run(engine.maintain())
    assert not engine.state("paper")["orders"]
    assert "1.5 times" in engine.signals["BTC-15", "snipe"]["status"]
    slug = "btc-15-test"
    _, exits = engine.snipe_quote(engine.markets[slug], engine.books[slug], "UP", D(".03"), mode="live")
    assert exits == {"take": "0.85"}


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_paper_snipe_edge_needs_fresh_index_and_full_size_then_allows_exit(rig, side):
    engine, sdk, now = rig
    now[0] = START + 100
    state = engine.state("paper")
    state["snipe_edge_filter"] = True
    engine.set_paper_strategy("snipe", True)
    direction = 1 if side == "UP" else -1

    async def workflow():
        history = engine.reference["BTC"]
        snipe_book(engine, side, seed=False)
        await engine.maintain()
        assert not state["orders"]
        assert "fresh index" in engine.signals["BTC-15", "snipe"]["status"]
        history.update({now[0] - i: {"close": 60000 + direction * (60 - i)} for i in range(121)})
        market = engine.markets["btc-15-test"]
        market["target"] = None
        await engine.maintain()
        assert not state["orders"]
        assert "price to beat" in engine.signals["BTC-15", "snipe"]["status"]
        with pytest.raises(TradeError, match="price to beat"):
            engine.snipe_quote(market, engine.books[market["slug"]], side, D(".03"), mode="live")
        market["target"] = "60000"
        snipe_book(engine, side, size="1")
        await engine.maintain()
        assert not state["orders"]
        assert "Insufficient depth" in engine.signals["BTC-15", "snipe"]["status"]
        now[0] += 6
        snipe_book(engine, side, seed=False)
        await engine.maintain()
        assert not state["orders"]
        history.update({now[0] - i: {"close": 60000 + direction * (61 - i)} for i in range(6)})
        await engine.maintain()
        [entry] = state["orders"].values()
        check = entry["snipe_edge"]
        assert entry["side"] == side and entry["state"] == "filled" and entry["snipe_budget"] == "3"
        assert D(check["break_even"]) == (D(entry["gross"]) + D(entry["fees"])) / D(entry["filled"])
        assert D(check["probability"]) - D(check["break_even"]) == D(check["edge"]) >= D(".01")
        history.clear()
        now[0] += 1
        snipe_book(engine, side, bid=".85", ask=".87")
        await engine.maintain()
        assert not state["positions"] and state["blotter"][-1]["reason"] == "Snipe take profit"
        assert not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("preview_fee, allowed", [(".02", True), (".03", True), (".04", False)])
def test_funded_snipe_edge_includes_higher_preview_fee(rig, monkeypatch, preview_fee, allowed):
    engine, sdk, _ = rig
    # Two contracts at 66¢ cost $1.35 with local fees, exactly 1¢ edge per contract.
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *args: D(".685"))
    sdk.preview_fee = preview_fee

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"}, tests={"snipe_edge_filter"}, budget=D("1.36"))
        snipe_book(engine)
        await engine.maintain()
        assert sdk.previews and bool(sdk.sent) == allowed
        if allowed:
            [order] = engine.state("live")["orders"].values()
            assert D(order["qty"]) == 2 and D(order["snipe_edge"]["edge"]) == D(".01")
        else:
            assert "After-fee edge" in engine.funded_signals["BTC-15", "snipe"]["status"]
            assert not engine.state("live")["orders"]

    asyncio.run(workflow())


def test_paper_snipe_edge_rechecks_rounded_cost_at_submission(rig, monkeypatch):
    engine, _, _ = rig
    state = engine.state("paper")
    state["snipe_edge_filter"] = True
    snipe_book(engine)
    # One contract at 66¢ costs 68¢ after rounding. Exactly 69% qualifies.
    probability = [D(".69")]
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *args: probability[0])
    order = engine.draft(order_payload(budget=".68", limit=".66", exits={"take": "0.85"}), source="snipe")
    assert D(order["qty"]) == 1 and D(order["snipe_edge"]["edge"]) == D(".01")
    probability[0] = D(".6899")
    with pytest.raises(TradeError, match="After-fee edge"):
        asyncio.run(engine.submit(order))
    assert not state["orders"]


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_paper_snipe_trend_waits_for_confirmation_and_never_blocks_exits(rig, side):
    engine, _, now = rig
    now[0] = START + 60
    state = engine.state("paper")
    state["snipe_trend"] = True
    engine.set_paper_strategy("snipe", True)

    async def workflow():
        direction = 1 if side == "UP" else -1
        history = engine.reference["BTC"] = {
            now[0] - i: {"close": 60000 + direction * (31 - i)} for i in range(121)
        }
        snipe_book(engine, side, seed=False)
        history[now[0] + 1] = {"close": 60000 + direction * 32}
        await engine.maintain()
        assert not state["orders"]
        now[0] += 1
        snipe_book(engine, side, seed=False)
        await engine.maintain()
        [entry] = state["orders"].values()
        assert entry["snipe_trend"] and entry["side"] == side and entry["state"] == "filled"
        assert entry["snipe_budget"] == "3"
        history.clear()
        now[0] += 1
        snipe_book(engine, side, seed=False, bid=".85", ask=".87")
        await engine.maintain()
        assert not state["positions"] and len(state["orders"]) == 2

    asyncio.run(workflow())


def aligned_snipe_book(engine, now, side="UP", *, bid=".64", ask=".66", size="20", weak=False):
    direction = 1 if side == "UP" else -1
    snipe_book(engine, side, bid=".60", ask=".62", stamp=now[0] - 10)
    engine.reference["BTC"] = {now[0] - 11: {"close": 60000 + 20 * direction},
                               now[0] - 1: {"close": 60000 + (21 if weak else 40) * direction}}
    snipe_book(engine, side, bid=bid, ask=ask, size=size)


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("case", ["full", "partial", "missed_add", "retry", "smaller_limit"])
def test_paper_snipe_allows_only_one_add_to_a_winner_then_closes_both(rig, monkeypatch, side, case):
    engine, sdk, now = rig
    state = engine.state("paper")
    state.update(snipe_scale=True, daily_loss_limit="60", per_buy_limit="2" if case == "smaller_limit" else "10")
    engine.running["snipe"] = True
    slug = "btc-15-test"
    match = engine.paper_match

    def expire_once(order, *, immediate_only=False):
        if immediate_only and ((case == "retry" and len(state["orders"]) == 1)
                               or (case == "missed_add" and order.get("snipe_stage") == "scale")):
            order["state"] = "expired"
            return
        match(order, immediate_only=immediate_only)

    monkeypatch.setattr(engine, "paper_match", expire_once)

    async def workflow():
        assert engine.metrics("paper")["snipe_risk_remaining"] == 20
        now[0] += 10
        aligned_snipe_book(engine, now, side, size="3" if case == "partial" else "20")
        await engine.maintain()
        if case == "retry":
            assert not state["positions"]
            now[0] += 1
            aligned_snipe_book(engine, now, side)
            await engine.maintain()
        first = list(state["orders"].values())[-1]
        position = state["positions"][slug]
        cost = D(position["basis"])
        assert first["snipe_stage"] == "entry"
        assert D(first["snipe_budget"]) == (2 if case == "smaller_limit" else 5)
        assert D(position["exits"]["take"]) == D(".85") and "snipe_runner" not in position
        now[0] += 15
        aligned_snipe_book(engine, now, side, bid=".72", ask=".73")
        await engine.maintain()
        add = list(state["orders"].values())[-1]
        assert add["snipe_stage"] == "scale" and add["side"] == side
        assert reserve(D(add["qty"]), D(add["limit"])) <= D(add["snipe_budget"]) <= cost / 2
        assert (D(add["filled"]) == 0) == (case == "missed_add")
        assert D(position["basis"]) <= min(D("7.50"), cost * D("1.5"))
        for bid, ask in [(".75", ".76"), (".85", ".86"), (".72", ".73")]:
            now[0] += 60
            aligned_snipe_book(engine, now, side, bid=bid, ask=ask)
            await engine.maintain()
        buys = [o for o in state["orders"].values() if o["action"] == "buy"]
        assert len(buys) == 2 + (case == "retry")
        assert not state["positions"] and not sdk.sent
        [sale] = state["blotter"]
        assert sale["reason"] == "Snipe take profit"
        assert D(sale["qty"]) == D(first["filled"]) + D(add["filled"])
        assert D(state["cash"]) == D(100) + D(sale["pnl"])

    asyncio.run(workflow())


@pytest.mark.parametrize("case", ["early", "weak", "opposite", "thin", "fees", "trim", "wide", "near_close",
                                   "stale", "custom", "disabled", "loss", "busy", "edge_filter"])
def test_paper_snipe_rejects_unsafe_or_ineligible_adds(rig, case):
    engine, sdk, now = rig
    state = engine.state("paper")
    state["snipe_scale"] = True
    engine.running["snipe"] = True
    engine.spread = D(".05")
    slug = "btc-15-test"

    async def workflow():
        now[0] += 10
        aligned_snipe_book(engine, now)
        await engine.evaluate(slug)
        [first] = state["orders"].values()
        now[0] += 14 if case == "early" else 20
        if case == "near_close":
            now[0] = START + 870
        if case == "trim":
            state["blotter"].append(dict(slug=slug, time=now[0], pnl="0"))
        if case == "custom":
            state["positions"][slug]["snipe_custom_exits"] = True
        if case == "disabled":
            state.update(snipe_scale=False, hypervisor_enabled=True)
        if case == "edge_filter":
            state["snipe_edge_filter"] = True  # Enough history for alignment, too little to estimate settlement.
        if case == "loss":
            state["blotter"].append(dict(slug="other", time=now[0], pnl="-5"))
        if case == "busy":
            first["state"] = "partial"
        bid, ask = (".68", ".69") if case == "fees" else (".72", ".76" if case == "wide" else ".73")
        aligned_snipe_book(engine, now, "DOWN" if case == "opposite" else "UP", bid=bid, ask=ask,
                           size="1" if case == "thin" else "20", weak=case == "weak")
        if case == "stale":
            now[0] += 4
        await engine.evaluate(slug)
        assert list(state["orders"].values()) == [first]
        assert not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("asset,side", [("BTC", "UP"), ("ETH", "DOWN")])
def test_paper_snipe_enters_on_enable_and_sells_remaining_at_target_or_better(rig, asset, side):
    engine, sdk, now = rig
    now[0] = START + 180
    slug = f"{asset.lower()}-15-test"
    key = f"{asset}-15"
    if asset == "ETH":
        engine.markets[slug] = {**engine.markets["btc-15-test"], "slug": slug, "asset": asset}
        engine.active[key] = slug
    state = engine.state("paper")

    async def workflow():
        for _ in range(12):
            now[0] += 1
            snipe_book(engine, side, slug=slug)
            await engine.maintain()
        assert state["orders"] == {}

        engine.set_paper_strategy("snipe", True)

        now[0] += 1
        snipe_book(engine, side, slug=slug)
        await engine.maintain()
        [entry] = state["orders"].values()
        assert (entry["source"], entry["kind"], entry["side"], entry["state"]) == ("snipe", "immediate", side, "filled")
        assert D(entry["limit"]) == D(".66") and D(entry["exits"]["take"]) == D(".85")
        engine.set_paper_strategy("snipe", False)
        state["positions"][slug]["exits"] = {"take": ".75"}  # Position opened with the previous default.
        assert D(snapshot(engine, "paper", key)["positions"][0]["exits"]["take"]) == D(".85")

        now[0] += 1
        snipe_book(engine, side, bid=".84", ask=".86", slug=slug)
        await engine.maintain()
        assert len(state["orders"]) == 1

        now[0] += 1
        snipe_book(engine, side, bid=".85", ask=".87", slug=slug, size="1")
        await engine.maintain()
        sale = list(state["orders"].values())[-1]
        assert D(sale["limit"]) == D(".85") and D(sale["filled"]) == 1
        assert D(state["positions"][slug]["qty"]) == D(entry["filled"]) - 1

        now[0] += 5
        snipe_book(engine, side, bid=".87", ask=".89", slug=slug)
        await engine.maintain()
        assert D(state["blotter"][-1]["exit"]) == D(".87")
        assert not state["positions"] and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("side,fast", [("UP", False), ("DOWN", True)])
def test_paper_snipe_reversal_requires_confirmation_and_bid_floor(rig, side, fast):
    engine, _, now = rig
    state = engine.state("paper")
    slug = "btc-15-test"
    snipe_book(engine, side)
    position = slow_position(engine, engine.markets[slug], now[0], side)
    position.update(source="snipe", entry_gross="6.6", basis="6.75", exits={"take": ".85"})
    direction = 1 if side == "UP" else -1

    async def tick(bid, ask):
        snipe_book(engine, side, bid=bid, ask=ask)
        await engine.maintain()

    async def workflow():
        now[0] += 31
        await tick(".02", ".04")
        assert not state["orders"]
        if fast:
            late_trend_reversal(engine, now[0], side, initial=75)
            await tick(".49", ".51")
            assert not state["orders"]
            now[0] += 1
            late_trend_reversal(engine, now[0], side, initial=75)
            await tick(".50", ".52")
            source, floor = "Snipe high-velocity reversal", D(".50")
        else:
            slow_readings(engine, now[0], side)
            engine.reference["BTC"][now[0] - 9]["close"] = 60000 + direction
            await tick(".38", ".40")
            assert not state["orders"]
            now[0] += 1
            slow_readings(engine, now[0], side)
            await tick(".34", ".36")
            assert not state["orders"]
            now[0] += 1
            slow_readings(engine, now[0], side)
            await tick(".37", ".39")
            source, floor = "Snipe reversal", D(".35")
        [sale] = state["orders"].values()
        assert sale["source"] == source and D(sale["limit"]) == floor
        assert D(state["blotter"][0]["exit"]) >= floor
        assert D(sale["qty"]) == D(position["qty"]) == 5
        now[0] += 6
        slow_readings(engine, now[0], side)
        await tick(*((".50", ".52") if fast else (".37", ".39")))
        assert len(state["orders"]) == 1
        now[0] += 6
        if fast:
            slow_readings(engine, now[0], side)
            await tick(".47", ".49")
            assert state["blotter"][-1]["reason"] == "Snipe continued decline"
        else:
            await tick(".68", ".70")
            assert len(state["orders"]) == 1
            now[0] += 6
            await tick(".69", ".71")
            assert state["blotter"][-1]["reason"] == "Snipe retest"
            assert D(state["blotter"][-1]["pnl"]) >= 0
        assert not state["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("qty,left,expected", [("5", "5", 0), ("7", "6", 0), ("6", "7", 0), ("12", "6", 6)])
def test_snipe_reversal_retry_respects_lot_and_trim_limits(qty, left, expected):
    position = {"qty": qty, "snipe_trim_left": left}
    assert Engine.snipe_reversal_size(position, {"minimum": "6", "step": "1"}) == expected


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_snipe_retries_partial_full_reversal_at_minimum(rig, mode):
    engine, sdk, now = rig
    slug = "btc-15-test"
    market = engine.markets[slug]
    market.update(minimum="6", step="1")
    position = slow_position(engine, market, now[0])
    position.update(source="snipe", exits={"take": ".85"})
    assert engine.snipe_reversal_size(position, market) == 10
    # Four contracts filled before cancellation. The remaining six are one valid lot.
    position.update(qty="6", basis="4.80", entry_gross="4.80", snipe_first_exit=".39", snipe_trim_left="6")
    state = engine.state(mode)
    if mode == "live":
        state["account"] = "account"
        state["positions"][slug] = engine.state("paper")["positions"].pop(slug)
        sdk.remote_net = D(6)
        sdk.preview_fee = ".01"
    slow_readings(engine, now[0])
    snipe_book(engine, bid=".39", ask=".41")
    asyncio.run(engine.maintain())
    [retry] = state["orders"].values()
    assert retry["source"] == "Snipe reversal" and D(retry["qty"]) == 6


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("decline", [False, True])
def test_snipe_partial_trim_before_retest_after_restart(rig, tmp_path, mode, decline):
    engine, sdk, now = rig
    slug = "btc-15-test"
    market = engine.markets[slug]
    position = slow_position(engine, market, now[0])
    position.update(source="snipe", basis="6.75", entry_gross="6.6", exits={"take": ".85"})
    if mode == "live":
        engine.state(mode)["account"] = "account"
        engine.state(mode)["positions"][slug] = engine.state("paper")["positions"].pop(slug)
        sdk.remote_net = D(10)
        sdk.preview_fee = ".01"

    async def tick(worker, bid, size="20"):
        now[0] += 6
        slow_readings(worker, now[0])
        snipe_book(worker, bid=bid, ask=str(D(bid) + D(".02")), size=size)
        await worker.maintain()

    async def workflow():
        await tick(engine, ".39", "2")
        if mode == "live":
            sdk.report = ("partial", D(2), D(".39"), D(".01"))
            sdk.remote_net = D(8)
            await tick(engine, ".39")
        assert D(position["snipe_trim_left"]) == 3
        engine.ledger.save(mode)
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            restored.markets[slug] = market
            restored.active["BTC-15"] = slug
            state = restored.state(mode)
            holding = state["positions"][slug]
            # Cancellation repeats the cumulative fill already saved before restart.
            sdk.report = ("canceled", D(2), D(".39"), D(".01"))
            await tick(restored, ".69")
            assert len(state["orders"]) == 1
            assert D(holding["snipe_trim_left"]) == 3
            if decline:
                await tick(restored, ".35")
                _, sale = state["orders"].values()
                assert sale["source"] == "Snipe continued decline" and D(sale["qty"]) == 8
                return
            await tick(restored, ".38")
            _, retry = state["orders"].values()
            assert retry["source"] == "Snipe reversal" and D(retry["qty"]) == 3
            if mode == "live":
                sdk.report = ("filled", D(3), D(".38"), D(".01"))
                sdk.remote_net = D(5)
                await tick(restored, ".38")
            assert D(holding["snipe_trim_left"]) == 0
            await tick(restored, ".69")
            _, _, sale = state["orders"].values()
            assert sale["source"] == "Snipe retest" and D(sale["qty"]) == 5
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_snipe_partial_trim_retries_only_outstanding_half(rig):
    engine, _, now = rig
    slug = "btc-15-test"
    state = engine.state("paper")
    position = slow_position(engine, engine.markets[slug], now[0], qty="7.36")
    position.update(source="snipe", exits={"take": ".85"})

    async def workflow():
        for size, remaining in [("1", "6.36"), ("20", "3.68"), ("20", "3.68")]:
            now[0] += 6
            slow_readings(engine, now[0])
            snipe_book(engine, bid=".37", ask=".39", size=size)
            await engine.maintain()
            assert D(position["qty"]) == D(remaining)
        assert [D(o["qty"]) for o in state["orders"].values()] == [D("3.68"), D("2.68")]
        now[0] += 6
        slow_readings(engine, now[0])
        snipe_book(engine, bid=".35", ask=".37")
        await engine.maintain()
        assert not state["positions"]
        assert state["blotter"][-1]["reason"] == "Snipe continued decline"

    asyncio.run(workflow())


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("rig", ["round_open"], indirect=True)
def test_snipe_retries_an_expired_entry_once_after_a_new_quote(rig, monkeypatch, mode):
    engine, sdk, now = rig
    now[0] = START + 8
    state = engine.state(mode)
    match = engine.paper_match

    def expire_buy(order, *, immediate_only=False):
        if immediate_only and order["source"] == "snipe":
            order["state"] = "expired"
            return
        match(order, immediate_only=immediate_only)

    async def expire_funded(order, *, before_send):
        before_send()
        sdk.sent.append(order["id"])
        return OrderPlacement(f"snipe-{len(sdk.sent)}", ("expired", D(0), D(0), D(0)))

    async def workflow():
        if mode == "paper":
            engine.set_paper_strategy("snipe", True)
            monkeypatch.setattr(engine, "paper_match", expire_buy)
        else:
            sdk.place = expire_funded
            await connect_and_arm_manual(engine)
            await arm_auto(engine, strategies={"snipe"})
        for _ in range(12):
            snipe_book(engine)
            await engine.maintain()
            now[0] += 1
        assert now[0] == START + 20 and not state["orders"] and not sdk.sent
        snipe_book(engine, bid=".77", ask=".79")
        await engine.maintain()
        assert not state["orders"]  # Less than 5¢ estimated net at the target.
        assert not any("snipe" in event["message"].lower() and "Skipped" in event["message"]
                       for event in state["events"])
        now[0] += 1
        snipe_book(engine)
        await engine.maintain()
        [first] = state["orders"].values()
        await engine.maintain()
        assert list(state["orders"].values()) == [first]
        for _ in range(15):
            now[0] += 1
            snipe_book(engine)
            await engine.maintain()
        assert [order["state"] for order in state["orders"].values()] == ["expired", "expired"]
        assert not state["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("invalid", ["dip", "stale"])
@pytest.mark.parametrize("rig", ["round_open"], indirect=True)
def test_snipe_accepts_first_fresh_qualifying_quote(rig, invalid):
    engine, _, now = rig
    now[0] = START + 20
    engine.set_paper_strategy("snipe", True)

    async def workflow():
        if invalid == "dip":
            snipe_book(engine, bid=".63", ask=".65")
        else:
            snipe_book(engine, stamp=now[0] - 4, observed=now[0])
        await engine.maintain()
        assert not engine.state("paper")["orders"]
        now[0] += 0.25
        snipe_book(engine, "DOWN")
        await engine.maintain()
        [entry] = engine.state("paper")["orders"].values()
        assert entry["side"] == "DOWN"

    asyncio.run(workflow())



@pytest.mark.parametrize("change", [None, "chance", "offer", "handoff"])
@pytest.mark.parametrize("rig", ["round_open"], indirect=True)
def test_funded_snipe_rechecks_the_book_after_preview(rig, change):
    engine, sdk, now = rig
    now[0] = START + 6
    state = engine.state("live")

    async def preview(order, *, manual):
        assert not manual
        sdk.previews.append(order["id"])
        now[0] += 1
        if change == "handoff":
            now[0] = START + 60
        if change == "chance":
            snipe_book(engine, bid=".63", ask=".65")
        elif change == "offer":
            snipe_book(engine, bid=".65", ask=".67")
        return "0.01"

    async def place(order, *, before_send):
        before_send()
        sdk.sent.append(order["id"])
        quantity = D(order["qty"])
        sdk.remote_net += quantity if order["action"] == "buy" else -quantity
        return OrderPlacement(f"snipe-{len(sdk.sent)}", ("filled", quantity, D(order["limit"]), D(".01")))

    async def workflow():
        sdk.preview = preview
        sdk.place = place
        await connect_and_arm_manual(engine)
        if change == "handoff":
            await arm_auto(engine, strategies={"snipe", "late_trend"},
                           schedule={"snipe": "00:05", "late_trend": "00:06"})
        else:
            await arm_auto(engine, strategies={"snipe"})
        for _ in range(13):
            now[0] += 1
            snipe_book(engine)
            await engine.maintain()
        assert now[0] == START + 19 and not sdk.previews and not sdk.sent and not state["orders"]
        now[0] += 1
        snipe_book(engine)
        await engine.maintain()
        assert not engine.state("paper")["orders"]
        assert len(sdk.previews) == 1, engine.funded_signals["BTC-15", "snipe"]["status"]
        if change:
            assert not state["orders"] and not sdk.sent
            return
        [entry] = state["orders"].values()
        assert entry["state"] == "filled" and entry["kind"] == "immediate"
        assert entry["automation_id"] == engine.automation.id

        await engine.halt("live", True)
        get_net = sdk.net

        async def falling_bid(slug):
            now[0] += 1
            snipe_book(engine, bid=".84", ask=".86")
            return await get_net(slug)

        sdk.net = falling_bid
        snipe_book(engine, bid=".88", ask=".90")
        await engine.maintain()
        assert sdk.sent == [entry["id"]]

        sdk.net = get_net
        now[0] += 5
        snipe_book(engine, bid=".88", ask=".90")
        await engine.maintain()
        [_, sale] = state["orders"].values()
        assert sale["state"] == "filled" and sale["source"] == "Snipe take profit"
        assert D(sale["limit"]) == D(".85") and not state["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("bid,ask,size,allowed", [
    (".63", ".65", "20", False),  # Cheaper but no longer a 65% midpoint.
    (".64", ".68", "20", False),  # Midpoint qualifies, spread no longer does.
    (".65", ".67", ".001", False),
    (".68", ".70", "20", False),
    (".65", ".67", "20", True),
])
def test_funded_snipe_rechecks_quote_after_throttle(rig, side, bid, ask, size, allowed):
    engine, sdk, now = rig
    engine.state("paper")["snipe_trend"] = True  # No index confirmation required in Funded.
    engine.state("paper")["snipe_edge_filter"] = True
    place = sdk.place

    async def delayed_place(order, *, before_send):
        now[0] += 1
        snipe_book(engine, side, bid=bid, ask=ask, size=size)
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.place = delayed_place
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"})
        snipe_book(engine, side, bid=".66", ask=".68")
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert len(sdk.previews) == 1 and D(order["limit"]) == D(".68")
        assert sdk.sent == ([order["id"]] if allowed else [])
        assert order["state"] == ("submitted" if allowed else "rejected")
        assert order.get("dispatch_block") == (None if allowed else "snipe_quote")
        assert bool(engine.metrics("live")["reserved"]) is allowed
        assert engine.funded_attempts(engine.automation) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("scale", [False, True])
@pytest.mark.parametrize("exact", [False, True])
def test_funded_snipe_rechecks_reserved_risk_after_throttle(rig, exact, scale):
    engine, sdk, now = rig
    place = sdk.place

    async def delayed_place(order, *, before_send):
        cost = reserve(D(order["qty"]), D(order["limit"]))
        excess = D(0) if exact else D(".01")
        # A settlement consumes the available room, including fractional-cent reservations.
        limit = D(20) if scale else D(5)
        if not scale:
            engine.set_daily_loss_limit("live", limit - excess)
        loss = limit - cost + (excess if scale else 0)
        engine.state("live")["blotter"].append({"time": now[0], "pnl": str(-loss)})
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.place = delayed_place
        await connect_and_arm_manual(engine)
        if scale:
            engine.state("live")["per_buy_limit"] = "10"
            engine.set_daily_loss_limit("live", D(60))
            await arm_auto(engine, strategies={"snipe"}, tests={"snipe_scale"}, budget=D(8))
            now[0] += 10
            aligned_snipe_book(engine, now)
        else:
            await arm_auto(engine, strategies={"snipe"})
            snipe_book(engine, bid=".73", ask=".75")
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.sent == ([order["id"]] if exact else [])
        assert bool(engine.metrics("live")["reserved"]) is exact
        if not exact:
            assert order["state"] == "rejected" and order["dispatch_block"] == "local_check"
            assert "remaining daily risk budget" in order["message"]

    asyncio.run(workflow())


@pytest.mark.parametrize("cap", ["allocation", "exposure_limit"])
def test_funded_snipe_scale_counts_its_reservation_once(rig, cap):
    engine, sdk, now = rig
    engine.state("live")[cap] = "5"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"}, tests={"snipe_scale"}, budget=D(5))
        now[0] += 10
        aligned_snipe_book(engine, now)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.sent == [order["id"]], order["message"]
        assert D("4.98") < engine.metrics("live")["reserved"] <= 5

    asyncio.run(workflow())


def funded_snipe_reversal(rig):
    engine, sdk, now = rig
    slug = "btc-15-test"
    state = engine.state("live")
    state["account"] = "account"
    sdk.remote_net = D(10)
    position = slow_position(engine, engine.markets[slug], now[0])
    position.update(source="snipe", exits={"take": ".85"})
    state["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    slow_readings(engine, now[0])
    snipe_book(engine, bid=".39", ask=".41")
    return state, position


@pytest.mark.parametrize("cause", ["deadline", "rate_limit", "local_check"])
def test_funded_snipe_reversal_keeps_half_size_and_labels_local_blocks(rig, cause):
    engine, sdk, now = rig
    state, position = funded_snipe_reversal(rig)

    async def block(order, *, before_send):
        raise SendBlocked("private detail", status=429 if cause == "rate_limit" else 0,
                          reasons={"LOCAL_DEADLINE_PASSED"} if cause == "deadline" else ())

    sdk.place = block
    asyncio.run(engine.maintain())
    [sale] = state["orders"].values()
    assert sale["source"] == "Snipe reversal" and D(sale["qty"]) == 5
    assert sale["state"] == "rejected" and sale["dispatch_block"] == cause
    assert D(position["qty"]) == 10 and "snipe_first_exit" not in position
    # Even a predicted deadline miss cannot retry the same still-valid signal.
    now[0] += 1.5
    slow_readings(engine, int(now[0]))
    asyncio.run(engine.maintain())
    assert len(state["orders"]) == 1
    now[0] += .5
    slow_readings(engine, int(now[0]))
    asyncio.run(engine.maintain())
    assert len(state["orders"]) == (2 if cause == "deadline" else 1)


@pytest.mark.parametrize("stage", ["account", "journal"])
@pytest.mark.parametrize("source,quantity,floor", [
    ("Snipe reversal", 5, ".35"), ("Snipe continued decline", 10, ".35"), ("Slow-reversal exit", 10, ".20"),
])
def test_funded_expired_reversal_rechecks_on_fresh_data(rig, monkeypatch, stage, source, quantity, floor):
    engine, sdk, now = rig
    state, position = funded_snipe_reversal(rig)
    if source == "Snipe continued decline":
        position.update(snipe_first_exit=".43", snipe_trim_left="0")
    if source == "Slow-reversal exit":
        position.update(source="late_trend", exits={}, late_trend_slow_reversal=True)
    # One-second candles. The previous second's confirmation has only 70 ms left.
    slow_readings(engine, now[0] - 1)
    now[0] += .93
    start = now[0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    save = engine.ledger.save
    checks, sent = [], []

    def delayed_save(mode):
        save(mode)
        if stage == "journal" and now[0] == start and any(o["state"] == "submitting" for o in state["orders"].values()):
            now[0] += .12

    async def open_ids(slug):
        checks.append(slug)
        if stage == "account" and now[0] == start:
            now[0] += .12
        return set()

    def exchange(request):
        sent.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"id": "accepted"})

    async def workflow():
        monkeypatch.setattr(engine.ledger, "save", delayed_save)
        sdk.open_ids = open_ids
        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
            sdk.place = Venue(Signer("test", base64.b64encode(bytes(32)).decode()), client).place
            await engine.maintain()
            assert not sent and len(checks) == 1 and D(position["qty"]) == 10
            if stage == "journal":
                [missed] = state["orders"].values()
                assert missed["dispatch_block"] == "deadline" and missed["state"] == "rejected"
                assert missed["submitted_at"] < missed["send_by"] <= missed["journaled_at"] < missed["expiry"]
            else:
                assert not state["orders"]
            now[0] = start + .5
            slow_readings(engine, int(now[0]))
            await engine.maintain()
            assert len(checks) == 1  # No rapid retries.
            now[0] = start + 1.1
            book(engine, bid=D(floor) - D(".01"), ask=D(floor) + D(".01"))
            await engine.maintain()
            assert len(checks) == 1  # No executable bid at the floor.
            now[0] = start + 1.2
            snipe_book(engine, bid=".39", ask=".41", seed=False)
            await engine.maintain()
            assert len(checks) == 2
            [sale] = engine.active_orders("live")
            assert sent == [sale["id"]] and sale["created"] > start
            assert sale["source"] == source
            assert D(sale["qty"]) == quantity and D(sale["limit"]) == D(floor)
            assert sale["journaled_at"] < sale["send_by"]

    asyncio.run(workflow())


@pytest.mark.parametrize("change", ["reference", "bid", "size", "new_signal_after_deadline"])
def test_funded_snipe_reversal_rechecks_after_throttle(rig, change):
    engine, sdk, now = rig
    state, position = funded_snipe_reversal(rig)
    place = sdk.place

    async def delayed_place(order, *, before_send):
        now[0] += 2 if change == "new_signal_after_deadline" else 1
        slow_readings(engine, now[0])
        if change == "reference":
            engine.reference["BTC"][now[0]]["close"] = 60001
        elif change == "bid":
            snipe_book(engine, bid=".34", ask=".36", seed=False)
        elif change == "size":
            position["qty"] = "8"
        return await place(order, before_send=before_send)

    sdk.place = delayed_place
    asyncio.run(engine.maintain())
    [sale] = state["orders"].values()
    assert not sdk.sent and sale["state"] == "rejected"
    assert sale["dispatch_block"] == ("deadline" if change == "new_signal_after_deadline" else "snipe_quote")
    assert "snipe_first_exit" not in position


@pytest.mark.parametrize("cause", ["account_mismatch", "uncertain", "zero_fill", "rate_limit"])
def test_funded_snipe_reversal_preserves_other_exit_guards(rig, cause):
    engine, sdk, now = rig
    state, position = funded_snipe_reversal(rig)

    async def blocked(order, *, before_send):
        raise SendBlocked("Exchange cooldown outlasts signal", status=429, reasons={"LOCAL_DEADLINE_PASSED"})

    async def workflow():
        if cause == "account_mismatch":
            sdk.remote_net = D(9)
        elif cause == "rate_limit":
            sdk.place = blocked
        elif cause == "uncertain":
            sdk.unknown = True
        else:
            sdk.report = ("expired", D(0), D(0), D(0))
        await engine.maintain()
        sdk.remote_net = D(10)
        now[0] += 3
        slow_readings(engine, now[0])
        snipe_book(engine, bid=".39", ask=".41")
        await engine.maintain()
        assert D(position["qty"]) == 10
        if cause == "account_mismatch":
            assert not state["orders"] and not sdk.sent
        else:
            [sale] = state["orders"].values()
            if cause == "rate_limit":
                assert sale["dispatch_block"] == "rate_limit" and not sdk.sent
            else:
                assert sdk.sent == [sale["id"]]
                assert sale["state"] == ("uncertain" if cause == "uncertain" else "expired")

    asyncio.run(workflow())


def test_order_lookup_404_blocks_its_round_but_allows_other_markets(rig):
    engine, sdk, _ = rig
    eth = "eth-15-test"
    engine.markets[eth] = {**engine.markets["btc-15-test"], "slug": eth, "asset": "ETH"}
    engine.active["ETH-15"] = eth

    async def missing(order, venue_id):
        raise VenueError("Order lookup returned HTTP 404", status=404)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15", "ETH-15"})
        snipe_book(engine)
        await engine.maintain()
        [first] = engine.active_orders("live")
        sdk.get = missing
        snipe_book(engine, slug=eth)
        await engine.maintain()
        orders = list(engine.state("live")["orders"].values())
        assert [order["key"] for order in orders] == ["BTC-15", "ETH-15"]
        assert first["state"] == "submitted" and first["lookup_missing"]
        assert engine.funded_round_attempted(first["slug"]) and engine.funded_entry_waiting(first["slug"])
        assert engine.metrics("live")["loss_check"] < 0

    asyncio.run(workflow())


@pytest.mark.parametrize("status", ["canceled", "expired", "filled"])
def test_funded_ioc_final_receipt_controls_retry_without_lookup(rig, status):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 280

    async def place(order, *, before_send):
        before_send()
        sdk.sent.append(order["id"])
        fill = (D(order["qty"]), D(order["limit"]), D(".01")) if status == "filled" else (D(0), D(0), D(0))
        return OrderPlacement(f"order-{len(sdk.sent)}", (status, *fill))

    async def workflow():
        sdk.place = place
        sdk.preview_fee = "0.00"
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        late_trend_streak(engine, now)
        for _ in range(15):
            late_trend_offer(engine)
            await engine.maintain()
            now[0] += 1
        assert len(sdk.sent) == (1 if status == "filled" else 2)
        assert not engine.active_orders("live")
        assert bool(engine.state("live")["positions"]) == (status == "filled")

    asyncio.run(workflow())


def test_funded_late_trend_zero_fill_retry_waits_for_newer_book_than_dispatch(rig):
    engine, sdk, now = rig
    now[0] = START + 620
    place = sdk.place

    async def missed_order(order, *, before_send):
        now[0] += 2
        late_trend_offer(engine, offer=".85")
        result = await place(order, before_send=before_send)
        return OrderPlacement(result.id, ("canceled", D(0), D(0), D(0)))

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"})
        sdk.preview_fee = "0"
        sdk.place = missed_order
        late_trend_streak(engine, now, offer=".85")
        await engine.maintain()
        [first] = engine.state("live")["orders"].values()
        sdk.place = place
        # The scan delay runs from decision time. The dispatch book is still fresh after it.
        for _ in range(2):
            now[0] += 2
            late_trend_index(engine, now[0], offset=100)
            await engine.maintain()
        assert sdk.sent == [first["id"]] and len(sdk.previews) == 1
        late_trend_offer(engine, offer=".85")
        await engine.maintain()
        [retry] = engine.active_orders("live")
        assert sdk.sent == [first["id"], retry["id"]] and len(sdk.previews) == 2
        assert retry["late_trend_estimate"]["book_time"] > first["late_trend_estimate"]["book_time"]

    asyncio.run(workflow())


def test_lowering_funded_daily_loss_limit_stops_active_automation(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.state("live")["blotter"].append({"time": now[0], "pnl": "-3"})
        engine.set_daily_loss_limit("live", D(3))
        with pytest.raises(TradeError, match="Daily loss limit"):
            await arm_auto(engine)

        engine.set_daily_loss_limit("live", D("3.01"))
        await arm_auto(engine)
        snipe_book(engine)
        await engine.maintain()
        assert not sdk.sent and not sdk.previews
        assert "daily risk budget" in engine.funded_signals["BTC-15", "snipe"]["status"]
        engine.set_daily_loss_limit("live", D(6))
        now[0] += 6
        snipe_book(engine)
        await engine.maintain()
        [order] = engine.active_orders("live")
        engine.set_daily_loss_limit("live", D(3))
        assert engine.funded_automation_status() == {"active": False, "reason": "Daily loss limit reached"}
        await engine.maintain()
        assert order["kind"] == "immediate" and sdk.sent == [order["id"]]

    asyncio.run(workflow())


def test_unattended_session_runs_funded_lifecycle_with_no_manual_order_intent(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        snipe_book(engine)
        await engine.maintain()
        assert not sdk.sent
        await arm_auto(engine)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.sent == [order["id"]]
        assert sdk.previews == [(order["id"], False)]
        assert order["automation_id"] == engine.automation.id
        assert order["kind"] == "immediate" and order["limit"] == "0.66" and not order.get("post_only")
        assert reserve(D(order["qty"]), D(order["limit"])) <= 3
        assert not engine.previews and not engine.state("paper")["orders"]
        assert engine.funded_automation_status()["attempts"] == 1
        sdk.report = ("filled", D(order["qty"]), D(".66"), D(".00"))
        await engine.maintain()
        holding = engine.state("live")["positions"][order["slug"]]
        assert holding["exits"] == {"take": "0.85"}
        assert engine.funded_signals["BTC-15", "snipe"]["status"] == "Funded filled"

        engine.stop_funded_automation("Stopped by the operator")
        sdk.remote_net = D(holding["qty"])
        now[0] += 1
        snipe_book(engine, bid=".85", ask=".86")
        await engine.maintain()
        [sale] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        assert sale["source"] == "Snipe take profit" and sale["limit"] == "0.85"
        sdk.report = ("filled", D(sale["qty"]), D(".85"), D(".00"))
        await engine.maintain()
        assert not engine.state("live")["positions"]
        assert D(engine.state("live")["blotter"][-1]["pnl"]) > 0

    asyncio.run(workflow())


def test_funded_session_scope_budget_and_disarm_are_enforced(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        snipe_book(engine)
        await arm_auto(engine, markets={"ETH-15"})
        await engine.maintain()
        assert not sdk.sent
        engine.stop_funded_automation("New session")
        with pytest.raises(TradeError, match="Select funded markets and strategies"):
            await arm_auto(engine, strategies={"reversal"})
        await arm_auto(engine)
        forged = engine.draft_strategy_entry("live", "btc-15-test", "snipe", "UP", D(5), D(".66"), {"take": "0.85"})
        with pytest.raises(TradeError, match="outside the armed"):
            await engine.submit(forged, session=engine.automation)
        session = engine.automation
        now[0] += 1
        book(engine)
        snipe_book(engine)
        candidate = engine.draft_strategy_entry("live", "btc-15-test", "snipe", "UP", D(3), D(".66"), {"take": "0.85"})
        await engine.halt("live", True)
        with pytest.raises(TradeError, match="automation is off"):
            await engine.submit(candidate, session=session)
        await engine.maintain()
        assert not sdk.sent and not engine.funded_automation_status()["active"]

    asyncio.run(workflow())


def test_unlimited_funded_session_preserves_order_deadlines(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, duration_minutes=None, max_orders=None)
        session = engine.automation
        assert session.expires is None and session.max_orders is None
        book(engine)
        snipe_book(engine)
        await engine.maintain()
        assert len(sdk.sent) == 1
        order = next(iter(engine.state("live")["orders"].values()))
        assert now[0] < order["expiry"] < now[0] + 900
        now[0] += 86401
        engine.check_funded_session(session)

    asyncio.run(workflow())


def test_funded_session_expiry_and_attempt_cap(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, duration_minutes=1)
        now[0] += 61
        book(engine)
        snipe_book(engine)
        await engine.maintain()
        assert not sdk.sent and engine.automation_reason == "Session time expired"
        await arm_auto(engine, max_orders=1)
        await engine.maintain()
        assert len(sdk.sent) == 1
        sdk.report = ("canceled", D(0), D(0), D(0))
        await engine.maintain()
        assert engine.automation is None and engine.automation_reason == "Session order limit reached"

    asyncio.run(workflow())


def test_funded_round_attempt_is_journaled_across_restart_and_rearm(rig, tmp_path):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        snipe_book(engine)
        await engine.maintain()
        sdk.report = ("canceled", D(0), D(0), D(0))
        # The first unfilled IOC is retryable. Journal both authorized attempts.
        now[0] += 2
        snipe_book(engine)
        await engine.maintain()
        await engine.maintain()
        assert len(sdk.sent) == 2 and not engine.active_orders("live")
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            assert not restored.live_armed and restored.automation is None
            restored.markets.update(engine.markets)
            restored.active.update(engine.active)
            book(restored)
            snipe_book(restored)
            await restored.maintain()
            await connect_and_arm_manual(restored)
            await arm_auto(restored)
            await restored.maintain()
            assert len(sdk.sent) == 2
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


@pytest.mark.parametrize("changed", ["stale", "signal", "depth", "balance", "halt"])
def test_funded_order_revalidates_after_signed_checks(rig, changed):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        snipe_book(engine)
        preview = sdk.preview

        async def drift(order, *, manual):
            result = await preview(order, manual=manual)
            if changed == "stale":
                now[0] += 6
            elif changed == "signal":
                snipe_book(engine, bid=".61", ask=".63")
            elif changed == "depth":
                now[0] += 1
                snipe_book(engine, size=".001")
            elif changed == "balance":
                engine.account = D(0)
            else:
                engine.state("live")["halt"] = True
            return result

        sdk.preview = drift
        await engine.maintain()
        assert len(sdk.previews) == 1
        assert not sdk.sent
        assert "Skipped" in engine.funded_signals["BTC-15", "snipe"]["status"]

    asyncio.run(workflow())


def test_funded_unknown_disarms_and_requires_reconciliation(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        snipe_book(engine)
        sdk.unknown = True
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert order["state"] == "uncertain"
        assert engine.state("live")["halt"]
        assert engine.automation_reason == "Uncertain exchange order"
        with pytest.raises(TradeError, match="Reconcile"):
            await engine.halt("live", False)
        now[0] += 3
        book(engine)
        snipe_book(engine)
        await engine.maintain()
        assert len(sdk.sent) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("distinct_second_match", [False, True])
def test_worker_recovers_old_order_by_signed_trade_history(rig, distinct_second_match):
    engine, _, now = rig
    market = engine.markets["btc-15-test"]
    order = engine.draft(order_payload(side="DOWN")) | {"mode": "live", "state": "uncertain"}
    state = engine.state("live")
    state["account"], state["halt"] = "account", True
    state["orders"][order["id"]] = order
    for i in range(81):
        state["orders"][str(i)] = order | {"id": str(i), "state": "canceled", "created": order["created"] + i + 1}
    assert snapshot(engine, "live", "BTC-15")["orders"][0] == order
    yes_limit = str(1 - D(order["limit"]))
    fill = {"id": "exchange-fill", "marketSlug": order["slug"], "side": "ORDER_SIDE_SELL", "price": yes_limit,
            "type": "ORDER_TYPE_LIMIT", "quantity": order["qty"], "tif": TIF["immediate"],
            "createTime": utc(order["created"] + 1)}
    qty = D(order["qty"])
    seen = []

    async def request(method, path, *, signed=False, params=None):
        assert method == "GET"
        seen.append(path)
        if path == "/v2/orders/open":
            assert signed and params["slugs"] == order["slug"]
            return {"orders": [], "eof": True}
        if path == "/v1/portfolio/activities":
            assert signed and params["marketSlug"] == order["slug"]
            if params["types"] == "ACTIVITY_TYPE_POSITION_RESOLUTION":
                return {"activities": [{"positionResolution": {
                    "marketSlug": order["slug"], "beforePosition": {"netPositionDecimal": str(-qty - 1),
                        "qtyBoughtDecimal": "0", "qtySoldDecimal": str(qty + 1), "bodPositionDecimal": "0",
                        "baseCost": "1", "realized": "0"},
                    "afterPosition": {"netPositionDecimal": "0", "realized": str(qty)},
                }}], "eof": True}
            assert params["types"] == "ACTIVITY_TYPE_TRADE"
            candidate = fill
            if params.get("cursor") and distinct_second_match:
                candidate = fill | {"id": "different-fill"}
            activity = {"trade": {"marketSlug": order["slug"], "isAggressor": True, "state": "TRADE_STATE_NEW",
                                  "aggressorExecution": {"order": candidate},
                                  "passiveExecution": {"order": fill | {"id": "counterparty"}}}}
            return {"activities": [activity], "eof": True} if params.get("cursor") else {
                "activities": [activity], "nextCursor": "two"}
        if path == "/v2/order/exchange-fill":
            assert signed
            return {"order": fill | {"side": "ASK", "time_in_force": TIF["immediate"],
                                     "create_time_ms": int((order["created"] + 1) * 1000),
                                     "cumQuantity": order["qty"], "avgPx": yes_limit,
                                     "commissionNotionalTotalCollected": ".01", "state": "ORDER_STATE_FILLED"}}
        assert path == f"/v1/markets/{order['slug']}/settlement"
        return {"slug": order["slug"], "settlement": "0"}

    venue = object.__new__(Venue)
    venue.signer, venue.request = object(), request
    engine.venue = venue
    now[0] = market["end"] + 3600
    asyncio.run(engine.maintain())
    assert state["halt"] and engine.automation is None
    if distinct_second_match:
        assert order["state"] == "uncertain" and engine.metrics("live")["reserved"] > 0
        assert "/v2/order/exchange-fill" not in seen
        return
    assert order["state"] == "filled" and order["venue_id"] == "exchange-fill"
    assert engine.metrics("live")["reserved"] == engine.metrics("live")["exposure"] == 0
    [closed] = state["blotter"]
    assert closed["time"] == market["end"] and D(closed["pnl"]) == qty * (1 - D(order["limit"])) - D(".01")
    assert not state["positions"]


@pytest.mark.parametrize("deadline_field", ["expiry", "send_by"])
@pytest.mark.parametrize("delay", ["throttle", "validation"])
def test_place_does_not_send_past_deadline(rig, monkeypatch, deadline_field, delay):
    engine, _, now = rig
    monkeypatch.setattr(time, "time", lambda: now[0])
    signer = Signer("mock-key", base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode())

    def exchange(_request):
        pytest.fail("expired order was sent over the network")

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
            venue = Venue(signer, client)
            if delay == "throttle":
                venue.blocked_until = time.monotonic() + 5
            order = engine.draft(order_payload())
            order[deadline_field] = now[0] + 1

            def validate():
                assert delay == "validation"
                now[0] += 1

            with pytest.raises(SendBlocked) as result:
                await venue.place(order, before_send=validate)
            assert result.value.definite_rejection
            assert "LOCAL_DEADLINE_PASSED" in result.value.reasons

    asyncio.run(workflow())


def test_funded_update_keeps_session_and_rejects_stale_edits(rig, tmp_path):
    engine, sdk, now = rig
    base = "http://127.0.0.1:8787"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        original = engine.automation
        app = create_app(tmp_path / "edit.sqlite", supplied_engine=engine)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            path = "/api/funded-automation/update"
            body = {"markets": ["BTC-15"], "strategies": ["snipe"], "budget": "2",
                    "max_orders": 3, "duration_minutes": 60, "revision": original.revision,
                    "confirmation": "UPDATE FUNDED AUTOMATION"}
            assert (await client.post(path, headers=headers, json=body)).status_code == 422
            body.update(max_spread=".02", hypervisor_cap=False, hypervisor_reference_balance=None,
                        tests=[], knn_margin=None, schedule=None, off_hours=None)
            assert (await client.post(path, json=body)).status_code == 403
            assert (await client.post(path, headers=headers, json=body | {"revision": None})).status_code == 422
            late = body | dict(strategies=["late_trend"], late_trend_percent="4",
                               late_trend_rug_test=True, late_trend_slow_reversal=True,
                               late_trend_dynamic_sizing=True, late_trend_edge_filter=False,
                               late_trend_start_after=480)
            for invalid in (late, late | {"late_trend_start_auto": None},
                            late | {"late_trend_start_auto": False, "late_trend_start_after": None}):
                assert (await client.post(path, headers=headers, json=invalid)).status_code == 422
                assert engine.automation is original
            now[0] += 70
            assert (await client.post(path, headers=headers, json=body | {"duration_minutes": 1})).status_code == 409
            assert engine.automation is original
            updated = (await client.post(path, headers=headers, json=body)).json()
            assert updated["duration_minutes"] == 60 and updated["expires"] == original.expires
            assert updated["revision"] != original.revision and updated["budget"] == "2"
            assert engine.automation.id == original.id and engine.live_armed and not sdk.sent
            assert (await client.post(path, headers=headers, json=body)).status_code == 409
            snipe_book(engine)
            await engine.maintain()
            [order] = engine.state("live")["orders"].values()
            assert order["automation_id"] == original.id and D(order["decision"]["budget"]) == 2
            body["revision"] = updated["revision"]
            assert (await client.post(path, headers=headers, json=body)).status_code == 409
            sdk.report = ("canceled", D(0), D(0), D(0))
            await engine.reconcile(order)
            assert (await client.post(path, headers=headers, json=body | {"max_orders": 1})).status_code == 409
            result = await client.post(path, headers=headers, json=body | {"max_orders": None, "duration_minutes": None})
            assert result.json()["attempts"] == 1 and result.json()["expires"] is None
            for automatic in (False, True):
                late.update(revision=result.json()["revision"], late_trend_start_auto=automatic)
                if automatic:
                    late.pop("late_trend_start_after")
                result = await client.post(path, headers=headers, json=late)
                assert result.status_code == 200, result.text
                assert result.json()["late_trend_start_auto"] is automatic
                assert engine.late_trend_manual_start("live") == 480
                assert result.json()["late_trend_start_after"] == engine.late_trend_start_after("live")
                assert engine.automation.id == original.id and result.json()["attempts"] == 1
            engine.stop_funded_automation("Operator stop")
            body["revision"] = result.json()["revision"]
            assert (await client.post(path, headers=headers, json=body)).status_code == 409
            assert engine.automation is None

    asyncio.run(workflow())


def test_funded_update_cannot_revive_stopped_session(rig):
    engine, sdk, _ = rig

    async def balance():
        engine.stop_funded_automation("Operator stop")
        return AccountBalance(D(50))

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        sdk.balance = balance
        with pytest.raises(TradeError, match="balance check"):
            await arm_auto(engine, revision=engine.automation.revision)
        assert engine.live_armed and engine.automation is None

    asyncio.run(workflow())


def test_funded_automation_http_boundary_and_independent_paper_state(rig, tmp_path):
    engine, sdk, _ = rig
    base = "http://127.0.0.1:8787"

    async def workflow():
        await connect_and_arm_manual(engine)
        app = create_app(tmp_path / "funded-http.sqlite", supplied_engine=engine)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            payload = {"markets": ["BTC-15"], "strategies": ["snipe"], "budget": "10",
                       "max_orders": 2, "duration_minutes": 60}
            path = "/api/funded-automation/arm"
            assert (await client.post(path, json=payload)).status_code == 403
            assert (await client.post(path, headers=headers, json=payload)).status_code == 422
            payload["confirmation"] = "ARM FUNDED AUTOMATION"
            assert (await client.post(path, headers=headers, json=payload | {"budget": "10.01"})).status_code == 409
            assert (await client.post(path, headers=headers, json=payload | {"max_spread": ".06"})).status_code == 422
            assert (await client.post(path, headers=headers, json=payload | {"late_trend_edge_filter": True})).status_code == 409
            invalid = payload | {"tests": ["late_trend_offer_band"]}
            assert (await client.post(path, headers=headers, json=invalid)).status_code == 409
            armed = await client.post(path, headers=headers, json=payload)
            assert armed.json()["active"] and not any(engine.running.values())
            assert armed.json()["budget"] == "10"
            assert armed.json()["max_spread"] == "0.02"
            assert armed.json()["late_trend_edge_filter"] is False
            assert not sdk.sent
            live = (await client.get("/api/state?mode=live")).json()
            assert live["funded_automation"]["markets"] == ["BTC-15"]
            assert live["funded_automation"]["strategies"] == ["snipe"]
            paper_snipe = await client.post("/api/strategy", headers=headers, json={"name": "snipe", "enabled": True})
            assert paper_snipe.status_code == 200 and engine.running["snipe"]
            snipe_book(engine)
            await engine.maintain()
            assert len(sdk.sent) == 1
            stopped = await client.post("/api/funded-automation/disarm", headers=headers, json={})
            assert stopped.status_code == 200 and stopped.json()["active"] is False
            assert engine.live_armed

    asyncio.run(workflow())


@pytest.mark.parametrize("cap,widen_after_preview,allowed", [
    (".02", False, False), (".03", False, True), (".03", True, False),
])
def test_funded_snipe_spread_cap_at_scan_and_submission(rig, monkeypatch, cap, widen_after_preview, allowed):
    engine, sdk, _ = rig

    async def preview(order, *, manual):
        if widen_after_preview:
            snipe_book(engine, bid=".63", ask=".67")
        return "0.00"

    async def workflow():
        snipe_book(engine, bid=".64", ask=".67")
        await connect_and_arm_manual(engine)
        await arm_auto(engine, max_spread=D(cap))
        monkeypatch.setattr(sdk, "preview", preview)
        await engine.maintain()
        assert bool(sdk.sent) == allowed
        if not allowed:
            assert "Spread" in engine.funded_signals["BTC-15", "snipe"]["status"]

    asyncio.run(workflow())


@pytest.mark.parametrize("change", ["spread", "signal", "daily_loss", "drawdown", "balance", "malformed"])
def test_funded_snipe_rechecks_after_throttle(rig, change):
    engine, sdk, now = rig
    place = sdk.place

    async def delayed_place(order, *, before_send):
        if change == "spread":
            snipe_book(engine, bid=".63", ask=".67")
        elif change == "signal":
            snipe_book(engine, bid=".61", ask=".63")
        elif change == "balance":
            engine.update_account_balance(AccountBalance(D(2)))
        elif change == "malformed":
            engine.reference["BTC"][now[0]]["close"] = None
        elif change == "drawdown":
            engine.state("live")["blotter"].extend([{"time": now[0], "pnl": "10"}, {"time": now[0], "pnl": "-8"}])
            engine.reset_funded_daily_pnl()
        else:
            engine.state("live")["blotter"].append({"time": now[0], "pnl": "-10"})
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.place = delayed_place
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        snipe_book(engine)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert order["state"] == "rejected" and not sdk.sent
        expected = "snipe_quote" if change in {"spread", "signal", "malformed"} else "local_check"
        assert order["dispatch_block"] == expected and not engine.metrics("live")["reserved"]
        assert engine.live_armed and not engine.state("live")["halt"]

    asyncio.run(workflow())


def test_edit_funded_limits_and_refresh_balance_without_arming(rig, tmp_path):
    engine, sdk, _ = rig
    engine.state("live")["account"] = "fixture"
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            assert (await client.post("/api/account/refresh", headers=headers, json={})).status_code == 200
            assert engine.exposure_limit("live") == 15
            edited = {"mode": "live", "per_buy": "12.25", "allocation": "125", "exposure_limit": "200"}
            assert (await client.post("/api/trade-limits", headers=headers, json=edited)).status_code == 200
            live = (await client.get("/api/state?mode=live")).json()
            assert live["account"]["balance"] == "80" and live["stats"]["available"] == "75"
            assert live["per_order_limit"] == "12.25" and live["funded_allocation"] == "125"
            assert live["exposure_limit"] == "200" and engine.exposure_limit("paper") == 15
            assert (await client.post("/api/trade-limits", headers=headers, json={**edited, "exposure_limit": "200.01"})).status_code == 422
            assert (await client.post("/api/trade-limits", headers=headers, json={**edited, "mode": "paper"})).status_code == 422
            assert live["halt"] and not sdk.sent and engine.per_buy_limit("paper") == 10
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk)
        try:
            assert restored.per_buy_limit("live") == D("12.25") and restored.funded_allocation() == 125
            assert restored.exposure_limit("live") == 200
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_snapshot_win_reset_keeps_full_fees_and_strategy_totals(rig):
    engine, _, now = rig
    state = engine.state("paper")
    state["blotter"] = [
        dict(time=now[0] - age, key=key, source=source, pnl=pnl, fees=".01")
        for age, key, source, pnl in (
            (2, "BTC-15", "manual", "4"),
            (0, "BTC-15", "manual", "-2"),
            (1, "ETH-15", "manual", "0"),
            (3, "BTC-15", "snipe", ".35"),
        )
    ]
    state["win_rate_reset_index"] = 1
    result = snapshot(engine, "paper", "BTC-15")
    stats = result["stats"]
    assert stats["count"] == 3 and stats["wins"] == 1
    assert stats["fees"] == D(".04") and stats["realized"] == D("2.35")
    assert stats["groups"] == [
        dict(key="BTC-15", source="manual", count=2, pnl=D(2)),
        dict(key="ETH-15", source="manual", count=1, pnl=D(0)),
        dict(key="BTC-15", source="snipe", count=1, pnl=D(".35")),
    ]
    assert result["blotter"] == state["blotter"][::-1]


def test_display_resets_preserve_positions_and_trade_history(rig, tmp_path):
    engine, _, now = rig
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "display.sqlite", supplied_engine=engine)

    async def workflow():
        order = engine.draft(order_payload())
        await engine.submit(order)
        position = engine.state("paper")["positions"][order["slug"]]
        engine.state("paper")["blotter"].append({"time": now[0], "slug": "old", "key": "BTC-15",
            "side": "UP", "qty": "1", "entry": ".5", "exit": "1", "fees": "0", "pnl": ".5",
            "source": "manual", "reason": "Settlement"})
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            url = "/api/display/paper/clear-pending-positions"
            assert (await client.post(url, headers=headers, json={})).status_code == 200
            assert len((await client.get("/api/state?mode=paper")).json()["positions"]) == 1
            now[0] = position["end"] + 1
            assert (await client.post(url, headers=headers, json={})).status_code == 200
            assert (await client.post("/api/display/paper/reset-win-rate", headers=headers, json={})).status_code == 200
            result = (await client.get("/api/state?mode=paper")).json()
            assert result["positions"] == [] and result["stats"]["count"] == 0
            assert len(result["blotter"]) == 1 and order["slug"] in engine.state("paper")["positions"]
            assert engine.metrics("paper")["exposure"] > 0
            assert engine.state("live").get("win_rate_reset_index") is None
        restored = Ledger(tmp_path / "engine.sqlite")
        try:
            assert restored.data["paper"]["positions"][order["slug"]]["hidden_pending"]
            assert restored.data["paper"]["win_rate_reset_index"] == 1
        finally:
            restored.conn.close()

    asyncio.run(workflow())


def test_retry_expired_positions_rechecks_selected_mode_with_funded_verification(rig, tmp_path):
    engine, sdk, now = rig
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "settlements.sqlite", supplied_engine=engine)
    market = engine.markets["btc-15-test"]
    slug = market["slug"]
    paper = slow_position(engine, market, now[0])
    live = engine.state("live")["positions"][slug] = {**paper}
    paper["hidden_pending"] = True
    verified = False

    async def check_resolution(*args, **kwargs):
        return ResolutionCheck.CONFIRMED if verified else ResolutionCheck.MISSING

    async def workflow():
        nonlocal verified
        sdk.check_resolution = check_resolution
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}

            async def retry(mode, queued):
                response = await client.post(f"/api/settlements/{mode}/retry", headers=headers, json={})
                assert response.status_code == 200 and response.json() == {"queued": queued}

            await retry("paper", 0)
            now[0] = market["end"]
            await engine.maintain()
            assert paper == engine.state("paper")["positions"][slug] and engine.settlement_attempts["paper", slug] > now[0]
            sdk.payout = D(1)
            await retry("live", 1)
            await engine.maintain()
            assert live["settlement_pending"] and not engine.state("live")["blotter"]
            assert engine.state("paper")["positions"]
            await retry("paper", 1)
            await engine.maintain()
            assert not engine.state("paper")["positions"] and engine.state("live")["positions"]
            await retry("live", 1)
            verified = True
            await engine.maintain()
            await retry("live", 0)
            for mode in ("paper", "live"):
                [trade] = engine.state(mode)["blotter"]
                assert trade["reason"] == "Settlement" and not engine.state(mode)["positions"]
            assert not sdk.sent

    asyncio.run(workflow())


def test_funded_fifty_dollar_ceiling_allows_one_full_order_with_headroom(rig, tmp_path):
    engine, _, _ = rig
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "limits.sqlite", supplied_engine=engine)

    async def workflow():
        await connect_and_arm_manual(engine)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            settings = "/api/trade-limits"
            assert (await client.post(settings, headers=headers, json={"mode": "live", "per_buy": "50.01"})).status_code == 422
            assert (await client.post(settings, headers=headers, json={"mode": "paper", "per_buy": "50"})).status_code == 422
            assert (await client.post(settings, headers=headers, json={"mode": "live", "per_buy": "50"})).status_code == 200
            state = (await client.get("/api/state?mode=live")).json()
            assert state["per_order_limit"] == state["exposure_limit"] == "50"
            assert engine.exposure_limit("paper") == 15
            arm = {"markets": ["BTC-15"], "strategies": ["snipe"], "duration_minutes": 30,
                   "max_orders": 2, "confirmation": "ARM FUNDED AUTOMATION"}
            assert (await client.post("/api/funded-automation/arm", headers=headers, json=arm)).json()["budget"] == "10"
            engine.stop_funded_automation("Testing $50 budget")
            armed = await client.post("/api/funded-automation/arm", headers=headers, json=arm | {"budget": "50"})
            assert armed.json()["budget"] == "50"
        with pytest.raises(TradeError, match="remaining daily risk budget"):
            engine.draft(order_payload(mode="live", budget="50"))
        engine.set_daily_loss_limit("live", D(50))
        order = engine.draft(order_payload(mode="live", budget="50"))
        assert D("49.90") < reserve(D(order["qty"]), D(order["limit"])) <= 50

    asyncio.run(workflow())


def test_funded_worker_signs_preview_places_ioc_order_and_reconciles(rig):
    engine, _, now = rig
    now[0] = int(time.time())
    market = engine.markets["btc-15-test"]
    market.update(start=now[0] - 30, end=now[0] + 270)
    engine.books.clear()
    book(engine)
    snipe_book(engine)
    account_key = Ed25519PrivateKey.generate()
    signer = Signer("mock-api-key", base64.b64encode(account_key.private_bytes_raw()).decode())
    signed_orders = []

    def mock_exchange(request):
        path, method = request.url.path, request.method
        assert request.url.host == "api.polymarket.us"
        stamp = request.headers["X-PM-Timestamp"]
        account_key.public_key().verify(base64.b64decode(request.headers["X-PM-Signature"]),
                                        f"{stamp}{method}{path}".encode())
        if path == "/v1/account/balances":
            return httpx.Response(200, json={"balances": [{"currency": "USD", "buyingPower": "50"}]})
        if path == "/v1/portfolio/positions":
            assert request.url.params["market"] == market["slug"]
            return httpx.Response(200, json={"positions": {}, "eof": True})
        if path == "/v2/orders/open":
            assert request.url.params["slugs"] == market["slug"]
            return httpx.Response(200, json={"orders": [], "eof": True})
        if path == "/v1/order/preview":
            preview = json.loads(request.content)["request"]
            assert preview["manualOrderIndicator"] == "MANUAL_ORDER_INDICATOR_AUTOMATIC"
            assert preview["tif"] == TIF["immediate"] and preview["intent"] == "ORDER_INTENT_BUY_LONG"
            assert "participateDontInitiate" not in preview
            estimate = {**preview, "commissionNotionalTotalCollected": {"value": ".03", "currency": "USD"}}
            return httpx.Response(200, json={"order": estimate})
        if path == "/v2/orders":
            assert method == "POST"
            [journaled] = engine.state("live")["orders"].values()
            assert journaled["state"] == "submitting"
            assert request.headers["Idempotency-Key"] == journaled["id"]
            payload = json.loads(request.content)
            assert payload == {
                "marketSlug": market["slug"], "side": "BID", "price": {"value": "0.66", "currency": "USD"},
                "quantity": journaled["qty"], "time_in_force": TIF["immediate"],
            }
            signed_orders.append(payload)
            return httpx.Response(200, json={"id": "venue-auto-order"})
        if path == "/v2/order/venue-auto-order":
            [original] = signed_orders
            return httpx.Response(200, json={"order": {
                **original, "id": "venue-auto-order", "cumQuantity": original["quantity"],
                "avgPx": {"value": ".66", "currency": "USD"}, "create_time_ms": int(now[0] * 1000),
                "state": "ORDER_STATE_FILLED", "commissionNotionalTotalCollected": {"value": ".00", "currency": "USD"},
            }})
        pytest.fail(f"Unexpected exchange request {method} {path}")

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_exchange)) as client:
            engine.venue = Venue(signer, client)
            await connect_and_arm_manual(engine)
            await arm_auto(engine)
            await engine.maintain()
            await engine.maintain()
            await engine.maintain()
            assert len(signed_orders) == 1
            [order] = engine.state("live")["orders"].values()
            assert order["state"] == "filled" and order["venue_id"] == "venue-auto-order"
            assert not engine.previews and not engine.state("paper")["orders"]

    asyncio.run(workflow())


@pytest.mark.parametrize(
    "bid,ask,target",
    [(".83", ".85", None), (".84", ".86", ".98"), (".89", ".91", ".98"),
     (".90", ".92", ".98"), (".94", ".96", ".98"),
     (".95", ".97", ".99"), (".96", ".98", ".99"), (".97", ".99", None), (".92", ".96", None)],
)
def test_paper_scalp_entry_band_and_profit_floor(rig, bid, ask, target):
    engine, sdk, _ = rig

    async def workflow():
        engine.paper_scalp_guard = False
        engine.running["scalp"] = True
        scalp_signal(engine, bid=bid, ask=ask)
        await engine.maintain()
        orders = list(engine.state("paper")["orders"].values())
        if target is None:
            assert not orders and not sdk.sent
        else:
            [order] = orders
            assert D(".85") <= D(order["limit"]) <= D(".97")
            assert D(order["limit"]) == D(bid) + D(".01")
            assert order["post_only"] and order["kind"] == "limit"
            assert order["expiry"] <= engine.clock() + 12
            assert D(order["exits"]["take"]) == D(target)

    asyncio.run(workflow())


@pytest.mark.parametrize("baseline,bid,ask,allowed", [
    (False, ".85", ".87", True), (False, ".86", ".88", False), (True, ".86", ".88", True),
])
def test_paper_scalp_requires_target_to_cover_stressed_loss(rig, baseline, bid, ask, allowed):
    engine, sdk, now = rig
    engine.paper_scalp_guard = not baseline
    engine.running["scalp"] = True
    scalp_signal(engine, bid=bid, ask=ask)

    async def workflow():
        await engine.maintain()
        orders = engine.state("paper")["orders"]
        if not allowed:
            assert not orders
            assert "stressed stop loss" in engine.signals["BTC-15", "scalp"]["status"]
            now[0] += 1
            scalp_signal(engine, bid=".85", ask=".87")
            await engine.maintain()
        [entry] = orders.values()
        assert entry["state"] == "working" and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("side,partial", [("UP", False), ("DOWN", False), ("UP", True)])
def test_paper_scalp_cancels_before_crossing_after_momentum_reverses(rig, side, partial):
    engine, sdk, now = rig
    engine.running["scalp"] = True
    if side == "UP":
        scalp_signal(engine, bid=".85", ask=".87")
    else:
        book(engine, bid=".13", ask=".15")
        end = now[0]
        engine.reference["BTC"] = {end - 15 + i: {"close": 60_000 - i * 3} for i in range(16)}
        engine.midpoints["btc-15-test"].clear()
        engine.midpoints["btc-15-test"].extend([(end - 5, D(".18")), (end - 3, D(".16")), (end, D(".14"))])

    async def workflow():
        await engine.maintain()
        [entry] = engine.state("paper")["orders"].values()
        assert entry["side"] == side
        if partial:
            now[0] += 1
            book(engine, bid=".83", ask=".85", size="1")
            await engine.maintain()
            assert entry["state"] == "partial"
        now[0] += 1
        engine.reference["BTC"][now[0]] = {"close": 59_950 if side == "UP" else 60_050}
        if side == "UP":
            book(engine, bid=".83", ask=".85")
        else:
            book(engine, bid=".15", ask=".17")
        await engine.maintain()
        assert entry["state"] == "canceled" and D(entry["filled"]) == int(partial)
        assert "momentum reversed" in entry["message"]
        positions = engine.state("paper")["positions"]
        if partial:
            assert D(positions[entry["slug"]]["qty"]) == 1
        else:
            assert not positions
        assert not sdk.sent

    asyncio.run(workflow())


def test_paper_scalp_skips_crosses_with_stale_reference_until_next_book(rig):
    engine, _, now = rig
    engine.running["scalp"] = True
    scalp_signal(engine, bid=".85", ask=".87")

    async def workflow():
        await engine.maintain()
        [entry] = engine.state("paper")["orders"].values()
        now[0] += 6
        book(engine, bid=".83", ask=".85")
        await engine.maintain()
        assert entry["state"] == "working" and D(entry["filled"]) == 0
        engine.reference["BTC"].update({now[0] - 5: {"close": 60_050}, now[0]: {"close": 60_060}})
        await engine.maintain()
        assert entry["state"] == "working" and D(entry["filled"]) == 0
        now[0] += 1
        book(engine, bid=".83", ask=".85")
        await engine.maintain()
        assert entry["state"] == "filled" and D(entry["filled"]) > 0

    asyncio.run(workflow())


def legacy_maker(engine, *, strategy="scalp", side="UP", limit="0.95"):
    """An outstanding venue order journaled before funded maker entries were retired."""
    range_order = strategy == "range_scalp"
    if not range_order and side == "UP":
        book(engine, bid=D(limit) - D(".01"), ask=D(limit) + D(".01"))
    exits = ({"stop": "0.34", "take": "0.49", "timed": 40} if range_order else
             {"stop": str(D(limit) - D(".05")), "take": "0.99" if D(limit) >= D(".96") else "0.98", "timed": 25})
    order = engine.draft(order_payload(kind="limit", side=side, limit=limit, exits=exits),
                         source=strategy, scalp_profile=True)
    order.update(mode="live", state="submitted", venue_id="old-order", automation_id="prior-session",
                 submitted_at=engine.clock())
    engine.state("live")["orders"][order["id"]] = order
    engine.ledger.save("live")
    return order


@pytest.mark.parametrize("fill,legacy,halts", [(".85", False, False), (".84", False, True), (".90", True, True)])
def test_funded_scalp_reconciles_against_its_approved_floor(rig, fill, legacy, halts):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        order = legacy_maker(engine, limit="0.95" if legacy else "0.85")
        if legacy:
            del order["entry_min"]
        sdk.report = ("filled", D(order["qty"]), D(fill), D(0))
        await engine.maintain()
        assert order["state"] == "filled"
        assert engine.state("live")["halt"] is halts
        assert (engine.automation is None) is halts

    asyncio.run(workflow())


@pytest.mark.parametrize("hard_stop", [False, True])
def test_refined_stop_ignores_flash_dips_and_keeps_hard_stop(rig, hard_stop):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        buy = legacy_maker(engine)
        sdk.report = ("filled", D(buy["qty"]), D(".95"), D(0))
        sdk.remote_net = D(buy["qty"])
        await engine.maintain()
        engine.stop_funded_automation("Test")

        now[0] += 1
        bid = ".85" if hard_stop else ".89"
        book(engine, bid=bid, ask=".91")
        await engine.maintain()
        if hard_stop:
            assert len(sdk.sent) == 1
            assert list(engine.state("live")["orders"].values())[-1]["source"] == "Stop loss"
            return
        assert not sdk.sent
        now[0] += 2
        book(engine, bid=".93", ask=".94")
        await engine.maintain()
        now[0] += 5
        book(engine, bid=".89", ask=".90")
        await engine.maintain()
        assert not sdk.sent
        now[0] += 3
        await engine.maintain()
        assert not sdk.sent
        book(engine, bid=".89", ask=".90")
        await engine.maintain()
        assert len(sdk.sent) == 1
        [sale] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        assert sale["source"] == "Stop loss"
        sdk.report = ("filled", D(sale["qty"]), D(".89"), D(".01"))
        await engine.maintain()
        assert engine.state("live")["blotter"][-1]["held_seconds"] == 11

    asyncio.run(workflow())


def test_retired_funded_strategy_cancels_working_maker_entry(rig):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        order = legacy_maker(engine)
        assert order["state"] == "submitted" and not engine.automation
        await engine.cancel_paused_funded_entries()
        assert sdk.canceled == [order["venue_id"]]
        await engine.maintain()
        assert len(sdk.canceled) == 1

    asyncio.run(workflow())


def test_legacy_down_entry_and_profit_exit_use_outcome_prices(rig):
    from terminal.venue import yes_price, yes_side

    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        book(engine, bid=".02", ask=".04")
        buy = legacy_maker(engine, side="DOWN", limit="0.97")
        assert buy["side"] == "DOWN" and buy["limit"] == "0.97"
        assert yes_side(buy) == "ASK" and yes_price(buy) == D(".03")
        sdk.report = ("filled", D(buy["qty"]), D(".97"), D(0))
        sdk.remote_net = -D(buy["qty"])
        await engine.maintain()

        now[0] += 1
        book(engine, bid=".01", ask=".02")
        await engine.maintain()
        assert not sdk.sent
        now[0] += 1
        engine.update_book({"slug": "btc-15-test", "bid": [], "ask": [(D(".01"), D(20))],
                            "open": True, "time": now[0], "source": "REST", "volume": "1"})
        await engine.maintain()
        [sale] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        assert sale["source"] == "99¢ cash-out" and sale["limit"] == "0.99"
        assert yes_side(sale) == "BID" and yes_price(sale) == D(".01")

    asyncio.run(workflow())


def ranging_market(engine, side="UP", *, baseline=".50", bounce=True, trending=False):
    now = int(engine.clock())
    offsets = list(range(-15, 16)) if trending else [0, 3, 0, -3] * 7 + [-3, -3, -3]
    engine.reference["BTC"] = {now - 30 + i: {"close": 60000 + move} for i, move in enumerate(offsets)}
    engine.books.clear()
    engine.midpoints.clear()
    engine.range_midpoints.clear()
    prices = [D(baseline)] * 5 + [D(".36"), D(".37"), D(".39")] if bounce else [D(baseline)] * 5 + [
        D(".43"), D(".41"), D(".39"),
    ]
    for age, midpoint in zip((24, 19, 15, 12, 9, 5, 3, 0), prices):
        mid = midpoint if side == "UP" else 1 - midpoint
        book(engine, bid=mid - D(".01"), ask=mid + D(".01"), stamp=now - age)


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_legacy_range_scalp_reconciles_and_exits_in_both_outcomes(rig, side):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        ranging_market(engine, side)
        order = legacy_maker(engine, strategy="range_scalp", side=side, limit="0.39")
        assert order["side"] == side and order["source"] == "range_scalp"
        assert order["limit"] == "0.39" and order["post_only"] and order["expiry"] == now[0] + 8
        assert order["exits"] == {"stop": "0.34", "take": "0.49", "timed": 40}
        sdk.report = ("filled", D(order["qty"]), D(".39"), D(0))
        sdk.remote_net = D(order["qty"]) * (1 if side == "UP" else -1)
        await engine.maintain()
        assert not engine.funded_automation_status()["active"] and not engine.state("live")["halt"]
        now[0] += 1
        book(engine, bid=".49", ask=".51")
        await engine.maintain()
        [exit_order] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        assert exit_order["side"] == side and exit_order["source"] == "Take profit" and exit_order["limit"] == "0.49"

    asyncio.run(workflow())


@pytest.mark.parametrize("case", ["one-way", "no bounce", "too little upside", "near close"])
def test_range_scalp_skips_unqualified_setups(rig, case):
    engine, sdk, now = rig
    ranging_market(engine, baseline=".45" if case == "too little upside" else ".50",
                   bounce=case != "no bounce", trending=case == "one-way")
    if case == "near close":
        engine.markets["btc-15-test"]["end"] = now[0] + 90
    engine.running["range_scalp"] = True
    asyncio.run(engine.maintain())
    assert not engine.state("paper")["orders"] and not sdk.sent


def test_range_scalp_paper_runs_from_fill_to_max_hold(rig):
    engine, sdk, now = rig

    async def workflow():
        ranging_market(engine)
        engine.running["range_scalp"] = True
        await engine.maintain()
        now[0] += 1
        book(engine, bid=".36", ask=".38")
        await engine.maintain()
        assert engine.state("paper")["positions"]["btc-15-test"]["source"] == "range_scalp"
        now[0] += 44
        book(engine, bid=".38", ask=".40")
        await engine.maintain()
        assert engine.state("paper")["positions"]
        now[0] += 1
        book(engine, bid=".38", ask=".40")
        await engine.maintain()
        [trade] = engine.state("paper")["blotter"]
        assert trade["reason"] == "Max hold" and trade["held_seconds"] == 45
        assert not engine.state("paper")["positions"] and not sdk.sent

    asyncio.run(workflow())


def late_trend_index(engine, now, *, direction=1, offset=0):
    engine.reference["BTC"] = {
        now - 60 + i: {"close": 60_000 + offset + direction * (i - 29)} for i in range(61)
    }


def late_trend_market(engine):
    slug = engine.active.pop("BTC-15")
    market = engine.markets[slug]
    market.update(minutes=15, end=START + 900)
    engine.active["BTC-15"] = slug
    return market


def late_trend_offer(engine, *, side="UP", offer=".97", spread=".01", offset=100):
    direction = 1 if side == "UP" else -1
    late_trend_index(engine, engine.clock(), direction=direction, offset=direction * offset)
    ask = D(offer)
    bid = ask - D(spread)
    if side == "DOWN":
        bid, ask = 1 - ask, 1 - bid
    return book(engine, bid=bid, ask=ask, slug=engine.active["BTC-15"])


def late_trend_streak(engine, now, **quote):
    for stamp in range(now[0] - 10, now[0] + 1):
        now[0] = stamp
        late_trend_offer(engine, **quote)


@pytest.mark.parametrize("change,reason", [
    ("streak gap", "continuous seconds"),
    ("reversal", "aligned trend"),
    ("filtered depth", "Insufficient depth"),
    ("valid", None),
])
def test_paper_late_trend_rechecks_after_journal_write(rig, monkeypatch, change, reason):
    engine, sdk, now = rig
    slug = engine.active["BTC-15"]
    state = engine.state("paper")
    engine.running["late_trend"] = True
    state["late_trend_edge_filter"] = True
    now[0] = START + 620
    late_trend_streak(engine, now, offer=".85")
    save = engine.ledger.save

    def delayed_save(mode):
        save(mode)
        if mode == "paper" and engine.active_orders(mode):
            now[0] += 4 if change == "streak gap" else 1
            if change == "reversal":
                late_trend_index(engine, now[0], direction=-1, offset=-100)
            elif change == "filtered depth":
                book(engine, bid=".84", ask=".85", size=".50")

    monkeypatch.setattr(engine.ledger, "save", delayed_save)
    asyncio.run(engine.evaluate(slug))
    [order] = state["orders"].values()
    assert not sdk.sent and not engine.metrics("paper")["reserved"]
    if reason:
        assert order["state"] == "canceled" and reason in order["message"]
        assert not state["positions"] and not state["spent_depth"] and D(state["cash"]) == 100
    else:
        assert order["state"] == "filled" and order["late_trend_estimate"]["time"] == now[0]


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("confidence,allowed", [(".863", False), (".87", True)])
def test_late_trend_checks_rounded_fee_on_executable_partial_size(rig, monkeypatch, mode, confidence, allowed):
    engine, sdk, now = rig
    now[0] = START + 620
    monkeypatch.setattr(late_trend, "up_probability", lambda *_: float(2 * D(confidence) - D(".845")))
    place = sdk.place

    async def thinner_book(order, *, before_send):
        book(engine, bid=".84", ask=".85", size=".57")
        return await place(order, before_send=before_send)

    async def workflow():
        if mode == "live":
            await connect_and_arm_manual(engine)
            await arm_auto(engine, strategies={"late_trend"})
            sdk.preview_fee = "0"
            sdk.place = thinner_book
        else:
            engine.running["late_trend"] = True
        late_trend_streak(engine, now, offer=".85")
        if mode == "paper":
            book(engine, bid=".84", ask=".85", size=".57")
        await engine.maintain()

    asyncio.run(workflow())
    # At 85¢, the rounded 1¢ fee on the visible 0.57 contracts costs over 1.75¢ per contract.
    state = engine.state(mode)
    if mode == "live":
        [order] = state["orders"].values()
        assert bool(sdk.sent) == allowed
        if not allowed:
            assert order["state"] == "rejected" and "after entry fees" in order["message"]
            assert not engine.metrics(mode)["reserved"]
    elif allowed:
        [position] = state["positions"].values()
        assert D(position["qty"]) == D(".57") and D(position["basis"]) == D(".4945")
    else:
        assert not state["orders"] and "after entry fees" in engine.signals["BTC-15", "late_trend"]["status"]
        decision = engine.late_trend_decision(engine.markets["btc-15-test"])
        assert decision["edge"] < 0 and "after entry fees" in decision["reason"]


@pytest.mark.parametrize("rig", ["new_setup"], indirect=True)
def test_late_trend_new_paper_and_funded_defaults_through_execution(rig, tmp_path):
    engine, sdk, now = rig
    sdk.preview_fee = "0"
    assert not engine.live_armed and not any(engine.running.values())
    paper = snapshot(engine, "paper", "BTC-15")
    assert paper["spread"] == D(".03") and paper["paper_late_trend_percent"] == 5
    assert paper["paper_late_trend_momentum"] and paper["paper_late_trend_dynamic_sizing"]
    assert not paper["paper_late_trend_filter"] and not paper["paper_late_trend_hedge"]
    assert not paper["paper_late_trend_offer_band"] and "late_trend_offer_band" in paper["funded_tests"]
    assert not paper["paper_late_trend_risk_cap"] and paper["stats"]["late_trend_buy_cap"] is None
    assert not paper["paper_late_trend_cap_only"] and "late_trend_cap_only" not in paper["funded_tests"]
    assert paper["hypervisor"]["paper_enabled"] and paper["hypervisor"]["paper_reference_balance"] == 1000
    assert paper["late_trend_stability"]["opens_after"] == 480 and not paper["late_trend_stability"]["automatic"]
    app = create_app(tmp_path / "defaults.sqlite", supplied_engine=engine)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            body = {"markets": list(MARKET_KEYS), "strategies": ["late_trend"], "max_orders": None,
                    "duration_minutes": None, "confirmation": "ARM FUNDED AUTOMATION"}
            path = "/api/funded-automation/arm"
            assert (await client.post(path, headers=headers, json=body)).status_code == 409
            await connect_and_arm_manual(engine)
            response = await client.post(path, headers=headers, json=body)
            assert response.status_code == 200
            session = response.json()
            assert session["max_orders"] is session["expires"] is None
            assert session["budget"] == "8" and session["max_spread"] == "0.03"
            assert session["late_trend_percent"] == "4" and session["late_trend_dynamic_sizing"]
            assert session["late_trend_start_after"] == 480 and not session["late_trend_start_auto"]
            assert session["hypervisor_cap"] and session["hypervisor_reference_balance"] is None
            assert set(session["tests"]) == {"late_trend_momentum", "late_trend_offer_band"} and not session["late_trend_edge_filter"]
            assert session["late_trend_offer_band"]
            engine.set_paper_strategy("late_trend", True)
            for elapsed in range(479, 491):
                now[0] = START + elapsed
                late_trend_offer(engine, offer=".86", spread=".03")
                await engine.maintain()
                for mode in ("paper", "live"):
                    assert bool(engine.state(mode)["orders"]) == (elapsed == 490)
            [simulated] = engine.state("paper")["orders"].values()
            [funded] = engine.state("live")["orders"].values()
            assert sdk.sent == [funded["id"]]
            for order in (simulated, funded):
                assert order["late_trend_offer_band"] is (order is funded)
                assert order["late_trend_slow_reversal"] and order["late_trend_rug_test"]
                assert order["late_trend_estimate"]["start_after"] == 480
            assert simulated["hypervisor"]["reference_balance"] == "1000"
            assert simulated["late_trend_hypervisor"] == "full" and "late_trend_hypervisor" not in funded
            assert simulated["late_trend_sizing"]["base_budget"] == 5
            assert D("2.50") < simulated["late_trend_sizing"]["budget"] < 5
            assert funded["hypervisor"].get("reference_balance") is None
            assert D(funded["decision"]["budget"]) == D(".32")

    asyncio.run(workflow())


def test_late_trend_cap_only_is_a_persisted_paper_preference(rig, tmp_path):
    engine, sdk, now = rig
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            path = "/api/paper-late-trend-cap-only"
            assert (await client.post(path, json={"enabled": True})).status_code == 403
            assert (await client.post(path, headers=headers, json={"enabled": True})).status_code == 200
            paper = (await client.get("/api/state?mode=paper")).json()
            assert paper["paper_late_trend_cap_only"] and not paper["hypervisor"]["paper_enabled"]
            body = {"strategies": ["late_trend"], "markets": ["BTC-15"], "tests": ["late_trend_cap_only"],
                    "max_orders": None, "duration_minutes": None, "confirmation": "ARM FUNDED AUTOMATION"}
            rejected = await client.post("/api/funded-automation/arm", headers=headers, json=body)
            assert rejected.status_code == 409 and "funded test" in rejected.json()["error"]
            assert not engine.automation and not sdk.sent

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.strategy_test("paper", "late_trend_cap_only")
        assert not restored.strategy_test("live", "late_trend_cap_only")
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("name", ["late_trend_offer_band", "late_trend_risk_cap", "late_trend_loss_pause"])
def test_late_trend_http_settings_are_mode_and_session_specific(rig, tmp_path, name):
    engine, sdk, _ = rig
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            path = "/api/paper-" + name.replace("_", "-")
            assert (await client.post(path, json={"enabled": True})).status_code == 403
            assert (await client.post(path, headers=headers, json={"enabled": True})).status_code == 200
            assert (await client.get("/api/state?mode=paper")).json()["paper_" + name]
            await connect_and_arm_manual(engine)
            body = {"strategies": ["late_trend"], "markets": ["ETH-15"], "max_orders": None,
                    "duration_minutes": None, "confirmation": "ARM FUNDED AUTOMATION"}
            for tests in ([name], []):
                result = await client.post("/api/funded-automation/arm", headers=headers, json=body | {"tests": tests})
                assert result.json()[name] == bool(tests)
                await client.post("/api/funded-automation/disarm", headers=headers, json={})
            assert engine.strategy_test("paper", name) and not sdk.sent

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk)
    try:
        assert restored.strategy_test("paper", name) and not restored.strategy_test("live", name)
        assert not restored.live_armed
    finally:
        restored.ledger.conn.close()


def test_saved_late_trend_choices_survive_reopening_an_existing_journal(rig, tmp_path):
    engine, sdk, now = rig
    assert not engine.strategy_test("paper", "late_trend_offer_band")
    engine.set_paper_late_trend_offer_band(True)
    engine.state("paper").update(late_trend_momentum=False, late_trend_start_after=600, late_trend_rug_test=False,
                                 late_trend_slow_reversal=False, strategy_spread=".01", hypervisor_enabled=False)
    engine.ledger.save("paper")
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.state("paper") == engine.state("paper")
        assert restored.paper_late_trend_percent() == 1 and restored.spread == D(".01")
        assert not restored.paper_late_trend_momentum() and not restored.paper_slow_reversal()
        assert restored.strategy_test("paper", "late_trend_offer_band")
        assert not restored.strategy_test("live", "late_trend_offer_band")
        assert restored.late_trend_start_after("paper") == 600 and not restored.late_trend_rug_test("paper")
        assert restored.paper_hypervisor_reference_balance() is None
    finally:
        restored.ledger.conn.close()


def test_funded_late_trend_defaults_respect_account_ceiling_and_explicit_overrides(rig, tmp_path):
    engine, sdk, _ = rig
    engine.state("live").update(per_buy_limit="1.25", late_trend_start_after=640)
    app = create_app(tmp_path / "overrides.sqlite", supplied_engine=engine)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        await connect_and_arm_manual(engine)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            body = {"markets": ["BTC-15"], "strategies": ["late_trend"], "max_orders": 3,
                    "duration_minutes": 10, "confirmation": "ARM FUNDED AUTOMATION",
                    "tests": [], "late_trend_percent": "0.50", "max_spread": "0.01", "hypervisor_cap": False,
                    "late_trend_dynamic_sizing": False, "late_trend_rug_test": False,
                    "late_trend_slow_reversal": False}
            path = "/api/funded-automation/arm"
            for invalid in ({"budget": None}, {"max_spread": None}, {"hypervisor_cap": None}):
                assert (await client.post(path, headers=headers, json=body | invalid)).status_code == 422
            assert (await client.post(path, headers=headers, json=body | {"budget": "2"})).status_code == 409
            response = await client.post(path, headers=headers, json=body)
            assert response.status_code == 200
            session = response.json()
            assert not session["tests"]
            assert session["budget"] == "1.25" and session["late_trend_start_after"] == 640
            assert session["max_orders"] == 3 and session["expires"] == engine.clock() + 600
            assert session["late_trend_percent"] == "0.50" and session["max_spread"] == "0.01"
            assert not session["hypervisor_cap"] and session["hypervisor_reference_balance"] is None
            assert not session["late_trend_dynamic_sizing"] and not session["late_trend_rug_test"]
            assert not session["late_trend_slow_reversal"] and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("key", ["BTC-15", "ETH-15"])
def test_book_fallback_checks_websocket_exchange_time(rig, key, monkeypatch):
    engine, sdk, now = rig
    slug = engine.active["BTC-15"]
    engine.active[key] = slug
    requested = []

    async def fetch(slug, *, fresh=False):
        requested.append((slug, fresh))
        return {**engine.books[slug], "time": now[0], "source": "REST"}

    monkeypatch.setattr(sdk, "book", fetch, raising=False)
    engine.books[slug].update(source="WebSocket", observed=now[0], time=now[0] - 2)
    asyncio.run(feeds.book(engine, key))
    assert not requested
    engine.books[slug]["time"] = now[0] - 6
    asyncio.run(feeds.book(engine, key))
    assert requested == [(slug, True)]


@pytest.mark.parametrize("capacity_drops", [False, True])
def test_late_trend_funded_uses_post_balance_quote_and_displayed_depth(rig, capacity_drops):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 250

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, late_trend_percent=D(10))
        late_trend_streak(engine, now, offer=".80")

        async def refreshed_balance():
            now[0] += 1
            late_trend_index(engine, now[0], offset=100)
            book(engine, bid=".80", ask=".81", size="2", slug=slug)
            return AccountBalance(D(75), D(80))

        sdk.balance = refreshed_balance
        if capacity_drops:
            original_preview = sdk.preview

            async def preview(order, *, manual):
                engine.set_trade_limits("live", engine.per_buy_limit("live"), D(2))
                return await original_preview(order, manual=manual)

            sdk.preview = preview
        await engine.maintain()
        if capacity_drops:
            assert len(sdk.previews) == 1 and not sdk.sent and not engine.state("live")["orders"]
            reason = engine.funded_signals["BTC-15", "late_trend"]["status"]
            assert "headroom is below the Late Trend entry size" in reason
            return
        [order] = engine.state("live")["orders"].values()
        assert sdk.sent == [order["id"]]
        assert D(order["limit"]) == D(".81") and D(order["qty"]) == 2
        assert D(order["late_trend_execution"]["budget_quantity"]) > 2
        assert order["decision"]["time"] == order["decision"]["book_time"] == now[0]

    asyncio.run(workflow())


def test_funded_late_trend_cannot_arm_on_conflicting_buying_power(rig):
    engine, sdk, _ = rig

    async def overlapping_balance():
        engine.update_account_balance(AccountBalance(D(0)))
        return AccountBalance(D(75))

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.balance = overlapping_balance
        with pytest.raises(TradeError, match="Buying power changed"):
            await arm_auto(engine, strategies={"late_trend"})
        assert engine.account == 0 and engine.automation is None and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("snapshot,stream", [("75", "40"), ("40", "75"), ("75", "75")])
def test_funded_late_trend_handles_balance_update_while_fetching_power(rig, snapshot, stream):
    engine, sdk, now = rig
    now[0] = late_trend_market(engine)["end"] - 250
    sdk.preview_fee = "0"

    async def overlapping_balance():
        # The stream and the outstanding REST request need not have distinct local timestamps.
        engine.update_account_balance(AccountBalance(D(stream), D(81)))
        return AccountBalance(D(snapshot), D(80))

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, max_orders=1)
        sdk.balance = overlapping_balance
        late_trend_streak(engine, now, offer=".80")
        await engine.maintain()
        assert (engine.account, engine.account_balance) == (D(stream), D(81))
        if snapshot != stream:
            assert not sdk.previews and not sdk.sent and not engine.state("live")["orders"]
            assert "Buying power changed" in engine.funded_signals["BTC-15", "late_trend"]["status"]

            async def settled_balance():
                return AccountBalance(D(stream), D(81))

            sdk.balance = settled_balance
            for _ in range(6):
                now[0] += 1
                late_trend_offer(engine, offer=".80")
                await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.sent == [order["id"]]
        assert D(order["qty"]) == estimate_size(D(stream) / 100, D(".80"), D(".01"))

    asyncio.run(workflow())


@pytest.mark.parametrize("stage", ["account", "dispatch"])
@pytest.mark.parametrize("power,allowed", [("40", False), ("80", True)])
def test_funded_late_trend_respects_balance_updates_before_signing(rig, stage, power, allowed):
    engine, sdk, now = rig
    now[0] = late_trend_market(engine)["end"] - 250
    place = sdk.place

    def update_balance():
        # Both balances cover the order, but $40 only allows 40¢ at the armed 1%.
        engine.update_account_balance(AccountBalance(D(power)))

    async def open_ids(slug):
        if stage == "account":
            update_balance()
        return set()

    async def delayed_place(order, *, before_send):
        if stage == "dispatch":
            update_balance()
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.open_ids, sdk.place, sdk.preview_fee = open_ids, delayed_place, "0"
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, late_trend_percent=D(1))
        late_trend_streak(engine, now, offer=".80")
        await engine.maintain()
        assert engine.account == D(power)
        assert bool(sdk.sent) is allowed
        assert bool(engine.metrics("live")["reserved"]) is allowed
        if allowed:
            [order] = engine.active_orders("live")
            assert D(order["qty"]) == estimate_size(D(".75"), D(".80"), D(".01"))
        elif stage == "account":
            assert not sdk.previews and not engine.state("live")["orders"]
        else:
            [order] = engine.state("live")["orders"].values()
            assert order["dispatch_block"] == "local_check" and "budget" in order["message"]

    asyncio.run(workflow())


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("managed", [False, True])
def test_late_trend_skips_when_pending_exposure_leaves_only_cents(rig, mode, managed):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 270
    prior = {"slug": "previous-round", "mode": mode, "action": "buy", "side": "UP", "key": "BTC-15",
             "end": market["start"], "exits": {}, "source": "late_trend", "filled": "0", "gross": "0", "fees": "0"}
    engine.apply_fill(prior, D(20), D("14.98"), D(0))
    engine.set_daily_loss_limit(mode, D(30))

    async def workflow():
        if mode == "live":
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, late_trend_percent=D(5),
                           hypervisor_cap=managed)
            sdk.preview_fee = "0"
            evaluate = engine.evaluate_funded
            signals = engine.funded_signals
        else:
            engine.running["late_trend"] = True
            engine.set_paper_late_trend_percent(D(5))
            engine.state("paper")["hypervisor_enabled"] = managed

            async def evaluate():
                await engine.evaluate(slug)

            signals = engine.signals

        late_trend_streak(engine, now, offer=".88")
        late_trend_offer(engine, offer=".90")
        await evaluate()
        assert not engine.state(mode)["orders"] and not sdk.previews and not sdk.sent
        assert "exposure headroom is below the Late Trend entry size" in signals["BTC-15", "late_trend"]["status"]

        engine.dispose(mode, prior["slug"], D(20), D(20), D(0), "Settlement")
        now[0] += 12
        late_trend_streak(engine, now, offer=".88")
        late_trend_offer(engine, offer=".90")
        await evaluate()
        [order] = engine.state(mode)["orders"].values()
        budget = D("3.00") if mode == "live" else D("5.25")
        if managed:
            assert D(order["hypervisor"]["round_budget"]) == budget
            budget = D(order["hypervisor"]["budget"])
        assert D(order["qty"]) == estimate_size(budget, D(".90"), D(".01"))

    asyncio.run(workflow())


def test_paper_momentum_streak_does_not_change_funded_confidence(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 260
    engine.set_paper_late_trend_momentum(True)
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, offer=".80")
    quote = engine.books[slug]
    baseline = engine.entry_confidence("live", market, quote, "UP", now[0])
    trial = engine.entry_confidence("paper", market, quote, "UP", now[0])
    midpoint = late_trend.market_midpoint(quote)
    assert midpoint < trial < baseline
    assert engine.late_trend_stable_seconds(market, "UP", now[0], mode="paper") == 10

    now[0] += 1
    engine.reference["BTC"] = {now[0] - 70 + i: {"close": 60_000 + 4 * min(i, 60) - max(0, i - 60)}
                               for i in range(71)}
    book(engine, bid=".79", ask=".80", slug=slug)
    asyncio.run(engine.evaluate(slug))
    assert "10-second index move" in engine.signals["BTC-15", "late_trend"]["status"]
    assert not engine.state("paper")["orders"]
    assert engine.late_trend_stable_seconds(market, "UP", now[0], mode="paper") == 0
    assert engine.late_trend_stable_seconds(market, "UP", now[0]) >= 10


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_paper_partial_hedge_uses_depth_once_and_survives_restart(rig, tmp_path, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 240
    engine.set_paper_late_trend_hedge(True)
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, side=side, offer=".90")
    asyncio.run(engine.evaluate(slug))
    initial = D(engine.state("paper")["positions"][slug]["qty"])
    engine.running["late_trend"] = False
    now[0] += 10
    direction = 1 if side == "UP" else -1
    engine.reference["BTC"] = {now[0] - i: {"close": 60_000 + direction * (i - 20)} for i in range(12)}
    held_bid, held_ask = D(".70"), D(".71")
    bid, ask = (held_bid, held_ask) if side == "UP" else (1 - held_ask, 1 - held_bid)
    book(engine, bid=bid, ask=ask, size=".49", slug=slug)
    asyncio.run(engine.maintain())
    [hedge] = [order for order in engine.state("paper")["orders"].values() if order["source"] == LATE_TREND_HEDGE]
    position = engine.state("paper")["positions"][slug]
    assert hedge["state"] == "filled" and D(hedge["filled"]) == D(".49") < initial / 2
    assert D(hedge["limit"]) == D(".68")
    assert D(position["qty"]) == initial - D(".49") and position["late_trend_hedged"]
    assert engine.state("paper")["blotter"][-1]["reason"] == LATE_TREND_HEDGE

    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.active, restored.markets = engine.active, engine.markets
        restored.reference, restored.range_midpoints = engine.reference, engine.range_midpoints
        now[0] += 1
        book(restored, bid=bid, ask=ask, slug=slug)
        asyncio.run(restored.maintain())
        assert D(restored.state("paper")["positions"][slug]["qty"]) == initial - D(".49")
        assert not sdk.sent
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("asset,threshold", [("BTC", 150), ("ETH", 6)])
@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("mode", ["paper", "live"])
def test_late_trend_95_cent_momentum_then_market_exit(rig, asset, threshold, side, mode):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290

    async def workflow():
        if mode == "live":
            sdk.preview_fee = "0.00"
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        else:
            engine.running["late_trend"] = True
        late_trend_streak(engine, now, side=side)
        await engine.maintain()
        [entry] = engine.state(mode)["orders"].values()
        if mode == "live":
            sdk.report = ("filled", D(entry["qty"]), D(".97"), D(".01"))
            sdk.remote_net = D(entry["qty"]) * (1 if side == "UP" else -1)
            cash_out_book(engine, side, ".94")
            await engine.maintain()
        market["asset"] = asset
        # Keep this fixture's BTC market key while exercising both asset thresholds.
        engine.active[f"{asset}-15"] = market["slug"]
        direction = 1 if side == "UP" else -1
        now[0] += 1
        cash_out_book(engine, side, ".95")
        engine.reference[asset] = {
            now[0] - 10: {"close": 60000 + direction * threshold},
            now[0]: {"close": 60000 + direction * (threshold + 1)},
        }
        await engine.maintain()
        assert len(engine.state(mode)["orders"]) == 1
        now[0] += 1
        cash_out_book(engine, side, ".94")
        engine.reference[asset] = {now[0]: {"close": 60000 + direction * threshold}}
        await engine.maintain()
        [sale] = [o for o in engine.state(mode)["orders"].values() if o["action"] == "sell"]
        assert sale["source"] == "Late Trend cash-out" and sale["limit"] == "0.92"

    asyncio.run(workflow())


def test_late_trend_hold_requires_fresh_favorable_reference(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    position = {"source": "late_trend", "side": "UP"}
    engine.reference["BTC"] = {now[0]: {"close": 59800}}
    assert not engine.late_trend_hold(position, market, now[0])
    engine.reference["BTC"] = {now[0] - 6: {"close": 60200}}
    assert not engine.late_trend_hold(position, market, now[0])
    engine.reference["BTC"] = {now[0] - 10: {"close": 60190}, now[0]: {"close": 60200}}
    assert engine.late_trend_hold(position, market, now[0])
    assert not engine.late_trend_hold({**position, "source": "manual"}, market, now[0])


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_late_trend_market_exit_retries_after_failed_attempt(rig, monkeypatch, mode):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290

    async def workflow():
        if mode == "live":
            sdk.preview_fee = "0.00"
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        else:
            engine.running["late_trend"] = True
        late_trend_streak(engine, now)
        await engine.maintain()
        [entry] = engine.state(mode)["orders"].values()
        if mode == "live":
            sdk.report = ("filled", D(entry["qty"]), D(".97"), D(0))
            sdk.remote_net = D(entry["qty"])
            cash_out_book(engine, "UP", ".94")
            await engine.maintain()
        submit = engine.submit
        attempts = []

        async def fail_once(order, **kwargs):
            if order["action"] == "sell":
                attempts.append(order["limit"])
                if len(attempts) == 1:
                    raise TradeError("simulated sale failure")
            return await submit(order, **kwargs)

        monkeypatch.setattr(engine, "submit", fail_once)
        now[0] += 1
        cash_out_book(engine, "UP", ".95")
        engine.reference["BTC"] = {now[0]: {"close": 60000}}
        await engine.maintain()
        assert attempts == ["0.93"]
        now[0] += 5
        cash_out_book(engine, "UP", ".92")
        await engine.maintain()
        assert attempts == ["0.93", "0.90"]
        [sale] = [o for o in engine.state(mode)["orders"].values() if o["action"] == "sell"]
        assert sale["source"] == "Late Trend cash-out"

    asyncio.run(workflow())


def test_late_trend_cash_out_waits_for_momentum_until_close(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    position = {"source": "late_trend", "side": "UP", "late_trend_cash_out_armed": True}
    engine.reference["BTC"] = {now[0] - 10: {"close": 60200}, now[0]: {"close": 60210}}
    assert not engine.late_trend_cash_out_ready(position, market, D(".95"), now[0])
    assert engine.late_trend_cash_out_ready(position, market, D(".99"), now[0])
    market["end"] = now[0] + 10
    assert engine.late_trend_cash_out_ready(position, market, D(".96"), now[0])


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("offer,band", [(".97", False), (".85", True)])
def test_late_trend_positions_cash_out_at_99_cents(rig, mode, side, offer, band):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290

    async def workflow():
        if mode == "live":
            sdk.preview_fee = "0.00"
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"},
                           tests={"late_trend_offer_band"} if band else set())
        else:
            engine.running["late_trend"] = True
            engine.set_paper_late_trend_offer_band(band)
        late_trend_streak(engine, now, side=side, offer=offer)
        await engine.maintain()
        [entry] = engine.state(mode)["orders"].values()
        assert entry["source"] == "late_trend"
        if mode == "live":
            sdk.report = ("filled", D(entry["qty"]), D(offer), D(".01"))
            sdk.remote_net = D(entry["qty"]) * (1 if side == "UP" else -1)
            cash_out_book(engine, side, ".94")
            await engine.maintain()
        assert engine.state(mode)["positions"][market["slug"]]["source"] == "late_trend"

        now[0] += 1
        cash_out_book(engine, side, ".94")
        await engine.maintain()
        assert len(engine.state(mode)["orders"]) == 1
        now[0] += 1
        cash_out_book(engine, side, ".99")
        await engine.maintain()
        [sale] = [order for order in engine.state(mode)["orders"].values() if order["action"] == "sell"]
        assert sale["source"] == "99¢ cash-out" and sale["limit"] == "0.99"
        assert sale["kind"] == "immediate" and sale["side"] == side
        assert D(sale["qty"]) == D(entry["filled"])
        if mode == "live":
            assert sale["id"] in sdk.sent
        else:
            assert not engine.state(mode)["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_late_trend_filter_uses_outcome_cost_and_full_unspent_depth(rig, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 290
    engine.running["late_trend"] = True
    engine.set_paper_late_trend_filter(True)
    engine.state("paper")["cash"] = "1000"

    async def workflow():
        late_trend_streak(engine, now, side=side, offer=".98")
        await engine.evaluate(slug)
        decision = engine.late_trend_decision(market)
        assert decision["probability"] == D(".9825")
        assert decision["edge"] < D(".01") and decision["baseline_ready"]
        assert "After-fee edge" in engine.signals["BTC-15", "late_trend"]["status"]
        assert not engine.state("paper")["orders"]

        now[0] += 1
        late_trend_offer(engine, side=side, offer=".95")
        engine.state("paper")["spent_depth"][slug] = {
            "time": now[0], "levels": {"BID:0.95" if side == "UP" else "ASK:0.05": "19"}
        }
        await engine.evaluate(slug)
        assert "Insufficient depth" in engine.late_trend_decision(market)["reason"]
        assert not engine.state("paper")["orders"]
        now[0] += 1
        late_trend_offer(engine, side=side, offer=".95")
        await engine.evaluate(slug)
        [order] = engine.state("paper")["orders"].values()
        assert order["side"] == side and order["state"] == "filled"
        assert not sdk.sent

    asyncio.run(workflow())


def test_late_trend_checkpoints_and_official_payout_survive_restart_without_trades(rig, tmp_path):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 300
    late_trend_index(engine, now[0])
    book(engine, bid=".58", ask=".60", slug=slug)
    engine.observe_late_trend()
    now[0] += 1
    book(engine, bid=".68", ask=".70", slug=slug)
    engine.observe_late_trend()

    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        now[0] = market["end"] + 20
        sdk.payout = D(".25")
        asyncio.run(feeds.record_settlements(restored))
        opening, early, regular = restored.ledger.late_trend.rows()
        assert opening["checkpoint"] == 540 and opening["time"] is None
        assert early["checkpoint"] == 420 and early["time"] is None
        assert regular["checkpoint"] == 300 and regular["book"]["ask"][0][0] == "0.60"
        assert regular["price"] == "0.60"
        assert early["payout"] == regular["payout"] == "0.25"
        assert not restored.state("paper")["orders"]
    finally:
        restored.ledger.conn.close()


def test_late_trend_replay_compares_same_eligible_rounds_and_forecast_baseline(tmp_path):
    path = tmp_path / "rounds.ndjson"
    frames = []

    def add(received, kind, data):
        frames.append(jsonify({"received": received, "kind": kind, "data": data}))

    for number in range(2):
        start = OFF_MARKET_START + 3600 * number
        end, slug = start + 900, f"btc-15-{start}"
        market = {"slug": slug, "asset": "BTC", "minutes": 15, "start": start, "end": end,
                  "target": "60000", "tick": ".01", "step": ".01", "minimum": ".01"}
        add(start, "market", market)
        for index in range(72):
            stamp = end - 360 + index
            close = 60200 + .2 * index
            add(stamp, "reference", {"asset": "BTC", "time": stamp, "close": close})
            if index == 59:
                add(stamp, "book", {"slug": slug, "time": stamp, "open": True, "volume": "0",
                                    "bid": [[".98", "10"]], "ask": [[".99", "10"]]})
            if index >= 61:
                add(stamp, "book", {"slug": slug, "time": stamp, "open": True, "volume": "0",
                                    "bid": [[".95", "10"]], "ask": [[".96", "10" if number else ".5"]]})
        add(end, "settlement", {"slug": slug, "payout": number})
    path.write_text("\n".join(frames))

    report = compare_late_trend(path)
    assert report["settled_eligible_rounds"] == 2
    assert report["baseline"]["filled_rounds"] == 2
    assert report["edge_filter"]["filled_rounds"] == 1
    assert report["baseline"]["max_realized_drawdown"] > 0
    assert report["edge_filter"]["max_realized_drawdown"] == 0
    assert report["net_pnl_change"] > 0
    assert report["edge_filter"]["net_pnl_per_eligible_round"] == report["edge_filter"]["net_pnl"] / 2
    calibration = next(row for row in report["forecast_calibration"] if row["checkpoint_seconds_left"] == 300)
    assert calibration["sample_count"] == calibration["paired_quote_count"] == 2


@pytest.mark.parametrize("asset", ["BTC", "ETH"])
def test_late_trend_sizing_replay_pairs_entries_with_different_budgets(tmp_path, asset):
    path = tmp_path / "rounds.ndjson"
    frames = []

    def add(received, kind, data):
        frames.append(jsonify({"received": received, "kind": kind, "data": data}))

    for number, (bid, ask) in enumerate(((".87", ".88"), (".95", ".96"))):
        start = OFF_MARKET_START + 3600 * number
        end, slug = start + 900, f"{asset.lower()}-15-{start}"
        add(start, "market", {"slug": slug, "asset": asset, "minutes": 15, "start": start, "end": end,
                              "target": "2000", "tick": ".01", "step": ".01", "minimum": ".01"})
        for index in range(73):
            stamp = end - 360 + index
            add(stamp, "reference", {"asset": asset, "time": stamp, "close": 2200 + .2 * index})
            add(stamp, "book", {"slug": slug, "time": stamp, "open": True, "volume": "0",
                                "bid": [[bid, "10"]], "ask": [[ask, "10"]]})
        add(end, "settlement", {"slug": slug, "payout": number})
    path.write_text("\n".join(frames))

    report = compare_late_trend(path, sizing_market=f"{asset}-15")
    fixed, dynamic = report["baseline"], report["dynamic_sizing"]
    assert report["settled_eligible_rounds"] == 2
    assert fixed["filled_rounds"] == dynamic["filled_rounds"] == 2
    assert fixed["reduced_size_rounds"] == 0 and dynamic["reduced_size_rounds"] == 1
    assert dynamic["filled_entry_cost"] < fixed["filled_entry_cost"]
    assert dynamic["max_realized_drawdown"] < fixed["max_realized_drawdown"]
    assert report["net_pnl_change"] > 0


@pytest.mark.parametrize(("budget", "guard_fills"), [("5.00", True), ("5.01", False)])
def test_paired_eth_entry_guard_uses_requested_reserve_before_ioc(tmp_path, budget, guard_fills):
    now = [OFF_MARKET_START]
    slug = "eth-15-study"
    market = {"slug": slug, "asset": "ETH", "minutes": 15, "start": OFF_MARKET_START, "end": OFF_MARKET_START + 900,
              "target": "2000", "tick": ".01", "step": ".01", "minimum": ".01"}
    venue = PaperSettlements()
    arms = {
        name: make_arm(tmp_path / f"{name}.sqlite", venue, lambda: now[0],
                       budget=D(budget), starts_after=510, guard=guard)
        for name, guard in (("baseline", False), ("guarded", True))
    }

    async def workflow():
        for elapsed in range(450, 522):
            now[0] = OFF_MARKET_START + elapsed
            await apply_tick(arms, venue, {
                "market": market,
                "book": {"slug": slug, "time": now[0], "open": True,
                         "bid": [[".96", "20"]], "ask": [[".97", "2"]]},
                "reference": [{"time": now[0], "close": 2200 + .2 * elapsed}],
                "settlements": {},
            })
        now[0] = market["end"]
        await apply_tick(arms, venue, {"market": None, "book": None, "reference": [],
                                     "settlements": {slug: "1"}})

    try:
        asyncio.run(workflow())
        baseline, guarded = (arms[name].state("paper") for name in ("baseline", "guarded"))
        [order] = baseline["orders"].values()
        assert D(order["filled"]) == 2 < D(order["qty"])
        assert order["state"] == "canceled"
        assert len(baseline["blotter"]) == 1
        if guard_fills:
            assert guarded["blotter"] == baseline["blotter"]
        else:
            assert not guarded["orders"] and not guarded["blotter"]
            assert "entry reserve exceeds $5.00" in arms["guarded"].signals["ETH-15", "late_trend"]["status"]
        assert all(not engine.state("live")["orders"] for engine in arms.values())
    finally:
        for engine in arms.values():
            engine.ledger.conn.close()


@pytest.mark.parametrize("asset", ["BTC", "ETH"])
def test_late_trend_paper_replay_starts_count_when_confidence_first_clears_the_ramp(tmp_path, asset):
    path = tmp_path / "threshold-ramp.ndjson"
    end = OFF_MARKET_START + 900
    slug = f"{asset.lower()}-15-{OFF_MARKET_START}"
    market = {"slug": slug, "asset": asset, "minutes": 15, "start": OFF_MARKET_START, "end": end,
              "target": "2000", "tick": ".01", "step": ".01", "minimum": ".01"}
    with path.open("w") as stream:
        def add(received, kind, data):
            stream.write(jsonify({"received": received, "kind": kind, "data": data}) + "\n")

        add(OFF_MARKET_START, "market", market)
        for stamp in range(end - 360, end - 229):
            add(stamp, "reference", {"asset": asset, "time": stamp, "close": 2200 + .2 * (stamp - OFF_MARKET_START)})
            add(stamp, "book", {"slug": slug, "time": stamp, "open": True, "volume": "0",
                                "bid": [[".56", "10"]], "ask": [[".57", "10"]]})
        add(end, "settlement", {"slug": slug, "payout": 1})

    engine, payouts = replay_late_trend_arm(path, tmp_path / "replay.sqlite", market=f"{asset}-15", dynamic=True)
    try:
        [entry] = engine.state("paper")["orders"].values()
        # The estimate is 77.75%. At 4:06 it ties the threshold, so the first valid sample is at 4:05.
        assert entry["submitted_at"] == end - 235
        assert entry["state"] == "filled"
        assert entry["late_trend_sizing"]["confidence"] == D(".7775")
        assert entry["late_trend_sizing"]["budget"] == D(".51")
        assert payouts == {slug: D(1)}
        assert not engine.state("live")["orders"]
    finally:
        engine.ledger.conn.close()


def late_trend_reversal(engine, now, side, *, swing=10, initial=30):
    direction = 1 if side == "UP" else -1
    offsets = [initial] * 21 + [initial - swing * step for step in range(1, 11)]
    engine.reference["BTC"] = {
        now - 30 + i: {"close": 60_000 + direction * offset} for i, offset in enumerate(offsets)
    }


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_paper_late_trend_rug_cashout_retries_partial_fill_after_restart(rig, tmp_path, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 290
    engine.set_paper_late_trend_rug_test(True)
    engine.running["late_trend"] = True
    rug_quote = {"bid": ".32", "ask": ".34"} if side == "UP" else {"bid": ".66", "ask": ".68"}

    async def workflow():
        late_trend_streak(engine, now, side=side)
        await engine.maintain()
        position = engine.state("paper")["positions"][slug]
        assert position["side"] == side and position["late_trend_rug_test"] and not position["exits"]
        original_qty = D(position["qty"])

        now[0] += 20
        late_trend_reversal(engine, now[0], side)
        book(engine, **rug_quote, size=".50")
        await engine.maintain()
        assert position["rug_cashout_at"] == now[0] and D(position["qty"]) == original_qty - D(".50")
        assert engine.state("paper")["blotter"][-1]["reason"] == "Rug cash-out"
        await engine.maintain()
        assert len(engine.state("paper")["orders"]) == 2

        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            restored.markets[slug] = market
            restored.active["BTC-15"] = slug
            restored.set_paper_late_trend_rug_test(False)
            # Another observation of the same exchange update cannot authorize another sale.
            book(restored, **rug_quote)
            await restored.maintain()
            assert len(restored.state("paper")["orders"]) == 2
            now[0] += 5
            book(restored, **rug_quote)
            await restored.maintain()
            rows = restored.state("paper")["blotter"]
            assert len(rows) == 2 and all(row["reason"] == "Rug cash-out" for row in rows)
            assert sum(D(row["qty"]) for row in rows) == original_qty
            assert not restored.state("paper")["positions"] and not sdk.sent
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


@pytest.mark.parametrize("mode,stage", [
    ("paper", "journal"), ("live", "account"), ("live", "dispatch"), ("live", "deadline"),
])
def test_late_trend_rug_cashout_rechecks_executable_bid(rig, monkeypatch, mode, stage):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = START + 630
    position = slow_position(engine, market, now[0])
    position.update(late_trend_rug_test=True, rug_cashout_at=now[0])
    state = engine.state(mode)
    if mode == "live":
        state["account"] = "account"
        state["positions"][market["slug"]] = engine.state("paper")["positions"].pop(market["slug"])
        sdk.remote_net = D(10)
    cash_out_book(engine, "UP", ".32")
    save, place = engine.ledger.save, sdk.place

    def delayed_save(mode):
        save(mode)
        if engine.active_orders(mode):
            now[0] += 5
            engine.books[market["slug"]]["observed"] = now[0]

    async def check_net(slug):
        cash_out_book(engine, "UP", ".29")
        return sdk.remote_net

    async def delayed_place(order, *, before_send):
        if stage == "deadline":
            now[0] += 5
            cash_out_book(engine, "UP", ".32")
        else:
            cash_out_book(engine, "UP", ".29")
        return await place(order, before_send=before_send)

    if stage == "journal":
        monkeypatch.setattr(engine.ledger, "save", delayed_save)
    elif stage == "account":
        sdk.net = check_net
    else:
        sdk.place = delayed_place
    asyncio.run(engine.manage_position(mode, position))
    assert not sdk.sent and not state["blotter"] and D(position["qty"]) == 10
    assert not engine.active_orders(mode)
    if stage == "account":
        assert not state["orders"]
    else:
        [order] = state["orders"].values()
        assert D(order["limit"]) == D(".30") and D(order["filled"]) == 0
        if mode == "live":
            assert order["dispatch_block"] == ("deadline" if stage == "deadline" else "local_check")


@pytest.mark.parametrize("filled", [D(0), D(2)])
def test_funded_rug_cashout_waits_for_terminal_report_and_new_exchange_book(rig, tmp_path, filled):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    position = slow_position(engine, market, now[0], "DOWN")
    position.update(late_trend_rug_test=True, rug_cashout_at=now[0])
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    sdk.remote_net = D(-10)
    place = sdk.place

    async def refreshed_place(order, *, before_send):
        now[0] += 1
        cash_out_book(engine, "DOWN", ".31", size="2")
        return await place(order, before_send=before_send)

    sdk.place = refreshed_place
    cash_out_book(engine, "DOWN", ".32")
    asyncio.run(engine.maintain())
    [first] = engine.active_orders("live")
    assert first["trigger_book_time"] == now[0] and D(first["cash_out_depth"]) == 2
    sdk.place = place
    sdk.remote_net += filled
    if filled:
        engine.apply_order_report(first, first["venue_id"], ("partial", filled, D(".31"), D(0)))
        asyncio.run(engine.manage_position("live", position))
        assert sdk.sent == [first["id"]]
    engine.apply_order_report(first, first["venue_id"], ("expired", filled, D(".31"), D(0)))
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.active.update(engine.active)
        restored.markets[slug] = market
        now[0] += 1
        cash_out_book(restored, "DOWN", ".31", stamp=now[0] - 1)
        asyncio.run(restored.maintain())
        assert sdk.sent == [first["id"]]
        cash_out_book(restored, "DOWN", ".28")
        asyncio.run(restored.maintain())
        [retry] = restored.active_orders("live")
        assert sdk.sent == [first["id"], retry["id"]]
        assert D(retry["qty"]) == 10 - filled and D(retry["limit"]) == D(".26")
    finally:
        restored.ledger.conn.close()


def test_paper_rug_cashout_uses_best_unspent_bid_for_limit(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    position = slow_position(engine, market, now[0])
    position.update(late_trend_rug_test=True, rug_cashout_at=now[0])
    quote = book(engine, bid=".45", ask=".46", size="1")
    engine.update_book({**quote, "bid": [*quote["bid"], (D(".38"), D(5)), (D(".35"), D(8))]})
    engine.state("paper")["spent_depth"][market["slug"]] = {"time": now[0], "levels": {"ASK:0.45": "1"}}
    asyncio.run(engine.manage_position("paper", position))
    [order] = engine.state("paper")["orders"].values()
    assert D(order["limit"]) == D(".36") and D(order["cash_out_depth"]) == D(order["filled"]) == 5
    assert D(position["qty"]) == 5


@pytest.mark.parametrize("case", ["disabled", "stale index", "stale book", "slow move", "no bid drop", "failed confirmation"])
def test_paper_rug_cashout_skips_unconfirmed_reversals(rig, case):
    engine, _, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 290
    engine.set_paper_late_trend_rug_test(case != "disabled")
    engine.running["late_trend"] = True

    async def workflow():
        late_trend_streak(engine, now)
        await engine.maintain()
        position = engine.state("paper")["positions"][slug]
        now[0] += 20
        if case == "slow move":
            late_trend_reversal(engine, now[0], "UP", swing=2, initial=10)
        else:
            late_trend_reversal(engine, now[0] - 6 if case == "stale index" else now[0], "UP")
        if case == "failed confirmation":
            engine.reference["BTC"][now[0] - 1]["close"] = 60_001
        if case == "no bid drop":
            book(engine, bid=".93", ask=".94")
        elif case == "stale book":
            book(engine, bid=".32", ask=".34", stamp=now[0] - 6, observed=now[0])
        else:
            book(engine, bid=".32", ask=".34")
        await engine.maintain()
        assert "rug_cashout_at" not in position and not engine.state("paper")["blotter"]
        assert len(engine.state("paper")["orders"]) == 1

    asyncio.run(workflow())


def test_funded_rug_cashout_uses_existing_exit_path_when_session_is_stopped(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 290

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.preview_fee = "0.00"
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, late_trend_rug_test=True)
        late_trend_streak(engine, now, side="DOWN")
        await engine.maintain()
        [entry] = engine.state("live")["orders"].values()
        quantity = D(entry["qty"])
        sdk.report = ("filled", quantity, D(entry["limit"]), D(".01"))
        sdk.remote_net = -quantity
        cash_out_book(engine, "DOWN", ".94")
        await engine.maintain()
        assert engine.state("live")["positions"][slug]["late_trend_rug_test"]
        await engine.halt("live", True)

        now[0] += 20
        late_trend_reversal(engine, now[0], "DOWN")
        book(engine, bid=".66", ask=".68")
        await engine.maintain()
        [sale] = [order for order in engine.state("live")["orders"].values() if order["action"] == "sell"]
        assert sale["kind"] == "immediate" and sale["source"] == "Rug cash-out" and D(sale["limit"]) == D(".30")
        assert sdk.sent == [entry["id"], sale["id"]]
        sdk.report = ("filled", quantity, D(".32"), D(".01"))
        await engine.maintain()
        assert engine.state("live")["blotter"][-1]["reason"] == "Rug cash-out"
        assert not engine.state("live")["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("seconds_left,side,offer,offset,expected", [
    (290, "UP", ".88", 2, True), (290, "DOWN", ".88", 2, True),
    (290, "DOWN", ".98", 2, False), (290, "DOWN", ".94", 100, True),
    (290, "UP", ".98", 100, True), (290, "UP", ".99", 100, False),
    (421, "UP", ".88", 100, False), (420, "UP", ".88", 100, False),
    (411, "UP", ".88", 100, False), (410, "UP", ".88", 100, True),
    (181, "UP", ".91", 100, True), (180, "UP", ".88", 100, False),
])
def test_late_trend_entry_requires_stable_confidence_inside_the_window(rig, mode, seconds_left, side, offer, offset, expected):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - seconds_left

    async def preview(order, *, manual=True):
        return "0.00"

    async def workflow():
        if mode == "live":
            sdk.preview = preview
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        else:
            engine.running["late_trend"] = True
        late_trend_streak(engine, now, side=side, offer=offer, offset=offset)
        await engine.maintain()
        orders = engine.state(mode)["orders"]
        if expected:
            [entry] = orders.values()
            assert D(entry["limit"]) == D(offer) and entry["side"] == side
            signals = engine.signals if mode == "paper" else engine.funded_signals
            confidence = signals["BTC-15", "late_trend"]["confidence"]
            assert D(offer) < confidence
            estimate = entry["late_trend_estimate"]
            assert D(estimate["confidence"]) == confidence
            assert D(estimate["break_even"]) >= D(offer)
            assert D(estimate["edge"]) == confidence - D(estimate["break_even"])
            if offset == 2:
                assert D(".85") < confidence < D(".95")
        else:
            assert not orders and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("side,outside,boundary", [("UP", ".79", ".80"), ("DOWN", ".91", ".90")])
def test_late_trend_offer_band_is_independent_and_can_enter_later(rig, mode, side, outside, boundary):
    engine, sdk, now = rig
    now[0] = START + 550
    sdk.preview_fee = "0"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, tests={"late_trend_offer_band"} if mode == "live" else set())
        engine.set_paper_late_trend_offer_band(mode == "paper")
        engine.running["late_trend"] = True
        late_trend_streak(engine, now, side=side, offer=outside)
        await engine.maintain()
        other = "live" if mode == "paper" else "paper"
        [unfiltered] = engine.state(other)["orders"].values()
        assert not unfiltered["late_trend_offer_band"] and D(unfiltered["limit"]) == D(outside)
        assert not engine.state(mode)["orders"]
        signals = engine.signals if mode == "paper" else engine.funded_signals
        assert "80¢ to 90¢" in signals["BTC-15", "late_trend"]["status"]
        if mode == "live":
            assert not sdk.previews and not sdk.sent and not engine.funded_automation_status()["attempts"]
        else:
            assert "80¢ to 90¢" in engine.late_trend_decision(engine.markets["btc-15-test"])["reason"]
        now[0] += 1
        late_trend_offer(engine, side=side, offer=boundary)
        await engine.maintain()
        [entry] = engine.state(mode)["orders"].values()
        assert entry["late_trend_offer_band"] and entry["side"] == side and D(entry["limit"]) == D(boundary)
        assert len(sdk.sent) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("recovery", [False, True])
def test_late_trend_risk_cap_includes_other_markets_and_drawdown(rig, recovery):
    engine, sdk, now = rig
    now[0] = START + 620
    state = engine.state("paper")
    state.update(late_trend_percent="5", late_trend_risk_cap=True, loss_recovery=recovery)
    state["blotter"].extend(dict(time=now[0] - 30, pnl=pnl) for pnl in ("2", "-1"))
    state["positions"]["prior"] = dict(slug="prior", key="ETH-15", end=START, basis=".4474")
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, offer=".85")
    forecast = engine.late_trend_decision(engine.markets["btc-15-test"])
    asyncio.run(engine.evaluate("btc-15-test"))
    [entry] = state["orders"].values()
    risk = entry["late_trend_risk"]
    assert D(entry["late_trend_percent"]) == 5
    assert D(risk["remaining"]) == D("8.55") and D(risk["cap"]) == D(".85")
    budget = D(".42") if recovery else D(".85")
    assert D(risk["before_cap"]) == 5 and D(risk["budget"]) == forecast["budget"] == budget
    assert D(entry["qty"]) == forecast["requested"] == estimate_size(budget, D(".85"), D(".01"))
    assert reserve(D(entry["qty"]), D(".85")) <= budget
    assert entry["state"] == "filled" and not sdk.sent


def test_late_trend_risk_cap_skips_subminimum_and_leaves_other_buys_alone(rig):
    engine, _, now = rig
    now[0] = START + 620
    state = engine.state("paper")
    state.update(late_trend_risk_cap=True, daily_loss_limit="5.00")
    engine.markets["btc-15-test"]["minimum"] = "1"
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, offer=".85")
    asyncio.run(engine.evaluate("btc-15-test"))
    assert not state["orders"]
    assert "market minimum" in engine.signals["BTC-15", "late_trend"]["status"]
    assert engine.late_trend_decision(engine.markets["btc-15-test"])["reason"]
    manual = engine.draft(order_payload(budget="2"))
    assert reserve(D(manual["qty"]), D(manual["limit"])) > D(".50")
    snipe_book(engine)
    snipe = engine.draft_strategy_entry("paper", "btc-15-test", "snipe", "UP", D(2), D(".66"), {"take": "0.85"})
    assert "late_trend_risk" not in snipe and D(snipe["snipe_budget"]) == 2


def test_late_trend_risk_cap_respects_smaller_budget_and_working_reservations(rig):
    engine, _, now = rig
    now[0] = START + 620
    state = engine.state("paper")
    state.update(late_trend_risk_cap=True, late_trend_percent=".5")
    state["orders"]["other"] = dict(slug="eth", state="working", action="buy", source="manual_desk",
                                    qty="2", filled="0", limit=".80")
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, offer=".85")
    asyncio.run(engine.evaluate("btc-15-test"))
    [entry] = [o for o in state["orders"].values() if o["source"] == "late_trend"]
    risk = entry["late_trend_risk"]
    assert D(risk["remaining"]) == D("8.36") and D(risk["cap"]) == D(".83")
    assert D(risk["budget"]) == D(risk["before_cap"]) == D(".49")


@pytest.mark.parametrize("stage", ["unchanged", "preview", "dispatch", "rolling_dispatch"])
@pytest.mark.parametrize("recovery", [False, True])
def test_funded_late_trend_risk_cap_rechecks_without_self_reservation(rig, stage, recovery):
    engine, sdk, now = rig
    live = engine.state("live")
    place = sdk.place
    tests = {"late_trend_risk_cap"} | ({"loss_recovery"} if recovery else set())

    async def preview(order, *, manual):
        if stage == "preview":
            live["daily_loss_limit"] = "8"
        return "0"

    async def delayed(order, *, before_send):
        if stage == "dispatch":
            live["daily_loss_limit"] = "8"
        elif stage == "rolling_dispatch":
            live["rolling_limits"] = {"24h": "8"}
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, tests=tests, late_trend_percent=D(10),
                       hypervisor_cap=True, hypervisor_reference_balance=D(100))
        sdk.preview, sdk.place = preview, delayed
        now[0] = START + 620
        late_trend_streak(engine, now, side="DOWN", offer=".85")
        await engine.maintain()
        assert bool(sdk.sent) == (stage == "unchanged")
        if stage == "preview":
            assert not live["orders"]
            assert "Skipped" in engine.funded_signals["BTC-15", "late_trend"]["status"]
        else:
            [order] = live["orders"].values()
            risk = order["late_trend_risk"]
            assert D(order["late_trend_percent"]) == 10
            assert D(risk["cap"]) == 1 and D(risk["before_cap"]) == 3
            assert D(risk["budget"]) == D(order["decision"]["budget"]) == (D(".50") if recovery else 1)
            if stage in ("dispatch", "rolling_dispatch"):
                assert order["dispatch_block"] == "local_check" and not engine.metrics("live")["reserved"]
                assert ("recovery budget" if recovery else "10%") in order["message"]

    asyncio.run(workflow())


@pytest.mark.parametrize("stage", ["preview", "dispatch"])
def test_funded_offer_band_rechecks_falling_down_offer(rig, stage):
    engine, sdk, now = rig
    now[0] = START + 560
    place = sdk.place

    async def preview(order, *, manual=True):
        if stage == "preview":
            late_trend_offer(engine, side="DOWN", offer=".79")
        return "0"

    async def delayed(order, *, before_send):
        assert stage == "dispatch"
        late_trend_offer(engine, side="DOWN", offer=".79")
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, tests={"late_trend_offer_band"})
        sdk.preview, sdk.place = preview, delayed
        late_trend_streak(engine, now, side="DOWN", offer=".81")
        market = engine.markets["btc-15-test"]
        with pytest.raises(TradeError, match="80¢ to 90¢"):
            engine.late_trend_quote(market, engine.books[market["slug"]], "DOWN", D(".02"),
                                    confidence=D(".99"), limit=D(".91"))
        await engine.maintain()
        assert not sdk.sent and not engine.metrics("live")["reserved"]
        if stage == "preview":
            assert not engine.state("live")["orders"]
            assert "80¢ to 90¢" in engine.funded_signals["BTC-15", "late_trend"]["status"]
        else:
            [entry] = engine.state("live")["orders"].values()
            assert entry["state"] == "rejected" and entry["dispatch_block"] == "local_check"
            assert "80¢ to 90¢" in entry["message"]

    asyncio.run(workflow())


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_late_trend_falling_threshold_cannot_qualify_cached_samples(rig, monkeypatch, mode):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 240
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *_: D(".775"))

    async def workflow():
        if mode == "live":
            await connect_and_arm_manual(engine)
            sdk.preview_fee = "0.00"
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        else:
            engine.running["late_trend"] = True

        late_trend_offer(engine, offer=".70")
        await engine.maintain()
        now[0] += 1
        await engine.maintain()
        assert late_trend_threshold(market["end"] - now[0]) < D(".775")

        for elapsed in range(11):
            now[0] += 1
            late_trend_offer(engine, offer=".70")
            await engine.maintain()
            assert bool(engine.state(mode)["orders"]) == (elapsed == 10)

        [entry] = engine.state(mode)["orders"].values()
        assert entry["submitted_at"] == market["end"] - 228
        assert sdk.sent == ([entry["id"]] if mode == "live" else [])

    asyncio.run(workflow())


@pytest.mark.parametrize("change,reason", [
    ("threshold", "current threshold"),
    ("trend", "fresh aligned trend"),
    ("book age", "recent exchange book update"),
    ("observation age", "fresh, open order book"),
    ("offer", "offer rose above"),
    ("fees", "must exceed 79.19%"),
])
def test_funded_late_trend_rechecks_after_preview(rig, monkeypatch, change, reason):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 241
    confidence = D(".82")
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *_: confidence)

    async def preview(order, *, manual=True):
        nonlocal confidence
        now[0] += 1
        late_trend_offer(engine, offer=".79" if change == "offer" else ".78")
        current_book = engine.books[market["slug"]]
        if change == "threshold":
            confidence = D(".775")
        elif change == "trend":
            late_trend_index(engine, now[0], direction=-1, offset=-100)
        elif change == "book age":
            current_book.update(time=now[0] - 6, observed=now[0])
        elif change == "observation age":
            current_book["observed"] = now[0] - 6
        elif change == "fees":
            confidence = D(".79")
        return "0.00"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        monkeypatch.setattr(sdk, "preview", preview)
        late_trend_streak(engine, now, offer=".78")
        await engine.maintain()
        assert reason in engine.funded_signals["BTC-15", "late_trend"]["status"]
        assert not engine.state("live")["orders"] and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("edge_enabled,confidence,change,reason", [
    (False, ".799", None, None),
    (True, ".799", None, "After-fee edge"),
    (True, ".84", None, None),
    (True, ".84", "depth", "Insufficient depth"),
    (True, ".84", "spread", "strategy spread limit"),
    (True, ".803", "preview fee", "After-fee edge"),
    (False, ".803", "preview fee", None),
    (False, ".799", "preview fee", "Estimated win chance"),
])
def test_funded_late_trend_uses_session_spread_and_rechecks_optional_edge(rig, monkeypatch, edge_enabled, confidence, change, reason):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 210
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *_: D(confidence))

    async def preview(order, *, manual):
        if change == "spread":
            book(engine, bid=".74", ask=".78")
        if change == "depth":
            book(engine, bid=".75", ask=".78", size=".01")
        return "0.02" if change == "preview fee" else "0.00"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, max_spread=D(".03"),
                       late_trend_edge_filter=edge_enabled)
        monkeypatch.setattr(sdk, "preview", preview)
        late_trend_streak(engine, now, offer=".78", spread=".03")
        await engine.maintain()
        if reason:
            assert reason in engine.funded_signals["BTC-15", "late_trend"]["status"]
            assert not sdk.sent and not engine.state("live")["orders"]
        else:
            [order] = engine.state("live")["orders"].values()
            assert sdk.sent == [order["id"]]
            assert ("edge_check" in order["decision"]) is edge_enabled
            if change == "preview fee":
                estimate = order["late_trend_estimate"]
                assert D(estimate["break_even"]) == D(".78") + D(".02") / D(order["qty"])
                assert D(estimate["edge"]) < D(".01")
        assert not engine.paper_late_trend_filter() and engine.spread == D(".02")

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("change,reason", [
    ("reversal", "fresh aligned trend"),
    ("future index", "fresh aligned trend"),
    ("batched dip", "10 continuous seconds"),
    ("dip", "10 continuous seconds"),
    ("spread", "spread limit"),
    ("lower", "at the entry limit"),
    ("better", None),
])
def test_funded_late_trend_rechecks_signal_after_throttling(rig, side, change, reason):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290
    original_place = sdk.place

    async def delayed_place(order, *, before_send):
        now[0] += 1
        if change == "reversal":
            late_trend_index(engine, now[0], direction=-1 if side == "UP" else 1)
        elif change == "future index":
            late_trend_index(engine, now[0] + 1, direction=1 if side == "UP" else -1,
                             offset=100 if side == "UP" else -100)
        elif change == "batched dip":
            last = engine.reference["BTC"][now[0] - 1]["close"]
            direction = 1 if side == "UP" else -1
            now[0] += 1
            engine.update_reference({"BTC": [
                {"time": now[0] - 1, "close": last - 11 * direction},
                {"time": now[0], "close": last + 2 * direction},
            ]})
        elif change == "dip":
            late_trend_offer(engine, side=side, offer=".50")
            late_trend_offer(engine, side=side)
        elif change == "spread":
            late_trend_offer(engine, side=side, spread=".05")
        else:
            late_trend_offer(engine, side=side, offer=".94" if change == "lower" else ".96")
        return await original_place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"})
        sdk.preview_fee = "0"
        sdk.place = delayed_place
        late_trend_streak(engine, now, side=side, offset=1000 if change == "batched dip" else 100)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert sdk.previews and order["side"] == side
        if reason:
            assert not sdk.sent and order["state"] == "rejected"
            assert order["dispatch_block"] == "local_check" and reason in order["message"]
            assert not engine.metrics("live")["reserved"]
        else:
            assert sdk.sent == [order["id"]] and D(order["limit"]) == D(".97")
            assert order["late_trend_estimate"]["time"] == now[0]

    asyncio.run(workflow())


def test_paper_late_trend_blocks_entry_when_realized_gains_have_been_given_back(rig):
    engine, _, now = rig
    now[0] = late_trend_market(engine)["end"] - 290
    state = engine.state("paper")
    state["blotter"] = [{"time": now[0] - 5, "pnl": "12"}, {"time": now[0] - 2, "pnl": "-9.995"}]
    engine.set_paper_strategy("late_trend", True)
    late_trend_streak(engine, now)
    asyncio.run(engine.evaluate("btc-15-test"))
    totals = engine.metrics("paper")
    assert totals["day"] > 0 and totals["daily_risk_remaining"] == 0
    assert not state["orders"] and "remaining daily risk budget" in engine.signals["BTC-15", "late_trend"]["status"]


@pytest.mark.parametrize("stage", ["draft", "dispatch", "exact"])
def test_funded_late_trend_reserves_peak_drawdown_and_counts_dispatch_once(rig, stage):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290
    live = engine.state("live")
    original_place = sdk.place

    async def place(order, *, before_send):
        cost = reserve(D(order["qty"]), D(order["limit"]))
        engine.set_daily_loss_limit("live", D(7) + cost - (D(".01") if stage == "dispatch" else 0))
        return await original_place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        live["blotter"] = [{"time": now[0] - 5, "pnl": "12"}, {"time": now[0] - 2, "pnl": "-7"}]
        engine.reset_funded_daily_pnl()
        engine.set_daily_loss_limit("live", D(7 if stage == "draft" else 10))
        await arm_auto(engine, strategies={"late_trend"})
        sdk.preview_fee = "0"
        sdk.place = place
        late_trend_streak(engine, now)
        await engine.maintain()
        if stage == "draft":
            assert not sdk.sent and not live["orders"]
            assert "remaining daily risk budget" in engine.funded_signals["BTC-15", "late_trend"]["status"]
        else:
            [order] = live["orders"].values()
            if stage == "dispatch":
                assert not sdk.sent and order["dispatch_block"] == "local_check"
                assert engine.metrics("live")["daily_risk_committed"] == 7
            else:
                assert sdk.sent == [order["id"]]

    asyncio.run(workflow())


def test_late_trend_rejects_a_missing_down_offer_and_checks_the_outcome_price(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 240
    data = late_trend_offer(engine, side="DOWN", offer=".99")
    with pytest.raises(TradeError, match="98¢ or less"):
        engine.late_trend_quote(market, data, "DOWN", D(".02"), confidence=D(".99"))
    with pytest.raises(TradeError, match="98¢ or less"):
        engine.draft_strategy_entry("paper", market["slug"], "late_trend", "DOWN", D(1), D(".99"), {})
    with pytest.raises(TradeError, match="No offer"):
        engine.late_trend_quote(market, {**data, "bid": []}, "DOWN", D(".02"), confidence=D(".99"))


@pytest.mark.parametrize("side,qualifies,too_low", [("UP", .92, .86), ("DOWN", .08, .14)])
def test_late_trend_rechecks_until_win_probability_qualifies(rig, monkeypatch, side, qualifies, too_low):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 300
    engine.running["late_trend"] = True
    forecast = None
    monkeypatch.setattr(late_trend, "up_probability", lambda *_: forecast)

    async def check(offer, probability):
        nonlocal forecast
        forecast = probability
        late_trend_offer(engine, side=side, offer=offer)
        await engine.maintain()
        now[0] += 1

    async def workflow():
        await check(".86", None)
        await check(".86", too_low)
        await check(".94", qualifies)
        assert not engine.state("paper")["orders"]
        assert "must exceed 94.39%" in engine.signals["BTC-15", "late_trend"]["status"]
        for _ in range(11):
            await check(".86", qualifies)
        [entry] = engine.state("paper")["orders"].values()
        assert entry["side"] == side and D(entry["limit"]) == D(".86")

    asyncio.run(workflow())


def test_late_trend_high_estimated_probability_still_needs_aligned_trend(rig, monkeypatch):
    engine, _, now = rig
    market = late_trend_market(engine)
    engine.running["late_trend"] = True
    now[0] = market["end"] - 300
    monkeypatch.setattr(late_trend, "up_probability", lambda *_: .96)

    async def workflow():
        late_trend_offer(engine, offer=".88")
        late_trend_index(engine, now[0], direction=-1, offset=100)
        await engine.maintain()
        assert not engine.state("paper")["orders"]
        assert "trend to align" in engine.late_trend_decision(market)["reason"]
        now[0] += 11
        late_trend_streak(engine, now, offer=".88")
        await engine.maintain()
        [entry] = engine.state("paper")["orders"].values()
        assert entry["side"] == "UP"

    asyncio.run(workflow())


@pytest.mark.parametrize("interruption", ["exactly_at_threshold", "missing_quote", "sample_gap", "side_change"])
def test_late_trend_restarts_the_streak_after_interruption(rig, monkeypatch, interruption):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 249
    engine.running["late_trend"] = True

    async def workflow():
        for _ in range(9):
            late_trend_offer(engine, offer=".74")
            await engine.maintain()
            now[0] += 1
        assert not engine.state("paper")["orders"]
        assert engine.late_trend_stable_seconds(market, "UP", now[0]) == 8

        if interruption == "exactly_at_threshold":
            with monkeypatch.context() as patch:
                patch.setattr(late_trend, "up_probability", lambda *_: .815)
                late_trend_offer(engine, offer=".74")
                await engine.maintain()
                assert engine.late_trend_decision(market)["probability"] == D(".775")
                assert "at or below the current threshold" in engine.signals["BTC-15", "late_trend"]["status"]
            now[0] += 1
        elif interruption == "missing_quote":
            engine.books.pop(market["slug"])
            await engine.maintain()
            now[0] += 1
        elif interruption == "sample_gap":
            await engine.maintain()
            assert engine.late_trend_stable_seconds(market, "UP", now[0]) == 8
            now[0] += 3

        side = "DOWN" if interruption == "side_change" else "UP"
        for elapsed in range(11):
            late_trend_offer(engine, side=side, offer=".74")
            await engine.maintain()
            assert bool(engine.state("paper")["orders"]) == (elapsed == 10)
            now[0] += 1
        [entry] = engine.state("paper")["orders"].values()
        assert entry["side"] == side

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("dip", [False, True])
def test_late_trend_checks_intermediate_reference_closes_in_a_batch(rig, side, dip):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290
    direction = 1 if side == "UP" else -1

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"})
        sdk.preview_fee = "0"
        engine.running["late_trend"] = True
        late_trend_streak(engine, now, side=side, offer=".88", offset=1000)
        start = now[0]
        last = engine.reference["BTC"][start]["close"]
        now[0] += 2
        # Newest first. The 30s trend can break for one close and recover by the next.
        engine.update_reference({"BTC": [
            {"time": start + 2, "close": last + 2 * direction},
            {"time": start + 1, "close": last + (-11 if dip else 1) * direction},
        ]})
        assert strategy_signals(market, engine.reference["BTC"], (), now[0])["late_trend"] == side
        await engine.maintain()
        if dip:
            assert not engine.state("paper")["orders"] and not sdk.previews and not sdk.sent
            assert engine.late_trend_stable_seconds(market, side, now[0]) == 0
            for elapsed in range(1, 11):
                now[0] += 1
                engine.update_reference({"BTC": [{"time": now[0], "close": last + (elapsed + 2) * direction}]})
                current = engine.books[market["slug"]]
                engine.update_book({**current, "time": now[0]})
                await engine.maintain()
                assert bool(engine.state("paper")["orders"]) == bool(sdk.sent) == (elapsed == 10)
        assert len(sdk.sent) == len(engine.state("paper")["orders"]) == 1

    asyncio.run(workflow())


def test_late_trend_batch_checks_confidence_even_when_the_trend_holds(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 324
    late_trend_streak(engine, now, offer=".70", offset=6)
    assert engine.late_trend_stable_seconds(market, "UP", now[0]) == 10
    now[0] += 2
    engine.update_reference({"BTC": [{"time": now[0] - 1, "close": 60033}, {"time": now[0], "close": 60034}]})
    quote = engine.books[market["slug"]]
    assert engine.late_trend_confidence(market, quote, "UP", now[0] - 1) < D(".80")
    assert engine.late_trend_confidence(market, quote, "UP", now[0]) > D(".80")
    assert engine.late_trend_stable_seconds(market, "UP", now[0]) == 0
    assert "10 continuous seconds" in engine.late_trend_decision(market)["reason"]


def test_late_trend_batch_only_resets_momentum_when_baseline_stays_aligned(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    engine.set_paper_late_trend_momentum(True)
    start = market["end"] - 290
    # A steady rise slows down in the last ten seconds.
    engine.reference["BTC"] = {start + i: {"close": 60990 + 3 * (i + 10)} for i in range(-70, -10)}
    for elapsed in range(-10, 1):
        now[0] = start + elapsed
        engine.reference["BTC"][now[0]] = {"close": 61000 + elapsed}
        book(engine, bid=".87", ask=".88")
    assert engine.late_trend_stable_seconds(market, "UP", now[0], mode="paper") == 10
    now[0] += 2
    # The first close ties the one ten seconds earlier, then the index recovers.
    engine.update_reference({"BTC": [{"time": start + 1, "close": 60991}, {"time": start + 2, "close": 61002}]})
    assert engine.late_trend_stable_seconds(market, "UP", now[0], mode="paper") == 0
    assert engine.late_trend_stable_seconds(market, "UP", now[0], mode="live") == 12


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_late_trend_updates_confidence_as_the_live_quote_moves(rig, side):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 290
    first = late_trend_offer(engine, side=side, offer=".54")
    first_confidence = engine.late_trend_confidence(market, first, side, now[0])
    now[0] += 1
    second = late_trend_offer(engine, side=side, offer=".72")
    second_confidence = engine.late_trend_confidence(market, second, side, now[0])
    assert first_confidence == D(".7625")
    assert second_confidence == D(".8525")
    decision = engine.late_trend_decision(market)
    assert decision["probability"] == second_confidence
    assert "10 continuous seconds" in decision["reason"]


def test_late_trend_index_forecast_accounts_for_recent_and_earlier_volatility():
    now = START + 300
    calm = {stamp: {"close": 500 + stamp - now} for stamp in range(now - 300, now + 1)}
    earlier_swings = {
        stamp: {"close": row["close"] + (10 if stamp % 2 else -10)} if stamp < now - 60 else row
        for stamp, row in calm.items()
    }
    recent_swings = {
        stamp: {"close": row["close"] + (20 if stamp % 2 else -20)} if now - 15 <= stamp < now else row
        for stamp, row in calm.items()
    }
    calm_probability = late_trend.up_probability(calm, 450, now + 300, now)
    earlier_probability = late_trend.up_probability(earlier_swings, 450, now + 300, now)
    recent_probability = late_trend.up_probability(recent_swings, 450, now + 300, now)
    assert .50 < recent_probability < earlier_probability < calm_probability == .99


@pytest.mark.parametrize("strategy,cap,bid,ask,allowed", [
    ("late_trend", ".05", ".85", ".90", True), ("late_trend", ".05", ".84", ".90", False),
    ("late_trend", ".02", ".85", ".90", False), ("scalp", ".05", ".84", ".89", True),
])
def test_paper_spread_setting_reaches_strategy_order_check(rig, tmp_path, strategy, cap, bid, ask, allowed):
    engine, _, now = rig
    if strategy == "late_trend":
        now[0] = late_trend_market(engine)["end"] - 290
    else:
        scalp_signal(engine, bid=bid, ask=ask)
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            setting = {"name": strategy, "enabled": True, "spread": cap}
            assert (await client.post("/api/strategy", headers=headers, json=setting)).status_code == 200
            assert (await client.post("/api/strategy", headers=headers, json=setting | {"spread": ".06"})).status_code == 422
            assert engine.spread == D(cap)
            if strategy == "late_trend":
                late_trend_streak(engine, now, offer=ask, spread=str(D(ask) - D(bid)))
            await engine.maintain()
            orders = engine.state("paper")["orders"]
            assert bool(orders) == allowed
            if not allowed:
                assert "spread" in engine.signals["BTC-15", strategy]["status"].lower()

    asyncio.run(workflow())


@pytest.mark.parametrize("minutes,left,direction,offset,expected", [
    (5, 290, 1, 0, None), (5, 90, 1, 0, None), (5, 11, -1, 0, None),
    (15, 421, 1, 0, None), (15, 420, 1, 0, "UP"), (15, 181, -1, 0, "DOWN"), (15, 180, 1, 0, None),
    (15, 240, 1, -40, None), (15, 240, -1, 40, None), (15, 240, 0, 10, None), (15, 240, 1, -31, None),
])
def test_late_trend_requires_the_entry_window_and_alignment(rig, minutes, left, direction, offset, expected):
    engine, _, _ = rig
    market = {**engine.markets["btc-15-test"], "minutes": minutes, "end": START + 60 * minutes}
    now = market["end"] - left
    late_trend_index(engine, now, direction=direction, offset=offset)
    history = engine.reference["BTC"]
    assert strategy_signals(market, history, (), now).get("late_trend") == expected
    assert "late_trend" not in strategy_signals(market, history, (), now + 6)
    del history[now - 24]
    assert "late_trend" not in strategy_signals(market, history, (), now)


def test_late_trend_start_is_saved_and_controls_each_modes_entry(rig, tmp_path):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.preview_fee = "0.01"
        engine.running["late_trend"] = True
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}

            async def timing(mode):
                data = (await client.get(f"/api/state?mode={mode}&key=BTC-15")).json()
                return data["late_trend_stability"]

            assert (await timing("paper"))["opens_after"] == (await timing("live"))["opens_after"] == 480
            assert (await timing("paper"))["max_opens_after"] == 709
            for seconds_left, expected in [(360, ".80"), (300, ".80"), (240, ".775"), (180, ".75")]:
                now[0] = market["end"] - seconds_left
                for mode in ("paper", "live"):
                    assert D((await timing(mode))["min_confidence"]) == D(expected)
            now[0] = market["start"]
            path = "/api/paper-late-trend-start"
            for invalid in (-1, 710, True, 495.5):
                assert (await client.post(path, json={"seconds": invalid}, headers=headers)).status_code == 422
            for valid in (0, 709, 495):
                assert (await client.post(path, json={"seconds": valid}, headers=headers)).status_code == 200
            arm = {
                "markets": ["BTC-15"], "strategies": ["late_trend"], "budget": "2", "tests": [],
                "max_orders": 3, "duration_minutes": 60, "confirmation": "ARM FUNDED AUTOMATION",
            }
            path = "/api/funded-automation/arm"
            assert (await client.post(path, json=arm | {"late_trend_start_after": 710}, headers=headers)).status_code == 422
            response = await client.post(path, json=arm | {"late_trend_start_after": 660}, headers=headers)
            assert response.status_code == 200 and response.json()["late_trend_start_after"] == 660
            assert (await timing("paper"))["opens_after"] == 495
            assert (await timing("live"))["opens_after"] == 660
            response = await client.post(path, json=arm | {"late_trend_start_after": 600}, headers=headers)
            assert response.status_code == 409

            for elapsed in range(480, 671):
                now[0] = market["start"] + elapsed
                late_trend_offer(engine, offer=".88")
                await engine.maintain()
                assert bool(engine.state("paper")["orders"]) == (elapsed >= 505)
                assert bool(engine.state("live")["orders"]) == (elapsed >= 670)
            assert len(sdk.sent) == 1

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.late_trend_start_after("paper") == 495
        assert restored.late_trend_start_after("live") == 660
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("opening", [300, 660])
def test_auto_late_trend_honors_learned_start_for_paper_and_funded(rig, tmp_path, monkeypatch, opening):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    monkeypatch.setattr(stock_sessions, "adjacent_events", lambda _: (None, None))
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.preview_fee = "0.01"
        engine.running["late_trend"] = True
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            path = "/api/paper-late-trend-start"
            assert (await client.post(path, json={}, headers=headers)).status_code == 422
            assert (await client.post(path, json={"automatic": True}, headers=headers)).status_code == 200
            response = await client.post("/api/funded-automation/arm", json={
                "markets": ["BTC-15"], "strategies": ["late_trend"], "budget": "2", "tests": [],
                "max_orders": 3, "duration_minutes": 60, "confirmation": "ARM FUNDED AUTOMATION",
                "late_trend_start_auto": True,
            }, headers=headers)
            assert response.status_code == 200 and response.json()["late_trend_start_after"] == 390

            for mode in ("paper", "live"):
                timing = snapshot(engine, mode, "BTC-15")["late_trend_stability"]
                assert timing["automatic"] and timing["opens_after"] == 390 and timing["manual_opens_after"] == 480

            early = market["start"] + 300
            # Match the feature vector at the first sample and give one candidate a better
            # settlement return. Other assets and outcomes learned later must be excluded.
            late_trend_index(engine, early, offset=100)
            vector = late_trend_timing.context(market, engine.reference["BTC"], early)
            returns = [0.1 if start == opening else 0 for start in late_trend_timing.STARTS]
            opposite = [0.5 if start == 960 - opening else 0 for start in late_trend_timing.STARTS]
            with engine.ledger.conn:
                engine.ledger.conn.executemany("""
                    INSERT INTO late_trend_timing(slug, asset, end, context, opens_after, neighbors, settled_at, returns)
                    VALUES (?,?,?,?,?,?,?,?)
                """, [
                    (f"{prefix}-{i}", asset, market["start"] - i * 900, json.dumps(vector), 390, 30,
                     settled_at, json.dumps(outcomes))
                    for prefix, asset, settled_at, outcomes in (
                        ("past", "BTC", market["start"], returns), ("eth", "ETH", market["start"], opposite),
                        ("future", "BTC", early + 1, opposite),
                    )
                    for i in range(30)
                ])
            for elapsed in range(299, opening + 11):
                now[0] = market["start"] + elapsed
                late_trend_offer(engine, offer=".88")
                await engine.maintain()
                for mode in ("paper", "live"):
                    assert bool(engine.state(mode)["orders"]) == (elapsed == opening + 10)
            assert len(sdk.sent) == 1
            assert next(iter(engine.state("live")["orders"].values()))["decision"]["start_after"] == opening
            for stamp, point in engine.reference["BTC"].items():
                close = point["close"]
                point.update(time=stamp, open=close, high=close, low=close)
            for mode in ("paper", "live"):
                timing = snapshot(engine, mode, "BTC-15")["late_trend_stability"]
                assert timing["opens_after"] == opening and timing["auto_neighbors"] == 30

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.automation is None
        for mode in ("paper", "live"):
            assert restored.late_trend_start_after(mode, market) == opening
    finally:
        restored.ledger.conn.close()


def test_auto_timing_shadow_quotes_are_independent_of_funded_momentum(rig, monkeypatch):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    monkeypatch.setattr(stock_sessions, "adjacent_events", lambda _: (None, None))
    asyncio.run(connect_and_arm_manual(engine))
    asyncio.run(arm_auto(engine, strategies={"late_trend"}, tests={"late_trend_momentum"}))
    now[0] = market["start"] + 310
    # Only the 50/50 timing baseline clears the threshold at this offer.
    late_trend_streak(engine, now, offer=".65")
    assert engine.late_trend_stable_seconds(market, "UP", now[0], starts_after=300, mode="live") == 0
    shadow = engine.ledger.late_trend_timing.observations[market["slug"]]
    assert shadow.quotes[300][0] == "UP"
    assert not sdk.sent and not engine.state("paper")["orders"]


@pytest.mark.parametrize("gapped", [False, True])
def test_auto_timing_records_shadow_quotes_and_settles_them(rig, monkeypatch, gapped):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    monkeypatch.setattr(stock_sessions, "adjacent_events", lambda _: (None, None))
    engine.set_paper_late_trend_start(None, automatic=True)
    model = engine.ledger.late_trend_timing
    for elapsed in range(299, 721):
        now[0] = market["start"] + elapsed
        if gapped and 505 <= elapsed < 530:
            continue
        late_trend_offer(engine, offer=".88" if elapsed < 380 else ".91")
    assert model.selection(market) == (390, 0)
    model.finish(now[0], 180)
    assert not model.due(market["end"] - 1)
    assert model.due(market["end"]) == (set() if gapped else {market["slug"]})
    now[0] = market["end"]
    engine.record("settlement", {"slug": market["slug"], "payout": D(1)})
    quotes, outcomes = engine.ledger.conn.execute(
        "SELECT quotes, returns FROM late_trend_timing WHERE slug=?", (market["slug"],),
    ).fetchone()
    if gapped:
        assert quotes is None and outcomes is None
    else:
        quotes, outcomes = json.loads(quotes), json.loads(outcomes)
        assert all(side == "UP" for side, _ in quotes)
        assert outcomes[0] == pytest.approx(1 - quotes[0][1])
        assert outcomes[0] > outcomes[late_trend_timing.STARTS.index(390)]
    assert not model.due(now[0])
    assert not sdk.sent and not engine.state("paper")["orders"]


def test_late_trend_paper_sizes_from_cash_and_waits_for_settlement(rig):
    engine, sdk, now = rig
    slug = "btc-15-test"
    market = late_trend_market(engine)
    engine.running["late_trend"] = True
    assert engine.paper_late_trend_percent() == 1
    engine.set_paper_late_trend_percent(D("1.25"))
    engine.state("paper")["cash"] = "80"
    now[0] = market["end"] - 290

    async def workflow():
        late_trend_streak(engine, now)
        await engine.maintain()
        [order] = engine.state("paper")["orders"].values()
        assert order["source"] == "late_trend" and order["kind"] == "immediate" and not order.get("post_only")
        assert D(order["qty"]) == estimate_size(D(1), D(".97"), D(".01"))
        assert order["state"] == "filled" and D(order["gross"]) + D(order["fees"]) <= 1
        position = engine.state("paper")["positions"][slug]
        assert position["exits"] == {}

        now[0] = market["end"] - 2
        book(engine, bid=".01", ask=".02")
        await engine.maintain()
        assert engine.state("paper")["positions"][slug] == position
        assert len(engine.state("paper")["orders"]) == 1

        now[0] = market["end"]
        await engine.maintain()
        assert slug in engine.state("paper")["positions"]
        sdk.payout = D(1)
        now[0] += 20
        await engine.maintain()
        [trade] = engine.state("paper")["blotter"]
        assert trade["reason"] == "Settlement" and D(trade["exit"]) == 1
        assert slug not in engine.state("paper")["positions"] and not sdk.sent

    asyncio.run(workflow())


def test_funded_late_trend_dynamic_sizing_uses_capped_budget(rig):
    engine, _, _ = rig
    capped_budget = D(10)
    assert engine.late_trend_sizing(capped_budget, D(".85"), D(".85"), True)["budget"] == 0
    assert engine.late_trend_sizing(capped_budget, D(".90"), D(".85"), True)["budget"] == D("7.50")
    assert engine.late_trend_sizing(capped_budget, D(".95"), D(".85"), True)["budget"] == capped_budget
    assert engine.late_trend_sizing(capped_budget, D(".90"), D(".85"), False)["budget"] == capped_budget


@pytest.mark.parametrize("stage", ["preview", "dispatch"])
@pytest.mark.parametrize("dynamic", [False, True])
def test_funded_late_trend_rechecks_dynamic_budget(rig, monkeypatch, stage, dynamic):
    engine, sdk, now = rig
    now[0] = late_trend_market(engine)["end"] - 240
    confidence = D(".96")
    monkeypatch.setattr(engine, "late_trend_confidence", lambda *_: confidence)
    place = sdk.place

    async def preview(order, *, manual):
        nonlocal confidence
        if stage == "preview":
            confidence = D(".85")
        return "0"

    async def delayed_place(order, *, before_send):
        nonlocal confidence
        confidence = D(".85")
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.preview, sdk.place = preview, delayed_place
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, late_trend_dynamic_sizing=dynamic,
                       late_trend_percent=D(10))
        late_trend_streak(engine, now, offer=".78")
        await engine.maintain()
        orders = engine.state("live")["orders"]
        assert bool(sdk.sent) is not dynamic
        if dynamic and stage == "preview":
            assert not orders and "budget" in engine.funded_signals["BTC-15", "late_trend"]["status"]
        else:
            [order] = orders.values()
            assert D(order["qty"]) == estimate_size(D(3), D(".78"), D(".01"))
            if dynamic:
                assert order["dispatch_block"] == "local_check" and not engine.metrics("live")["reserved"]

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_paper_late_trend_dynamic_sizing_waits_when_below_minimum(rig, tmp_path, monkeypatch, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    market["minimum"] = ".97"
    now[0] = market["end"] - 240
    win_probability = .925
    monkeypatch.setattr(late_trend, "up_probability",
                        lambda *_: win_probability if side == "UP" else round(1 - win_probability, 6))
    engine.running["late_trend"] = True
    app = create_app(tmp_path / "sizing.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"

    async def workflow():
        nonlocal win_probability
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            assert not engine.paper_late_trend_dynamic_sizing()
            response = await client.post("/api/paper-late-trend-dynamic-sizing", headers=headers, json={"enabled": True})
            assert response.status_code == 200
            late_trend_streak(engine, now, side=side, offer=".88")
            await engine.maintain()
            assert not engine.state("paper")["orders"]
            sizing = engine.signals["BTC-15", "late_trend"]["late_trend_sizing"]
            assert sizing["confidence"] == D(".90") and sizing["budget"] == D(".85")
            assert engine.late_trend_decision(market)["reason"] == "Dynamic paper size is below the market minimum"

            win_probability = .985
            now[0] += 1
            late_trend_offer(engine, side=side, offer=".88")
            await engine.maintain()
            await engine.maintain()
            [order] = engine.state("paper")["orders"].values()
            assert order["state"] == "filled" and order["side"] == side
            assert D(order["qty"]) == estimate_size(D(".94"), D(".88"), D(".01"))
            assert order["late_trend_sizing"]["base_budget"] == D(1)
            assert order["late_trend_sizing"]["budget"] == D(".94")

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk)
    try:
        assert restored.paper_late_trend_dynamic_sizing()
        [order] = restored.state("paper")["orders"].values()
        assert D(order["late_trend_sizing"]["confidence"]) == D(".93")
    finally:
        restored.ledger.conn.close()
    assert not sdk.sent


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("seconds_left", [900, 421, 180, 179])
def test_late_trend_quote_and_submission_both_enforce_entry_window(rig, mode, seconds_left):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]

    async def workflow():
        if mode == "live":
            await connect_and_arm_manual(engine)
            await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"})
        now[0] = market["end"] - 290
        late_trend_streak(engine, now)
        # The funded fixture has $75 buying power and a 1% session cap.
        if mode == "live":
            with pytest.raises(TradeError, match="session sizing budget"):
                engine.draft_strategy_entry(mode, slug, "late_trend", "UP", D(1), D(".97"), {})
        order = engine.draft_strategy_entry(mode, slug, "late_trend", "UP", D(".75"), D(".97"), {})

        now[0] = market["end"] - seconds_left
        engine.books.clear()
        fresh_book = late_trend_offer(engine)
        with pytest.raises(TradeError, match="8:00 elapsed until 3:00 remaining"):
            engine.late_trend_quote(market, fresh_book, "UP", D(".02"), confidence=D(".99"))
        with pytest.raises(TradeError, match="8:00 elapsed until 3:00 remaining"):
            await engine.submit(order, approved=True)
        assert not engine.state(mode)["orders"] and not sdk.sent

    asyncio.run(workflow())


def test_retired_five_minute_round_cannot_enter_in_either_mode(rig):
    engine, sdk, _ = rig
    market = engine.markets["btc-15-test"]
    market.update(minutes=5, end=START + 300)
    engine.active = {"BTC-5": market["slug"]}
    engine.running["scalp"] = True
    scalp_signal(engine)

    async def workflow():
        await connect_and_arm_manual(engine)
        for markets in ({"BTC-5"}, {"BTC-5", "BTC-15"}):
            with pytest.raises(TradeError, match="Select funded markets and strategies"):
                await arm_auto(engine, markets=markets, strategies={"late_trend", "snipe"})
        with pytest.raises(TradeError, match="retired for new entries"):
            engine.draft(order_payload(), source="scalp")
        await engine.maintain()
        assert not engine.state("paper")["orders"] and not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("preview_change", [None, "fee", "window", "trend", "probability", "higher_offer", "better_offer",
                                           "lower_market_confidence", "interrupted_confidence"])
def test_funded_late_trend_reads_buying_power_and_rechecks_before_sending(rig, monkeypatch, preview_change):
    engine, sdk, now = rig
    slug = "btc-15-test"
    market = late_trend_market(engine)
    now[0] = market["end"] - 181

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, late_trend_percent=D(2))
        late_trend_streak(engine, now, side="DOWN")

        async def refreshed_balance():
            return AccountBalance(D("56.99"))

        async def venue_preview(order, *, manual=True):
            assert not manual
            assert D(order["qty"]) == estimate_size(D("1.13"), D(".97"), D(".01"))
            if preview_change == "window":
                now[0] += 1
            elif preview_change == "trend":
                late_trend_index(engine, now[0], direction=1, offset=-100)
            elif preview_change == "probability":
                monkeypatch.setattr(late_trend, "up_probability", lambda *_: .04)
            elif preview_change == "higher_offer":
                late_trend_offer(engine, side="DOWN", offer=".98")
            elif preview_change == "better_offer":
                late_trend_offer(engine, side="DOWN", offer=".96")
            elif preview_change == "lower_market_confidence":
                late_trend_offer(engine, side="DOWN", offer=".94")
            elif preview_change == "interrupted_confidence":
                late_trend_offer(engine, side="DOWN", offer=".50")
                late_trend_offer(engine, side="DOWN")
            return "0.01" if preview_change == "fee" else "0.00"

        sdk.balance = refreshed_balance
        sdk.preview = venue_preview
        await engine.maintain()
        if preview_change not in (None, "better_offer"):
            assert not engine.state("live")["orders"] and not sdk.sent
            reason = {
                "fee": "Estimated win chance must exceed 97.88%",
                "window": "8:00 elapsed until 3:00 remaining", "trend": "fresh aligned trend",
                "probability": "must exceed 97.20%", "higher_offer": "offer rose above the checked limit",
                "lower_market_confidence": "must exceed 97.20%", "interrupted_confidence": "10 continuous seconds",
            }
            assert reason[preview_change] in engine.funded_signals["BTC-15", "late_trend"]["status"]
        else:
            [order] = engine.state("live")["orders"].values()
            assert sdk.sent == [order["id"]] and order["side"] == "DOWN"
            assert order["kind"] == "immediate" and order["exits"] == {} and not order.get("post_only")
            assert order["send_by"] == market["end"] - 180
            assert D(order["limit"]) == D(".97")
            fill_price = D(".96") if preview_change == "better_offer" else D(".97")
            sdk.report = ("filled", D(order["qty"]), fill_price, D(".01"))
            await engine.maintain()
            assert engine.state("live")["positions"][slug]["exits"] == {}
            assert not engine.state("paper")["orders"]

    asyncio.run(workflow())


def test_refined_partial_entry_cancels_remainder_before_exit(rig):
    engine, sdk, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        buy = legacy_maker(engine)
        sdk.report = ("partial", D(1), D(".95"), D(0))
        sdk.remote_net = D(1)
        await engine.maintain()
        assert sdk.canceled == [buy["venue_id"]] and buy["cancel_pending"]

        now[0] += 1
        book(engine, bid=".98", ask=".99")
        await engine.maintain()
        assert sdk.canceled == [buy["venue_id"]]
        assert not sdk.sent

        sdk.report = ("canceled", D(1), D(".95"), D(0))
        now[0] += 5
        book(engine, bid=".98", ask=".99")
        await engine.maintain()
        [sale] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        assert D(sale["qty"]) == D(1) and sale["limit"] == "0.98"

    asyncio.run(workflow())


def test_operator_login_protects_terminal_and_revokes_session(rig, tmp_path):
    from terminal.auth import password_hash

    engine, _, _ = rig
    password = "test-only passphrase"
    salt = bytes(16)
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "operator.sqlite", supplied_engine=engine, credentials=credentials)

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            assert (await client.get("/")).headers["location"] == "/login"
            for route in ("/api/state", "/api/session", "/api/stream", "/api/blotter.csv"):
                assert (await client.get(route)).status_code == 401
            form = {"username": "operator", "password": password}
            assert (await client.post("/login", data=form)).status_code == 403
            assert (await client.post("/login", data=form, headers={
                "Origin": "null", "Sec-Fetch-Site": "cross-site",
            })).status_code == 403
            login = await client.post("/login", data=form, headers={
                "Origin": "null", "Sec-Fetch-Site": "same-origin",
            })
            assert login.status_code == 303 and "HttpOnly" in login.headers["set-cookie"]
            assert (await client.get("/api/state")).status_code == 200
            assert (await client.post("/logout", headers={"Origin": origin})).status_code == 303
            assert (await client.get("/api/state")).status_code == 401

    asyncio.run(workflow())


def test_lan_https_keeps_login_host_and_origin_checks(rig, tmp_path):
    from terminal.auth import password_hash

    engine, _, _ = rig
    password = "test-only passphrase"
    salt = bytes(16)
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    origin = "https://192.168.1.42:8787"
    app = create_app(tmp_path / "lan.sqlite", supplied_engine=engine, credentials=credentials,
                     trusted_host="192.168.1.42:8787", trusted_origin=origin)

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            assert (await client.get("/api/session")).status_code == 401
            assert (await client.get("/", headers={"Host": "evil.example"})).status_code == 403
            form = {"username": "operator", "password": password}
            response = await client.post("/login", data=form, headers={"Origin": origin})
            assert response.status_code == 303 and "Secure" in response.headers["set-cookie"]
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": "https://evil.example", "X-Roundline-Token": token}
            assert (await client.post("/api/preview", json={}, headers=headers)).status_code == 403
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/api/state")).status_code == 200

    asyncio.run(workflow())


def test_worker_restart_is_authenticated_and_scheduled_once(rig, tmp_path):
    from terminal.auth import password_hash

    engine, _, _ = rig
    password = "test restart passphrase"
    salt = bytes(16)
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    origin = "http://127.0.0.1:8787"
    requests = []

    class TrackedLock(asyncio.Lock):
        def __init__(self):
            super().__init__()
            self.queued = asyncio.Queue()

        async def acquire(self):
            if self.locked():
                self.queued.put_nowait(None)
            return await super().acquire()

    async def request_restart():
        requests.append(True)

    app = create_app(tmp_path / "restart.sqlite", supplied_engine=engine, credentials=credentials,
                     request_worker_restart=request_restart)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine)
        engine.running["late_trend"] = True
        engine.lock = lock = TrackedLock()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            path = "/api/worker/restart"
            assert (await client.post(path, json={}, headers={"Origin": origin})).status_code == 401
            form = {"username": "operator", "password": password}
            assert (await client.post("/login", data=form, headers={"Origin": origin})).status_code == 303
            session = (await client.get("/api/session")).json()
            assert session["can_restart_worker"] is True
            assert (await client.post(path, json={}, headers={"Origin": origin})).status_code == 403
            headers = {"Origin": origin, "X-Roundline-Token": session["token"]}
            assert (await client.get(path)).status_code == 405
            assert (await client.post(path, json={}, headers=headers | {"Origin": "http://example.invalid"})).status_code == 403
            assert not requests and engine.automation is not None
            async with lock:
                restart = asyncio.create_task(client.post(path, json={}, headers=headers))
                await asyncio.wait_for(lock.queued.get(), timeout=2)
                queued_change = asyncio.create_task(client.post("/api/strategy", json={
                    "name": "late_trend", "enabled": True, "spread": ".02",
                }, headers=headers))
                await asyncio.wait_for(lock.queued.get(), timeout=2)

            for response in (await restart, await client.post(path, json={}, headers=headers)):
                assert response.status_code == 202 and response.json() == {"restarting": True}
            assert (await queued_change).status_code == 503
            assert requests == [True]
            assert engine.automation is None and not engine.live_armed and not any(engine.running.values())
            assert (await client.post("/api/gate", json={"mode": "live", "halt": False}, headers=headers)).status_code == 503

    asyncio.run(workflow())


def slow_position(engine, market, now, side="UP", qty="10"):
    position = {"slug": market["slug"], "key": f'{market["asset"]}-15', "side": side,
                "end": market["end"], "qty": qty, "basis": str(D(qty) * D('.80')),
                "entry_gross": str(D(qty) * D('.80')), "source": "late_trend", "high": "0",
                "exits": {}, "opened_at": now - 30, "late_trend_slow_reversal": True}
    engine.state("paper")["positions"][market["slug"]] = position
    return position


def slow_readings(engine, now, side="UP"):
    price = 59999 if side == "UP" else 60001
    engine.reference["BTC"] = {t: {"close": price} for t in range(now - 9, now + 1)}


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("case", ["valid", "missing", "threshold", "stale_book", "stale_reference", "depth", "disabled"])
def test_slow_reversal_conditions(rig, side, case):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0], side)
    slow_readings(engine, now[0], side)
    if case == "missing":
        del engine.reference["BTC"][now[0] - 5]
    if case == "threshold":
        engine.reference["BTC"][now[0] - 5]["close"] = 60000
    if case == "stale_reference":
        slow_readings(engine, now[0] - 2, side)
    if case == "disabled":
        position.pop("late_trend_slow_reversal")
    bid, ask = (".50", ".52") if side == "UP" else (".48", ".50")
    book(engine, bid=bid, ask=ask, size="8" if case == "depth" else "20",
         stamp=now[0] - 6 if case == "stale_book" else now[0], observed=now[0])
    asyncio.run(engine.manage_position("paper", position))
    rows = engine.state("paper")["blotter"]
    if case == "valid":
        assert len(rows) == 1 and rows[0]["reason"] == "Slow-reversal exit"
        assert D(rows[0]["qty"]) == 10 and D(position["slow_trim_target"]) == 10
        assert D(position["slow_trim_filled"]) == 10
        [order] = engine.state("paper")["orders"].values()
        assert D(order["limit"]) >= D('.20')
    else:
        assert not rows and "slow_trim_target" not in position


def test_paper_slow_reversal_cannot_match_after_signal_deadline(rig, monkeypatch):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = START + 620
    position = slow_position(engine, market, now[0])
    slow_readings(engine, now[0])
    book(engine, bid=".50", ask=".52")
    save = engine.ledger.save

    def delayed_save(mode):
        save(mode)
        if engine.active_orders(mode):
            now[0] += 2

    monkeypatch.setattr(engine.ledger, "save", delayed_save)
    asyncio.run(engine.manage_position("paper", position))
    [order] = engine.state("paper")["orders"].values()
    assert order["state"] == "canceled" and "deadline" in order["message"]
    assert D(position["qty"]) == 10 and not engine.state("paper")["blotter"]


def test_slow_reversal_partial_restart(rig, tmp_path):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    slow_readings(engine, now[0])
    book(engine, bid=".50", ask=".52")
    original_match = engine.paper_match
    def partial(order, **kwargs):
        engine.books[market["slug"]]["bid"] = [(D('.50'), D(2))]
        original_match(order, **kwargs)
    engine.paper_match = partial
    asyncio.run(engine.manage_position("paper", position))
    assert D(position["slow_trim_target"]) == 10 and D(position["slow_trim_filled"]) == 2
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.markets[market["slug"]] = market
        restored.active["BTC-15"] = market["slug"]
        now[0] += 6
        slow_readings(restored, now[0])
        book(restored, bid=".50", ask=".52")
        position = restored.state("paper")["positions"][market["slug"]]
        asyncio.run(restored.manage_position("paper", position))
        assert [D(row["qty"]) for row in restored.state("paper")["blotter"]] == [2, 8]
        assert not restored.state("paper")["positions"]
    finally:
        restored.ledger.conn.close()


def test_synthetic_slow_reversal_replay_comparison(tmp_path):
    from terminal.app import late_trend_metrics, replay_late_trend_arm

    path = tmp_path / "synthetic.ndjson"
    frames = []
    def add(stamp, kind, data):
        frames.append(jsonify({"received": stamp, "kind": kind, "data": data}))
    for number in range(2):
        start = OFF_MARKET_START + number * 3600
        end, slug = start + 900, f"synthetic-{number}"
        add(start, "market", {"slug": slug, "asset": "BTC", "minutes": 15, "start": start,
                              "end": end, "target": "60000", "tick": ".01", "step": ".01", "minimum": ".01"})
        for i in range(200):
            stamp = end - 360 + i
            price = 60200 + .2 * min(i, 71) if i < 72 else max(59999, 60214.2 - (i - 71) * 2.2)
            add(stamp, "reference", {"asset": "BTC", "time": stamp, "close": price})
            bid, ask = (".50", ".52") if i >= 180 else (".94", ".95")
            add(stamp, "book", {"slug": slug, "time": stamp, "open": True, "volume": "0",
                                "bid": [[bid, "20"]], "ask": [[ask, "20"]]})
        add(end, "settlement", {"slug": slug, "payout": number})
    path.write_text("\n".join(frames))
    baseline, payouts = replay_late_trend_arm(path, tmp_path / "base.sqlite", market="BTC-15", rug=True)
    variant, variant_payouts = replay_late_trend_arm(path, tmp_path / "trim.sqlite", market="BTC-15", rug=True, slow=True)
    try:
        def entries(engine):
            return [(o["slug"], o["side"], o["qty"], o["gross"], o["fees"]) for o in engine.state("paper")["orders"].values() if o["action"] == "buy"]
        assert entries(baseline) == entries(variant) and len(entries(baseline)) == 2
        assert payouts == variant_payouts
        rows = variant.state("paper")["blotter"]
        trims = [r for r in rows if r["reason"] == "Slow-reversal exit"]
        assert len(trims) == 2
        recovered = sum(D(o["gross"]) - D(o["fees"]) for o in variant.state("paper")["orders"].values()
                        if o["source"] == "Slow-reversal exit" and payouts[o["slug"]] == 0)
        forgone = sum(D(r["qty"]) for r in trims if payouts[r["slug"]] == 1)
        base = late_trend_metrics(baseline, set(payouts))
        changed = late_trend_metrics(variant, set(payouts))
        print(f"synthetic replay: baseline pnl={base['net_pnl']} drawdown={base['max_realized_drawdown']}; trim pnl={changed['net_pnl']} drawdown={changed['max_realized_drawdown']}; loser proceeds net={recovered}; winner payout forgone={forgone}")
        assert recovered > 0 and forgone > 0
    finally:
        baseline.ledger.conn.close()
        variant.ledger.conn.close()


def test_slow_reversal_rug_wins_when_both_trigger(rig):
    engine, _, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    position["late_trend_rug_test"] = True
    late_trend_reversal(engine, now[0], "UP", swing=10, initial=-10)
    book(engine, bid=".32", ask=".34")
    asyncio.run(engine.manage_position("paper", position))
    assert engine.state("paper")["blotter"][-1]["reason"] == "Rug cash-out"
    assert not engine.state("paper")["positions"]


@pytest.mark.parametrize("qty,minimum,expected", [("5.35", "1", "5.3"), ("1.9", "1", "1.9"), (".9", "1", None)])
def test_slow_reversal_rounding_and_minimum(rig, qty, minimum, expected):
    engine, _, now = rig
    market = late_trend_market(engine)
    market.update(step=".1", minimum=minimum)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0], qty=qty)
    slow_readings(engine, now[0])
    book(engine, bid=".50", ask=".52")
    asyncio.run(engine.manage_position("paper", position))
    rows = engine.state("paper")["blotter"]
    assert (str(D(rows[0]["qty"])) if rows else None) == expected


def test_slow_reversal_eth_and_setting_defaults(rig):
    engine, _, now = rig
    assert engine.paper_slow_reversal() is False
    engine.set_paper_slow_reversal(True)
    market = late_trend_market(engine)
    market["asset"] = "ETH"
    engine.active["ETH-15"] = engine.active.pop("BTC-15")
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0], "DOWN")
    engine.reference["ETH"] = {t: {"close": 60001} for t in range(now[0] - 9, now[0] + 1)}
    book(engine, bid=".48", ask=".50")
    asyncio.run(engine.manage_position("paper", position))
    assert engine.state("paper")["blotter"][-1]["reason"] == "Slow-reversal exit"


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_funded_slow_trim_partial_reconciliation_and_restart(rig, tmp_path, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 290
    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.preview_fee = "0.00"
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"},
                       late_trend_rug_test=False, late_trend_slow_reversal=True)
        assert engine.funded_automation_status()["late_trend_slow_reversal"]
        late_trend_streak(engine, now, side=side)
        await engine.maintain()
        [entry] = engine.state("live")["orders"].values()
        quantity = D(entry["qty"])
        sdk.report = ("filled", quantity, D(entry["limit"]), D('.01'))
        sdk.remote_net = quantity if side == "UP" else -quantity
        cash_out_book(engine, side, ".94")
        await engine.maintain()
        position = engine.state("live")["positions"][slug]
        assert position["late_trend_slow_reversal"]
        await engine.halt("live", True)
        now[0] += 20
        slow_readings(engine, now[0], side)
        bid, ask = (".50", ".52") if side == "UP" else (".48", ".50")
        book(engine, bid=bid, ask=ask)
        await engine.maintain()
        [sale] = [o for o in engine.state("live")["orders"].values() if o["action"] == "sell"]
        target = D(position["slow_trim_target"])
        assert D(sale["qty"]) == target == quantity and D(sale["limit"]) >= D('.20')
        partial = (target / 2).quantize(D('.01'), rounding='ROUND_DOWN')
        sdk.report = ("partial", partial, D('.50'), D('.01'))
        sdk.remote_net = (quantity - partial) * (1 if side == "UP" else -1)
        now[0] += 3
        await engine.maintain()
        assert D(position["slow_trim_filled"]) == partial
        now[0] += 6
        slow_readings(engine, now[0], side)
        book(engine, bid=bid, ask=ask)
        await engine.maintain()
        assert len(sdk.sent) == 2  # A still-active IOC is never duplicated.
        engine.ledger.save("live")
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            restored.markets[slug] = market
            restored.active["BTC-15"] = slug
            sdk.report = ("canceled", partial, D('.50'), D('.01'))
            slow_readings(restored, now[0], side)
            book(restored, bid=bid, ask=ask)
            await restored.maintain()
            sales = [o for o in restored.state("live")["orders"].values() if o["action"] == "sell"]
            assert len(sales) == 2 and D(sales[-1]["qty"]) == target - partial
            sdk.report = ("filled", target - partial, D('.50'), D('.01'))
            now[0] += 3
            await restored.maintain()
            assert slug not in restored.state("live")["positions"]
            assert sum(D(r["qty"]) for r in restored.state("live")["blotter"]) == target
            assert all(r["reason"] == "Slow-reversal exit" for r in restored.state("live")["blotter"])
        finally:
            restored.ledger.conn.close()
    asyncio.run(workflow())


@pytest.mark.parametrize("status,filled", [("expired", "0"), ("canceled", "2")])
def test_funded_slow_exit_one_fast_retry_after_reconciliation(rig, status, filled):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = start = market["end"] - 250
    slow_position(engine, market, start)
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    sdk.remote_net = D(10)
    checks = []

    async def net(slug):
        checks.append(slug)
        return sdk.remote_net

    async def workflow():
        sdk.net = net
        slow_readings(engine, start)
        cash_out_book(engine, "UP", ".50")
        await engine.maintain()
        [first] = engine.active_orders("live")
        now[0] += .5
        sdk.report = (status, D(filled), D(".50"), D(0))
        sdk.remote_net -= D(filled)
        await engine.maintain()
        assert not engine.active_orders("live") and len(sdk.sent) == 1
        now[0] = start + 1
        slow_readings(engine, now[0])
        await engine.maintain()  # Same book.
        cash_out_book(engine, "UP", ".19")
        await engine.maintain()  # Below the existing floor.
        assert checks == [slug]
        now[0] += .25
        cash_out_book(engine, "UP", ".35")
        await engine.maintain()
        [retry] = engine.active_orders("live")
        assert checks == [slug, slug] and retry["slow_retry"]
        assert retry["trigger_book_time"] > first["trigger_book_time"]
        assert D(retry["qty"]) == 10 - D(filled) and D(retry["limit"]) == D(".20")
        assert sdk.sent == [first["id"], retry["id"]]
        sdk.report = ("expired", D(0), D(0), D(0))
        now[0] = start + 3
        slow_readings(engine, now[0])
        cash_out_book(engine, "UP", ".35")
        await engine.maintain()
        assert not engine.active_orders("live") and len(sdk.sent) == 2
        now[0] = start + 7
        slow_readings(engine, now[0])
        cash_out_book(engine, "UP", ".35")
        await engine.maintain()
        assert len(sdk.sent) == 3

    asyncio.run(workflow())


def test_early_slow_exit_retry_requires_fresh_account_match_after_restart(rig, tmp_path):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    slug = market["slug"]
    slow_position(engine, market, now[0])
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][slug] = engine.state("paper")["positions"].pop(slug)
    sdk.remote_net = D(10)
    slow_readings(engine, now[0])
    cash_out_book(engine, "UP", ".45")
    asyncio.run(engine.maintain())
    [order] = engine.active_orders("live")
    engine.apply_order_report(order, order["venue_id"], ("expired", D(0), D(0), D(0)))
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.markets[slug] = market
        restored.active["BTC-15"] = slug
        now[0] += .5
        slow_readings(restored, int(now[0]))
        cash_out_book(restored, "UP", ".40")
        asyncio.run(restored.maintain())
        assert len(sdk.sent) == 1
        now[0] += .5
        sdk.remote_net = D(9)
        slow_readings(restored, int(now[0]))
        cash_out_book(restored, "UP", ".35")
        asyncio.run(restored.maintain())
        assert len(sdk.sent) == 1 and not restored.active_orders("live")
        assert "differ" in restored.state("live")["events"][-1]["message"]
    finally:
        restored.ledger.conn.close()


def test_funded_exit_precedes_slow_settlement_and_journals_target_with_intent(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    live = engine.state("live")
    live["account"] = "account"
    for mode in ("paper", "live"):
        engine.state(mode)["positions"]["old"] = dict(position, slug="old", end=START)
    live["positions"][market["slug"]] = engine.state("paper")["positions"].pop(market["slug"])
    sdk.remote_net = D(10)
    calls = []
    place = sdk.place

    async def settlement(slug):
        calls.append("settlement")
        now[0] += 3

    async def check_intent(order, *, before_send):
        stored = json.loads(engine.ledger.conn.execute("SELECT journal FROM ledger WHERE mode='live'").fetchone()[0])
        assert stored["positions"][market["slug"]]["slow_trim_target"] == order["qty"]
        assert stored["orders"][order["id"]]["state"] == "submitting"
        calls.append("exit")
        return await place(order, before_send=before_send)

    sdk.settlement, sdk.place = settlement, check_intent
    slow_readings(engine, now[0])
    cash_out_book(engine, "UP", ".50")
    asyncio.run(engine.maintain())
    assert calls == ["exit", "settlement", "settlement"] and len(sdk.sent) == 1


def test_funded_slow_trim_unknown_order_blocks_retry(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    engine.state("paper")["positions"].clear()
    engine.state("live")["positions"][market["slug"]] = position
    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.remote_net = D(10)
        sdk.unknown = True
        slow_readings(engine, now[0])
        book(engine, bid=".50", ask=".52")
        await engine.manage_position("live", position)
        [order] = engine.state("live")["orders"].values()
        assert order["state"] == "uncertain"
        now[0] += 10
        slow_readings(engine, now[0])
        book(engine, bid=".50", ask=".52")
        await engine.manage_position("live", position)
        assert len(sdk.sent) == 1 and D(position["slow_trim_filled"]) == 0
    asyncio.run(workflow())


def test_funded_slow_trim_rechecks_after_account_verification(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    engine.state("paper")["positions"].clear()
    engine.state("live")["positions"][market["slug"]] = position
    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.remote_net = D(10)
        slow_readings(engine, now[0])
        book(engine, bid=".50", ask=".52")
        async def shifted_net(slug):
            now[0] += 7
            return D(10)
        sdk.net = shifted_net
        await engine.manage_position("live", position)
        assert not sdk.sent
    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("change", ["reference", "bid", "depth", "rug", "deadline", "valid"])
def test_funded_slow_reversal_rechecks_after_throttle(rig, side, change):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = start = market["end"] - 250
    position = slow_position(engine, market, start, side)
    position["late_trend_rug_test"] = True
    live = engine.state("live")
    live["account"] = "account"
    live["positions"][market["slug"]] = engine.state("paper")["positions"].pop(market["slug"])
    sdk.remote_net = D(10 if side == "UP" else -10)
    place = sdk.place

    async def delayed_place(order, *, before_send):
        now[0] += 2 if change == "deadline" else 1
        slow_readings(engine, now[0], side)
        if change == "reference":
            engine.reference["BTC"][now[0]]["close"] = 60000
        elif change == "rug":
            late_trend_reversal(engine, now[0], side, initial=-10)
        bid = ".71" if change == "bid" else ".50"
        cash_out_book(engine, side, bid, size="9.99" if change == "depth" else "10")
        return await place(order, before_send=before_send)

    sdk.place = delayed_place
    slow_readings(engine, start, side)
    cash_out_book(engine, side, ".50")
    asyncio.run(engine.maintain())
    [sale] = live["orders"].values()
    assert sale["source"] == "Slow-reversal exit"
    assert sdk.sent == ([sale["id"]] if change == "valid" else [])
    assert sale["send_by"] == start + 2 and D(sale["limit"]) == D(".20")
    assert D(position["qty"]) == 10 and D(position["slow_trim_filled"]) == 0
    if change != "valid":
        assert sale["state"] == "rejected" and not engine.active_orders("live")
        assert sale["dispatch_block"] == ("deadline" if change == "deadline" else "local_check")
    if change in {"rug", "deadline"}:
        sdk.place = place
        asyncio.run(engine.maintain())
        [retry] = engine.active_orders("live")
        assert sdk.sent == [retry["id"]] and retry["id"] != sale["id"]
        assert retry["source"] == ("Rug cash-out" if change == "rug" else "Slow-reversal exit")


def test_funded_rug_has_priority_over_slow_trim(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    now[0] = market["end"] - 250
    position = slow_position(engine, market, now[0])
    position["late_trend_rug_test"] = True
    engine.state("paper")["positions"].clear()
    engine.state("live")["positions"][market["slug"]] = position
    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.remote_net = D(10)
        late_trend_reversal(engine, now[0], "UP", swing=10, initial=-10)
        book(engine, bid=".32", ask=".34")
        await engine.manage_position("live", position)
        [order] = engine.state("live")["orders"].values()
        assert order["source"] == "Rug cash-out" and D(order["qty"]) == 10
        assert "slow_trim_target" not in position
    asyncio.run(workflow())


def test_tradevisor_updates_validate_order_and_staleness(rig):
    from pydantic import ValidationError

    from terminal.webhooks import message_adapter

    engine, _, now = rig
    update = {"kind": "tradevisor", "id": "tv-btc-5", "asset": "BTC", "minutes": 15,
              "timestamp": now[0], "symbol": "BINANCE:BTCUSDT", "votes": [1, 1, -1, -1, -1, None],
              "long_score": 35, "short_score": 45, "relative_volume": .95}
    parsed = message_adapter.validate_python(update).model_dump()
    engine.ledger.import_alerts([parsed, {**parsed, "timestamp": now[0] - 300, "long_score": 0}])
    assert engine.ledger.tradevisor("BTC", 15, now[0]) == {**parsed, "stale": False}
    assert engine.ledger.tradevisor("ETH", 15, now[0]) is None
    assert engine.ledger.tradevisor("BTC", 15, now[0] + 1801)["stale"]
    assert not engine.ledger.alerts()
    with pytest.raises(ValidationError):
        message_adapter.validate_python({**update, "votes": [1, 1]})


def volatility_points(asset, latest, shock_at, direction):
    anchor = 60_000 if asset == "BTC" else 2_000
    for stamp in range(min(shock_at, latest) - 150, latest + 1):
        noise = .00001 * (stamp % 2)
        move = direction * (.0013 + .00025 * (stamp - shock_at)) if stamp >= shock_at else 0
        price = anchor * (1 + noise + move)
        yield {"time": stamp, "open": price, "high": price, "low": price, "close": price}


def set_volatility_market(engine, asset, minutes):
    market = engine.markets["btc-15-test"]
    market.update(asset=asset, minutes=minutes, end=START + minutes * 60)
    engine.active = {f"{asset}-{minutes}": market["slug"]}
    return market


@pytest.mark.parametrize(("asset", "minutes", "side"), [
    ("BTC", 5, "UP"), ("BTC", 15, "DOWN"), ("ETH", 5, "DOWN"), ("ETH", 15, "UP"),
])
@pytest.mark.parametrize("enabled", [True, False])
def test_volatility_adverse_spike_applies_to_managed_manual_positions(rig, asset, minutes, side, enabled):
    engine, sdk, now = rig
    market = set_volatility_market(engine, asset, minutes)

    async def workflow():
        if minutes == 5:
            engine.apply_fill({"mode": "paper", "slug": market["slug"], "key": f"{asset}-5", "side": side,
                               "end": market["end"], "action": "buy", "source": "manual", "exits": {},
                               "filled": "0", "gross": "0", "fees": "0"},
                              D(4), D(2), D(".07"))
        else:
            await accept(engine, order_payload(side=side))
        position = engine.state("paper")["positions"][market["slug"]]
        assert not engine.volatility_settings["paper"].enabled and not engine.volatility_settings["live"].enabled
        if enabled:
            engine.set_volatility("paper", volatility.Settings(enabled=True))
        now[0] += 12
        engine.update_reference({asset: volatility_points(asset, now[0] - 1, now[0] - 2, -1 if side == "UP" else 1)})
        book(engine)
        await engine.maintain()
        sells = [o for o in engine.state("paper")["orders"].values() if o["action"] == "sell"]
        assert not sdk.sent
        if enabled:
            [sale] = sells
            assert sale["source"] == volatility.SOURCE and sale["state"] == "filled"
            reading = sale["volatility"]
            assert reading["ratio"] > 3 and reading["adverse_bps"] > 8 and reading["count"] == 2
            assert D(reading["bid"]) == (D(".47") if side == "UP" else D(".50"))
            assert reading["quantity"] == position["qty"] == sale["filled"]
            assert engine.state("paper")["blotter"][-1]["reason"] == volatility.SOURCE
        else:
            assert not sells and engine.volatility_status("paper", position) is None
    asyncio.run(workflow())


@pytest.mark.parametrize("case", ["favorable", "reference stale", "history short", "missing second", "duplicate", "one bad tick", "current candle"])
def test_volatility_requires_fresh_complete_distinct_adverse_observations(rig, case):
    engine, _, now = rig

    async def workflow():
        await accept(engine, order_payload())
        position = engine.state("paper")["positions"]["btc-15-test"]
        engine.set_volatility("paper", volatility.Settings(enabled=True))
        now[0] += 15
        latest = now[0] - (8 if case == "reference stale" else 1)
        shock_at = latest if case == "duplicate" else latest - 1
        points = list(volatility_points("BTC", latest, shock_at, 1 if case == "favorable" else -1))
        if case == "history short":
            points = points[-20:]
        elif case == "missing second":
            del points[-3]
        elif case == "one bad tick":
            points[-1].update(points[-2], time=latest)
        elif case == "current candle":
            points = list(volatility_points("BTC", now[0], latest, -1))
        for _ in range(4):
            engine.update_reference({"BTC": points})
            book(engine)
            await engine.maintain()
        status = engine.volatility_status("paper", position)
        assert status["status"] == "Monitoring" and status["count"] < 2
        if case in {"duplicate", "current candle"}:
            assert status["count"] == 1
        assert not engine.state("paper")["blotter"]
    asyncio.run(workflow())


@pytest.mark.parametrize("competitor", ["rug", "slow", "stop", "working limit", "stale book", "thin book"])
def test_volatility_arbitration_and_executable_depth(rig, competitor):
    engine, _, now = rig
    market = set_volatility_market(engine, "BTC", 15)
    position = slow_position(engine, market, now[0])
    engine.set_volatility("paper", volatility.Settings(enabled=True))
    if competitor == "rug":
        position.update(late_trend_rug_test=True, rug_cashout_at=now[0])
    elif competitor == "stop":
        position["exits"] = {"stop": ".60"}
    elif competitor not in {"slow", "rug"}:
        position.pop("late_trend_slow_reversal")

    async def workflow():
        if competitor == "working limit":
            working = await accept(engine, order_payload(action="sell", kind="limit", limit=".65"))
        now[0] += 12
        points = list(volatility_points("BTC", now[0], now[0] - 3, -1))
        for point in points:
            # Start the entire short window on the losing side so the slow trim also qualifies.
            point.update({field: point[field] - 20 for field in ("open", "high", "low", "close")})
        engine.update_reference({"BTC": points})
        if competitor == "thin book":
            market["minimum"] = "1"
        book(engine, bid=".50", ask=".52", observed=now[0],
             stamp=now[0] - 6 if competitor == "stale book" else now[0],
             size=".50" if competitor == "thin book" else "20")
        assert engine.volatility_reading("paper", position).count == 2
        if competitor == "slow":
            from terminal.engine import late_trend_slow_detected
            assert late_trend_slow_detected(market, position, engine.reference["BTC"], now[0], D(".50"))
        await engine.maintain()
        if competitor in {"rug", "slow", "stop"}:
            [sale] = engine.state("paper")["orders"].values()
            assert sale["source"] == {"rug": "Rug cash-out", "slow": volatility.SOURCE, "stop": "Stop loss"}[competitor]
            assert D(sale["qty"]) == 10 and "slow_trim_target" not in position
        else:
            assert not engine.state("paper")["blotter"]
            status = engine.volatility_status("paper", position)
            assert status["status"] == "Blocked" and status["count"] == 2
            if competitor == "working limit":
                assert working["state"] == "working" and len(engine.state("paper")["orders"]) == 1
    asyncio.run(workflow())


def test_volatility_paper_partial_fill_retries_remaining_on_new_depth(rig):
    engine, _, now = rig

    async def workflow():
        entry = await accept(engine, order_payload())
        engine.set_volatility("paper", volatility.Settings(enabled=True))
        now[0] += 12
        shock_at = now[0] - 2
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
        quote = book(engine, bid=".40", ask=".42", size="1")
        engine.update_book({**quote, "bid": [*quote["bid"], (D(".37"), D(20))]})
        await engine.maintain()
        position = engine.state("paper")["positions"]["btc-15-test"]
        remainder = D(entry["filled"]) - 1
        assert D(position["qty"]) == remainder
        await engine.maintain()
        now[0] += 5
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
        book(engine, bid=".40", ask=".42", size="8", stamp=now[0] - 5, observed=now[0])
        await engine.maintain()
        assert len(engine.state("paper")["orders"]) == 2
        book(engine, bid=".40", ask=".42")
        await engine.maintain()
        first, second = [o for o in engine.state("paper")["orders"].values() if o["action"] == "sell"]
        assert first["state"] == "canceled" and D(first["filled"]) == 1 and D(first["limit"]) == D(".38")
        assert second["state"] == "filled" and D(second["filled"]) == remainder
        assert not engine.state("paper")["positions"]
    asyncio.run(workflow())


@pytest.mark.parametrize("case", ["disabled", "paused", "account mismatch", "quote moves", "reference stale", "reject"])
def test_funded_volatility_respects_account_arming_and_cashout_guards(rig, case):
    engine, sdk, now = rig
    market = set_volatility_market(engine, "BTC", 15)
    position = slow_position(engine, market, now[0])
    position.pop("late_trend_slow_reversal")
    engine.state("paper")["positions"].clear()
    engine.state("live")["positions"][market["slug"]] = position
    sdk.remote_net = D(10)

    async def workflow():
        await connect_and_arm_manual(engine)
        if case != "disabled":
            engine.set_volatility("live", volatility.Settings(enabled=True))
        if case == "paused":
            await engine.halt("live", True)
        elif case == "account mismatch":
            sdk.remote_net = D(9)
        elif case in {"quote moves", "reference stale"}:
            async def changed_net(slug):
                if case == "quote moves":
                    book(engine, bid=".34", ask=".36")
                else:
                    now[0] += 5
                    book(engine, bid=".50", ask=".52")
                return D(10)
            sdk.net = changed_net
        elif case == "reject":
            async def rejected(order, *, before_send):
                before_send()
                sdk.sent.append(order["id"])
                raise VenueError("Order rejected", status=422)
            sdk.place = rejected
        now[0] += 12
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, now[0] - 2, -1)})
        book(engine, bid=".50", ask=".52")
        await engine.maintain()
        if case == "reject":
            [sale] = engine.state("live")["orders"].values()
            assert sale["state"] == "rejected" and len(sdk.sent) == 1
            assert not engine.state("live")["halt"]
        else:
            assert not sdk.sent and not engine.state("live")["orders"]
        status = engine.volatility_status("live", position)
        assert status is None if case == "disabled" else status["status"] == "Blocked"
        assert not engine.state("live")["blotter"] and position["qty"] == "10"
    asyncio.run(workflow())


@pytest.mark.parametrize("stage", ["account", "dispatch"])
def test_funded_volatility_yields_to_rug_trigger(rig, stage):
    engine, sdk, now = rig
    market = set_volatility_market(engine, "BTC", 15)
    position = slow_position(engine, market, now[0])
    position["late_trend_rug_test"] = True
    engine.state("paper")["positions"].clear()
    engine.state("live")["positions"][market["slug"]] = position

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_volatility("live", volatility.Settings(enabled=True))
        now[0] += 12
        shock_at = now[0] - 2
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
        book(engine, bid=".50", ask=".52")

        async def new_reference_during_net_check(slug):
            engine.update_reference({"BTC": volatility_points("BTC", now[0], shock_at, -1)})
            return D(10)

        place = sdk.place

        async def delayed_place(order, *, before_send):
            engine.update_reference({"BTC": volatility_points("BTC", now[0], shock_at, -1)})
            return await place(order, before_send=before_send)

        if stage == "account":
            sdk.net = new_reference_during_net_check
        else:
            sdk.remote_net = D(10)
            sdk.place = delayed_place
        await engine.maintain()
        assert not sdk.sent and position["rug_cashout_at"] == now[0]
        if stage == "account":
            assert engine.volatility_status("live", position)["reason"] == "Rug cash-out has priority"
        else:
            [blocked] = engine.state("live")["orders"].values()
            assert blocked["dispatch_block"] == "local_check" and "has priority" in blocked["message"]
            sdk.place = place
        await engine.maintain()
        [sale] = engine.active_orders("live")
        assert sale["source"] == "Rug cash-out" and len(sdk.sent) == 1 and D(sale["qty"]) == 10
    asyncio.run(workflow())


@pytest.mark.parametrize("unknown", [True, False])
def test_funded_volatility_reconciles_before_selling_the_remainder(rig, tmp_path, unknown):
    engine, sdk, now = rig
    market = set_volatility_market(engine, "BTC", 15)
    position = slow_position(engine, market, now[0])
    position.pop("late_trend_slow_reversal")
    engine.state("paper")["positions"].clear()
    slug = market["slug"]
    engine.state("live")["positions"][slug] = position
    enabled = volatility.Settings(enabled=True)
    sdk.remote_net = D(10)
    sdk.unknown = unknown

    async def workflow():
        await connect_and_arm_manual(engine)
        engine.set_volatility("live", enabled)
        now[0] += 12
        shock_at = now[0] - 2
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
        book(engine, bid=".50", ask=".52")
        await engine.maintain()
        [sale] = engine.state("live")["orders"].values()
        assert sale["state"] == ("uncertain" if unknown else "submitted")
        assert D(sale["qty"]) == 10
        assert engine.volatility_status("live", position)["status"] == "Awaiting reconciliation"
        if unknown:
            assert engine.state("live")["halt"] and not sale.get("venue_id")
            with pytest.raises(TradeError, match="unresolved"):
                await engine.halt("live", False)
        else:
            sdk.report = ("partial", D(4), D(".50"), D(".03"))
            sdk.remote_net = D(6)
        now[0] += 6
        engine.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
        book(engine, bid=".50", ask=".52")
        await engine.maintain()
        assert len(sdk.sent) == 1 and position["qty"] == ("10" if unknown else "6")

        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            assert not restored.volatility_settings["live"].enabled
            restored.active["BTC-15"] = slug
            restored.markets[slug] = market
            restored_position = restored.state("live")["positions"][slug]
            sale = restored.state("live")["orders"][sale["id"]]
            assert restored.volatility_status("live", restored_position)["status"] == "Awaiting reconciliation"
            sdk.report = ("canceled", D(4), D(".50"), D(".03"))
            await restored.reconcile(sale, "mock-order")
            assert sale["state"] == "canceled" and restored_position["qty"] == "6"
            assert len(restored.state("live")["blotter"]) == 1
            sdk.remote_net, sdk.unknown = D(6), False
            sdk.report = ("filled", D(6), D(".50"), D(".04"))
            await connect_and_arm_manual(restored)
            restored.set_volatility("live", enabled)
            now[0] += 2
            restored.update_reference({"BTC": volatility_points("BTC", now[0] - 1, shock_at, -1)})
            book(restored, bid=".50", ask=".52")
            await restored.maintain()
            assert len(sdk.sent) == 2
            remainder_sale = restored.state("live")["orders"][sdk.sent[-1]]
            assert D(remainder_sale["qty"]) == 6
            await restored.reconcile(remainder_sale)
            assert not restored.state("live")["positions"]
            assert sum(D(row["qty"]) for row in restored.state("live")["blotter"]) == 10
        finally:
            restored.ledger.conn.close()
    asyncio.run(workflow())


def test_volatility_settings_endpoint_requires_explicit_funded_authorization(rig, tmp_path):
    engine, _, now = rig
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "isolated.sqlite", supplied_engine=engine)

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            session = (await client.get("/api/session")).json()
            headers = {"Origin": origin, "X-Roundline-Token": session["token"]}
            path = "/api/volatility-cash-out"
            settings = volatility.Settings(enabled=True, short_seconds=6, confirmation=3).model_dump()
            assert (await client.post(path, json={"mode": "paper", "settings": settings})).status_code == 403
            response = await client.post(path, headers=headers, json={"mode": "paper", "settings": settings})
            assert response.status_code == 200 and response.json() == settings
            state = (await client.get("/api/state?mode=paper&key=BTC-15")).json()
            assert state["volatility_settings"] == settings
            invalid = {"mode": "paper", "settings": settings | {"confirmation": 1}}
            assert (await client.post(path, headers=headers, json=invalid)).status_code == 422
            funded = {"mode": "live", "settings": settings}
            assert (await client.post(path, headers=headers, json=funded)).status_code == 409
            funded["authorization"] = "ENABLE FUNDED VOLATILITY CASH-OUT"
            assert (await client.post(path, headers=headers, json=funded)).status_code == 409
            await connect_and_arm_manual(engine)
            assert (await client.post(path, headers=headers, json=funded)).status_code == 200
            assert engine.volatility_settings["live"].enabled
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), engine.venue, clock=lambda: now[0])
        try:
            assert restored.volatility_settings["paper"].model_dump() == settings
            assert not restored.volatility_settings["live"].enabled
        finally:
            restored.ledger.conn.close()
    asyncio.run(workflow())


def test_volatility_paired_synthetic_replay_same_entries_and_costs(tmp_path):
    entry_at, shock_at, end = START + 30, START + 43, START + 900
    markets = {asset: {"slug": f"{asset.lower()}-15-replay", "asset": asset, "minutes": 15,
                       "start": START, "end": end, "target": "60000" if asset == "BTC" else "2000",
                       "tick": ".01", "step": ".01", "minimum": ".01"}
               for asset in ("BTC", "ETH")}
    frames = [{"kind": "book", "received": shock_at + 2, "data": {
        "slug": markets["BTC"]["slug"], "bid": [[".40", "20"]], "ask": [[".42", "20"]],
        "open": True, "time": shock_at + 2, "source": "Synthetic",
    }}]
    for asset, market in markets.items():
        frames.append({"kind": "market", "received": entry_at + 1, "data": market})
        for point in volatility_points(asset, shock_at + 2, shock_at, -1):
            frames.append({"kind": "reference", "received": max(entry_at + 1, point["time"] + 1),
                           "data": {"asset": asset, **point}})
        frames.append({"kind": "settlement", "received": end + 1, "data": {"slug": market["slug"], "payout": 0}})
    path = tmp_path / "paired-volatility.ndjson"
    path.write_text("\n".join(jsonify(frame) for frame in sorted(frames, key=lambda frame: frame["received"])))

    async def replay_arm(enabled):
        now = [entry_at]
        engine = Engine(Ledger(tmp_path / f"{enabled}.sqlite"), feeds.DemoVenue(), demo=True,
                        clock=lambda: now[0], late_trend_journal=False)
        try:
            engine.set_volatility("paper", volatility.Settings(enabled=enabled))
            entries = []
            for asset, market in markets.items():
                slug = market["slug"]
                engine.active[f"{asset}-15"], engine.markets[slug] = slug, market
                book(engine, slug=slug)
                entry = await accept(engine, order_payload(slug=slug))
                entries.append(tuple(entry[field] for field in ("slug", "side", "filled", "gross", "fees")))
            await feeds.replay(path, engine, lambda stamp: now.__setitem__(0, stamp))
            assert not engine.state("paper")["positions"]
            return entries, engine.metrics("paper")["realized"], engine.state("paper")
        finally:
            engine.ledger.conn.close()

    base_entries, base_pnl, base = asyncio.run(replay_arm(False))
    variant_entries, variant_pnl, variant = asyncio.run(replay_arm(True))
    assert variant_entries == base_entries and len(base["blotter"]) == len(variant["blotter"]) == 2
    assert all(row["reason"] == "Settlement" for row in base["blotter"])
    [sale] = [order for order in variant["orders"].values() if order["source"] == volatility.SOURCE]
    assert sale["slug"] == markets["BTC"]["slug"] and sale["state"] == "filled" and sale["volatility"]["bid"] == "0.40"
    assert any("ETH-15 UP · Volatility cash-out · Blocked · Waiting for a fresh" in event["message"]
               for event in variant["events"])
    assert variant_pnl - base_pnl == D(sale["gross"]) - D(sale["fees"])
    print(f"Synthetic paired replay: 2 confirmed signals, 1 executable, realized P&L {base_pnl} → {variant_pnl}, "
          f"change {variant_pnl - base_pnl}")


def test_retired_hourly_position_keeps_its_exit_after_restart(rig, tmp_path, monkeypatch):
    engine, venue, now = rig
    slug = "btc-hourly-test"
    market = {**engine.markets["btc-15-test"], "slug": slug, "minutes": 60, "end": START + 3600}
    discovered = []
    bid, size = [D(".46")], [D(1)]

    async def discover(asset, minutes):
        discovered.append((asset, minutes))
        return market

    async def get_book(requested_slug, *, fresh):
        assert requested_slug == slug and fresh
        return {"slug": slug, "bid": [(bid[0], size[0])], "ask": [(D(".48"), D(20))],
                "open": True, "time": now[0], "source": "REST", "volume": "0"}

    monkeypatch.setattr(venue, "discover", discover, raising=False)
    monkeypatch.setattr(venue, "book", get_book, raising=False)

    engine.apply_fill({"mode": "paper", "slug": slug, "key": "BTC-60", "side": "UP", "end": market["end"],
                       "action": "buy", "source": HOURLY_LATE_TREND, "exits": {},
                       "filled": "0", "gross": "0", "fees": "0"}, D(3), D("2.43"), D(".03"))
    engine.ledger.save("paper")
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), venue, clock=lambda: now[0])

    async def workflow():
        await feeds.retired_books(restored)
        state = snapshot(restored, "paper", "BTC-15")
        assert "BTC-60" not in state["markets"] and state["positions"][0]["exit_bid"] == D(".46")
        await restored.maintain()
        assert not restored.state("paper")["orders"]

        bid[0] = D(".45")
        now[0] += 1
        await feeds.retired_books(restored)
        await restored.maintain()
        [partial] = restored.state("paper")["orders"].values()
        assert partial["source"] == HOURLY_CASH_OUT and D(partial["filled"]) == 1
        assert restored.state("paper")["positions"][slug]["qty"] == "2"

        bid[0], size[0] = D(".44"), D(10)
        now[0] += 1
        await feeds.retired_books(restored)
        await restored.maintain()
        assert not restored.state("paper")["positions"]
        assert all(order["action"] == "sell" for order in restored.state("paper")["orders"].values())
        await feeds.retired_books(restored)
        assert "BTC-60" not in restored.active and discovered == [("BTC", 60)]

    try:
        asyncio.run(workflow())
    finally:
        restored.ledger.conn.close()


def test_retired_manual_buy_limits_are_canceled(rig):
    engine, venue, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        paper = await accept(engine, order_payload(kind="limit", limit=".45"))
        live = await accept(engine, order_payload(mode="live", kind="limit", limit=".45"))
        assert paper["state"] == "working" and live["state"] == "submitted"
        now[0] += 1
        book(engine, bid=".42", ask=".44")
        await engine.maintain()
        assert paper["state"] == "canceled" and D(paper["filled"]) == 0
        assert venue.canceled == [live["venue_id"]] and live["state"] == "working"
        assert not engine.state("paper")["positions"] and not engine.state("live")["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("case", [
    "invalid_history", "excess_pages", "invalid_cursor",
    "sale", "partial", "addition", "duplicate", "missing_page", "wrong_fee", "early", "working",
    "nonflat", "mixed", "bad_credit", "wrong_id", "zero_fill", "wrong_net", "missing_time", "duplicate_resolution", "wrong_basis",
])
def test_automatic_outside_trade_reconciliation(rig, tmp_path, case):
    engine, sdk, now = rig
    state = engine.state("live")
    slug = "btc-15-test"
    down = case in ("addition", "partial", "bad_credit", "duplicate_resolution")
    side = "DOWN" if down else "UP"
    position = {"slug": slug, "key": "BTC-15", "side": side, "qty": "2", "basis": "1.02",
                "entry_gross": "1", "source": "manual", "end": START + 900, "exits": {}}
    state["positions"][slug] = position
    state["orders"]["entry"] = {"slug": slug, "side": side, "action": "buy", "filled": "2",
                                "gross": "1", "fees": ".02", "venue_id": "app", "state": "filled"}
    if case == "wrong_basis":
        position["basis"] = "1.03"
    if case == "zero_fill":
        state["orders"]["other"] = state["orders"]["entry"] | {"venue_id": "other", "filled": "0",
                                                               "state": "canceled"}
    sdk.payout = D(0 if down else 1)
    now[0] = START + 901
    cash = D(state["cash"])

    def trade(key, entry, qty, px, fee, second):
        execution = {"id": "exec-" + key, "lastShares": qty, "lastPx": px,
                     "commissionNotionalCollected": fee,
                     "order": {"id": key, "marketSlug": slug,
                               "side": "ORDER_SIDE_BUY" if entry != down else "ORDER_SIDE_SELL"}}
        if second:
            execution["transactTime"] = utc(START + second)
        return {"trade": {"marketSlug": slug, "state": "TRADE_STATE_NEW", "isAggressor": entry,
                          "aggressorExecution" if entry else "passiveExecution": execution}}

    entry = trade("unknown" if case == "wrong_id" else "app", True, "2", ".5",
                  ".03" if case == "wrong_fee" else ".02", 20)
    addition = case in ("addition", "bad_credit")
    outside = [trade("other", addition, "1" if down else "2", ".2" if down else ".8", ".01",
                     10 if case == "early" else None if case == "missing_time" else 30)]
    if case == "duplicate":
        outside *= 2
    if case == "mixed":
        outside.append(trade("third", True, "1", ".5", ".01", 40))
    resolutions = []
    if down or case == "wrong_net":
        size = 3 if addition else 1
        resolutions.append({"positionResolution": {"marketSlug": slug, "beforePosition": {
            "netPositionDecimal": str(-size), "qtyBoughtDecimal": "0" if addition else "1",
            "qtySoldDecimal": "3" if addition else "2", "bodPositionDecimal": "0",
            "baseCost": ".5", "realized": "0"}, "afterPosition": {
                "netPositionDecimal": "0", "realized": "0" if case == "bad_credit" else str(size - .5)}}})

    resolution_pages = []

    async def request(method, path, *, signed, params):
        assert signed and method == "GET" and path == "/v1/portfolio/activities"
        assert params["marketSlug"] == slug
        if params["types"] == "ACTIVITY_TYPE_POSITION_RESOLUTION":
            resolution_pages.append(params.get("cursor"))
            if case == "invalid_history":
                return {"activities": {}, "eof": True}
            if case == "invalid_cursor":
                return {"activities": [], "eof": True, "nextCursor": False}
            if case == "excess_pages" and len(resolution_pages) <= 5:
                return {"activities": [], "nextCursor": str(len(resolution_pages))}
            return {"activities": resolutions * (2 if case == "duplicate_resolution" else 1), "eof": True}
        if not params.get("cursor"):
            return {"activities": outside, "nextCursor": "next"}
        return {"activities": [entry], "eof": case != "missing_page"}

    venue = object.__new__(Venue)
    venue.request, venue.net, venue.open_ids = request, sdk.net, sdk.open_ids
    sdk.check_resolution, sdk.reconcile_outside = venue.check_resolution, venue.reconcile_outside
    sdk.working = {"working"} if case == "working" else set()
    sdk.remote_net = D(case == "nonflat")
    engine.ledger.save("live")
    asyncio.run(engine.manage_position("live", position))
    restored = Ledger(tmp_path / "engine.sqlite")
    try:
        saved = restored.data["live"]
        if case == "excess_pages":
            assert resolution_pages == [None, "1", "2", "3", "4"]
        if case in ("invalid_history", "invalid_cursor", "excess_pages"):
            assert saved["positions"][slug]["settlement_issue"] == ResolutionCheck.UNAVAILABLE
        if case not in ("sale", "partial", "addition"):
            assert saved["positions"][slug]["settlement_pending"]
            assert not saved["blotter"] and D(saved["cash"]) == cash
            return
        assert not saved["positions"]
        rows = saved["blotter"]
        assert rows[-1]["outside_execution_ids"] == ["exec-other"]
        assert [r["reason"] for r in rows] == {
            "sale": ["External sale"], "partial": ["External sale", "Settlement"],
            "addition": ["Settlement"]}[case]
        proceeds = {"sale": D("1.59"), "partial": D("1.79"), "addition": D(2)}[case]
        assert D(saved["cash"]) == cash + proceeds
        assert sum(D(row["pnl"]) for row in rows) == proceeds - D("1.02")
        assert saved["orders"] == state["orders"] and not sdk.sent
    finally:
        restored.conn.close()


def test_funded_settlement_requires_attributable_account_credit(rig, tmp_path):
    engine, sdk, now = rig
    market = engine.markets["btc-15-test"]
    slug = market["slug"]
    state = engine.state("live")
    position = {"slug": slug, "key": "BTC-15", "side": "DOWN", "qty": "2.5", "basis": "2",
                "entry_gross": "1.96", "source": "manual", "end": market["end"], "exits": {}}
    state["positions"][slug] = position
    state["orders"]["buy"] = {"slug": slug, "side": "DOWN", "action": "buy", "filled": "3",
                              "state": "canceled", "created": START, "source": "manual"}
    state["orders"]["trim"] = {"slug": slug, "side": "DOWN", "action": "sell", "filled": ".5",
                               "state": "uncertain", "created": START + 1, "source": "manual"}
    sdk.payout = D(0)
    now[0] = market["end"] + 1
    before = {"netPositionDecimal": "-2.5", "qtyBoughtDecimal": ".5", "qtySoldDecimal": "3",
              "baseCost": "1.96", "realized": "0"}
    after = {"netPositionDecimal": "0", "realized": "0"}
    activities = []
    pages = []
    fail = False

    async def request(method, path, *, signed, params):
        assert signed and method == "GET" and path == "/v1/portfolio/activities"
        if fail:
            raise VenueError("Account request failed")
        pages.append(params.get("cursor"))
        if not params.get("cursor"):
            return {"activities": [], "nextCursor": "page2"}
        return {"activities": activities, "eof": True}

    venue = object.__new__(Venue)
    venue.request = request
    sdk.check_resolution = venue.check_resolution
    app = create_app(tmp_path / "settlement.sqlite", supplied_engine=engine)

    async def workflow():
        nonlocal fail
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787") as client):
            async def settlement_view():
                response = await client.get("/api/state?mode=live")
                return response.json()["positions"][0]["settlement"]

            async def assert_pending(check):
                now[0] += 121
                await engine.manage_position("live", position)
                assert await settlement_view() == {"status": "Awaiting account reconciliation", "detail": check.value}
                assert position["settlement_pending"] and not state["blotter"]
                assert state["positions"][slug]["basis"] == "2"

            await engine.manage_position("live", position)
            assert not pages
            assert (await settlement_view())["status"] == "Awaiting order reconciliation"
            state["orders"]["trim"]["state"] = "canceled"
            await assert_pending(ResolutionCheck.MISSING)
            assert pages == [None, "page2"]

            activities.append({"positionResolution": {"marketSlug": slug,
                               "beforePosition": before, "afterPosition": after}})
            await assert_pending(ResolutionCheck.CREDIT_MISMATCH)
            before["qtyBoughtDecimal"] = "1.5"
            after["realized"] = ".54"
            await assert_pending(ResolutionCheck.POSITION_MISMATCH)
            dashboard = (await client.get("/api/status/live")).json()
            row = next(row for row in dashboard["rounds"] if row["slug"] == slug)
            assert row["status"] == "Awaiting account reconciliation"
            assert row["detail"].endswith(ResolutionCheck.POSITION_MISMATCH.value)
            restored = Ledger(tmp_path / "engine.sqlite")
            try:
                assert restored.data["live"]["positions"][slug]["settlement_issue"] == ResolutionCheck.POSITION_MISMATCH
            finally:
                restored.conn.close()

            fail = True
            await assert_pending(ResolutionCheck.UNAVAILABLE)
            signer, sdk.signer = sdk.signer, None
            assert (await settlement_view())["detail"] == "Connect the funded account to verify settlement."
            sdk.signer = signer
            before["qtyBoughtDecimal"] = ".5"
            fail = False
            now[0] += 121
            await engine.manage_position("live", position)

    asyncio.run(workflow())
    assert not state["positions"] and len(state["blotter"]) == 1
    assert D(state["blotter"][0]["pnl"]) == D(".5")


@pytest.mark.parametrize("bid,depth,neighbors,enabled,expected", [
    (".80", "20", 12, True, True), (".80", "20", 11, True, False),
    (".80", ".01", 12, True, False), (".48", "20", 12, True, False),
    (".80", "20", 12, False, False),
])
def test_paper_knn_exit(rig, bid, depth, neighbors, enabled, expected):
    from terminal import knn_exit

    engine, venue, now = rig
    engine.set_paper_knn(enabled, D(".01"))
    model = engine.knn
    order = engine.draft(order_payload())
    asyncio.run(engine.submit(order))
    slug = order["slug"]
    market = engine.markets[slug]
    now[0] = START + 841
    boundary = int(now[0]) // 60 * 60
    history = engine.reference["BTC"]
    for t, offset in zip(range(boundary - 301, boundary, 60), [6, 5, 4, 3, 2, 1]):
        history[t] = {"close": 60000 + offset}
    # Unfinished minute must not alter the feature vector.
    history[boundary] = {"close": 61000}
    _, vector = knn_exit.features(history, market, now[0])
    for i in range(neighbors):
        prior = dict(market, slug=f"prior-{i}", start=START-300, end=START)
        model.observe(prior, "UP", START - 60, vector, float(bid), START - 60)
        model.settle(prior["slug"], 0, START + 1)
    book(engine, bid=bid, ask=".90", size=depth)
    position = engine.state("paper")["positions"][slug]
    asyncio.run(engine.manage_position("paper", position))
    if not expected:
        asyncio.run(engine.manage_position("paper", position))
    sells = [o for o in engine.state("paper")["orders"].values() if o["action"] == "sell"]
    assert len(sells) == int(expected)
    if expected:
        assert sells[0]["source"] == knn_exit.SOURCE and sells[0]["state"] == "filled"
    assert not venue.sent


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_hypervisor_paper_entry_scale_stop_reentry_and_round_budget(rig, side):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    state = engine.state("paper")
    state["hypervisor_enabled"] = True
    engine.running["late_trend"] = True
    engine.set_paper_late_trend_percent(D(10))
    engine.set_paper_late_trend_rug_test(False)

    def quotes(at, start, finish):
        for i in range(11):
            now[0] = at - 10 + i
            offer = D(start) + (D(finish) - D(start)) * i / 10
            late_trend_offer(engine, side=side, offer=offer, spread=".01")

    def entries():
        return [o for o in state["orders"].values() if o["action"] == "buy"]

    async def workflow():
        quotes(START + 621, ".80", ".90")
        await engine.maintain()
        [first] = entries()
        assert first["state"] == "filled" and first["hypervisor"]["stage"] == "entry"
        assert D(first["hypervisor"]["budget"]) <= 5
        # A new preference cannot remove an existing position's stop or change its round policy.
        state["late_trend_cap_only"] = True
        await engine.maintain()
        assert len(entries()) == 1
        quotes(START + 643, ".84", ".94")
        await engine.maintain()
        assert [o["hypervisor"]["stage"] for o in entries()] == ["entry", "scale"]
        assert all(o["state"] == "filled" for o in entries())
        now[0] += 1
        late_trend_offer(engine, side=side, offer=".70")
        await engine.maintain()
        assert slug not in state["positions"] and state["blotter"][-1]["reason"] == "Hypervisor stop"
        quotes(START + 660, ".84", ".94")
        await engine.maintain()
        assert len(entries()) == 2
        quotes(START + 695, ".84", ".94")
        await engine.maintain()
        assert [o["hypervisor"]["stage"] for o in entries()] == ["entry", "scale", "re-entry"]
        assert all(o["late_trend_hypervisor"] == "full" for o in entries())
        assert sum(D(o["gross"]) + D(o["fees"]) for o in entries()) <= D(first["hypervisor"]["round_budget"])
        now[0] += 1
        late_trend_offer(engine, side=side, offer=".70")
        await engine.maintain()
        assert slug not in state["positions"]
        assert not sdk.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("managed", [False, True])
def test_paper_cap_only_respects_hypervisor_switch_and_does_not_top_up_partial_fill(rig, managed):
    engine, sdk, now = rig
    state = engine.state("paper")
    state.update(hypervisor_enabled=managed, late_trend_cap_only=True, late_trend_percent="10")
    engine.running["late_trend"] = True
    now[0] = START + 620
    late_trend_streak(engine, now, offer=".83")
    book(engine, bid=".82", ask=".83", size=".25")
    asyncio.run(engine.maintain())
    [order] = state["orders"].values()
    assert order["late_trend_hypervisor"] == ("cap_only" if managed else "off")
    assert ("hypervisor" in order) == managed
    assert order["state"] == "canceled" and D(order["filled"]) == D(".25") < D(order["qty"])
    for elapsed in range(630, 641):
        now[0] = START + elapsed
        late_trend_offer(engine, offer=D(".85") + (elapsed - 630) * D(".005"))
    asyncio.run(engine.maintain())
    assert len(state["orders"]) == 1 and not sdk.sent


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("exit_reason", ["99¢ cash-out", "Slow-reversal exit"])
def test_late_trend_cap_only_keeps_entry_checks_and_strategy_exits_across_restart(rig, tmp_path, side, exit_reason):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    state = engine.state("paper")
    state.update(hypervisor_enabled=True, late_trend_cap_only=True, late_trend_slow_reversal=True)
    engine.set_paper_late_trend_percent(D(10))
    engine.running["late_trend"] = True

    def quotes(worker, at, start, finish):
        for i in range(11):
            now[0] = at - 10 + i
            late_trend_offer(worker, side=side, offer=D(start) + (D(finish) - D(start)) * i / 10)

    quotes(engine, START + 610, ".90", ".80")
    asyncio.run(engine.maintain())
    assert not state["orders"]
    assert "opposes entry" in engine.signals["BTC-15", "late_trend"]["status"]
    quotes(engine, START + 621, ".80", ".90")
    asyncio.run(engine.maintain())
    [buy] = state["orders"].values()
    assert buy["late_trend_hypervisor"] == "cap_only" and buy["state"] == "filled"
    assert D(buy["hypervisor"]["budget"]) <= 5 < D(buy["hypervisor"]["round_budget"])
    state["late_trend_cap_only"] = False
    engine.ledger.save("paper")

    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        restored.markets[slug] = market
        restored.active["BTC-15"] = slug
        restored.running["late_trend"] = True
        state = restored.state("paper")
        quotes(restored, START + 643, ".84", ".94")
        asyncio.run(restored.maintain())
        now[0] += 1
        late_trend_offer(restored, side=side, offer=".70")
        asyncio.run(restored.maintain())
        assert len(state["orders"]) == 1 and state["positions"][slug]["qty"] == buy["filled"]
        now[0] += 1
        if exit_reason == "99¢ cash-out":
            cash_out_book(restored, side, ".99")
        else:
            slow_readings(restored, now[0], side)
            cash_out_book(restored, side, ".50")
        asyncio.run(restored.maintain())
        assert not state["positions"] and state["blotter"][-1]["reason"] == exit_reason
        quotes(restored, START + 695, ".84", ".94")
        asyncio.run(restored.maintain())
        assert len(state["orders"]) == 2 and not sdk.sent
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("move", [None, "preview", "dispatch"])
@pytest.mark.parametrize("reference", [None, D(12)])
def test_funded_session_hypervisor_caps_and_rechecks(rig, monkeypatch, move, reference):
    engine, sdk, now = rig
    late_trend_market(engine)
    now[0] = START + 621
    sdk.preview_fee = "0"
    original = sdk.preview
    place = sdk.place

    def opposing_velocity():
        # Still inside the Late Trend quote band, but contract velocity now opposes the order.
        now[0] += 1
        late_trend_offer(engine, offer=".86")

    async def preview(order, *, manual=True):
        result = await original(order, manual=manual)
        if move == "preview":
            opposing_velocity()
        return result

    async def delayed_place(order, *, before_send):
        if move == "dispatch":
            opposing_velocity()
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, markets={"BTC-15"}, strategies={"late_trend"}, hypervisor_cap=True, late_trend_percent=D(10),
                       hypervisor_reference_balance=reference)
        monkeypatch.setattr(sdk, "preview", preview)
        sdk.place = delayed_place
        late_trend_streak(engine, now, offer=".88")
        late_trend_offer(engine, offer=".90")
        await engine.maintain()
        assert len(sdk.previews) == 1
        if move == "preview":
            assert not sdk.sent and not engine.state("live")["orders"]
            assert "opposes entry" in engine.funded_signals["BTC-15", "late_trend"]["status"]
        elif move == "dispatch":
            [order] = engine.state("live")["orders"].values()
            assert not sdk.sent and order["state"] == "rejected"
            assert "opposes entry" in order["message"] and not engine.metrics("live")["reserved"]
        else:
            [placed] = engine.state("live")["orders"].values()
            assert sdk.sent == [placed["id"]]
            plan = placed["hypervisor"]
            assert plan["reference_balance"] == (str(reference) if reference is not None else None)
            expected = D("1.12") if reference is None else D(3)
            assert reserve(D(placed["qty"]), D(placed["limit"])) <= D(plan["budget"]) == expected
            assert placed["automation_id"] == engine.automation.id

    asyncio.run(workflow())


@pytest.mark.parametrize(("strategy", "expected"), [("scalp", D(7)), ("late_trend", D(10))])
def test_paper_hypervisor_reference_is_saved_and_sizes_each_strategy(rig, monkeypatch, strategy, expected):
    engine, _, _ = rig
    market = late_trend_market(engine)
    monkeypatch.setattr(engine, "hypervisor_sample", lambda _: {
        "issue": None, "seconds_elapsed": 100, "seconds_left": 200, "spread": .01,
        "distance_bps": 4, "index_bps_s": .15, "contract_cents_s": .2, "quadrant": 2, "session": "Core hours",
    })
    original_metrics = engine.metrics("paper")
    monkeypatch.setattr(engine, "metrics", lambda _, **kwargs: {**original_metrics, "available": D(7)})

    def budget():
        return D(engine.hypervisor_plan(market, strategy, "UP", D(10), D(".50"))["budget"])

    assert budget() == 5
    engine.set_paper_hypervisor_reference_balance(D(50))
    journal = engine.ledger.conn.execute("SELECT journal FROM ledger WHERE mode = 'paper'").fetchone()[0]
    assert json.loads(journal)["hypervisor_reference_balance"] == "50"
    assert budget() == expected
    engine.set_paper_hypervisor_reference_balance(D(8))
    assert budget() == 4
    engine.set_paper_hypervisor_reference_balance(None)
    assert budget() == 5


# Manual desk uses the existing preview/confirm lifecycle; no test connects to a venue.
def manual_payload(**overrides):
    return {"mode": "paper", "slug": "btc-15-test", "side": "UP", "action": "buy",
            "kind": "immediate", "amount": "2", **overrides}


async def manual_accept(engine, **overrides):
    preview = await engine.manual_preview(manual_payload(**overrides))
    return await engine.confirm(preview["token"])


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("amount", ["2", "5", "10"])
def test_manual_desk_presets_and_dollar_sells(rig, side, amount):
    engine, venue, now = rig

    async def workflow():
        snipe_book(engine, side, bid=".47", ask=".50", size="100")
        buy = await manual_accept(engine, side=side, amount=amount)
        assert buy["source"] == "manual_desk" and buy["state"] == "filled"
        assert D(buy["gross"]) + D(buy["fees"]) <= D(amount)
        held = D(buy["filled"])
        now[0] += 1
        snipe_book(engine, side, bid=".60", ask=".63", size="100")
        sell = await manual_accept(engine, side=side, action="sell", amount="2")
        assert D(sell["filled"]) == min(held, D("3.33"))
        assert D(sell["gross"]) <= 2
        assert not venue.sent

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
@pytest.mark.parametrize("target", ["0.80", "0.85", "0.90", "0.95", "0.99"])
def test_manual_desk_cashout_targets(rig, side, target):
    engine, _, now = rig

    async def workflow():
        snipe_book(engine, side, bid=".47", ask=".50")
        buy = await manual_accept(engine, side=side, cashout=target, rug_guard=True)
        position = engine.state("paper")["positions"][buy["slug"]]
        await engine.halt("paper", True)
        now[0] += 1
        snipe_book(engine, side, bid=str(D(target) - D(".01")), ask=target)
        await engine.manage_position("paper", position)
        assert len(engine.state("paper")["orders"]) == 1
        now[0] += 1
        snipe_book(engine, side, bid=target, ask=str(min(D(".999"), D(target) + D(".01"))))
        await engine.manage_position("paper", position)
        exit_order = list(engine.state("paper")["orders"].values())[-1]
        assert exit_order["source"] == "Take profit" and exit_order["state"] == "filled"
        assert D(exit_order["limit"]) == D(target)
        assert D(exit_order["gross"]) / D(exit_order["filled"]) >= D(target)
        assert not engine.state("paper")["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_manual_desk_95_99_limit_partial_fill_restart_and_exit(rig, tmp_path, side):
    engine, venue, now = rig

    async def workflow():
        snipe_book(engine, side, bid=".96", ask=".97")
        buy = await manual_accept(engine, side=side, kind="limit", limit=".95", cashout="0.99", rug_guard=True)
        assert buy["state"] == "working" and D(buy["filled"]) == 0
        now[0] += 1
        snipe_book(engine, side, bid=".93", ask=".94", size="1")
        engine.paper_match(buy)
        assert buy["state"] == "partial" and D(buy["filled"]) == 1
        position = engine.state("paper")["positions"][buy["slug"]]
        assert position["exits"] == {"take": "0.99", "stop": "0.20"}
        now[0] += 1
        snipe_book(engine, side, bid=".93", ask=".94", size="100")
        engine.paper_match(buy)
        assert buy["state"] == "filled"
        path = tmp_path / "restored-manual.sqlite"
        backup = Ledger(path)
        engine.ledger.conn.backup(backup.conn)
        backup.conn.close()
        restored = Engine(Ledger(path), venue, clock=lambda: now[0])
        try:
            restored.markets.update(engine.markets)
            restored.active.update(engine.active)
            held = restored.state("paper")["positions"][buy["slug"]]
            assert held["exits"] == position["exits"] and held["source"] == "manual_desk"
            now[0] += 1
            snipe_book(restored, side, bid=".98", ask=".99")
            await restored.manage_position("paper", held)
            assert len(restored.state("paper")["orders"]) == 1
            now[0] += 1
            snipe_book(restored, side, bid=".99", ask=".999")
            await restored.manage_position("paper", held)
            row = restored.state("paper")["blotter"][-1]
            assert row["source"] == "manual_desk" and D(row["pnl"]) > 0
            assert not restored.state("paper")["positions"]
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


@pytest.mark.parametrize("side", ["UP", "DOWN"])
def test_manual_desk_rug_cancels_limit_then_exits_partial_depth(rig, side):
    engine, _, now = rig

    async def workflow():
        snipe_book(engine, side, bid=".47", ask=".50")
        buy = await manual_accept(engine, side=side, rug_guard=True)
        position = engine.state("paper")["positions"][buy["slug"]]
        resting = await manual_accept(engine, side=side, action="sell", kind="limit", limit=".99")
        assert resting["state"] == "working"
        now[0] += 1
        snipe_book(engine, side, bid=".21", ask=".23")
        await engine.manage_position("paper", position)
        assert resting["state"] == "working"
        now[0] += 1
        snipe_book(engine, side, bid=".20", ask=".22", size="1")
        await engine.manage_position("paper", position)
        assert resting["state"] == "canceled"
        now[0] += 5
        snipe_book(engine, side, bid=".19", ask=".21", size="1")
        await engine.manage_position("paper", position)
        stop = list(engine.state("paper")["orders"].values())[-1]
        assert stop["source"] == "Stop loss" and D(stop["filled"]) == 1
        assert stop["state"] == "canceled"  # IOC remainder; no overselling.
        remaining = D(position["qty"])
        now[0] += 5
        snipe_book(engine, side, bid=".18", ask=".20", size="100")
        await engine.manage_position("paper", position)
        final = list(engine.state("paper")["orders"].values())[-1]
        assert D(final["filled"]) == remaining
        assert not engine.state("paper")["positions"]

    asyncio.run(workflow())


def test_manual_desk_exits_off_and_stale_quote(rig):
    engine, _, now = rig

    async def workflow():
        buy = await manual_accept(engine)
        position = engine.state("paper")["positions"][buy["slug"]]
        for bid, ask in [(".99", ".999"), (".19", ".21")]:
            now[0] += 1
            book(engine, bid=bid, ask=ask)
            await engine.manage_position("paper", position)
            assert len(engine.state("paper")["orders"]) == 1
        position["exits"] = {"stop": ".20"}
        now[0] += 6
        await engine.manage_position("paper", position)
        assert len(engine.state("paper")["orders"]) == 1
        with pytest.raises(TradeError, match="fresh"):
            await engine.manual_preview(manual_payload(action="sell"))

    asyncio.run(workflow())


@pytest.mark.parametrize("excess", [D(0), D(".0001")])
def test_manual_desk_rechecks_exact_reserve_after_preview(rig, excess):
    engine, venue, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        preview = await engine.manual_preview(manual_payload(mode="live", kind="limit", limit=".45"))
        loss = D(10) - preview["max_cost"] + excess
        engine.state("live")["blotter"].append({"time": now[0], "pnl": str(-loss)})
        if excess:
            with pytest.raises(TradeError, match="remaining daily risk budget"):
                await engine.confirm(preview["token"])
            assert not venue.sent and not engine.state("live")["orders"]
        else:
            order = await engine.confirm(preview["token"])
            assert venue.sent == [order["id"]]
            assert engine.metrics("live")["daily_risk_committed"] == 10
            await engine.cancel_paused_funded_entries()
            assert not venue.canceled

    asyncio.run(workflow())


@pytest.mark.parametrize("limit", ["daily", "per_buy", "rolling"])
def test_paper_partial_buy_rechecks_full_commitment_before_next_fill(rig, limit):
    engine, _, now = rig

    async def workflow():
        order = await manual_accept(engine, kind="limit", limit=".45")
        engine.set_daily_loss_limit("paper", D(2))
        now[0] += 1
        book(engine, bid=".42", ask=".44", size="1")
        engine.paper_match(order)
        assert order["state"] == "partial"
        totals = engine.metrics("paper")
        assert totals["reserved"] < D("1.75") < totals["daily_risk_committed"] <= 2
        if limit == "daily":
            engine.set_daily_loss_limit("paper", D("1.75"))
        elif limit == "rolling":
            engine.set_daily_loss_limit("paper", D(2), rolling={"24h": D("1.75")})
        else:
            engine.set_trade_limits("paper", D("1.75"))
        now[0] += 1
        book(engine, bid=".42", ask=".44")
        engine.paper_match(order)
        assert order["state"] == "canceled" and D(order["filled"]) == 1
        assert engine.metrics("paper")["reserved"] == 0
        assert engine.metrics("paper")["exposure"] == D(".45")

    asyncio.run(workflow())


@pytest.mark.parametrize("limit", ["daily", "per_buy", "allocation", "exposure_limit", "rolling"])
def test_funded_resting_buy_keeps_reserve_until_limit_cancellation_confirmed(rig, limit):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        order = await manual_accept(engine, mode="live", kind="limit", limit=".45")
        reserved = engine.metrics("live")["reserved"]
        assert D("1.90") < reserved <= 2
        engine.set_daily_loss_limit("live", D(2))
        await engine.cancel_paused_funded_entries()
        assert not sdk.canceled
        if limit == "daily":
            engine.set_daily_loss_limit("live", D("1.90"))
        elif limit == "rolling":
            engine.set_daily_loss_limit("live", D(2), rolling={"72h": D("1.90")})
        else:
            engine.set_trade_limits("live", **({"per_buy": D(2)} | {limit: D("1.90")}))
        await engine.cancel_paused_funded_entries()
        await engine.cancel_paused_funded_entries()
        assert sdk.canceled == [order["venue_id"]] and order["cancel_pending"]
        assert engine.metrics("live")["reserved"] == reserved
        sdk.report = ("canceled", D(0), D(0), D(0))
        await engine.reconcile(order)
        assert not engine.metrics("live")["reserved"]

    asyncio.run(workflow())


def test_manual_desk_funded_approval_reconciliation_and_retirement(rig):
    engine, venue, now = rig

    async def workflow():
        with pytest.raises(TradeError, match="Connect"):
            await engine.manual_preview(manual_payload(mode="live"))
        await connect_and_arm_manual(engine)
        preview = await engine.manual_preview(manual_payload(mode="live", kind="limit", limit=".45"))
        assert not venue.sent and venue.previews[-1][1] is True
        order = await engine.confirm(preview["token"])
        assert len(venue.sent) == 1 and order["source"] == "manual_desk"
        with pytest.raises(TradeError, match="already used"):
            await engine.confirm(preview["token"])
        await engine.cancel_paused_funded_entries()
        assert not venue.canceled  # New manual desk limits are not legacy retired entries.
        order["state"] = "uncertain"
        with pytest.raises(TradeError, match="Reconcile"):
            await engine.manual_preview(manual_payload(mode="live"))
        assert len(venue.sent) == 1

    asyncio.run(workflow())


def test_manual_desk_limits_guards_and_expiry(rig):
    engine, _, now = rig

    async def workflow():
        engine.state("paper")["halt"] = True
        with pytest.raises(TradeError, match="paused"):
            await engine.manual_preview(manual_payload())
        engine.state("paper")["halt"] = False
        engine.set_trade_limits("paper", D(5))
        with pytest.raises(TradeError, match="budget"):
            await engine.manual_preview(manual_payload(amount="10"))
        preview = await engine.manual_preview(manual_payload())
        now[0] += 13
        book(engine)
        with pytest.raises(TradeError, match="expired"):
            await engine.confirm(preview["token"])
        resting = await manual_accept(engine, kind="limit", limit=".45")
        with pytest.raises(TradeError, match="working order"):
            await engine.manual_preview(manual_payload())
        now[0] = resting["expiry"]
        book(engine)
        engine.paper_match(resting)
        assert resting["state"] == "expired" and not engine.state("paper")["positions"]

    asyncio.run(workflow())


def test_manual_desk_api_validation_csrf_and_rule_updates(rig, tmp_path):
    engine, _, _ = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            path = "/api/manual/preview"
            assert (await client.post(path, json=manual_payload())).status_code == 403
            headers = {"Origin": base, "X-Roundline-Token": (await client.get("/api/session")).json()["token"]}
            for invalid in [{"amount": "3"}, {"cashout": "0.88"}, {"kind": "limit"},
                            {"limit": ".95"}, {"rug_guard": "true"}, {"action": "sell", "rug_guard": True},
                            {"kind": "limit", "limit": "NaN"}, {"source": "scalp"}]:
                response = await client.post(path, headers=headers, json=manual_payload(**invalid))
                assert response.status_code == 422
            assert not engine.state("paper")["orders"]
            response = await client.post(path, headers=headers, json=manual_payload(cashout="0.85", rug_guard=True))
            assert response.status_code == 200
            confirmed = await client.post("/api/confirm", headers=headers, json={"token": response.json()["token"]})
            assert confirmed.status_code == 200 and confirmed.json()["state"] == "filled"
            exits = await client.post("/api/exits", headers=headers,
                                     json={"mode": "paper", "slug": "btc-15-test", "exits": {"take": None, "stop": None}})
            assert exits.status_code == 200
            assert engine.state("paper")["positions"]["btc-15-test"]["exits"] == {}

    asyncio.run(workflow())


@pytest.mark.parametrize("stage", ["account", "dispatch"])
@pytest.mark.parametrize("trigger,bid,changed_bid", [("Take profit", ".95", ".94"), ("Stop loss", ".20", ".21")])
def test_manual_desk_funded_exit_rechecks_trigger(rig, trigger, bid, changed_bid, stage):
    engine, venue, now = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        buy = await manual_accept(engine, mode="live", cashout="0.95", rug_guard=True)
        quantity = D(buy["qty"])
        engine.apply_order_report(buy, buy["venue_id"], ("filled", quantity, D(".50"), D(".03")))
        position = engine.state("live")["positions"][buy["slug"]]
        venue.remote_net = quantity
        now[0] += 1
        book(engine, bid=bid, ask=str(D(bid) + D(".01")))

        async def drifting_net(slug):
            book(engine, bid=changed_bid, ask=str(D(changed_bid) + D(".01")))
            return quantity

        place = venue.place

        async def delayed_place(order, *, before_send):
            book(engine, bid=changed_bid, ask=str(D(changed_bid) + D(".01")))
            return await place(order, before_send=before_send)

        if stage == "account":
            venue.net = drifting_net
        else:
            venue.place = delayed_place
        await engine.manage_position("live", position)
        assert len(venue.sent) == 1
        if stage == "account":
            assert len(engine.state("live")["orders"]) == 1
            assert "Manual exit trigger changed" in engine.state("live")["events"][-1]["message"]
        else:
            _, blocked = engine.state("live")["orders"].values()
            assert blocked["source"] == trigger and blocked["dispatch_block"] == "local_check"
            assert "Manual exit trigger changed" in blocked["message"]

    asyncio.run(workflow())


def test_manual_desk_excludes_strategy_exit_models_and_other_holdings(rig, monkeypatch):
    engine, _, now = rig

    def unexpected(*args):
        pytest.fail("A strategy exit model evaluated a manual-desk holding")

    async def workflow():
        buy = await manual_accept(engine)
        position = engine.state("paper")["positions"][buy["slug"]]
        engine.paper_knn_enabled = True
        engine.volatility_settings["paper"] = volatility.Settings(enabled=True)
        monkeypatch.setattr(engine, "knn_exit_limit", unexpected)
        monkeypatch.setattr(engine, "volatility_reading", unexpected)
        now[0] += 1
        book(engine)
        await engine.manage_position("paper", position)
        assert engine.volatility_status("paper", position) is None
        assert len(engine.state("paper")["orders"]) == 1
        with pytest.raises(TradeError, match="holding"):
            await engine.manual_preview(manual_payload(action="sell", side="DOWN"))
        position["source"] = "scalp"
        with pytest.raises(TradeError, match="manual-desk holding"):
            await engine.manual_preview(manual_payload(action="sell"))
        with pytest.raises(TradeError, match="Close the current position"):
            await engine.manual_preview(manual_payload())

    asyncio.run(workflow())


@pytest.mark.parametrize("instant,expected", [
    ("2026-12-15T00:00:00-05:00", "snipe"),
    ("2026-12-15T08:14:59-05:00", "snipe"),
    ("2026-12-15T08:15:00-05:00", "late_trend"),
    ("2026-07-15T16:29:59-04:00", "late_trend"),
    ("2026-07-15T16:30:00-04:00", "snipe"),
    ("2026-11-01T01:30:00-04:00", "snipe"),
    ("2026-11-01T01:30:00-05:00", "snipe"),
])
def test_daily_schedule(instant, expected):
    schedule = {"snipe": "16:30", "late_trend": "08:15"}
    assert scheduled_strategy(schedule, datetime.fromisoformat(instant).timestamp()) == expected


def test_schedule_validation():
    for value in ("24:00", "08:60", "08:15", "1:05"):
        with pytest.raises(TradeError):
            validate_schedule({"snipe": value, "late_trend": "08:15"})
    with pytest.raises(TradeError):
        validate_schedule({"snipe": "16:30", "late_trend": "08:15"}, {"snipe"})


def test_paper_schedule_gates_enabled_snipe(rig):
    engine, sdk, now = rig
    state = engine.state("paper")
    state["schedule"] = {"late_trend": "00:05", "snipe": "00:09"}
    engine.set_paper_strategy("snipe", True)

    async def workflow():
        for second in range(230, 241):
            now[0] = START + second
            snipe_book(engine)
            await engine.maintain()
            assert bool(state["orders"]) == (second == 240)

    asyncio.run(workflow())


@pytest.mark.parametrize("instant,percent", [
    ("2026-12-18T20:59:59-05:00", 100), ("2026-12-18T21:00:00-05:00", 50),
    ("2026-12-19T00:00:00-05:00", 50), ("2026-12-19T08:59:59-05:00", 50),
    ("2026-12-19T09:00:00-05:00", 100), ("2026-07-01T01:00:00Z", 50),
    ("2026-11-01T01:30:00-04:00", 50), ("2026-11-01T01:30:00-05:00", 50),
    ("2026-03-08T03:00:00-04:00", 50),
])
def test_off_hours_use_new_york_wall_time(instant, percent):
    now = datetime.fromisoformat(instant).timestamp()
    assert OffHours().percent_at(now) == 100
    assert OffHours(enabled=True).percent_at(now) == percent


def test_off_hours_daytime_custom_budget_rounds_down():
    hours = OffHours(enabled=True, start="10:05", end="13:20", percent="33.33")
    start = datetime.fromisoformat("2026-12-19T10:05:00-05:00").timestamp()
    assert hours.budget(D("3.00"), start - 1) == D(3)
    assert hours.budget(D("3.00"), start) == D(".99")
    assert hours.budget(D("3.00"), start + 195 * 60) == D(3)


@pytest.mark.parametrize("strategy", ["scalp", "range_scalp"])
def test_new_funded_maker_entries_rejected_and_legacy_schedule_requires_review(rig, tmp_path, strategy):
    engine, sdk, now = rig
    preset = {"late_trend": "08:15", "snipe": "16:30", strategy: "22:00"}
    engine.state("live")["schedule_preset"] = preset
    engine.ledger.save("live")
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "funded.sqlite", supplied_engine=engine)

    async def workflow():
        await connect_and_arm_manual(engine)
        with pytest.raises(TradeError, match="Select funded markets and strategies"):
            await arm_auto(engine, strategies={strategy})
        with pytest.raises(TradeError, match="retired"):
            engine.draft(order_payload(mode="live"), source=strategy)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            headers = {"Origin": origin, "X-Roundline-Token": (await client.get("/api/session")).json()["token"]}
            payload = {"markets": ["BTC-15"], "strategies": [strategy, "late_trend"], "max_orders": None,
                       "duration_minutes": None, "confirmation": "ARM FUNDED AUTOMATION"}
            path = "/api/funded-schedule-preset"
            assert (await client.post(path, headers=headers, json={"schedule": preset})).status_code == 422
            assert (await client.post("/api/funded-automation/arm", headers=headers, json=payload)).status_code == 422
            assert (await client.post("/api/paper-schedule", headers=headers, json={"schedule": preset})).status_code == 200
            live = (await client.get("/api/state?mode=live")).json()
            assert list(live["strategies"]) == ["late_trend", "snipe"]
            assert live["funded_schedule_preset"] is None
            assert live["funded_schedule_review"] == {"late_trend": "08:15", "snipe": "16:30"}
            assert engine.state("live")["schedule_preset"] == preset
            paper = (await client.get("/api/state?mode=paper")).json()
            assert list(paper["strategies"]) == ["late_trend", "snipe", "scalp", "range_scalp"]
            assert paper["paper_schedule"] == preset
            assert (await client.post(path, headers=headers, json={"schedule": None})).status_code == 200
            assert snapshot(engine, "live", "BTC-15")["funded_schedule_review"] is None
            assert not sdk.sent and not engine.automation

    asyncio.run(workflow())


def test_upgrade_ignores_retired_filters_preserves_journals_and_saved_sizing(rig, tmp_path):
    engine, sdk, now = rig
    for mode in ("paper", "live"):
        engine.state(mode).update(pause_during_market_chaos=True, fgi_filter={"enabled": True, "threshold": 100},
                                  late_trend_start_after=510, late_trend_percent="3")
        engine.ledger.save(mode)
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    restored.active.update(engine.active)
    restored.markets.update(engine.markets)
    restored.set_paper_strategy("snipe", True)
    app = create_app(tmp_path / "old.sqlite", supplied_engine=restored)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            headers = {"Origin": origin, "X-Roundline-Token": (await client.get("/api/session")).json()["token"]}
            for endpoint in ("/api/market-chaos/live", "/api/fear-greed-filter"):
                assert (await client.post(endpoint, headers=headers, json={})).status_code == 404
            assert restored.paper_late_trend_percent() == 3
            await connect_and_arm_manual(restored)
            await arm_auto(restored)
            snipe_book(restored)
            await restored.maintain()
            for mode in ("paper", "live"):
                state = snapshot(restored, mode, "BTC-15")
                assert state["late_trend_stability"]["opens_after"] == 510
                assert not {"fgi_filter", "fgi_feed", "fgi_observations", "market_chaos_reason",
                            "pause_during_market_chaos"}.intersection(state)
                [order] = state["orders"]
                assert order["side"] == "UP" and "fgi_observation" not in order
                assert restored.state(mode)["fgi_filter"]["enabled"]
            assert len(sdk.sent) == 1

    asyncio.run(workflow())


@pytest.mark.parametrize("rig", ["new_setup"], indirect=True)
def test_late_trend_default_uses_available_cash_before_off_hours_and_confidence(rig):
    engine, _, _ = rig
    state = engine.state("paper")
    state["orders"]["old"] = {"action": "buy", "qty": "10", "filled": "2", "limit": ".50",
                              "state": "partial", "slug": "other"}
    state["off_hours"] = {"enabled": True}
    assert engine.metrics("paper")["available"] == D("95.86")
    sizing = engine.paper_late_trend_sizing(D(".90"), D(".85"))
    assert sizing["base_budget"] == D("2.39")
    assert sizing["budget"] == D("1.79")


@pytest.mark.parametrize("reference,expected", [(None, ".75"), (D(4), "1.00"), (D(100), "1.50")])
def test_off_hours_hypervisor_applies_reduction_once(rig, monkeypatch, reference, expected):
    engine, sdk, now = rig
    monkeypatch.setattr(engine, "hypervisor_sample", lambda _: {
        "issue": None, "seconds_elapsed": 30, "seconds_left": 870, "spread": .02,
        "distance_bps": 4, "index_bps_s": .15, "contract_cents_s": .2, "quadrant": 2,
        "session": "Core hours", "time": now[0], "reference_time": now[0],
    })
    sdk.preview_fee = "0"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, hypervisor_cap=True, hypervisor_reference_balance=reference,
                       off_hours={"enabled": True})
        snipe_book(engine)
        await engine.maintain()
        [order] = engine.state("live")["orders"].values()
        assert D(order["hypervisor"]["round_budget"]) == D("1.50")
        assert D(order["snipe_budget"]) == D(expected)
        assert sdk.sent == [order["id"]]

    asyncio.run(workflow())


def test_off_hours_never_round_up_to_a_minimum_order(rig):
    engine, sdk, _ = rig
    engine.set_paper_strategy("snipe", True)
    hours = {"enabled": True, "percent": "0.01"}
    engine.state("paper")["off_hours"] = hours

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, off_hours=hours)
        snipe_book(engine)
        await engine.maintain()
        assert not sdk.sent and not sdk.previews
        assert all(not engine.state(mode)["orders"] for mode in ("paper", "live"))

    asyncio.run(workflow())


@pytest.mark.parametrize("strategy", ["snipe", "late_trend"])
def test_off_hours_reduce_paper_and_funded_orders_independently(rig, strategy):
    engine, sdk, now = rig
    engine.state("paper").update(off_hours={"enabled": True}, late_trend_percent="5")
    engine.set_paper_strategy(strategy, True)
    sdk.preview_fee = "0"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={strategy}, late_trend_percent=D(5),
                       off_hours={"enabled": True, "percent": "25"})
        if strategy == "late_trend":
            now[0] = START + 550
            late_trend_streak(engine, now, offer=".87")
            price, paper_budget = D(".87"), D("2.50")
        else:
            snipe_book(engine)
            price, paper_budget = D(".66"), D("1.50")
        await engine.maintain()
        [paper] = engine.state("paper")["orders"].values()
        [funded] = engine.state("live")["orders"].values()
        for order, percent, budget in ((paper, "50", paper_budget), (funded, "25", D(".75"))):
            assert order["off_hours_percent"] == percent
            assert D(order["qty"]) == estimate_size(budget, price, D(".01"))
            assert reserve(D(order["qty"]), price) <= budget
        assert D(funded["decision"]["budget"]) == D(".75")
        assert sdk.sent == [funded["id"]]

    asyncio.run(workflow())


@pytest.mark.parametrize("strategy", ["scalp", "range_scalp"])
def test_off_hours_restrict_working_paper_maker_orders(rig, strategy):
    engine, _, now = rig
    engine.set_paper_strategy(strategy, True)
    engine.state("paper")["off_hours"] = {"enabled": True, "percent": "25"}
    if strategy == "scalp":
        scalp_signal(engine, bid=".84", ask=".86")
    else:
        ranging_market(engine)
    asyncio.run(engine.evaluate("btc-15-test"))
    [order] = engine.active_orders("paper")
    assert D(order["qty"]) == estimate_size(D(".75"), D(order["limit"]), D(".01"))
    engine.state("paper")["off_hours"]["percent"] = "10"
    engine.paper_match(order)
    assert order["state"] == "canceled" and "Off-hours" in order["message"]


def test_off_hours_do_not_scale_manual_orders_or_exits(rig):
    engine, _, now = rig
    engine.state("paper")["off_hours"] = {"enabled": True, "percent": "25"}

    async def workflow():
        buy = await manual_accept(engine)
        assert D(buy["qty"]) == estimate_size(D(2), D(buy["limit"]), D(".01"))
        sale = await manual_accept(engine, action="sell", amount="10")
        assert sale["filled"] == buy["filled"] and not engine.state("paper")["positions"]

    asyncio.run(workflow())


@pytest.mark.parametrize("change", ["preview", "dispatch"])
def test_off_hours_boundary_blocks_previous_budget_before_signing(rig, change):
    engine, sdk, now = rig
    now[0] = START + 59
    place = sdk.place

    async def preview(order, *, manual):
        sdk.previews.append(order["id"])
        if change == "preview":
            now[0] = START + 60
        return "0"

    async def delayed_place(order, *, before_send):
        now[0] = START + 60
        return await place(order, before_send=before_send)

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, off_hours={"enabled": True, "start": "00:06", "end": "00:07"})
        sdk.place, sdk.preview = delayed_place, preview
        snipe_book(engine)
        await engine.maintain()
        assert sdk.previews and not sdk.sent and not engine.metrics("live")["reserved"]
        if change == "dispatch":
            [order] = engine.state("live")["orders"].values()
            assert order["dispatch_block"] == "deadline"
        else:
            assert not engine.state("live")["orders"]

    asyncio.run(workflow())


def test_paper_schedule_api_restart(rig, tmp_path):
    engine, sdk, now = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    base = "http://127.0.0.1:8787"
    schedule = {"snipe": "16:30", "late_trend": "08:15"}

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            state = (await client.get("/api/state", headers=headers)).json()
            assert state["paper_schedule"] is None
            assert state["off_hours"] == {"enabled": False, "start": "21:00", "end": "09:00", "percent": "50"}
            path = "/api/paper-schedule"
            for invalid in ({"enabled": 1}, {"start": "24:00"}, {"end": "9:00"}, {"end": "21:00"},
                            {"percent": 0}, {"percent": 101}, {"percent": "0.005"}, {"percent": "NaN"}):
                response = await client.post(path, headers=headers, json={"schedule": schedule, "off_hours": invalid})
                assert response.status_code == 422
            assert not engine.state("paper").get("schedule") and not engine.off_hours("paper").enabled
            response = await client.post(path, headers=headers, json={"schedule": None, "off_hours": {"enabled": True}})
            assert response.status_code == 200 and engine.off_hours("paper").enabled
            assert not engine.off_hours("live").enabled
            response = await client.post(path, headers=headers, json={"schedule": schedule})
            assert response.status_code == 200
            engine.set_paper_strategy("snipe", True)

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.state("paper")["schedule"] == schedule
        assert restored.off_hours("paper") == OffHours(enabled=True)
        assert not any(restored.running.values()) and restored.automation is None
    finally:
        restored.ledger.conn.close()


def test_funded_schedule_preset_is_not_authorization(rig, tmp_path):
    engine, sdk, now = rig
    base = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    schedule = {"snipe": "16:30", "late_trend": "08:15"}
    path = "/api/funded-schedule-preset"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": base, "X-Roundline-Token": token}
            assert (await client.post(path, json={"schedule": schedule})).status_code == 403
            hours = {"enabled": True, "start": "18:30", "end": "06:20", "percent": "37.25"}
            assert (await client.post(path, headers=headers, json={"schedule": schedule, "off_hours": hours})).status_code == 200
            live = (await client.get("/api/state?mode=live")).json()
            assert live["off_hours"] == hours and not engine.off_hours("paper").enabled
            assert live["funded_schedule_preset"] == schedule and live["paper_schedule"] is None
            assert not engine.live_armed and not engine.automation
            await connect_and_arm_manual(engine)
            payload = {"markets": ["BTC-15"], "strategies": list(schedule), "schedule": schedule,
                       "max_orders": 2, "duration_minutes": 60, "confirmation": "ARM FUNDED AUTOMATION"}
            arm_path = "/api/funded-automation/arm"
            invalid = payload | {"off_hours": {"enabled": True, "percent": "100.01"}}
            assert (await client.post(arm_path, headers=headers, json=invalid)).status_code == 422
            response = await client.post(arm_path, headers=headers, json=payload)
            assert response.json()["scheduled"] == "snipe"
            assert response.json()["off_hours"] == hours and response.json()["off_hours_percent"] == "37.25"
            engine.stop_funded_automation("Session finished")
            response = await client.post(arm_path, headers=headers, json=payload | {"off_hours": {"enabled": False}})
            assert response.json()["off_hours_percent"] == "100" and not engine.automation.off_hours.enabled
            assert (await client.post(path, headers=headers, json={"schedule": None})).status_code == 409
            assert not sdk.sent

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.state("live")["schedule_preset"] == schedule
        assert restored.off_hours("live") == OffHours(enabled=True, start="18:30", end="06:20", percent="37.25")
        assert not restored.live_armed and restored.automation is None
    finally:
        restored.ledger.conn.close()


@pytest.mark.parametrize("in_flight", [False, True])
def test_funded_pause_during_dispatch(rig, tmp_path, monkeypatch, in_flight):
    """Exercise the authenticated gate while confirm holds the engine lock."""
    engine, sdk, now = rig
    monkeypatch.setattr(time, "time", lambda: now[0])
    origin = "http://127.0.0.1:8787"
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    started, release, paused = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent = []
    pause = engine.pause_funded_entries

    def observe_pause():
        pause()
        paused.set()

    async def exchange(request):
        sent.append(request.headers["Idempotency-Key"])
        started.set()
        await release.wait()
        return httpx.Response(200, json={"id": "accepted"})

    async def workflow():
        await connect_and_arm_manual(engine)
        preview = await engine.manual_preview(manual_payload(mode="live", kind="limit", limit=".45"))
        unused = await engine.manual_preview(manual_payload(mode="live"))
        paper = await engine.manual_preview(manual_payload())
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as http,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client):
            venue = Venue(Signer("test-key", base64.b64encode(bytes(32)).decode()), http)

            async def place(order, *, before_send):
                if not in_flight:
                    started.set()
                return await venue.place(order, before_send=before_send)

            sdk.place = place
            monkeypatch.setattr(engine, "pause_funded_entries", observe_pause)
            if not in_flight:
                await venue.throttle.acquire()
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            payload = {"mode": "live", "halt": True}
            assert (await client.post("/api/gate", json=payload)).status_code == 403
            assert engine.live_armed
            confirm = asyncio.create_task(client.post("/api/confirm", headers=headers, json={"token": preview["token"]}))
            await asyncio.wait_for(started.wait(), 2)
            gate = asyncio.create_task(client.post("/api/gate", headers=headers, json=payload))
            await asyncio.wait_for(paused.wait(), 2)
            assert engine.lock.locked() and not engine.live_armed
            assert unused["token"] not in engine.previews and paper["token"] in engine.previews
            if not in_flight:
                venue.throttle.release()
            release.set()
            assert (await confirm).status_code == 200
            assert (await gate).status_code == 200
            [order] = engine.state("live")["orders"].values()
            assert sent == ([order["id"]] if in_flight else [])
            assert sdk.canceled == (["accepted"] if in_flight else [])
            assert order["state"] == ("submitted" if in_flight else "rejected")
            assert bool(engine.metrics("live")["reserved"]) is in_flight

    asyncio.run(workflow())


@pytest.mark.parametrize("auto", [False, True])
def test_pause_wins_over_balance_check(rig, auto):
    engine, sdk, _ = rig

    async def balance():
        engine.pause_funded_entries()
        return AccountBalance(D(50))

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.balance = balance
        with pytest.raises(TradeError, match="balance check"):
            if auto:
                await arm_auto(engine)
            else:
                await engine.halt("live", False)
        assert engine.state("live")["halt"] and not engine.live_armed and engine.automation is None

    asyncio.run(workflow())


def test_manual_cancel_intent_survives_failure_restart_and_late_fill(rig, tmp_path):
    engine, sdk, now = rig
    attempts = []

    async def fail_once(order):
        attempts.append(order["id"])
        if len(attempts) == 1:
            raise TimeoutError

    async def workflow():
        await connect_and_arm_manual(engine)
        order = await manual_accept(engine, mode="live", kind="limit", limit=".45")
        sdk.cancel = fail_once
        await engine.halt("live", True)
        await engine.cancel_paused_funded_entries()
        assert attempts == [order["id"]] and order["cancel_pending"]
        assert "timed out" in order["message"]
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            assert not restored.live_armed
            await restored.halt("live", False)
            now[0] += 3
            sdk.report = ("partial", D(1), D(".44"), D(".01"))
            await restored.maintain()
            assert attempts == [order["id"]] * 2 and restored.metrics("live")["reserved"] > 0
            now[0] += 3
            sdk.report = ("canceled", D(2), D(".445"), D(".02"))
            await restored.maintain()
            assert restored.metrics("live")["reserved"] == 0 and len(attempts) == 2
            position = restored.state("live")["positions"][order["slug"]]
            assert position["qty"] == "2" and D(position["basis"]) == D(".91")
            assert len(sdk.sent) == 1
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


@pytest.mark.parametrize("interruption", ["cancel", "transport", "duplicate"])
def test_interrupted_or_colliding_placement_is_never_resubmitted(rig, tmp_path, interruption, caplog):
    engine, sdk, now = rig
    started = asyncio.Event()
    private = "synthetic-debug-info"

    async def interrupted(order, *, before_send):
        before_send()
        sdk.sent.append(order["id"])
        started.set()
        if interruption == "cancel":
            await asyncio.Future()
        if interruption == "transport":
            raise RuntimeError(private)
        return OrderPlacement("previous", ("filled", D(order["qty"]), D(".50"), D(".01")))

    async def workflow():
        await connect_and_arm_manual(engine)
        state = engine.state("live")
        if interruption == "duplicate":
            state["orders"]["old"] = {"state": "expired", "venue_id": "previous", "slug": "old"}
        sdk.place = interrupted
        task = asyncio.create_task(manual_accept(engine, mode="live"))
        await asyncio.wait_for(started.wait(), 2)
        if interruption == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        [order] = engine.active_orders("live")
        assert order["state"] == "uncertain" and not order.get("venue_id")
        assert not state["positions"] and not engine.live_armed and state["halt"]
        assert private not in jsonify(state) and private not in caplog.text
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            await restored.maintain()
            assert restored.metrics("live")["reserved"] > 0
            with pytest.raises(TradeError, match="already been submitted"):
                await restored.submit(order | {"state": "draft"}, approved=True)
            assert sdk.sent == [order["id"]]
            if interruption == "duplicate":
                with pytest.raises(TradeError, match="conflicts"):
                    await restored.reconcile(restored.active_orders("live")[0], "previous")
                assert not sdk.canceled
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


@pytest.mark.parametrize("report", [
    ("partial", "2", ".45", ".02"),  # First fill at .30, second implied fill at .60 exceeds .51.
    ("partial", "2", ".35", "0"),
    ("partial", "1", ".31", ".01"),
    ("filled", "1", ".30", ".01"),
    ("rejected", "1", ".30", ".01"),
    ("partial", "0", "0", "0"),
    ("canceled", "100", ".30", ".01"),
])
def test_conflicting_report_quarantines_without_mutating_position(rig, report):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        order = await manual_accept(engine, mode="live")
        sdk.report = ("partial", D(1), D(".30"), D(".01"))
        await engine.reconcile(order)
        before = engine.metrics("live")
        position = engine.state("live")["positions"][order["slug"]].copy()
        sdk.report = (report[0], *map(D, report[1:]))
        await engine.maintain()
        assert order["state"] == "uncertain" and not engine.live_armed
        assert engine.state("live")["positions"][order["slug"]] == position
        assert engine.metrics("live") == before and not sdk.canceled
        sdk.report = ("canceled", D(1), D(".30"), D(".01"))
        await engine.reconcile(order)
        assert order["state"] == "canceled" and engine.metrics("live")["reserved"] == 0
        assert not engine.live_armed and len(sdk.sent) == 1

    asyncio.run(workflow())


def test_journal_write_failure_prevents_placement_and_rearm(rig):
    import sqlite3

    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        preview = await engine.manual_preview(manual_payload(mode="live"))
        engine.ledger.conn.execute("PRAGMA query_only=ON")
        with pytest.raises(sqlite3.OperationalError):
            await engine.confirm(preview["token"])
        engine.ledger.conn.execute("PRAGMA query_only=OFF")
        assert engine.ledger.funded_save_failed and engine.state("live")["halt"]
        assert not sdk.sent and not engine.active_orders("live")
        with pytest.raises(TradeError, match="journal write failed"):
            await engine.halt("live", False)

    asyncio.run(workflow())


def test_future_book_does_not_poison_reconnection(rig):
    engine, _, now = rig
    book(engine, stamp=now[0] + 3600)
    now[0] += 2
    current = book(engine, bid=".51", ask=".52")
    assert engine.market_orderable(current["slug"])[1] is current


@pytest.mark.parametrize("positions", [{"other": {}}, {"slug": None}, {"slug": {"marketSlug": "other", "netPosition": "0"}}])
def test_filtered_position_response_cannot_be_treated_as_flat(positions):
    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"eof": True, "positions": positions}),
        )) as client:
            venue = Venue(Signer("fixture", base64.b64encode(bytes(32)).decode()), client)
            with pytest.raises(ValueError, match="position"):
                await venue.net("slug")

    asyncio.run(workflow())


def test_retry_after_date_does_not_hold_worker_lock_or_resend(monkeypatch):
    from email.utils import formatdate

    calls = []
    monkeypatch.setattr(time, "time", lambda: START)

    def exchange(request):
        calls.append(request.method)
        return httpx.Response(429, headers={"Retry-After": formatdate(START + 60, usegmt=True)},
                              json={"details": [{"reason": []}, {"reason": "INSUFFICIENT_FUNDS"}]})

    async def workflow():
        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
            venue = Venue(client=client)
            with pytest.raises(VenueError) as failed:
                await venue.request("POST", "/test")
            assert not failed.value.definite_rejection
            assert venue.blocked_until - time.monotonic() > 59
            with pytest.raises(VenueError) as blocked:
                await asyncio.wait_for(venue.request("GET", "/test"), timeout=.5)
            assert blocked.value.status == 429 and calls == ["POST"]

    asyncio.run(workflow())


def test_read_only_ledger_still_allows_emergency_cancel(rig):
    engine, sdk, _ = rig

    async def workflow():
        await connect_and_arm_manual(engine)
        order = await manual_accept(engine, mode="live", kind="limit", limit=".45")
        engine.ledger.conn.execute("PRAGMA query_only=ON")
        await engine.halt("live", True)
        assert engine.ledger.funded_save_failed and not engine.live_armed
        assert sdk.canceled == [order["venue_id"]]
        assert order["cancel_pending"] and engine.metrics("live")["reserved"] > 0

    asyncio.run(workflow())


def test_shutdown_signal_blocks_order_during_connection_drain(rig, tmp_path):
    import signal

    import uvicorn

    from terminal.app import WorkerServer

    engine, sdk, _ = rig
    app = create_app(tmp_path / "web.sqlite", supplied_engine=engine)
    server = WorkerServer(uvicorn.Config(app, log_config=None))

    async def stop_before_send(order, *, before_send):
        server.handle_exit(signal.SIGTERM, None)
        before_send()
        pytest.fail("Dispatched during shutdown")

    async def workflow():
        async with app.router.lifespan_context(app):
            await connect_and_arm_manual(engine)
            sdk.place = stop_before_send
            result = await manual_accept(engine, mode="live")
            assert result["state"] == "rejected" and "restarting" in result["message"]
            assert server.should_exit and engine.restarting and not sdk.sent
            assert not engine.active_orders("live")

    asyncio.run(workflow())


def test_market_stream_gap_falls_back_to_rest_and_recovers(rig):
    engine, sdk, now = rig
    key = "BTC-15"
    slug = engine.active[key]
    calls = []

    async def rest(requested, *, fresh):
        assert fresh and requested == slug
        calls.append(requested)
        return engine.books[slug] | {"time": now[0], "observed": now[0], "source": "REST"}

    async def workflow():
        sdk.book = rest
        engine.books[slug]["source"] = "WebSocket"
        await feeds.book(engine, key)
        assert not calls
        now[0] += 6
        await feeds.book(engine, key)
        assert calls == [slug] and engine.market_orderable(slug)[1]["source"] == "REST"
        now[0] += 1
        engine.update_book(engine.books[slug] | {"time": now[0], "observed": now[0], "source": "WebSocket"})
        await feeds.book(engine, key)
        assert calls == [slug] and engine.market_orderable(slug)[1]["source"] == "WebSocket"
        engine.update_reference({"BTC": [{"time": now[0], "close": 1}, {"time": now[0] + 3600, "close": 2}]})
        assert max(engine.reference["BTC"]) == now[0]

    asyncio.run(workflow())


@pytest.mark.parametrize("status,reasons,rejected", [
    (400, ["POST_ONLY_WOULD_CROSS"], True),
    (400, ["INSUFFICIENT_FUNDS", "ORDER_OUTCOME_UNKNOWN"], False),
    (503, ["INSUFFICIENT_FUNDS"], False),
    (408, ["POST_ONLY_WOULD_CROSS"], False),
    (429, [], False),
    (422, ["ORDER_OUTCOME_UNKNOWN"], False),
    (401, [], True),
])
def test_definite_rejection_requires_consistent_response(status, reasons, rejected):
    assert VenueError("Test", status=status, reasons=reasons).definite_rejection is rejected


def test_storage_failure_after_ack_recovers_as_uncertain_without_reposting(rig, tmp_path):
    import sqlite3

    engine, sdk, now = rig

    async def accepted(order, *, before_send):
        before_send()
        sdk.sent.append(order["id"])
        engine.ledger.conn.execute("PRAGMA query_only=ON")
        return OrderPlacement("accepted")

    async def workflow():
        await connect_and_arm_manual(engine)
        sdk.place = accepted
        with pytest.raises(sqlite3.OperationalError):
            await manual_accept(engine, mode="live")
        assert engine.ledger.funded_save_failed and engine.state("live")["halt"]
        restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
        try:
            [order] = restored.active_orders("live")
            assert order["state"] == "uncertain" and "venue_id" not in order
            assert not restored.live_armed and restored.metrics("live")["reserved"] > 0
            await restored.maintain()
            assert sdk.sent == [order["id"]]
            sdk.report = ("filled", D(order["qty"]), D(".50"), D(".01"))
            await restored.reconcile(order, "accepted")
            assert order["state"] == "filled" and not restored.live_armed
            assert len(restored.state("live")["positions"]) == 1 and len(sdk.sent) == 1
        finally:
            restored.ledger.conn.close()

    asyncio.run(workflow())


def test_offline_funded_replay_adapter_verifies_simulated_settlement(rig):
    from research.replay_funded_audit import OfflineExchange

    engine, _, now = rig
    exchange = engine.venue = OfflineExchange(1, D(1))
    exchange.engine = engine

    async def workflow():
        await connect_and_arm_manual(engine)
        order = await manual_accept(engine, mode="live")
        now[0] += 1
        exchange.arrive(now[0], book(engine, observed=now[0]))
        await engine.reconcile(order)
        assert order["state"] == "filled"
        exchange.payouts[order["slug"]] = D(1)
        now[0] = order["end"] + 1
        await engine.maintain()
        assert not engine.state("live")["positions"]
        assert engine.state("live")["blotter"][0]["reason"] == "Settlement"

    asyncio.run(workflow())


@pytest.mark.parametrize("sign,side", [(1, "UP"), (-1, "DOWN")])
def test_jarvis_paper_window(rig, sign, side):
    engine, _, now = rig
    stamp = now[0]
    engine.update_reference({"BTC": [
        {"time": stamp + i, **dict.fromkeys(("open", "high", "low", "close"), 60000 + sign * (80 + i))}
        for i in range(-2400, 1)
    ]})
    book(engine, bid=".49", ask=".51")

    def watch():
        return snapshot(engine, "paper", "BTC-15")["jarvis"]

    row = watch()
    assert row["side"] == row["short"] == row["long"] == side
    assert row["reason"] is None and row["edge"] == row["win"] - D(".53")
    assert row["room"] == D(".47")
    assert snapshot(engine, "live", "BTC-15")["jarvis"] is None
    engine.reference["BTC"][stamp - 2400]["close"] = 60000 + sign * 100
    assert "disagree" in watch()["reason"]
    del engine.reference["BTC"][stamp - 2400]
    assert watch()["long"] is None and watch()["reason"]
    book(engine, bid=".47")
    assert "Spread" in watch()["reason"]
    book(engine, bid=".49", size=".5")
    assert "size" in watch()["reason"]
    bid, ask = (".98", ".99") if sign == 1 else (".01", ".02")
    book(engine, bid=bid, ask=ask)
    assert watch()["edge"] < 0 and "edge" in watch()["reason"]
    now[0] += 6
    assert "book" in watch()["reason"]
    book(engine, bid=".49")
    assert "index" in watch()["reason"]
    now[0] = START + 360
    assert "ended" in watch()["reason"]


@pytest.mark.parametrize("feature", ["snipe_runner", "snipe_scale", "snipe_recovery"])
@pytest.mark.parametrize("off_hours", [False, True])
def test_funded_entry_tests_use_armed_settings_only(rig, feature, off_hours):
    engine, sdk, now = rig
    live = engine.state("live")
    engine.state("paper").update(snipe_trend=True, snipe_edge_filter=True)
    live["per_buy_limit"] = "10"

    async def workflow():
        await connect_and_arm_manual(engine)
        with pytest.raises(TradeError, match="only one"):
            await arm_auto(engine, strategies={"snipe"}, tests={"snipe_runner", "snipe_scale"})
        with pytest.raises(TradeError, match="matching strategy"):
            await arm_auto(engine, strategies={"late_trend"}, tests={feature})
        await arm_auto(engine, strategies={"snipe"}, tests={feature}, budget=D(8), knn_margin=D(".02"),
                       off_hours={"enabled": off_hours})
        assert engine.funded_automation_status()["tests"] == [feature]
        now[0] += 10
        aligned_snipe_book(engine, now)
        await engine.maintain()
        assert len(sdk.sent) == 1, engine.funded_signals
        order = live["orders"][sdk.sent[0]]
        assert not order["snipe_trend"]
        qty = D(order["qty"])
        engine.apply_order_report(order, order["venue_id"], ("filled", qty, D(".66"), D(".03")))
        sdk.remote_net = qty
        position = live["positions"][order["slug"]]
        assert position["knn_session"] == engine.automation.id
        assert engine.live_knn.margin == .02 and not engine.paper_knn_enabled
        assert bool(position.get("snipe_runner")) == (feature == "snipe_runner")
        normal = D(4) if feature == "snipe_recovery" else D(5)
        assert D(order["snipe_budget"]) == (normal / 2 if off_hours else normal)
        assert ("stop" in position["exits"]) == (feature == "snipe_recovery")
        now[0] += 16
        aligned_snipe_book(engine, now, bid=".72", ask=".73")
        await engine.maintain()
        assert len(sdk.sent) == (2 if feature == "snipe_scale" else 1), engine.funded_signals
        if feature == "snipe_scale":
            add = live["orders"][sdk.sent[-1]]
            assert add["snipe_stage"] == "scale"
            assert D(add["snipe_budget"]) <= D(position["basis"]) / 2
            engine.apply_order_report(add, add["venue_id"], ("filled", D(add["qty"]), D(".73"), D(".03")))
            sdk.remote_net += D(add["qty"])
            now[0] += 20
            aligned_snipe_book(engine, now, bid=".74", ask=".75")
            await engine.maintain()
            assert len(sdk.sent) == 2

    asyncio.run(workflow())


def test_funded_momentum_and_hedge_are_independent_of_paper(rig):
    engine, sdk, now = rig
    market = late_trend_market(engine)
    slug = market["slug"]
    now[0] = market["end"] - 240
    sdk.preview_fee = ".01"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, tests={"late_trend_momentum", "late_trend_hedge"},
                       late_trend_percent=D(5), late_trend_rug_test=False)
        late_trend_streak(engine, now, offer=".90")
        assert engine.entry_confidence("live", market, engine.books[slug], "UP", now[0]) < engine.entry_confidence(
            "paper", market, engine.books[slug], "UP", now[0])
        await engine.maintain()
        assert len(sdk.sent) == 1, engine.funded_signals
        orders = engine.state("live")["orders"]
        order = orders[sdk.sent[0]]
        assert order["late_trend_hedge"]
        sdk.remote_net = D(order["qty"])
        engine.apply_order_report(order, order["venue_id"], ("filled", sdk.remote_net, D(".90"), D(".01")))
        now[0] += 10
        engine.reference["BTC"] = {now[0] - i: {"close": 60_000 + i - 20} for i in range(12)}
        book(engine, bid=".70", ask=".71", size=".49", slug=slug)
        await engine.maintain()
        assert len(sdk.sent) == 2, engine.state("live")["events"][-2:]
        hedge = orders[sdk.sent[-1]]
        assert hedge["action"] == "sell" and D(hedge["qty"]) == D(".49")
        assert not engine.paper_late_trend_hedge() and not engine.paper_late_trend_momentum()

    asyncio.run(workflow())


@pytest.mark.parametrize("changed", [False, True])
def test_funded_knn_requires_independent_history_and_profitable_dispatch(rig, changed):
    from terminal import knn_exit

    engine, sdk, now = rig
    slug = "btc-15-test"
    market = engine.markets[slug]

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"}, knn_margin=D(".01"))
        snipe_book(engine)
        await engine.maintain()
        order = engine.state("live")["orders"][sdk.sent[0]]
        sdk.remote_net = D(order["qty"])
        engine.apply_order_report(order, order["venue_id"], ("filled", sdk.remote_net, D(".66"), D(".03")))
        now[0] = START + 841
        boundary = int(now[0]) // 60 * 60
        engine.reference["BTC"] = {t: {"close": 60006 - i} for i, t in enumerate(range(boundary - 301, boundary, 60))}
        _, vector = knn_exit.features(engine.reference["BTC"], market, now[0])
        engine.set_paper_knn(True, D(".99"))
        for i in range(12):
            prior = dict(market, slug=f"prior-{i}", start=START-300, end=START)
            engine.live_knn.observe(prior, "UP", START - 60, vector, .78, START - 60)
            engine.live_knn.settle(prior["slug"], 0, START + 1)
        assert engine.ledger.conn.execute("SELECT COUNT(*) FROM knn_examples").fetchone()[0] == 0
        book(engine, bid=".79", ask=".80")
        place = sdk.place

        async def place_exit(order, *, before_send):
            if changed:
                book(engine, bid=".60", ask=".61")
            return await place(order, before_send=before_send)

        sdk.place = place_exit
        await engine.manage_position("live", engine.state("live")["positions"][slug])
        sell, = [row for row in engine.state("live")["orders"].values() if row["action"] == "sell"]
        assert sell["source"] == knn_exit.SOURCE
        assert sell["state"] == ("rejected" if changed else "submitted")
        assert len(sdk.sent) == (1 if changed else 2)

    asyncio.run(workflow())


def test_funded_snipe_filters_require_alignment_and_full_exchange_depth(rig):
    engine, sdk, now = rig
    now[0] = START + 100

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"snipe"}, tests={"snipe_trend", "snipe_edge_filter"})
        for size in ("20", "1", "20"):
            now[0] += 2
            if now[0] > START + 102:
                engine.reference["BTC"] = {now[0] - i: {"close": 60060 - i} for i in range(121)}
            snipe_book(engine, size=size, seed=False)
            await engine.maintain()
            status = engine.funded_signals["BTC-15", "snipe"]["status"]
            if now[0] == START + 102:
                assert not sdk.sent and "30-second" in status
            elif size == "1":
                assert not sdk.sent and "Insufficient depth" in status
        assert len(sdk.sent) == 1
        entry = engine.state("live")["orders"][sdk.sent[0]]
        assert entry["snipe_trend"] and D(entry["snipe_edge"]["edge"]) >= D(".01")

    asyncio.run(workflow())


def test_loss_recovery_sizes_from_realized_net_exits_until_repaid(rig, tmp_path):
    engine, sdk, now = rig
    state = engine.state("paper")
    state["loss_recovery"] = True
    engine.running["snipe"] = True
    budgets = []
    for index, result in enumerate(["-.05", "-.09", ".06", ".08", "0"]):
        # New market each round. Carry the first two losses across midnight.
        now[0] = START + 30 + 900 * index + (86400 if index >= 2 else 0)
        slug = f"round-{index}"
        engine.markets[slug] = dict(engine.markets["btc-15-test"], slug=slug, start=now[0] - 30, end=now[0] + 870)
        engine.active["BTC-15"] = slug
        snipe_book(engine, slug=slug)
        asyncio.run(engine.maintain())
        [order] = [o for o in state["orders"].values() if o["slug"] == slug]
        plan = order["loss_recovery"]
        assert order["state"] == "filled" and order["exits"] == {"take": "0.85"}
        assert D(plan["deficit"]) == [0, D(".05"), D(".14"), D(".08"), 0][index]
        assert reserve(D(order["qty"]), D(order["limit"])) <= D(plan["budget"]) <= 3
        budgets.append(D(plan["budget"]))
        position = state["positions"][slug]
        assert position["loss_recovery"]
        # Split the realized result across two fills, including exit fees.
        quantity, basis = D(position["qty"]), D(position["basis"])
        for _ in range(2):
            engine.dispose("paper", slug, quantity / 2, (basis + D(result)) / 2 + D(".01"), D(".01"), "manual")
        assert all(row["loss_recovery"] for row in state["blotter"])
        if index == 1:
            engine.ledger.save("paper")
            restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
            try:
                assert restored.recovery_deficits("paper", "BTC-15") == {"snipe": D(".14")}
                assert not restored.live_armed
            finally:
                restored.ledger.conn.close()
    assert budgets[0] == budgets[4] == D("1.50") < budgets[1] < budgets[3] < budgets[2] < 3
    assert not sdk.sent


@pytest.mark.parametrize("name,price,target", [
    ("late_trend", ".83", ".99"), ("scalp", ".90", ".98"), ("range_scalp", ".35", ".52"),
])
def test_loss_recovery_only_counts_enrolled_strategy_market_and_mode(rig, name, price, target):
    engine, _, now = rig
    state = engine.state("paper")
    state["loss_recovery"] = True
    row = dict(slug="loss", time=now[0], source=name, key="BTC-15", pnl="-2", loss_recovery=True)
    state["blotter"].extend([dict(row, loss_recovery=False), dict(row, source="snipe"), dict(row, key="ETH-15")])
    engine.state("live")["blotter"].append(row)
    assert engine.recovery_deficits("paper", "BTC-15") == {"snipe": D(2)}
    market = engine.markets["btc-15-test"]

    def plan():
        return engine.loss_recovery_plan("paper", market, name, D(3), D(price), {"take": target})

    assert D(plan()["budget"]) == D("1.50")
    state["blotter"].extend([dict(row, slug="win", pnl="5"), row, dict(row, slug="partial", pnl=".12")])
    state["daily_pnl_reset"] = dict(time=now[0], closed_trades=len(state["blotter"]))
    assert D(plan()["deficit"]) == D("1.88")
    assert D(plan()["budget"]) == D(plan()["cap"]) == 3
    assert D(plan()["target"]) == D(target)
    state["blotter"].append(dict(row, slug="repaid", pnl="1.90"))
    assert D(plan()["budget"]) == D("1.50")
    market["minimum"] = "10"
    with pytest.raises(TradeError, match="below the market minimum"):
        plan()


def test_loss_recovery_late_trend_partial_entry_blocks_reuse_even_if_disabled(rig):
    engine, sdk, now = rig
    state = engine.state("paper")
    state.update(hypervisor_enabled=True, loss_recovery=True, late_trend_percent="10")
    engine.running["late_trend"] = True
    now[0] = START + 620
    late_trend_streak(engine, now, offer=".83")
    book(engine, bid=".82", ask=".83", size=".25")
    asyncio.run(engine.maintain())
    [order] = state["orders"].values()
    assert D(order["filled"]) == D(".25") < D(order["qty"])
    assert D(order["loss_recovery"]["cap"]) == D(order["hypervisor"]["budget"])
    assert not engine.recovery_deficits("paper", "BTC-15")
    market = engine.markets[order["slug"]]
    with pytest.raises(TradeError, match="previous loss recovery"):
        engine.loss_recovery_plan("paper", market, "late_trend", D(3), D(".83"), {})
    state["loss_recovery"] = False
    with pytest.raises(TradeError, match="one filled entry"):
        engine.hypervisor_plan(market, "late_trend", "UP", D(10), D(".84"))
    engine.dispose("paper", market["slug"], D(".25"), D(0), D(0), "Settlement")
    loss = D(order["gross"]) + D(order["fees"])
    for point in engine.reference["BTC"].values():
        point.update(open=point["close"], high=point["close"], low=point["close"])
    assert snapshot(engine, "paper", "BTC-15")["recovery_deficits"]["late_trend"] == loss
    assert not sdk.sent


@pytest.mark.parametrize("stage", ["preview", "dispatch", "unchanged"])
@pytest.mark.parametrize("name", ["snipe", "late_trend"])
def test_loss_recovery_funded_rechecks_after_net_recovery(rig, stage, name):
    engine, sdk, now = rig
    live = engine.state("live")
    row = dict(slug="old", time=now[0], source=name, key="BTC-15", pnl="-.20", loss_recovery=True)
    live["blotter"].append(row)
    place = sdk.place

    async def preview(order, *, manual):
        if stage == "preview":
            live["blotter"].append(dict(row, pnl=".20"))
        return "0"

    async def delayed_place(order, *, before_send):
        if stage == "dispatch":
            live["blotter"].append(dict(row, pnl=".20"))
        return await place(order, before_send=before_send)

    async def workflow():
        sdk.preview, sdk.place = preview, delayed_place
        await connect_and_arm_manual(engine)
        with pytest.raises(TradeError, match="only one"):
            await arm_auto(engine, tests={"loss_recovery", "snipe_recovery"})
        await arm_auto(engine, strategies={name}, tests={"loss_recovery"}, late_trend_percent=D(10))
        if name == "late_trend":
            now[0] = START + 620
            late_trend_streak(engine, now, offer=".83")
        else:
            snipe_book(engine)
        await engine.maintain()
        if stage == "preview":
            assert not live["orders"] and "recovery budget" in engine.funded_signals["BTC-15", name]["status"]
        else:
            [order] = live["orders"].values()
            plan = order["loss_recovery"]
            assert D("1.50") < D(plan["budget"]) == D(order["decision"]["budget"]) <= D(3)
            if stage == "dispatch":
                assert order["dispatch_block"] == "local_check" and not engine.metrics("live")["reserved"]
        assert bool(sdk.sent) is (stage == "unchanged")

    asyncio.run(workflow())


@pytest.mark.parametrize("other", ["recovery", "runner", "scale"])
def test_loss_recovery_opt_in_is_exclusive_and_paper_only(rig, tmp_path, other):
    engine, sdk, now = rig
    app = create_app(tmp_path / "settings.sqlite", supplied_engine=engine)
    origin = "http://127.0.0.1:8787"

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            token = (await client.get("/api/session")).json()["token"]
            headers = {"Origin": origin, "X-Roundline-Token": token}
            path = "/api/paper-loss-recovery"
            other_path = f"/api/paper-snipe-{other}"
            paper = (await client.get("/api/state")).json()
            assert not paper["paper_loss_recovery"] and "loss_recovery" in paper["funded_tests"]
            assert (await client.post(path, json={"enabled": True})).status_code == 403
            for endpoint, enabled, expected in [
                (other_path, True, 200), (path, True, 409), (other_path, False, 200),
                (path, True, 200), (other_path, True, 409),
            ]:
                assert (await client.post(endpoint, headers=headers, json={"enabled": enabled})).status_code == expected

    asyncio.run(workflow())
    restored = Engine(Ledger(tmp_path / "engine.sqlite"), sdk, clock=lambda: now[0])
    try:
        assert restored.strategy_test("paper", "loss_recovery")
        assert not restored.strategy_test("live", "loss_recovery") and not sdk.sent
    finally:
        restored.ledger.conn.close()


def test_loss_recovery_nets_profitable_trim_against_losing_settlement(rig):
    engine, _, _ = rig
    state = engine.state("paper")
    state["loss_recovery"] = True
    engine.running["snipe"] = True
    snipe_book(engine)
    asyncio.run(engine.maintain())
    [order] = state["orders"].values()
    slug = order["slug"]
    size = D(order["filled"])
    engine.dispose("paper", slug, size - D(".10"), (size - D(".10")) * D(".85"), D(".02"), "Take profit")
    engine.dispose("paper", slug, D(".10"), D(0), D(0), "Settlement")
    trim, settlement = state["blotter"]
    assert D(trim["pnl"]) > -D(settlement["pnl"]) > 0
    assert engine.recovery_deficits("paper", "BTC-15") == {"snipe": 0}


@pytest.mark.parametrize("strategy", ["scalp", "range_scalp"])
def test_loss_recovery_maker_budget_respects_off_hours_and_canceled_orders(rig, strategy):
    engine, _, _ = rig
    state = engine.state("paper")
    state.update(loss_recovery=True, off_hours={"enabled": True})
    engine.set_paper_strategy(strategy, True)
    if strategy == "scalp":
        scalp_signal(engine, bid=".84", ask=".86")
    else:
        ranging_market(engine)
    asyncio.run(engine.evaluate("btc-15-test"))
    [order] = engine.active_orders("paper")
    assert D(order["loss_recovery"]["budget"]) == D(".75")
    assert D(order["loss_recovery"]["cap"]) == D("1.50")
    assert order["post_only"] and order["loss_recovery"]["target"] == order["exits"]["take"]
    state["off_hours"]["percent"] = "10"
    engine.paper_match(order)
    assert order["state"] == "canceled" and not engine.recovery_deficits("paper", "BTC-15")


def test_loss_recovery_keeps_snipe_daily_risk_and_manual_size(rig):
    engine, _, now = rig
    state = engine.state("paper")
    state["loss_recovery"] = True
    manual = engine.draft(order_payload())
    assert "loss_recovery" not in manual
    assert D(manual["qty"]) == estimate_size(D(3), D(manual["limit"]), D(".01"))
    state["blotter"].append(dict(slug="previous", time=now[0], source="snipe", key="BTC-15",
                                  loss_recovery=True, pnl="-2"))
    snipe_book(engine)
    engine.running["snipe"] = True
    state["daily_loss_limit"] = "2.60"
    asyncio.run(engine.maintain())
    assert not state["orders"] and "full contract" in engine.signals["BTC-15", "snipe"]["status"]
    state["daily_loss_limit"] = "3.25"
    asyncio.run(engine.maintain())
    [order] = state["orders"].values()
    assert D(order["loss_recovery"]["budget"]) == D("1.25")
    assert reserve(D(order["qty"]), D(order["limit"])) <= D("1.25")


def test_loss_recovery_waits_for_missing_funded_entry_in_prior_round(rig):
    engine, sdk, _ = rig
    live = engine.state("live")
    sdk.preview_fee = "0"
    previous = dict(slug="previous", key="BTC-15", source="snipe", action="buy", state="submitted",
                    lookup_missing=True, qty="1", limit=".66", filled="0", loss_recovery={"deficit": ".15"})
    live["orders"]["missing"] = previous

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, tests={"loss_recovery"})
        snipe_book(engine)
        await engine.evaluate_funded()
        assert not sdk.previews and not sdk.sent
        assert "previous loss recovery order" in engine.funded_signals["BTC-15", "snipe"]["status"]
        previous["state"] = "canceled"
        engine.next_funded_scan.clear()
        await engine.evaluate_funded()
        assert len(sdk.sent) == 1
        assert D(live["orders"][sdk.sent[0]]["loss_recovery"]["budget"]) == D("1.50")

    asyncio.run(workflow())


def test_history_indexes_upgrade_existing_ledger(tmp_path):
    path = tmp_path / "history.sqlite"
    old = Ledger(path)
    old.conn.execute("DROP INDEX alerts_recent")
    old.conn.execute("DROP INDEX late_trend_pending")
    old.import_alerts([{"id": str(i), "timestamp": i} for i in range(105)])
    for i in range(8):
        old.late_trend.save(str(i), i, 1, {})
    old.late_trend.settle("0", 1)
    old.late_trend.tried("1", 5)
    old.conn.close()

    for _ in range(2):
        ledger = Ledger(path)
        assert [a["timestamp"] for a in ledger.alerts()] == list(range(104, 4, -1))
        assert ledger.late_trend.due(6) == ["2", "3", "4", "5"]
        assert ledger.conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == 105
        assert len(list(ledger.late_trend.rows())) == 8
        indexes = {row[0] for row in ledger.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"alerts_recent", "late_trend_pending"} <= indexes
        ledger.conn.close()


def test_loss_pause_uses_complete_same_asset_rounds(rig):
    engine, _, now = rig
    now[0] = START + 620
    market = engine.markets["btc-15-test"]
    state = engine.state("paper")
    loss = dict(time=START - 900, slug="prior", key="BTC-15", source="late_trend", pnl="-1")
    state["blotter"].extend([loss, loss | dict(time=START - 901, pnl="1"),
                             loss | dict(slug="other", key="ETH-15"), loss | dict(slug="manual", source="manual"),
                             loss | dict(slug="later", time=now[0] + 1), loss | dict(slug="old", time=START - 901)])
    assert not engine.late_trend_loss_pause("paper", market, now[0])
    loss["pnl"] = "-1.01"
    state["positions"]["prior"] = {"qty": "1"}
    assert not engine.late_trend_loss_pause("paper", market, now[0])
    del state["positions"]["prior"]
    assert engine.late_trend_loss_pause("paper", market, now[0])
    assert not engine.late_trend_loss_pause("live", market, now[0])


def test_loss_pause_skips_paper_entry_without_consuming_attempt(rig):
    engine, _, now = rig
    now[0] = START + 620
    state = engine.state("paper")
    state["blotter"].append(dict(time=START, slug="prior", key="BTC-15", source="late_trend", pnl="-1"))
    engine.running["late_trend"] = True
    late_trend_streak(engine, now, offer=".85")
    market = engine.markets["btc-15-test"]
    assert engine.late_trend_decision(market)["baseline_ready"]
    state["late_trend_loss_pause"] = True
    assert "loss pause" in engine.late_trend_decision(market)["reason"]
    asyncio.run(engine.evaluate(market["slug"]))
    assert not state["orders"]


def test_funded_loss_pause_rechecks_after_preview(rig):
    engine, sdk, now = rig
    live = engine.state("live")

    async def preview(order, *, manual):
        live["blotter"].append(dict(time=START, slug="prior", key="BTC-15", source="late_trend", pnl="-1"))
        return "0"

    async def workflow():
        await connect_and_arm_manual(engine)
        await arm_auto(engine, strategies={"late_trend"}, tests={"late_trend_loss_pause"}, late_trend_percent=D(10),
                       hypervisor_cap=True, hypervisor_reference_balance=D(100))
        sdk.preview = preview
        now[0] = START + 620
        late_trend_streak(engine, now, side="DOWN", offer=".85")
        await engine.maintain()
        assert live["blotter"] and not live["orders"] and not sdk.sent
        assert "loss pause" in engine.funded_signals["BTC-15", "late_trend"]["status"]

    asyncio.run(workflow())
