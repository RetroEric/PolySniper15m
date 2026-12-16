import asyncio
from types import SimpleNamespace

import httpx

from terminal import stats_log
from terminal.app import create_app
from terminal.auth import password_hash
from terminal.engine import Engine, Ledger
from terminal.trade_context import round_scorecard


def test_round_scorecard_keeps_closed_snipe_before_manual_reentry():
    exit_leg = dict(slug="round", key="BTC-15", source="snipe", qty="2", time=1800000000, pnl="-0.50")
    buy = dict(slug="round", action="buy", source="snipe", filled="2", gross="1.30", fees="0.03")

    def scores(**holding):
        return round_scorecard([exit_leg], [buy], [dict(slug="round", **holding)])["overall"]

    closed = scores(source="manual_desk")
    assert closed["losses"] == closed["rounds_with_matched_entry_cost"] == 1
    assert str(closed["net_usd"]) == "-0.50"
    assert scores(source="snipe")["rounds"] == 0
    assert scores()["rounds"] == 0


def test_samples_retention_and_authenticated_api(tmp_path):
    now = [1_800_000_000.0]
    engine = Engine(Ledger(tmp_path / "ledger.sqlite"), SimpleNamespace(signer=None), clock=lambda: now[0])
    store = stats_log.StatsLog(engine.ledger.conn)
    engine.active["BTC-15"] = "test-round"
    engine.books["test-round"] = {"time": now[0] - 2, "open": True, "source": "test"}
    store.sample(engine)
    store.sample(engine)
    assert len(store.read(now[0], 1)) == 1
    sample = store.read(now[0], 1)[0]
    assert sample["markets"]["BTC-15"]["book_usable"] is True
    assert sample["markets"]["BTC-15"]["book_age_seconds"] == 2
    assert sample["worker_age_seconds"] is None
    assert sample["modes"]["paper"]["closed_trades"] == 0
    salt = bytes(16)
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash("diagnostic-test-password", salt).hex()}
    app = create_app(tmp_path / "app.sqlite", supplied_engine=engine, credentials=credentials)
    base = "http://127.0.0.1:8787"

    async def check_api():
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            assert (await client.get("/api/stats-log")).status_code == 401
            await client.post("/login", data={"username": "operator", "password": "diagnostic-test-password"}, headers={"Origin": base})
            response = await client.get("/api/stats-log?hours=1")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["samples"][0]["markets"]["BTC-15"]["slug"] == "test-round"
            assert (await client.get("/api/stats-log?hours=169")).status_code == 422

    asyncio.run(check_api())
    now[0] += stats_log.RETENTION + 60
    store.sample(engine)
    assert engine.ledger.conn.execute("SELECT count(*) FROM diagnostic_stats").fetchone()[0] == 1
    engine.ledger.conn.close()


def test_rebate_audit_counts_completed_usd_credits_once():
    import asyncio

    from research.reconcile import REBATE, rebate_credits

    def row(ref, value, currency="USD", status="COMPLETED"):
        return dict(type=REBATE, accountBalanceChange={
            "transactionId": ref, "status": f"ACCOUNT_BALANCE_CHANGE_STATUS_{status}",
            "amount": {"currency": currency, "value": value}, "createTime": "2026-12-15T12:00:00Z",
        })

    class Account:
        async def request(self, method, path, *, signed, params):
            assert method == "GET" and signed and path == "/v1/portfolio/activities"
            posted = row("one", "2.50")
            if params.get("cursor") == "second":
                return dict(activities=[posted, row("other-currency", "10", "CAD")], eof=True)
            return dict(activities=[posted, row("pending", "7.25", status="PENDING")], nextCursor="second", eof=False)

    result = asyncio.run(rebate_credits(Account(), 1797280000, 1797390000))
    assert str(result["posted_usd"]) == "2.50"
    assert result["statuses"]["ACCOUNT_BALANCE_CHANGE_STATUS_PENDING"] == 1


def test_context_export_from_existing_ledger(tmp_path):
    import io
    import json
    import zipfile

    now = 1_800_000_000
    path = tmp_path / "existing ledger.sqlite"
    ledger = Ledger(path)
    secret = "private-value-do-not-export"
    paper = ledger.data["paper"]
    paper["schedule"] = {"late_trend": "08:15", "snipe": "16:30"}
    paper["blotter"] = [
        {"time": now - age, "key": "BTC-15", "side": "UP", "slug": "test-round",
         "reason": "Settlement", "source": "snipe", "fees": "0.01", "pnl": amount,
         "held_seconds": 100, "private": secret}
        for age, amount in [(1, "-0.50"), (10, "-2.00"), (900000, "1.25"), (5, "0")]
    ]
    paper["win_rate_reset_index"] = 4
    ledger.save("paper")
    live = ledger.data["live"]
    live["account"] = secret
    live["events"] = [{"message": secret}]
    live["orders"][secret] = {"id": secret, "venue_id": secret, "message": secret, "state": "filled",
                              "slug": "test-round", "action": "buy", "filled": "2"}
    live["positions"]["test-round"] = {"slug": "test-round", "qty": "2", "basis": "1", "end": now + 60, "private": secret}
    live["orders"]["blocked"] = dict(slug="test-round", action="sell", state="rejected", filled="0",
                                     dispatch_block="deadline", message=secret)
    ledger.save("live")
    ledger.conn.close()
    engine = Engine(Ledger(path), SimpleNamespace(signer=None), clock=lambda: now)
    store = stats_log.StatsLog(engine.ledger.conn)
    # Pre-upgrade diagnostic rows have no settings.
    old = stats_log.snapshot(engine)
    for mode in old["modes"].values():
        mode.pop("settings")
    old.update(version=1, time=now - 60, private=secret)
    with store.conn:
        store.conn.execute("INSERT INTO diagnostic_stats VALUES (?,?,?)",
                           (now // 60 - 1, now - 60, json.dumps(old, default=str)))
    store.sample(engine)
    credentials = {"username": "operator", "salt": bytes(16).hex(),
                   "hash": password_hash("context-test-password", bytes(16)).hex()}
    app = create_app(path, supplied_engine=engine, credentials=credentials)
    base = "http://127.0.0.1:8787"

    async def download():
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            route = "/api/trade-context.zip"
            assert (await client.get(route)).status_code == 401
            await client.post("/login", data={"username": "operator", "password": "context-test-password"},
                              headers={"Origin": base})
            before = engine.ledger.conn.total_changes
            response = await client.get(route)
            assert engine.ledger.conn.total_changes == before
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["content-type"] == "application/zip"
            assert "polysniper-context-" in response.headers["content-disposition"]
            return response.content

    with zipfile.ZipFile(io.BytesIO(asyncio.run(download()))) as archive:
        assert archive.testzip() is None
        assert all(secret.encode() not in archive.read(name) for name in archive.namelist())
        stats = json.loads(archive.read("stats.json"))
        assert stats["samples"] == 2
        samples = [json.loads(line) for line in archive.read("diagnostics.ndjson").splitlines()]
        assert samples[1]["modes"]["paper"]["settings"]["schedule"] == paper["schedule"]
        assert any(json.loads(line).get("dispatch_block") == "deadline"
                   for line in archive.read("live/orders.ndjson").splitlines())
        assert len(archive.read("paper/exits.ndjson").splitlines()) == 4
        assert not archive.read("live/exits.ndjson")
        assert json.loads(archive.read("live/positions.ndjson"))["qty"] == "2"
        assert stats["modes"]["live"]["entry_orders"]["with_fills"] == 1
        assert stats["modes"]["live"]["overall"]["win_pct"] is None
        totals = stats["modes"]["paper"]["overall"]
        assert totals == stats["modes"]["paper"]["breakdowns"]["source"]["snipe"]
        assert totals["net_usd"] == "-1.25" and totals["fees_usd"] == "0.04"
        assert totals["max_realized_drawdown_usd"] == "2.50" and totals["win_pct"] == 25
        round_totals = stats["modes"]["paper"]["round_scorecard"]["overall"]
        assert round_totals["rounds"] == 1 and round_totals["net_usd"] == "-1.25"
        assert round_totals["win_pct"] == 0 and round_totals["net_per_dollar_deployed_matched_rounds"] is None
        assert stats["modes"]["live"]["verified_rebate_credits_usd"] is None
        assert samples[-1]["ledger_save_ms"]["samples"] >= 2
    engine.ledger.conn.close()
