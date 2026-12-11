from datetime import datetime
from decimal import Decimal

import pytest

from terminal import hypervisor
from terminal.engine import Ledger
from terminal.status_context import ET


def et(value):
    return datetime.fromisoformat(value).replace(tzinfo=ET).timestamp()


@pytest.mark.parametrize("clock,quadrant", [("10:14:59", 1), ("10:15:00", 2), ("10:30:00", 3),
                                            ("10:45:00", 4), ("11:00:00", 1)])
def test_quadrant_uses_clock_hour_across_round_lengths(clock, quadrant):
    now = et("2026-12-09T" + clock)
    for minutes in (5, 15, 60):
        start = now // (minutes * 60) * minutes * 60
        market = {"asset": "BTC", "minutes": minutes, "start": start, "end": start + minutes * 60, "target": "100"}
        sample = hypervisor.observe(market, None, {}, [], now)
        assert hypervisor.supported(market)
        assert sample["quadrant"] == quadrant and sample["seconds_elapsed"] == now - start
        assert hypervisor.entry(sample, "UP", "entry")[0] == 0


@pytest.mark.parametrize("clock,phase", [("2026-07-06T09:30", "Open window"), ("2026-12-09T15:55", "Close window"),
                                          ("2026-12-24T12:55", "Close window"), ("2026-12-24T13:15", "Off hours"),
                                          ("2026-12-25T09:30", "Closed"), ("2026-12-06T12:00", "Closed"),
                                          ("2029-03-05T10:00", "Calendar unavailable")])
def test_session_risk_across_dst_closures_and_calendar_coverage(clock, phase):
    assert hypervisor.session(et(clock)) == phase


def test_price_log_keeps_first_observation_and_separate_settlement_time(tmp_path):
    path = tmp_path / "test.sqlite"
    journal = Ledger(path)
    market = {"asset": "ETH", "minutes": 15, "slug": "round", "start": 0, "end": 900, "target": 100}
    now = 332
    book = {"open": True, "time": now, "source": "Synthetic", "bid": [(Decimal(".50"), 2)], "ask": [(Decimal(".51"), 2)]}
    history = {321: {"close": 100}, 331: {"close": 101}, 332: {"close": 999}, 333: {"close": 999}}
    sample = hypervisor.observe(market, book, history, [(322, Decimal(".48"))], now)
    assert sample["reference_price"] == 101 and sample["index_bps_s"] == pytest.approx(10)
    assert sample["contract_cents_s"] == pytest.approx(.25)
    stale = hypervisor.observe(market, book, history, [], now + 8)
    assert hypervisor.entry(stale, "UP", "entry")[0] == 0
    assert hypervisor.stop_reason(stale, "UP", Decimal(".10"), Decimal(".50")) is None
    journal.prices.save(market, sample, book, True)
    journal.prices.save(market, {**sample, "reference_price": 999}, book, True)
    assert not journal.prices.due(899)
    journal.conn.close()
    restored = Ledger(path)
    try:
        assert restored.prices.due(901) == ["round"]
        restored.prices.tried("round", 901)
        assert not restored.prices.due(902)
        restored.prices.settle("round", Decimal(1), 904)
        [row] = restored.prices.rows(0, 10)
        assert row["reference_price"] == 101 and row["time"] == now and row["demo"]
        assert row["outcome_up"] == "1" and row["outcome_received"] == 904
        assert row["book"]["ask"] == [["0.51", 2]]
    finally:
        restored.conn.close()


def test_sizing_combines_quadrant_session_side_and_round_buffers():
    ready = {"issue": None, "seconds_elapsed": 100, "seconds_left": 200, "spread": .01,
             "distance_bps": -4, "index_bps_s": -.15, "contract_cents_s": -.2, "quadrant": 2, "session": "Core hours"}
    assert hypervisor.entry(ready, "DOWN", "entry")[0] == Decimal(".50")
    assert hypervisor.entry(ready, "UP", "entry")[0] == 0
    for quadrant in (1, 4):
        near_open = {**ready, "quadrant": quadrant, "session": "Open window"}
        assert hypervisor.entry(near_open, "DOWN", "scale")[0] == Decimal(".25") * Decimal(".75") * Decimal(".50")
    for change in ({"seconds_elapsed": 14}, {"seconds_left": 30}, {"spread": .06}, {"contract_cents_s": .01}):
        assert hypervisor.entry({**ready, **change}, "DOWN", "entry")[0] == 0
    weak = {**ready, "distance_bps": -1}
    assert hypervisor.entry(weak, "DOWN", "entry")[0] == Decimal(".25")
    assert hypervisor.entry(weak, "DOWN", "re-entry")[0] == 0


def test_bid_stop_can_exit_with_missing_offer_and_no_reference():
    now = et("2026-12-09T10:42")
    market = {"asset": "BTC", "minutes": 15, "start": now - 720, "end": now + 180, "target": "100"}
    one_side = {"time": now, "observed": now, "open": True, "bid": [(Decimal(".42"), 1)], "ask": []}
    sample = hypervisor.observe(market, one_side, {}, [], now)
    assert hypervisor.entry(sample, "UP", "entry")[0] == 0
    assert hypervisor.stop_reason(sample, "UP", Decimal(".42"), Decimal(".53"))
    assert not hypervisor.stop_reason({**sample, "book_fresh": False}, "UP", Decimal(".42"), Decimal(".53"))
