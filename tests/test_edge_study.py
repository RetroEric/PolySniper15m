import asyncio
import io
import json
from contextlib import ExitStack
from datetime import date

import httpx
import pytest

from research import edge_study
from research.edge_capture import Capture
from research.edge_replay import Events, Limits, Profile, Study, StudyEngine, frames, replay
from terminal.engine import D, reserve


def make_book(stamp):
    return dict(slug="round", bid=[(D(".78"), D(9))], ask=[(D(".80"), D(2))],
                open=True, observed=stamp, time=stamp, source="REST")


def make_order():
    return dict(id="1", study_id="d1", mode="paper", slug="round", key="ETH-15",
                source="late_trend", action="buy", side="UP", state="working",
                qty="3", filled="0", gross="0", fees="0", limit="0.80",
                expiry=110, end=900, submitted_at=100, exits={})


def test_delayed_partial_fill_and_reconciliation():
    now = [100]
    venue_payouts = {}
    stream = io.StringIO()
    engine = StudyEngine(lambda: now[0], venue_payouts, {}, Events(stream, "test"),
                         "holdout", "stress", "risk", Limits(D(5), D(10), D(20)))
    try:
        order = make_order()
        engine.markets["round"] = {"step": ".01"}
        engine.state("paper")["orders"]["1"] = order
        engine.books["round"] = make_book(now[0])
        assert engine.exposure("round") == (reserve(D(3), D(".8")),) * 2
        now[0] = 103
        engine.paper_match(order)
        assert order["state"] == "working"
        engine.books["round"] = make_book(now[0])
        engine.paper_match(order)
        assert D(order["filled"]) == 1
        assert order["state"] == "canceled"
        engine.paused.add(date(1969, 12, 31))
        now[0] = 900
        venue_payouts["round"] = D(1)
        asyncio.run(engine.manage_position("paper", engine.state("paper")["positions"]["round"]))
        assert not engine.state("paper")["positions"]
        assert D(engine.state("paper")["cash"]) - 100 == D(engine.state("paper")["blotter"][0]["pnl"])
        assert [json.loads(line)["kind"] for line in stream.getvalue().splitlines()] == [
            "fill", "order_terminal", "settlement",
        ]
    finally:
        engine.ledger.conn.close()


def test_spot_uses_receipt_time_and_discards_history_on_gap():
    with ExitStack() as stack:
        study = Study(date(2026, 12, 1), Limits(D(1), D(2), D(3)), Events(io.StringIO(), "test"), stack)
        engine = study.engines["holdout", "ordinary", "spot"]
        study.now = 100
        study.ingest("spot", dict(asset="ETH", time=101, price="2000"))
        study.ingest("spot", dict(asset="ETH", time=90, price="2000"))
        assert not study.spot["ETH"]
        study.ingest("spot", dict(asset="ETH", time=100, price="2000"))
        study.now = 131
        study.ingest("spot", dict(asset="ETH", time=131, price="2002"))
        study.ingest("spot", dict(asset="ETH", time=131, price="999"))
        assert engine.spot_context("ETH") == (0, D(".001"))
        study.ingest("gap", dict(source="coinbase", reason="disconnect"))
        assert engine.spot_context("ETH") == (None, None)


def test_replay_deduplicates_overlapping_frames(tmp_path):
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    data = {"version": 1, "kind": "gap", "received": 100,
            "data": {"source": "coinbase", "reason": "disconnect"}}
    for file in (first, second):
        file.write_text(json.dumps(data) + "\n")
    results = []
    for paths in ([first, second], [second, first]):
        output = io.StringIO()
        result = asyncio.run(replay(paths, date(2026, 12, 1), Limits(D(1), D(2), D(3)), output, "test"))
        results.append((result, output.getvalue()))
    assert results[0] == results[1]
    assert results[0][0]["gaps"][0]["count"] == 1


def test_compressed_capture_publishes_only_closed_stream(tmp_path):
    capture = Capture(tmp_path, compress=True)
    capture.write("gap", {"source": "test", "reason": "fixture"})
    assert not list(tmp_path.glob("*.jsonl.gz"))
    capture.close()
    [path] = tmp_path.glob("*.jsonl.gz")
    [(_, kind, data)] = frames(path)
    assert kind == "gap" and data["reason"] == "fixture"
    assert not list(tmp_path.glob("*.partial"))


def index_seed(start, asset="BTC", price=100):
    return [(start, "reference", dict(asset=asset, time=start - i, close=price)) for i in range(120, 0, -1)]


def test_snipe_exit_study_mirrors_entry_and_holds_past_the_target(tmp_path):
    start = 1797350400
    mkt = dict(slug="round", asset="BTC", minutes=15, start=start, end=start + 900,
               tick=".01", step=".01", minimum="1", target="95000")
    events = [(0, "market", mkt)]
    events.extend((0, "reference", dict(asset="BTC", time=start + i, close=95001)) for i in range(-120, 1))
    events.extend((i, "reference", dict(asset="BTC", time=start + i, close=95001)) for i in range(1, 22))
    for when, bid, ask in ((21, ".65", ".66"), (24, ".65", ".66"), (30, ".86", ".87"), (33, ".86", ".87")):
        book = dict(slug="round", time=start + when, observed=start + when, open=True, source="REST",
                    bid=[[bid, "50"]], ask=[[ask, "50"]])
        events.append((when, "book", book))
    events.append((905, "settlement", {"slug": "round", "payout": "0"}))
    path = tmp_path / "snipe.jsonl"
    path.write_text("".join(json.dumps(dict(received=start + t, kind=k, data=d)) + "\n" for t, k, d in events))
    output = io.StringIO()
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), output, "test",
                                profile=Profile("snipe")))
    partition = result["partitions"]["holdout"]
    for scenario in ("ordinary", "stress"):
        arms = partition["scenarios"][scenario]["arms"]
        assert arms["baseline"]["filled_entries"] == arms["no_target"]["filled_entries"] == 1
        assert arms["baseline"]["deployed_usd"] == arms["settlement_only"]["deployed_usd"]
        assert arms["baseline"]["net"] > 0 > arms["no_target"]["net"] == arms["settlement_only"]["net"]
        assert all(arms[name]["reconciled"] for name in ("baseline", "no_target", "settlement_only"))
    assert partition["status"]["no_target"] == "insufficient_evidence"
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert sum(row["kind"] == "shared_entry" for row in rows) == 4
    assert not any(row.get("arm") == "settlement_only" and row.get("action") == "sell" for row in rows)


@pytest.mark.parametrize("rebound,thin", [(False, False), (True, False), (False, True)])
def test_snipe_reversal_replay_shares_entries_and_prices_the_missed_recovery(tmp_path, rebound, thin):
    start = 1797350400
    market = dict(slug="btc", asset="BTC", minutes=15, start=start, end=start + 900,
                  tick=".01", step=".01", minimum=".01", target="100")
    events = index_seed(start, market["asset"]) + [(start, "market", market)]
    for second in range(56):
        now = start + second
        bid, ask = (".64", ".66") if second < 30 else (".39", ".41")
        if second >= 50:
            bid, ask = (".70", ".72") if rebound else (".20", ".22")
        # A short first fill leaves a tradable remainder above the floor for the next attempt.
        size = "2" if thin and 39 <= second <= 42 else "100"
        events.append((now, "reference", dict(asset="BTC", time=now, close=101 if second < 30 else 99)))
        events.append((now, "book", dict(slug="btc", time=now, observed=now, open=True, source="REST",
                                         bid=[[bid, size]], ask=[[ask, "100"]])))
    events.append((start + 905, "settlement", dict(slug="btc", payout=0)))
    path = tmp_path / "reversal.jsonl"
    path.write_text("".join(json.dumps(dict(received=t, kind=k, data=d)) + "\n" for t, k, d in events))
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("snipe-reversal")))
    holdout = result["partitions"]["holdout"]
    assert holdout["status"]["full_reversal"] == "insufficient_evidence"
    for scenario in holdout["scenarios"].values():
        base, full = (scenario["arms"][name] for name in ("baseline", "full_reversal"))
        assert base["filled_entries"] == full["filled_entries"] == 1
        assert base["deployed_usd"] == full["deployed_usd"]
        assert base["reconciled"] and full["reconciled"]
        assert full["filled_sell_orders_by_exit"] == {"Snipe reversal": 2 if thin else 1}
        assert full["short_sell_orders_by_exit"] == ({"Snipe reversal": 1} if thin else {})
        assert (full["net"] < base["net"] if rebound else full["net"] > base["net"])


@pytest.mark.parametrize("payout", [0, 1])
def test_snipe_runner_replay_leaves_only_paid_for_quantity_to_settle(tmp_path, payout):
    start = 1797350400
    market = dict(slug="btc", asset="BTC", minutes=15, start=start, end=start + 900,
                  tick=".01", step=".01", minimum=".01", target="100")
    frames = index_seed(start, market["asset"]) + [(start, "market", market)]
    for second in range(36):
        now = start + second
        frames.append((now, "reference", dict(asset="BTC", time=now, close=100 + second / 10)))
        bid, ask = (".64", ".66") if second < 30 else (".85", ".86")
        frames.append((now, "book", dict(slug="btc", time=now, observed=now, open=True, source="REST",
                                         bid=[[bid, "100"]], ask=[[ask, "100"]])))
    frames.append((start + 905, "settlement", dict(slug="btc", payout=payout)))
    path = tmp_path / "runner.jsonl"
    path.write_text("".join(json.dumps(dict(received=t, kind=k, data=d)) + "\n" for t, k, d in frames))
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(5), D(10), D(20)), io.StringIO(), "test",
                                profile=Profile("snipe-runner", budget=D(5))))
    for scenario in result["partitions"]["holdout"]["scenarios"].values():
        base, runner = (scenario["arms"][name] for name in ("baseline", "runner"))
        assert base["deployed_usd"] == runner["deployed_usd"]
        assert base["reconciled"] and runner["reconciled"]
        assert base["filled_sell_orders_by_exit"] == {"Snipe take profit": 1}
        assert runner["filled_sell_orders_by_exit"] == {"Snipe cost recovery": 1}
        assert runner["net"] >= 0
        assert (runner["net"] > base["net"]) == bool(payout)


@pytest.mark.parametrize("wins", [True, False])
def test_snipe_scale_replay_compares_single_and_staged_entries_after_latency(tmp_path, wins):
    start = 1797350400
    market = dict(slug="eth", asset="ETH", minutes=15, start=start, end=start + 900,
                  tick=".01", step=".01", minimum=".01", target="100")
    events = index_seed(start, market["asset"]) + [(start, "market", market)]
    for second in range(56):
        now = start + second
        events.append((now, "reference", dict(asset="ETH", time=now, close=100 + second / 10)))
        bid, ask = (".64", ".66") if second < 40 else (".71", ".72")
        if second >= 50:
            bid, ask = (".85", ".86") if wins else (".22", ".23")
        events.append((now, "book", dict(slug="eth", time=now, observed=now, open=True, source="REST",
                                         bid=[[bid, "100"]], ask=[[ask, "100"]])))
    events.append((start + 905, "settlement", dict(slug="eth", payout=int(wins))))
    path = tmp_path / "scale.jsonl"
    path.write_text("".join(json.dumps(dict(received=t, kind=k, data=d)) + "\n" for t, k, d in events))
    stream = io.StringIO()
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D("7.5"), D(15), D(20)), stream, "test",
                                profile=Profile("snipe-scale", budget=D(5))))
    for scenario in result["partitions"]["holdout"]["scenarios"].values():
        base, larger, scale = (scenario["arms"][name] for name in ("baseline", "larger_entry", "scale_in"))
        assert all(arm["reconciled"] for arm in (base, larger, scale))
        assert base["filled_entries"] == larger["filled_entries"] == 1
        assert scale["filled_entries"] == 2 and scale["scale_orders"] == scale["filled_scale_orders"] == 1
        assert 4 < base["deployed_usd"] <= 5 < larger["deployed_usd"] <= D("7.50")
        assert scale["deployed_usd"] == base["deployed_usd"] + scale["scale_cost_usd"]
        assert 2 < scale["scale_cost_usd"] <= base["deployed_usd"] / 2
        if wins:
            assert scale["net"] > base["net"] > 0
            assert scale["filled_sell_orders_by_exit"] == {"Snipe take profit": 1}
        else:
            assert scale["net"] == -scale["deployed_usd"] < base["net"] < 0
    assert result["partitions"]["holdout"]["status"]["scale_in"] == "insufficient_evidence"


def test_snipe_chop_study_only_enters_on_fresh_aligned_index_trends(tmp_path):
    start = 1797350400
    path = tmp_path / "snipe-chop.jsonl"
    index_paths = {
        "up": lambda sec: 100 + sec / 10,
        "down": lambda sec: 100 - sec / 10,
        "range": lambda sec: 100 + (-1) ** sec,
        "opposes_quote": lambda sec: 100 - sec / 10,
        "losing_side": lambda sec: 90 + sec / 10,
        "gap": lambda sec: 100 + sec / 10,
        "stale": lambda sec: 100 + sec / 10,
    }
    with path.open("w") as stream:
        def write(t, kind, data):
            stream.write(json.dumps(dict(received=t, kind=kind, data=data)) + "\n")

        for slug, close_at in index_paths.items():
            market = dict(slug=slug, asset="BTC", minutes=15, start=start, end=start + 900,
                          tick=".01", step=".01", minimum="1", target="100")
            write(start, "market", market)
            bid, ask = (".34", ".35") if slug == "down" else (".65", ".66")
            for t, kind, data in index_seed(start):
                write(t, kind, data)
            for elapsed in range(46):
                t = start + elapsed
                if not (slug == "gap" and elapsed == 20 or slug == "stale" and elapsed > 30):
                    write(t, "reference", dict(asset="BTC", time=t, close=close_at(elapsed)))
                if elapsed >= (38 if slug == "stale" else 20):
                    write(t, "book", dict(slug=slug, time=t, observed=t, open=True, source="REST",
                                          bid=[[bid, "50"]], ask=[[ask, "50"]]))
            write(start + 900, "settlement", dict(slug=slug, payout="1" if slug == "up" else "0"))
            start += 900

    output = io.StringIO()
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(20)), output, "test",
                                profile=Profile("snipe-chop")))
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    holdout = result["partitions"]["holdout"]
    assert holdout["status"]["trend_filter"] == "insufficient_evidence"
    for scenario, report in holdout["scenarios"].items():
        arms = report["arms"]
        assert set(arms["baseline"]["net_by_market"]) == set(index_paths) - {"range", "stale"}
        assert arms["trend_filter"]["filled_entries"] == 2
        assert set(arms["trend_filter"]["net_by_market"]) == {"up", "down"}
        assert arms["baseline"]["reconciled"] and arms["trend_filter"]["reconciled"]
        filtered = [r for r in rows if r.get("scenario") == scenario and r.get("arm") == "trend_filter"
                    and r["kind"] == "submitted" and r["action"] == "buy"]
        assert {(r["side"], int(r["time"]) % 900) for r in filtered} == {("UP", 30), ("DOWN", 30)}


def test_snipe_range_study_compares_legacy_entries_with_centered_and_offset_targets(tmp_path):
    start = 1797350400
    events = []
    for slug, target in (("center", "100"), ("offset", "98")):
        events.extend(index_seed(start))
        events.append((start, "market", dict(slug=slug, asset="BTC", minutes=15, start=start,
                                             end=start + 900, tick=".01", step=".01", minimum="1", target=target)))
        for i in range(31):
            t = start + i
            events.append((t, "reference", dict(asset="BTC", time=t, close=100 + (-1) ** i)))
            events.append((t, "book", dict(slug=slug, time=t, observed=t, open=True, source="REST",
                                           bid=[[".65", "50"]], ask=[[".66", "50"]])))
        events.append((start + 900, "settlement", dict(slug=slug, payout=1)))
        start += 900
    path = tmp_path / "range.jsonl"
    path.write_text("".join(json.dumps(dict(received=t, kind=k, data=d)) + "\n" for t, k, d in events))
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("snipe-range")))
    for scenario in result["partitions"]["holdout"]["scenarios"].values():
        arms = scenario["arms"]
        assert set(arms["baseline"]["net_by_market"]) == {"center", "offset"}
        assert set(arms["range_filter"]["net_by_market"]) == {"offset"}


def test_snipe_edge_replay_requires_value_at_decision_and_depth_after_delay(tmp_path):
    start = 1797350400
    path = tmp_path / "snipe-edge.jsonl"
    with path.open("w") as stream:
        def write(t, kind, data):
            stream.write(json.dumps(dict(received=t, kind=kind, data=data)) + "\n")

        for slug, target in (("aligned", "3000"), ("opposed", "3100")):
            write(start, "market", dict(slug=slug, asset="ETH", minutes=15, start=start, end=start + 900,
                                        tick=".01", step=".01", minimum=".01", target=target))
            for t, kind, data in index_seed(start, "ETH", 3000):
                write(t, kind, data)
            for elapsed in range(66):
                t = start + elapsed
                write(t, "reference", dict(asset="ETH", time=t, close=3000 + elapsed))
                if elapsed >= 60:
                    size = "50" if elapsed == 60 else "2"
                    write(t, "book", dict(slug=slug, time=t, observed=t, open=True, source="REST",
                                          bid=[[".65", "50"]], ask=[[".66", size]]))
            write(start + 900, "settlement", dict(slug=slug, payout=int(slug == "aligned")))
            start += 900

    output = io.StringIO()
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), output, "test",
                                profile=Profile("snipe-edge")))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 2 and holdout["status"]["fee_edge"] == "insufficient_evidence"
    for scenario, expected_size in (("ordinary", 2), ("stress", 1)):
        arms = holdout["scenarios"][scenario]["arms"]
        base, filtered = arms["baseline"], arms["fee_edge"]
        assert base["filled_entries"] == 2 and filtered["filled_entries"] == 1
        assert base["reconciled"] and filtered["reconciled"]
        assert filtered["net_by_market"] == {"aligned": base["net_by_market"]["aligned"]}
        assert filtered["net"] + filtered["deployed_usd"] == expected_size
        assert filtered["net_per_eligible_round"] == filtered["net"] / 2
        assert arms["no_trade"]["net"] == 0
    decisions = [r for r in map(json.loads, output.getvalue().splitlines())
                 if r["kind"] == "risk_decision" and r["arm"] == "fee_edge"]
    assert len(decisions) == 2 and all(D(r["fee_edge"]["edge"]) >= D(".01") for r in decisions)


def late_trend_capture(tmp_path, assets, *, cheaper_after=None, narrow_after=None, drop_after=None, payout="1"):
    start = 1797350400
    path = tmp_path / "late.jsonl"
    with path.open("w") as stream:
        def write(t, kind, data):
            stream.write(json.dumps(dict(received=t, kind=kind, data=data)) + "\n")

        for index, asset in enumerate(assets):
            slug = f"{asset}-round" + (str(index) if asset in assets[:index] else "")
            write(start, "market", dict(slug=slug, asset=asset, minutes=15, start=start, end=start + 900,
                                        tick=".01", step=".01", minimum="1", target="2900"))
            for elapsed in range(540, 631):
                t = start + elapsed
                write(t, "reference", dict(asset=asset, time=t, close=3000 + elapsed / 100))
                bid, ask = ((".84", ".86") if cheaper_after is not None and elapsed >= cheaper_after
                            else (".95", ".97"))
                if narrow_after is not None and elapsed >= narrow_after:
                    bid, ask = ".84", ".85"
                if drop_after is not None and elapsed >= drop_after:
                    bid, ask = ".69", ".71"
                write(t, "book", dict(slug=slug, time=t, observed=t, open=True, source="REST",
                                      bid=[[bid, "50"]], ask=[[ask, "50"]]))
            result = payout[asset] if isinstance(payout, dict) else payout
            write(start + 903, "settlement", dict(slug=slug, payout=result))
            start += 1800
    return path


@pytest.mark.parametrize("payout", ["1", "0"])
def test_late_trend_hypervisor_replay_measures_recovery_and_larger_loss(tmp_path, payout):
    path = late_trend_capture(tmp_path, ["ETH", "BTC"], cheaper_after=590, drop_after=616, payout=payout)
    output = io.StringIO()
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), output, "test",
                                profile=Profile("late-trend-hypervisor", slow=True, rug=True)))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 2 and holdout["status"]["cap_only"] == "insufficient_evidence"
    for scenario in holdout["scenarios"].values():
        baseline, candidate = (scenario["arms"][key] for key in ("baseline", "cap_only"))
        assert baseline["reconciled"] and candidate["reconciled"]
        assert baseline["closed_rounds"] == candidate["closed_rounds"] == 2
        assert baseline["deployed_usd"] == candidate["deployed_usd"] > 0
        assert baseline["net"] < 0
        if payout == "1":
            assert candidate["net"] > 0 and candidate["winning_rounds"] == 2
        else:
            assert candidate["net"] == -candidate["deployed_usd"] < baseline["net"]
    exits = [r for r in map(json.loads, output.getvalue().splitlines()) if r["kind"] == "position_close"]
    assert len(exits) == 4 and all(r["arm"] == "baseline" and r["reason"] == "Hypervisor stop" for r in exits)


@pytest.mark.parametrize("payout", ["0", "1"])
def test_late_trend_risk_cap_compares_fixed_and_remaining_risk(tmp_path, payout):
    path = late_trend_capture(tmp_path, ["ETH", "BTC"], cheaper_after=590, payout=payout)
    output = io.StringIO()
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), output, "test",
                                profile=Profile("late-trend-risk-cap", slow=True, rug=True)))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 2 and holdout["status"]["risk_cap"] == "insufficient_evidence"
    for scenario in holdout["scenarios"].values():
        baseline, fixed, capped = (scenario["arms"][key] for key in ("baseline", "fixed_cap", "risk_cap"))
        comparison = scenario["comparisons"]["risk_cap"]
        assert comparison["vs_fixed_cap"]["net_improvement"] == capped["net"] - fixed["net"]
        assert not comparison["gates"]["beats_fixed_cap"]
        assert all(row["reconciled"] and row["closed_rounds"] == 2 for row in (baseline, fixed, capped))
        assert baseline["deployed_usd"] > fixed["deployed_usd"] >= capped["deployed_usd"]
        if payout == "0":
            assert baseline["net"] < fixed["net"] < capped["net"] < 0
        else:
            assert baseline["net"] > fixed["net"] == capped["net"] > 0
    decisions = [r for r in map(json.loads, output.getvalue().splitlines())
                 if r["kind"] == "risk_decision" and r["arm"] == "risk_cap"]
    assert len(decisions) == 4 and all(D(r["worst_cost"]) <= D(r["late_trend_risk"]["cap"]) for r in decisions)


@pytest.mark.parametrize("narrow_after", [None, 615, 620])
def test_price_size_replay_waits_for_lower_offer_and_compares_each_control(tmp_path, narrow_after):
    path = late_trend_capture(tmp_path, ["ETH", "BTC"], cheaper_after=590, narrow_after=narrow_after,
                              payout={"ETH": "0", "BTC": "1"})
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("late-trend-price-size", slow=True, rug=True)))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 2
    assert set(holdout["status"].values()) == {"insufficient_evidence"}
    for name, scenario in holdout["scenarios"].items():
        arms, comparisons = scenario["arms"], scenario["comparisons"]
        # At 620 the Hypervisor clears at 628. The recording ends before the stressed arrival at 631.
        fills = narrow_after is not None and (narrow_after < 620 or name == "ordinary")
        assert arms["baseline"]["closed_rounds"] == 2
        assert arms["baseline"]["loss_to_win_ratio"] > 1
        assert arms["baseline"]["break_even_win_pct"] > arms["baseline"]["nonflat_win_pct"] == 50
        for arm, controls in (("narrow_fixed_cap", ["fixed_cap", "narrow"]),
                              ("narrow_risk_cap", ["fixed_cap", "risk_cap", "narrow", "narrow_fixed_cap"])):
            for control in controls:
                pair = comparisons[arm][f"vs_{control}"]
                assert pair["net_improvement"] == arms[arm]["net"] - arms[control]["net"]
                assert not comparisons[arm]["gates"][f"beats_{control}"]
        for wide, narrow in (("baseline", "narrow"), ("fixed_cap", "narrow_fixed_cap"),
                             ("risk_cap", "narrow_risk_cap")):
            result = arms[narrow]
            assert result["reconciled"] and arms[wide]["reconciled"]
            assert result["net_per_eligible_round"] == result["net"] / 2
            if not fills:
                assert result["filled_entries"] == result["net"] == 0
                assert result["break_even_win_pct"] is result["loss_to_win_ratio"] is None
            else:
                assert result["closed_rounds"] == 2 and result["winning_rounds"] == 1
                assert result["loss_to_win_ratio"] < arms[wide]["loss_to_win_ratio"]
        if fills:
            assert arms["narrow"]["deployed_usd"] > arms["narrow_fixed_cap"]["deployed_usd"]
            assert arms["narrow_fixed_cap"]["deployed_usd"] > arms["narrow_risk_cap"]["deployed_usd"]


def test_late_trend_btc_only_keeps_skipped_eth_winner_in_comparison(tmp_path):
    path = late_trend_capture(tmp_path, ["ETH", "BTC"])
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("late-trend-markets")))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 2
    for scenario in holdout["scenarios"].values():
        baseline, candidate = (scenario["arms"][key] for key in ("baseline", "btc_only"))
        assert baseline["filled_entries"] == 2 and candidate["filled_entries"] == 1
        assert candidate["net_by_market"] == {"BTC-round": baseline["net_by_market"]["BTC-round"]}
        assert candidate["net_per_eligible_round"] == candidate["net"] / 2
        assert scenario["comparisons"]["btc_only"]["net_improvement"] == -baseline["net_by_market"]["ETH-round"]
        assert candidate["reconciled"] and baseline["reconciled"]


@pytest.mark.parametrize("cheaper_after", [None, 620])
def test_late_trend_offer_band_replays_skips_and_later_qualifying_quotes(tmp_path, cheaper_after):
    path = late_trend_capture(tmp_path, ["ETH"], cheaper_after=cheaper_after)
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("late-trend-offer-band")))
    holdout = report["partitions"]["holdout"]
    assert holdout["scored_rounds"] == 1 and holdout["status"]["offer_band"] == "insufficient_evidence"
    for scenario in holdout["scenarios"].values():
        baseline, candidate = (scenario["arms"][key] for key in ("baseline", "offer_band"))
        assert baseline["filled_entries"] == 1 and baseline["reconciled"] and candidate["reconciled"]
        gates = scenario["comparisons"]["offer_band"]["gates"]
        if cheaper_after is None:
            assert candidate["closed_rounds"] == candidate["filled_entries"] == 0
            assert candidate["win_pct"] is None and not gates["win_rate_target"]
            assert candidate["net_per_eligible_round"] == 0
        else:
            assert candidate["closed_rounds"] == candidate["winning_rounds"] == 1
            assert candidate["win_pct"] == 100 and gates["win_rate_target"]
            assert candidate["net"] > baseline["net"] > 0


def test_late_trend_fee_edge_skips_a_baseline_fill_on_eth(tmp_path):
    path = late_trend_capture(tmp_path, ["ETH"])
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("late-trend-edge")))
    arms = report["partitions"]["holdout"]["by_asset"]["ETH"]["scenarios"]["ordinary"]["arms"]
    assert arms["baseline"]["filled_entries"] == 1
    assert arms["fee_edge"]["filled_entries"] == 0
    assert arms["fee_edge"]["entry_skip_events"]["fee_or_depth_edge"] > 0
    assert arms["baseline"]["calibration"]["samples"] == arms["fee_edge"]["calibration"]["samples"] == 1


def test_smollm_replay_makes_one_decision_and_keeps_the_same_controls(tmp_path):
    path = late_trend_capture(tmp_path, ["BTC", "ETH"], cheaper_after=540)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        data = row["data"]
        if row["kind"] == "market":
            start = data["start"]
        elapsed = row["received"] - start
        if row["kind"] == "book" and elapsed < 606:
            data.update(bid=[[".82", "50"]], ask=[[".84", "50"]])
        if row["kind"] == "reference" and data["asset"] == "ETH":
            # Prior half-minute down, current half-minute strongly up, last 10s slightly down.
            # This differs from always accepting an improving contract midpoint.
            if elapsed < 570:
                data["close"] = 3006.5 - (elapsed - 540) / 30
            elif 600 <= elapsed <= 610:
                data["close"] = 3005.99 - (elapsed - 599) / 1000
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    output = io.StringIO()
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), output, "test",
                                profile=Profile("late-trend-smollm")))
    holdout = result["partitions"]["holdout"]
    assert holdout["status"]["smollm"] == "insufficient_evidence"
    assert holdout["scored_rounds"] == 2
    assert len(result["profile"]["smollm"]["votes"]) == 27
    for scenario in holdout["scenarios"].values():
        arms = scenario["arms"]
        assert arms["baseline"]["filled_entries"] == arms["contract_momentum"]["filled_entries"] == 2
        assert arms["smollm"]["filled_entries"] == 1
        assert arms["smollm"]["net_by_market"] == {"BTC-round": arms["baseline"]["net_by_market"]["BTC-round"]}
        assert arms["smollm"]["entry_skip_events"]["smollm_veto"] == 1
        assert arms["smollm"]["momentum_decisions"] == 2
        assert arms["smollm"]["differences_from_contract_rule"] == 1
        assert not scenario["comparisons"]["smollm"]["gates"]["beats_contract_momentum"]
        assert all(arms[a]["reconciled"] for a in ("baseline", "contract_momentum", "smollm"))
    events = [json.loads(line) for line in output.getvalue().splitlines()]
    model = [row for row in events if row["kind"] == "momentum_decision" and row["arm"] == "smollm"]
    assert len(model) == 4
    assert all(row["reference_time"] < row["time"] and row["book_time"] <= row["time"] for row in model)
    assert {row["signals"]: row["allow"] for row in model} == {
        "positive positive positive": True, "negative negative positive": False,
    }


@pytest.mark.parametrize("price,limit,reason", [(None, 3, "fee_or_depth_edge"), (540, 1, "market_exposure_limit")])
def test_smollm_never_overrides_earlier_gates(tmp_path, price, limit, reason):
    path = late_trend_capture(tmp_path, ["ETH"], cheaper_after=price)
    output = io.StringIO()
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(limit), D(6), D(10)), output, "test",
                                profile=Profile("late-trend-smollm")))
    assert '"momentum_decision"' not in output.getvalue()
    for scenario in result["partitions"]["holdout"]["scenarios"].values():
        for arm in ("smollm", "contract_momentum", "baseline"):
            assert scenario["arms"][arm]["entry_orders"] == 0
            assert scenario["arms"][arm]["entry_skip_events"][reason] > 0


@pytest.mark.parametrize("model_reply", [
    "not json",
    '{"observations":[{"statement":"Unsupported","evidence":["unknown"]}]}',
])
def test_malformed_ollama_output_keeps_metrics(tmp_path, monkeypatch, model_reply):
    (tmp_path / "report.json").write_text('{"run_id":"test","partitions":{},"gaps":[]}')
    (tmp_path / "events.jsonl").write_text('{"run_id":"test","event_id":"known","kind":"data_gap"}\n')
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"message": {"content": model_reply}}))
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(edge_study.httpx, "Client", lambda **kwargs: client)
    result = edge_study.summary(tmp_path, "test")
    assert result["partitions"] == {}
    assert result["ollama"]["status"] == "failed"


def test_ollama_references_map_to_original_event_ids(monkeypatch):
    def respond(request):
        payload = json.loads(request.content)
        field = payload["format"]["$defs"]["Observation"]["properties"]["evidence"]["items"]
        assert field["enum"] == ["1"]
        content = '{"observations":[{"statement":"Coinbase disconnected","evidence":["1"]}]}'
        return httpx.Response(200, json={"message": {"content": content}})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(edge_study.httpx, "Client", lambda **kwargs: client)
    result = edge_study.ollama_notes("test", {}, [{"event_id": "run:95", "kind": "data_gap"}])
    assert result["observations"][0]["evidence"] == ["run:95"]


def test_exit_comparison_mirrors_partial_entry_and_reports_missing_settlement():
    with ExitStack() as stack:
        study = Study(date(1969, 12, 31), Limits(D(1), D(2), D(3)),
                      Events(io.StringIO(), "test"), stack, compare_exits=True)
        study.now = 103
        study.ingest("market", {"slug": "round", "asset": "ETH", "minutes": 15, "start": 0, "end": 900,
                                "step": ".01", "target": "2000"})
        baseline = study.engines["holdout", "stress", "baseline"]
        order = make_order()
        baseline.state("paper")["orders"]["1"] = order
        baseline.books["round"] = make_book(103)
        baseline.paper_match(order)
        for follower in baseline.exit_followers:
            assert follower.state("paper")["positions"] == baseline.state("paper")["positions"]
            assert follower.state("paper")["cash"] == baseline.state("paper")["cash"]
        report = study.exit_report("stress")
        assert report["missing_settlements"] == ["round"]
        assert report["shared_entry_fills"] == 1
        assert report["training_rounds"] == 0


def test_exit_study_knn_freezes_labels_at_cutoff():
    with ExitStack() as stack:
        study = Study(date(2026, 12, 1), Limits(D(1), D(2), D(3)),
                      Events(io.StringIO(), "test"), stack, compare_exits=True)
        model = study.engines["development", "ordinary", "knn"].knn
        cutoff = model.training_cutoff
        market = {"asset": "ETH", "minutes": 15, "start": cutoff - 1000, "end": cutoff - 100}
        vector = (1., .2, .3)
        for index in range(12):
            slug = str(index)
            model.observe({**market, "slug": slug}, "UP", 0, vector, .85, cutoff - 200)
            model.settle(slug, 0, cutoff - 1 if index < 11 else cutoff)
        heldout = study.engines["holdout", "ordinary", "knn"].knn
        test_market = {**market, "slug": "test", "start": cutoff, "end": cutoff + 900}
        assert not heldout.observe(test_market, "UP", 1, vector, .85, cutoff + 60)
        model.observe({**market, "slug": "extra"}, "UP", 0, vector, .85, cutoff - 200)
        model.settle("extra", 0, cutoff - 1)
        assert heldout.observe(test_market, "UP", 2, vector, .85, cutoff + 120)


def test_snipe_recovery_replay_two_stops_then_one_target(tmp_path):
    events = []
    for i in range(3):
        start = 1797350400 + 900 * i
        slug = f"eth-{i}"
        market = dict(slug=slug, asset="ETH", minutes=15, start=start, end=start + 900,
                      tick=".01", step=".01", minimum=".01", target="100")
        events.append((start, "market", market))
        events.extend(index_seed(start, "ETH", 101))
        for second in range(50):
            now = start + second
            events.append((now, "reference", dict(asset="ETH", time=now, close=101)))
            bid, ask = (".64", ".66") if second < 35 else ((".85", ".86") if i == 2 else (".61", ".63"))
            events.append((now, "book", dict(slug=slug, time=now, observed=now, open=True, source="REST",
                                             bid=[[bid, "100"]], ask=[[ask, "100"]])))
        events.append((start + 905, "settlement", dict(slug=slug, payout=int(i == 2))))
    path = tmp_path / "recovery.jsonl"
    path.write_text("".join(json.dumps(dict(received=t, kind=k, data=d)) + "\n" for t, k, d in sorted(events, key=lambda row: row[0])))
    result = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("snipe-recovery")))
    for scenario in result["partitions"]["holdout"]["scenarios"].values():
        fixed, recovery = (scenario["arms"][name] for name in ("fixed_stop", "recovery"))
        assert fixed["reconciled"] and recovery["reconciled"]
        assert recovery["filled_sell_orders_by_exit"] == {"Stop loss": 2, "Snipe take profit": 1}
        assert recovery["deployed_usd"] > fixed["deployed_usd"]
        assert recovery["max_realized_drawdown"] > fixed["max_realized_drawdown"]
        assert recovery["net"] > max(0, fixed["net"])


@pytest.mark.parametrize("payout", ["0", "1"])
def test_loss_pause_replay_uses_known_settlement(tmp_path, payout):
    path = late_trend_capture(tmp_path, ["BTC", "BTC"], cheaper_after=590, payout=payout)
    report = asyncio.run(replay([path], date(2026, 12, 15), Limits(D(3), D(6), D(10)), io.StringIO(), "test",
                                profile=Profile("late-trend-loss-pause", slow=True, rug=True)))
    for scenario in report["partitions"]["holdout"]["scenarios"].values():
        baseline, pause = (scenario["arms"][key] for key in ("baseline", "loss_pause"))
        assert baseline["reconciled"] and pause["reconciled"]
        assert baseline["closed_rounds"] == 2
        assert pause["closed_rounds"] == (1 if payout == "0" else 2)
