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
