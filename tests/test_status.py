import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from terminal import status
from terminal.app import create_app
from terminal.auth import password_hash
from terminal.engine import ET, Engine, FundedAutomation, Ledger
from terminal.status_context import StatusContext, news_items, session_windows
from terminal.venue import AccountBalance, VenueError

NOW = int(datetime(2026, 12, 4, 14, 0, tzinfo=ET).timestamp())


def make_engine(tmp_path, now):
    engine = Engine(Ledger(tmp_path / "status.sqlite"), SimpleNamespace(signer=None), clock=lambda: now[0])
    engine.state("live")["account"] = "test-account"
    engine.state("live")["started"] = now[0] - 3600
    return engine


def test_isolated_authenticated_status(tmp_path):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    salt = bytes(16)
    password = "isolated-status-test"
    credentials = {"username": "operator", "salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    app = create_app(tmp_path / "app.sqlite", supplied_engine=engine, credentials=credentials)
    base = "http://127.0.0.1:8787"
    async def workflow():
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            assert (await client.get("/status")).headers["location"] == "/login"
            for path in ("live", "history", "context"):
                assert (await client.get(f"/api/status/{path}")).status_code == 401
            login = await client.post("/login", data={"username": "operator", "password": password},
                               headers={"Origin": base})
            assert login.status_code == 303
            engine.maintenance_seen = NOW
            engine.live_armed = True
            engine.automation = FundedAutomation("status-test", frozenset({"BTC-15"}), frozenset({"late_trend"}),
                                                 Decimal(10), 3, NOW - 20, NOW + 250, Decimal(5), True, 600, False)
            engine.active["BTC-15"] = "current"
            engine.markets["current"] = {"start": NOW - 660, "end": NOW + 240}
            engine.state("live")["orders"]["earlier"] = {
                "key": "BTC-15", "slug": "previous", "state": "uncertain", "lookup_missing": True,
                "created": NOW - 500, "action": "buy", "side": "UP", "qty": "2", "filled": "0", "limit": ".85",
            }
            response = await client.get("/api/status/live")
            assert response.headers["Cache-Control"] == "no-store"
            data = response.json()
            assert data["session"]["started"] == NOW - 20
            assert data["worker"] == "Online"
            assert [(row["slug"], row["status"]) for row in data["rounds"]] == [
                ("current", "Waiting for entry"), ("previous", "Awaiting reconciliation"),
            ]
            assert data["unresolved"] == 1
            engine.event("live", "BTC-15 late_trend UP · Skipped", key="BTC-15", slug="current", end=NOW + 240,
                         session="status-test", decision="skipped")
            now[0] += 65
            data = (await client.get("/api/status/live")).json()
            assert data["worker"] == "Stale"
            assert data["rounds"][0]["status"] == "Entry missed"
            engine.maintenance_seen = now[0]
            assert (await client.get("/api/status/live")).json()["worker"] == "Online"
            journal = engine.state("live")
            journal["positions"]["expired"] = {
                "slug": "expired", "key": "BTC-15", "side": "UP", "qty": "1",
                "end": NOW - 500, "settlement_pending": True,
            }
            now[0] = NOW + 99
            rounds = status.round_activity(engine, engine.automation, journal, list(journal["orders"].values()), now[0])
            assert {row["slug"] for row in rounds} == {"current", "previous", "expired"}
            now[0] += 1
            rounds = status.round_activity(engine, engine.automation, journal, list(journal["orders"].values()), now[0])
            assert [row["slug"] for row in rounds] == ["current"]
            assert journal["positions"]["expired"]["settlement_pending"]
            assert journal["orders"]["earlier"]["state"] == "uncertain"
            assert (await client.get("/api/status/history?hours=2")).status_code == 422
            assert (await client.get("/api/status/context")).json()["month"] == "2026-12"

    asyncio.run(workflow())
    engine.ledger.conn.close()


def test_balance_history_gap_restart_and_realized_pnl(tmp_path):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    engine.venue.signer = SimpleNamespace(fingerprint="test-account")
    store = status.StatusHistory(engine.ledger.conn)

    class ReadOnly:
        fail = False

        async def balance(self, *, signer):
            assert signer.fingerprint == "test-account"
            if self.fail:
                raise VenueError("Exchange unavailable")
            return AccountBalance(Decimal(75), Decimal(100))

    reader = ReadOnly()
    engine.maintenance_seen = NOW
    asyncio.run(store.sample(engine, reader))
    reader.fail = True
    now[0] += 300
    asyncio.run(store.sample(engine, reader))
    assert store.failed
    reader.fail = False
    now[0] += 300
    asyncio.run(store.sample(engine, reader))
    assert not store.failed
    store.save("other-account", now[0], AccountBalance(Decimal(999), Decimal(999)), None)
    engine.state("live")["blotter"] = [{"pnl": "4.1", "time": NOW}, {"pnl": "-1.2", "time": NOW + 301}]
    reopened = status.StatusHistory(engine.ledger.conn)
    result = status.history(engine, reopened, 24)
    assert [point["bucket"] for point in result["balances"]] == [NOW // 300, NOW // 300 + 2]
    assert [point["worker_ok"] for point in result["balances"]] == [1, 0]
    assert reopened.latest("test-account")["balance"] == "100"
    assert result["day"] is None
    assert result["performance"]["pnl"] == Decimal("2.9")
    assert result["performance"]["drawdown"] == Decimal("1.2")
    assert result["performance"]["rating"] == "Profitable"
    assert result["profit"][-1]["value"] == Decimal("2.9")
    engine.ledger.conn.close()


def test_context_cache_recovers_without_replacing_good_data(tmp_path, monkeypatch):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    monkeypatch.setenv("CRYPTOPANIC_AUTH_TOKEN", "fixture-token")
    ctx = StatusContext(engine.ledger.conn, engine.clock)
    outcomes = iter((200, 429, 200))
    good = {"results": [{"id": 7, "slug": "news-item", "title": "Market news",
                        "published_at": "2026-12-04T14:00:00Z", "source": {"title": "Example"}}]}

    def respond(request):
        assert request.url.path == "/api/developer/v2/posts/"
        code = next(outcomes)
        return httpx.Response(code, json=good if code == 200 else {})

    class Done(Exception):
        pass

    checks = iter(("Current", "Stale", "Current"))

    async def advance(seconds):
        expected = next(checks)
        cached = ctx.snapshot()["news"]
        assert cached["status"] == expected
        assert cached["data"][0]["publisher"] == "Example"
        assert "fixture-token" not in str(cached)
        if expected == "Current" and now[0] > NOW:
            raise Done
        now[0] += seconds

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with monkeypatch.context() as patch:
                patch.setattr("terminal.status_context.asyncio.sleep", advance)
                try:
                    await ctx.run(client, "news", 300)
                except Done:
                    return
        raise AssertionError("Provider polling did not finish")

    asyncio.run(run())
    assert news_items({"results": [good["results"][0]] * 2})[0]["url"] == "https://cryptopanic.com/news/7/news-item/"
    early_close = datetime(2026, 11, 27, 12, 30, tzinfo=ET)
    ny = session_windows(early_close.timestamp())[-1]
    assert ny["active"] and ny["next"] == early_close.replace(hour=13, minute=0).timestamp()
    sunday = datetime(2026, 12, 6, 19, 0, tzinfo=ET)
    assert session_windows(sunday.timestamp())[0]["active"]
    engine.ledger.conn.close()


def test_sentiment_poll_limit_survives_failure_and_restart(tmp_path, monkeypatch):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    monkeypatch.setenv("COINGECKO_DEMO_API_KEY", "test-key")
    calls = []

    def respond(request):
        calls.append(now[0])
        if len(calls) == 1:
            return httpx.Response(200, json={"data": {"fear_and_greed_index": {"value": 15, "sentiment": "extreme_fear"}}})
        return httpx.Response(503)

    class Stop(Exception):
        pass

    async def stop(_seconds):
        raise Stop

    async def run_once():
        ctx = StatusContext(engine.ledger.conn, engine.clock)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with monkeypatch.context() as patch:
                patch.setattr("terminal.status_context.asyncio.sleep", stop)
                with pytest.raises(Stop):
                    await ctx.run(client, "sentiment", 43200)
        return ctx

    ctx = asyncio.run(run_once())
    assert len(calls) == 1 and ctx.snapshot()["sentiment"]["status"] == "Current"
    now[0] += 100
    asyncio.run(run_once())
    assert len(calls) == 1
    now[0] = NOW + 43200
    ctx = asyncio.run(run_once())
    assert len(calls) == 2 and ctx.snapshot()["sentiment"]["status"] == "Cached"
    now[0] += 100
    asyncio.run(run_once())
    assert len(calls) == 2
    now[0] = NOW + 86400
    assert ctx.snapshot()["sentiment"]["status"] == "Cached"
    now[0] += 1
    assert ctx.snapshot()["sentiment"]["status"] == "Stale"
    engine.ledger.conn.close()


def test_health_and_readiness_are_bodyless_and_do_not_wait_for_trade_lock(tmp_path):
    from terminal import feeds

    now = [NOW]
    engine = make_engine(tmp_path, now)
    app = create_app(tmp_path / "demo.sqlite", supplied_engine=engine, demo=True, credentials={"kind": "pin"})
    base = "http://127.0.0.1:8787"

    async def workflow():
        async with (app.router.lifespan_context(app), engine.lock,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client):
            async def probe(expected):
                assert (await client.get("/healthz")).status_code == 204
                response = await asyncio.wait_for(client.get("/readyz"), 1)
                assert response.status_code == expected
                assert not response.content and response.headers["cache-control"] == "no-store"
                assert not response.cookies

            await probe(503)
            assert (await client.head("/healthz")).status_code == 204
            assert (await client.post("/readyz")).status_code == 401
            assert (await client.get("/readyz", headers={"Host": "wrong.example"})).status_code == 403
            assert (await client.get("/api/status/live")).status_code == 401
            engine.maintenance_seen = now[0]
            await probe(503)
            await feeds.demo_tick(engine)
            await probe(204)
            assert not engine.live_armed and engine.venue.signer is None
            now[0] += 6
            await probe(503)
            await feeds.demo_tick(engine)
            engine.maintenance_seen = now[0] - 16
            await probe(503)
            engine.maintenance_seen = now[0]
            await probe(204)
            journal = engine.state("live")
            journal["orders"]["pending"] = {"state": "uncertain"}
            await probe(503)
            assert "Funded order awaiting reconciliation" in status.readiness_issues(engine)
            journal["orders"].clear()
            journal["positions"]["old"] = {"settlement_pending": True}
            assert "Funded settlement awaiting account verification" in status.readiness_issues(engine)
            journal["positions"].clear()
            engine.account_expected = True
            await probe(503)
            engine.account_expected = False
            engine.ledger.funded_save_failed = True
            await probe(503)
            engine.ledger.funded_save_failed = False
            await probe(204)
            engine.restarting = True
            await probe(503)

    try:
        asyncio.run(workflow())
    finally:
        engine.ledger.conn.close()
