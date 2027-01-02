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
            for path in ("live", "history", "context", "live?mode=paper", "history?mode=paper"):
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
            assert data["mode"] == "live"
            assert data["exit_count"] == 0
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
                "end": NOW - 500, "settlement_pending": True, "basis": "0.75",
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
            journal["blotter"] = [{"time": NOW, "pnl": "1.25", "fees": "0.05", "key": "BTC-15",
                                   "slug": "current", "side": "UP", "reason": "Settlement", "qty": "2"}]
            report = (await client.get("/api/status/history?hours=1")).json()
            assert report["hour"] == report["earnings"]["per_hour"] == "1.25"
            assert report["earnings"]["daily"][0]["wins"] == 1
            assert report["earnings"]["per_day"] is None
            assert (await client.get("/api/status/live")).json()["exit_count"] == 1
            for path in ("live", "history"):
                assert (await client.get(f"/api/status/{path}?mode=invalid")).status_code == 422
                response = await client.get(f"/api/status/{path}?mode=paper")
                assert response.status_code == 200 and response.json()["mode"] == "paper"
                assert response.headers["Cache-Control"] == "no-store"
                assert "previous" not in response.text
                if path == "live":
                    assert response.json()["exit_count"] == 0
            assert (await client.get("/api/status/context")).json()["month"] == "2026-12"

    asyncio.run(workflow())
    engine.ledger.conn.close()


def test_paper_status_uses_only_simulation_and_respects_schedule_and_pauses(tmp_path):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    engine.maintenance_seen = NOW
    engine.account_expected = True
    engine.account = engine.account_balance = Decimal("8765")
    engine.event("live", "Private funded event")
    engine.event("paper", "Paper activity")
    engine.active["BTC-15"] = "current"
    engine.markets["current"] = {"start": NOW - 630, "end": NOW + 270}
    engine.running["late_trend"] = True
    engine.signals["BTC-15", "late_trend"] = {"slug": "current", "status": "Waiting for trend", "time": NOW}
    engine.signals["BTC-15", "snipe"] = {"slug": "current", "status": "Disabled", "time": NOW + 1}
    engine.funded_signals["BTC-15", "late_trend"] = {"slug": "current", "status": "Private funded signal", "time": NOW}
    journal = engine.state("paper")
    journal["cash"] = "42"
    journal["positions"]["past"] = {
        "key": "ETH-15", "slug": "past", "end": NOW - 1200, "qty": "2", "side": "DOWN",
        "basis": "1.25", "settlement_pending": True,
    }
    journal["orders"]["open"] = {
        "key": "ETH-15", "slug": "working", "state": "partial", "created": NOW - 30,
        "action": "buy", "qty": "3", "filled": "1", "limit": ".5", "side": "UP",
    }

    def read():
        return status.live(engine, None, "paper")

    try:
        data = read()
        assert data["strategies"] == ["late_trend"] and data["gate"] == "Open"
        assert data["account"] == {"time": NOW, "balance": None, "cash": 42, "buying_power": Decimal("40.96")}
        assert data["basis"] == Decimal("1.25") and data["reserved"] == Decimal("1.04")
        assert data["positions"] == 1 and data["unresolved"] == 0
        assert "8765" not in str(data) and "funded" not in str(data).lower()
        assert any(row["message"] == "Paper activity" for row in data["logs"])
        rounds = {row["slug"]: row for row in data["rounds"]}
        assert rounds["past"]["status"] == "Awaiting settlement"
        assert rounds["working"]["status"] == "Order pending"
        assert rounds["current"]["detail"] == "Waiting for trend"
        journal["schedule"] = {"snipe": "08:00", "late_trend": "16:30"}
        assert read()["gate"] == "Outside schedule" and read()["rounds"][0]["status"] == "Monitoring"
        journal["schedule"] = None
        journal["halt"] = True
        assert read()["gate"] == "Paused" and read()["rounds"][0]["status"] == "Monitoring"
        journal["halt"] = False
        journal["daily_loss_limit"] = "1"
        assert read()["gate"] == "Daily loss limit reached"
        journal["daily_loss_limit"] = "2.29"
        assert read()["gate"] == "Daily risk budget exhausted"
        assert read()["rounds"][0]["status"] == "Monitoring"
        del journal["daily_loss_limit"]
        journal["rolling_limits"] = {"24h": "2.29"}
        assert read()["gate"] == "24h risk budget exhausted"
        del journal["rolling_limits"]
        engine.markets["current"]["start"] = NOW - 300
        assert read()["rounds"][0]["detail"] == "Scans from 8:00 elapsed"
        engine.markets["current"]["start"] = NOW - 630
        now[0] += 90
        assert read()["rounds"][0]["status"] == "Entry window closed"
        assert read()["worker"] == "Stale"
        assert "Funded account disconnected" in status.readiness_issues(engine)
    finally:
        engine.ledger.conn.close()


def test_paper_history_uses_existing_equity_samples_and_only_realized_exits(tmp_path):
    from terminal.stats_log import StatsLog

    now = [NOW]
    engine = make_engine(tmp_path, now)
    store = StatsLog(engine.ledger.conn)
    journal = engine.state("paper")
    journal["started"] = NOW - 86400
    engine.state("live")["blotter"] = [{"time": NOW, "pnl": "900"}]
    journal["blotter"] = [{"time": NOW - 10, "pnl": "4.25"}, {"time": NOW, "pnl": "-1.50"}]
    try:
        store.sample(engine)
        engine.set_paper_equity(Decimal("125"))
        now[0] += 60
        engine.maintenance_seen = now[0]
        store.sample(engine)
        now[0] += 540
        journal["positions"]["expired"] = {"slug": "expired", "end": NOW, "basis": "1"}
        store.sample(engine)
        result = status.history(engine, StatsLog(engine.ledger.conn), 24, "paper")
        assert result["balances"] == [
            {"bucket": NOW // 300, "time": NOW + 60, "value": "125", "worker_ok": 1},
            {"bucket": NOW // 300 + 2, "time": NOW + 600, "value": None, "worker_ok": 0},
        ]
        assert result["day"] == result["profit"][-1]["value"] == Decimal("2.75")
        assert result["performance"]["drawdown"] == Decimal("1.50")
        assert result["performance"]["count"] == 2
        assert result["earnings"]["per_day"] == result["day"]
        assert result["earnings"]["win_pct"] == 50
        assert result["earnings"]["net_usd"] == Decimal("2.75")
        journal["started"] = NOW - 60
        assert status.history(engine, store, 1, "paper")["day"] is None
        now[0] += 3601
        assert status.history(engine, store, 1, "paper")["balances"] == []
    finally:
        engine.ledger.conn.close()


def test_earnings_match_range_after_fees_and_ignore_display_resets(tmp_path):
    engine = make_engine(tmp_path, [NOW])
    store = status.StatusHistory(engine.ledger.conn)
    journal = engine.state("live")
    journal.update(started=NOW - 2 * 86400, win_rate_reset_index=4, daily_pnl_reset={"time": NOW})
    journal["blotter"] = [
        {"time": NOW - 86401, "pnl": "10"},
        {"time": NOW - 86400, "pnl": "6.00", "fees": ".12"},
        {"time": NOW - 1, "pnl": "-2.50", "fees": ".03", "slug": "partial"},
        {"time": NOW - 3600, "pnl": "1.00", "fees": ".05", "slug": "partial"},
        {"time": NOW, "pnl": "0.00"},
        {"time": NOW + 1, "pnl": "90.00"},
    ]
    try:
        result = status.history(engine, store, 24)
        scores = result["earnings"]
        assert result["day"] == scores["net_usd"] == scores["per_day"] == Decimal("4.50")
        assert scores["per_hour"] == Decimal(".1875")
        assert scores["max_realized_drawdown_usd"] == Decimal("2.50")
        assert scores["fees_usd"] == Decimal(".20")
        assert scores["mean_net_usd"] == Decimal("1.125")
        assert (scores["wins"], scores["losses"], scores["flat"], scores["win_pct"]) == (2, 1, 1, 50)
        assert result["hour"] == Decimal("-1.50")
        assert result["performance"]["pnl"] == Decimal("14.50")
        assert scores["hourly"][-1]["start"] == NOW
        assert scores["hourly"][-1]["count"] == 1
        assert scores["hourly"][-2]["pnl"] == result["hour"]
        assert scores["hourly"][-3]["count"] == 0
        assert [day["pnl"] for day in scores["daily"]] == [Decimal(6), Decimal("-1.50")]
        for hours in status.RANGES:
            report = status.history(engine, store, hours)
            selected = report["earnings"]
            for buckets in (selected["hourly"], selected["daily"]):
                assert sum(row["pnl"] for row in buckets) == selected["net_usd"] == report["profit"][-1]["value"]
                assert sum(row["count"] for row in buckets) == selected["exits"]
                assert sum(row["fees"] for row in buckets) == selected["fees_usd"]
        short = status.history(engine, store, 1)["earnings"]
        assert short["per_hour"] == result["hour"] and short["per_day"] is None
        assert short["win_pct"] == 33.33
        # Only two days of journal coverage, even when requesting a full week.
        assert status.history(engine, store, 168)["earnings"]["per_day"] == Decimal("7.25")
    finally:
        engine.ledger.conn.close()


def test_earnings_distinguish_missing_history_idle_time_and_flat_exits(tmp_path):
    engine = make_engine(tmp_path, [NOW])
    store = status.StatusHistory(engine.ledger.conn)
    journal = engine.state("live")
    try:
        journal["account"] = None
        assert status.history(engine, store, 24)["earnings"] is None
        journal["account"] = "test-account"
        quiet = status.history(engine, store, 24)["earnings"]
        assert quiet["win_pct"] is quiet["mean_net_usd"] is quiet["per_day"] is None
        assert quiet["per_hour"] == quiet["net_usd"] == quiet["exits"] == 0
        journal["started"] = NOW
        journal["blotter"] = [{"time": NOW, "pnl": "0"}]
        report = status.history(engine, store, 24)
        flat = report["earnings"]
        assert flat["win_pct"] == 0 and flat["flat"] == flat["exits"] == 1
        assert flat["per_hour"] is flat["per_day"] is report["day"] is report["hour"] is None
    finally:
        engine.ledger.conn.close()


@pytest.mark.parametrize(("month", "day", "hours"), [(3, 8, 23), (11, 1, 25)])
def test_earnings_bucket_by_eastern_clock_across_dst(month, day, hours):
    start = datetime(2026, month, day, tzinfo=ET).timestamp()
    end = start + hours * 3600
    exits = [{"time": start + offset, "pnl": "1"} for offset in (3600, 7200)]
    hourly, daily = status.earnings_breakdown(exits, start, end)
    assert len(hourly) == hours
    assert len(daily) == 1 and daily[0]["end"] == end and daily[0]["pnl"] == 2
    assert hourly[1]["count"] == hourly[2]["count"] == 1


def test_five_minute_samples_refresh_worker_without_arming(tmp_path, monkeypatch):
    now = [NOW]
    engine = make_engine(tmp_path, now)
    store = status.StatusHistory(engine.ledger.conn)
    engine.venue.signer = SimpleNamespace(fingerprint="test-account")
    calls = []

    async def balance(*, signer):
        calls.append(now[0])
        if len(calls) == 2:
            raise VenueError("Exchange unavailable")
        return AccountBalance(Decimal(70 + len(calls)), Decimal(80 + len(calls)))

    async def advance(seconds):
        assert seconds == 300
        assert not engine.live_armed and not engine.automation
        if len(calls) == 3:
            assert not store.failed and engine.account == 73 and engine.account_balance == 83
            assert engine.account_seen == NOW + 600
            raise asyncio.CancelledError
        assert store.failed is (len(calls) == 2)
        assert engine.account == 71 and engine.account_balance == 81 and engine.account_seen == NOW
        now[0] += seconds

    monkeypatch.setattr(status.asyncio, "sleep", advance)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(store.run(engine, SimpleNamespace(balance=balance)))
        assert calls == [NOW, NOW + 300, NOW + 600]
    finally:
        engine.ledger.conn.close()


@pytest.mark.parametrize("case", ["demo", "disconnected", "unverified", "changed", "newer"])
def test_background_balance_respects_account_and_newer_updates(tmp_path, case):
    engine = make_engine(tmp_path, [NOW])
    engine.demo = case == "demo"
    if case != "disconnected":
        engine.venue.signer = SimpleNamespace(fingerprint="other" if case == "unverified" else "test-account")
    store = status.StatusHistory(engine.ledger.conn)

    async def balance(*, signer):
        assert case in {"changed", "newer"}
        if case == "changed":
            engine.venue.signer = None
        else:
            engine.update_account_balance(AccountBalance(Decimal(40), Decimal(50)))
        return AccountBalance(Decimal(75), Decimal(90))

    try:
        asyncio.run(store.sample(engine, SimpleNamespace(balance=balance)))
        if case == "newer":
            assert engine.account == 40 and engine.account_balance == 50
            assert store.latest("test-account")["balance"] == "50"
        else:
            assert engine.account is engine.account_balance is None
            assert store.latest("test-account") is None
    finally:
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
