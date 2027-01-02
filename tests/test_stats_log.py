import asyncio
from decimal import Decimal
from types import SimpleNamespace

import httpx

from terminal import stats_log
from terminal.app import create_app
from terminal.auth import password_hash
from terminal.engine import Engine, Ledger
from terminal.trade_context import export_order, round_scorecard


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
    paper["snipe_recovery"] = True
    paper["snipe_trend"] = True
    paper["snipe_edge_filter"] = True
    paper["late_trend_offer_band"] = True
    paper["late_trend_cap_only"] = True
    paper["late_trend_risk_cap"] = True
    paper["daily_loss_percent"] = "3"
    paper["rolling_limits"] = {"72h": "2.75"}
    paper["orders"]["trend"] = dict(slug="other-round", action="buy", state="expired", filled="0",
                                    snipe_range=dict(mean=100, regime="RANGE", private=secret),
                                    snipe_edge=dict(probability=".72", break_even=".68", edge=".04", private=secret),
                                    source="snipe", snipe_trend=True, snipe_recovery=dict(deficit=".15", private=secret), private=secret)
    paper["win_rate_reset_index"] = 4
    ledger.save("paper")
    live = ledger.data["live"]
    live["account"] = secret
    live["events"] = [{"message": secret}]
    live["orders"][secret] = {"id": secret, "venue_id": secret, "message": secret, "state": "filled",
                              "slug": "test-round", "action": "buy", "filled": "2", "source": "late_trend",
                              "late_trend_offer_band": False,
                              "late_trend_percent": "4",
                              "late_trend_risk_cap": True,
                              "late_trend_risk": dict(cap="1", before_cap="3", budget=".50", remaining="10", private=secret),
                              "loss_recovery": dict(deficit=".12", budget="2.30", private=secret),
                              "decision": dict(confidence=".92", private=secret),
                              "late_trend_estimate": dict(edge=".01", private=secret)}
    live["positions"]["test-round"] = {"slug": "test-round", "qty": "2", "basis": "1", "end": now + 60, "private": secret}
    live["orders"]["blocked"] = dict(slug="test-round", action="sell", state="rejected", filled="0",
                                     submitted_at=now - .1, send_by=now - .05, journaled_at=now,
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
        guide = archive.read("README.md").decode()
        prompt = guide.split("## Suggested Codex prompt", 1)[1]
        for instruction in ("offline and read-only", "Paper (paper/) and Funded (live/)",
                            "round_scorecard", "Do not subtract fees twice", "local dispatch blocks",
                            "recommend no change", "chronological out-of-sample test", "forward Paper test"):
            assert instruction in prompt
        stats = json.loads(archive.read("stats.json"))
        assert stats["samples"] == 2
        samples = [json.loads(line) for line in archive.read("diagnostics.ndjson").splitlines()]
        assert samples[1]["modes"]["paper"]["settings"]["snipe_recovery"] is True
        assert json.loads(archive.read("paper/orders.ndjson"))["snipe_recovery"] == {"deficit": ".15"}
        assert samples[1]["modes"]["paper"]["settings"]["snipe_trend"] is True
        assert samples[1]["modes"]["paper"]["settings"]["snipe_edge_filter"] is True
        assert samples[1]["modes"]["paper"]["settings"]["late_trend_offer_band"] is True
        assert samples[1]["modes"]["paper"]["settings"]["late_trend_cap_only"] is True
        assert samples[1]["modes"]["paper"]["settings"]["late_trend_risk_cap"] is True
        risk = samples[1]["modes"]["paper"]["metrics"]
        assert Decimal(risk["daily_loss_percent"]) == 3 and Decimal(risk["daily_loss_limit"]) == 3
        assert Decimal(risk["daily_loss_ceiling"]) == 10 and "daily_loss_base" not in risk
        assert risk["risk_window"] == "72h" and Decimal(risk["risk_remaining"]) == Decimal(".25")
        assert Decimal(risk["rolling_risk"]["72h"]["drawdown"]) == Decimal("2.50")
        assert "late_trend_buy_cap" in samples[1]["modes"]["paper"]["metrics"]
        assert json.loads(archive.read("paper/orders.ndjson"))["snipe_range"] == {"mean": 100, "regime": "RANGE"}
        assert json.loads(archive.read("paper/orders.ndjson"))["snipe_edge"] == {
            "probability": ".72", "break_even": ".68", "edge": ".04"}
        assert json.loads(archive.read("paper/orders.ndjson"))["snipe_trend"] is True
        assert samples[1]["modes"]["paper"]["settings"]["schedule"] == paper["schedule"]
        orders = [json.loads(line) for line in archive.read("live/orders.ndjson").splitlines()]
        [blocked] = [o for o in orders if o.get("dispatch_block") == "deadline"]
        assert blocked["submitted_at"] < blocked["send_by"] <= blocked["journaled_at"]
        assert len(archive.read("paper/exits.ndjson").splitlines()) == 4
        entry = next(o for o in orders if o["action"] == "buy")
        assert "journaled_at" not in entry and "send_by" not in entry
        assert entry["loss_recovery"] == {"deficit": ".12", "budget": "2.30"}
        assert entry["late_trend_signal"] == {"confidence": ".92"}
        assert entry["late_trend_estimate"] == {"edge": ".01"}
        assert entry["late_trend_offer_band"] is False
        assert entry["late_trend_risk_cap"] is True
        assert entry["late_trend_percent"] == "4"
        assert entry["late_trend_risk"] == {"cap": "1", "before_cap": "3", "budget": ".50", "remaining": "10"}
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


def test_reconciliation_covers_active_markets_and_pending_once(tmp_path, monkeypatch, capsys):
    import json
    import sys
    from unittest.mock import AsyncMock

    from research import reconcile

    now = 1_800_000_000
    path = tmp_path / "ledger.sqlite"
    ledger = Ledger(path)
    live = ledger.data["live"]
    live["positions"] = {
        "held": dict(slug="held", side="DOWN", qty="2", basis="1", end=now + 10),
        "expired": dict(slug="expired", side="UP", qty="1", basis=".5", end=now),
    }
    live["orders"] = {
        "entry": dict(slug="entry", state="working", venue_id="private-entry"),
        "held": dict(slug="held", state="partial", venue_id="private-held", filled="2", gross="1"),
        "expired": dict(slug="expired", state="uncertain"),
        "closed": dict(slug="closed", state="canceled"),
    }
    ledger.save("live")
    before = ledger.conn.execute("SELECT journal FROM ledger WHERE mode='live'").fetchone()
    offline = asyncio.run(reconcile.report(path, now))
    assert offline["current_market_count"] == 2
    assert offline["pending_count"] == 1
    assert "quantity_check" not in offline["current_markets"][0]

    class Account:
        http = SimpleNamespace(aclose=AsyncMock())

        async def net(self, slug):
            return {"entry": 0, "held": -2, "expired": 0}[slug]

        async def open_ids(self, slug):
            return {"entry": {"private-other"}, "held": {"private-held"}, "expired": set()}[slug]

        async def get(self, order, venue_id):
            return ("partial", 2, reconcile.D(".5"), 0) if venue_id == "private-held" else ("canceled", 0, 0, 0)

        async def settlement(self, slug):
            assert slug == "expired"
            return None

        async def request(self, method, path, *, signed, params):
            assert method == "GET" and signed
            return dict(activities=[], eof=True)

    account = Account()
    monkeypatch.setattr(reconcile, "account_signer", lambda path, journal: object())
    monkeypatch.setattr(reconcile, "Venue", lambda signer: account)
    result = asyncio.run(reconcile.report(path, now, verify=True))
    account.http.aclose.assert_awaited_once()
    entry, held = result["current_markets"]
    assert entry["missing_open_ids"] == entry["unexpected_open_ids"] == 1
    assert held["journal_signed_quantity"] == -2
    assert "private-" not in json.dumps(result, default=str)
    monkeypatch.setattr(reconcile, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(sys, "argv", ["reconcile", str(path), "--summary", "--verify-account"])
    reconcile.main()
    summary = json.loads(capsys.readouterr().out)
    assert "pending" not in summary and "current_markets" not in summary
    assert summary["quantity_checks"] == {"matched": 2, "flat_after_expiry": 1}
    assert summary["open_orders_checks"] == {"matched": 1, "mismatch": 1, "unidentified_or_duplicate": 1}
    assert summary["signed_order_outcomes"] == {
        "matched": 1, "state_quantity_or_fee_mismatch": 1, "unidentified_or_duplicate": 1,
    }
    assert ledger.conn.execute("SELECT journal FROM ledger WHERE mode='live'").fetchone() == before
    ledger.conn.close()


def test_reconciliation_preserves_independent_lookup_results():
    from unittest.mock import AsyncMock

    from research.reconcile import check_market

    venue = SimpleNamespace(net=AsyncMock(side_effect=TimeoutError), open_ids=AsyncMock(return_value=set()))
    row = asyncio.run(check_market(venue, "market", [], 1))
    assert row["quantity_check"] == "unverified"
    assert row["open_orders_check"] == "matched"
    venue = SimpleNamespace(net=AsyncMock(return_value=0), open_ids=AsyncMock(side_effect=ValueError))
    row = asyncio.run(check_market(venue, "market", [], 1))
    assert row["quantity_check"] == "mismatch"
    assert row["open_orders_check"] == "unverified"


def test_late_edge_bands_require_one_matched_buy_and_combine_partial_exits():
    leg = dict(slug="round", key="BTC-15", source="late_trend", qty="1", time=1800000000, pnl=".1")
    buy = dict(slug="round", action="buy", source="late_trend", filled="2", gross="1.70", fees=".02")

    def bands(*orders):
        return round_scorecard([leg, leg], orders, [])["breakdowns"]["late_trend_edge"]

    matched = buy | {"late_trend_estimate": {"edge": ".01"}}
    assert bands(matched, buy | {"filled": "0"})["at_least_1c"]["rounds"] == 1
    assert bands(buy | {"late_trend_estimate": {"edge": ".009"}})["below_1c"]["wins"] == 1
    assert bands(buy)["unknown"]["rounds"] == 1
    half = matched | {"filled": "1"}
    assert bands(half)["unknown"]["rounds"] == bands(half, half)["unknown"]["rounds"] == 1


def test_late_trend_scorecard_groups_actual_start_and_recorded_offer_test():
    leg = dict(slug="round", key="ETH-15", source="late_trend", qty="1", time=1800000000, pnl=".1")
    buy = dict(slug="round", action="buy", source="late_trend", filled="2", gross="1.70", limit=".85")

    def scores(*entries):
        return round_scorecard([leg, leg], entries, [])["breakdowns"]

    current = buy | {"decision": {"start_after": 390}, "late_trend_estimate": {"start_after": 510},
                     "late_trend_offer_band": True}
    groups = scores(current)
    assert groups["late_trend_start"]["08:30"]["wins"] == 1
    assert groups["late_trend_offer_band"]["enabled"]["rounds"] == 1
    for policy in ("full", "cap_only", "off"):
        exported = export_order(current | {"late_trend_hypervisor": policy})
        assert scores(exported)["late_trend_hypervisor"][policy]["rounds"] == 1
    assert scores(current | {"late_trend_hypervisor": True})["late_trend_hypervisor"]["unknown"]["rounds"] == 1
    legacy = scores(buy | {"late_trend_signal": {"start_after": 390}})
    assert legacy["late_trend_start"]["06:30"]["rounds"] == 1
    assert legacy["late_trend_offer_band"]["unknown"]["rounds"] == 1
    assert legacy["late_trend_percent"]["unknown"]["rounds"] == 1
    assert scores(current | {"late_trend_offer_band": False})["late_trend_offer_band"]["disabled"]["wins"] == 1
    half = current | {"filled": "1"}
    for incomplete in (scores(buy), scores(half), scores(half, half)):
        for field in ("late_trend_start", "late_trend_offer_band"):
            assert incomplete[field]["unknown"]["rounds"] == 1


def test_late_trend_buy_limit_uses_one_matched_order_even_with_price_improvement():
    leg = dict(slug="round", key="ETH-15", source="late_trend", qty="1", time=1800000000, pnl=".1")
    buy = dict(slug="round", action="buy", source="late_trend", filled="2", gross="1.54", limit=".86")

    def bands(*orders):
        return round_scorecard([leg, leg], orders, [])["breakdowns"]["late_trend_buy_limit"]

    for price, band in ((".79", "below_80c"), (".80", "80_to_85c"), (".85", "80_to_85c"),
                        (".8501", "above_85_to_90c"), (".90", "above_85_to_90c"), (".91", "above_90c")):
        group = bands(buy | {"limit": price}, buy | {"filled": "0"})
        assert set(group) == {band}
        assert group[band]["rounds"] == 1 and group[band]["net_usd"] == Decimal(".2")
    for invalid in ("", None, True, "NaN", 0, 1, {}):
        assert bands(buy | {"limit": invalid})["unknown"]["wins"] == 1
    half = buy | {"filled": "1", "gross": ".77"}
    assert bands(half)["unknown"]["rounds"] == 1
    assert bands(half | {"created": 1}, half | {"created": 2})["unknown"]["rounds"] == 1


def test_late_trend_scale_ins_require_agreement_for_each_setting():
    leg = dict(slug="round", key="ETH-15", source="late_trend", qty="1", time=1800000000, pnl=".1")
    buy = dict(slug="round", action="buy", source="late_trend", filled="1", gross=".85", fees=".01",
               created=10, late_trend_estimate={"start_after": 510, "edge": ".03"}, late_trend_offer_band=True,
               late_trend_hypervisor="full", late_trend_risk_cap=True, late_trend_percent="4.00")
    second = buy | {"created": 20, "late_trend_estimate": {}, "late_trend_signal": {"start_after": 510}}

    def groups(later):
        orders = [later, buy, buy | {"filled": "0", "late_trend_offer_band": False}]
        return round_scorecard([leg, leg | {"pnl": "-.5"}], orders, [])["breakdowns"]

    matched = groups(second)
    assert matched["late_trend_start"]["08:30"]["rounds"] == 1
    enabled = matched["late_trend_offer_band"]["enabled"]
    assert enabled["losses"] == 1 and str(enabled["net_usd"]) == "-0.4"
    assert str(enabled["deployed_usd_matched_rounds"]) == "1.72"
    assert matched["late_trend_edge"]["unknown"]["rounds"] == 1
    assert matched["late_trend_hypervisor"]["full"]["rounds"] == 1
    assert matched["late_trend_risk_cap"]["enabled"]["rounds"] == 1
    assert groups(second | {"late_trend_percent": "4"})["late_trend_percent"]["4%"]["rounds"] == 1
    for size in ("2", None, "invalid", "NaN", "100.01", True):
        assert groups(second | {"late_trend_percent": size})["late_trend_percent"]["unknown"]["rounds"] == 1
    assert groups(second | {"late_trend_hypervisor": "off"})["late_trend_hypervisor"]["unknown"]["rounds"] == 1
    for flag in (False, 1, None):
        assert groups(second | {"late_trend_risk_cap": flag})["late_trend_risk_cap"]["unknown"]["rounds"] == 1
        mixed = groups(second | {"late_trend_offer_band": flag})
        assert mixed["late_trend_offer_band"]["unknown"]["rounds"] == 1
        assert mixed["late_trend_start"]["08:30"]["rounds"] == 1
    for start in (390, 510.0, None):
        mixed = groups(second | {"late_trend_signal": {"start_after": start}})
        assert mixed["late_trend_start"]["unknown"]["rounds"] == 1
        assert mixed["late_trend_offer_band"]["enabled"]["rounds"] == 1
    for invalid in ({"created": 10}, {"created": None}, {"gross": "0"}, {"filled": ".5"}):
        incomplete = groups(second | invalid)
        for field in ("late_trend_start", "late_trend_offer_band", "late_trend_hypervisor", "late_trend_risk_cap",
                      "late_trend_percent"):
            assert incomplete[field]["unknown"]["rounds"] == 1


def test_snipe_regime_uses_initial_filled_buy_once_and_never_backfills():
    leg = dict(slug="round", key="ETH-15", source="snipe", qty="1", time=1800000000, pnl=".2")
    buy = dict(slug="round", action="buy", source="snipe", filled="1", gross=".7", created=10)
    first = buy | {"snipe_range": {"regime": "TRANSITION"}}
    later = buy | {"created": 20, "snipe_range": {"regime": "RANGE"}}

    def regimes(*orders):
        return round_scorecard([leg, leg | {"pnl": "-.5"}], orders, [])["breakdowns"]["snipe_entry_regime"]

    result = regimes(later, first, later | {"created": 5, "filled": "0"})
    assert list(result) == ["TRANSITION"]
    assert result["TRANSITION"]["rounds"] == 1
    assert str(result["TRANSITION"]["mean_loss_usd"]) == "-0.3"
    assert result["TRANSITION"]["mean_win_usd"] is None
    for ambiguous in (buy, first | {"created": None}, first | {"created": 20},
                      first | {"snipe_stage": "re-entry"}, first | {"snipe_range": {"regime": "private"}}):
        assert regimes(ambiguous, later)["unknown"]["rounds"] == 1
    assert regimes(first)["unknown"]["rounds"] == 1


def test_round_payoffs_exclude_flats_and_separate_losses():
    leg = dict(key="BTC-15", source="snipe", time=1800000000)
    rows = [dict(leg, slug=str(i), pnl=pnl) for i, pnl in enumerate([".2", ".4", "0", "-1"])]
    scores = round_scorecard(rows, [], [])["overall"]
    assert str(scores["mean_win_usd"]) == "0.3"
    assert str(scores["mean_loss_usd"]) == "-1"
    assert scores["loss_to_win_ratio"] == Decimal(1) / Decimal(".3")
    assert scores["win_pct"] == 50 and scores["nonflat_win_pct"] == 66.67
    assert scores["break_even_win_pct"] == 76.92
    for subset, pct in (([], None), (rows[2:3], None), (rows[:3], 100), (rows[2:], 0)):
        one_sided = round_scorecard(subset, [], [])["overall"]
        assert one_sided["nonflat_win_pct"] == pct
        assert one_sided["loss_to_win_ratio"] is one_sided["break_even_win_pct"] is None
