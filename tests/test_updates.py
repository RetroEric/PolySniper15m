import asyncio
import os
import sqlite3
import subprocess
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from terminal import auth, feeds, updates
from terminal.app import create_app
from terminal.engine import Engine, Ledger, TradeError

INSTALLED, TARGET, NEXT = ("a" * 40, "b" * 40, "c" * 40)
ORIGIN = "http://127.0.0.1:8787"


def test_update_checks_and_revision_specific_reminders(tmp_path, monkeypatch):
    source = updates.UpdateSource(tmp_path, tmp_path / "demo.sqlite")
    service = updates.Updates(source, installed=INSTALLED)
    checks = []
    downloads = []
    monkeypatch.setattr(source, "download", lambda installed, target: downloads.append((installed, target)))
    upstream = [TARGET]
    now = [10.0]
    monkeypatch.setattr(updates, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(source, "latest_revision", lambda: checks.append(now[0]) or upstream[0])
    monkeypatch.setattr(source, "already_contains", lambda installed, latest: installed == latest)
    engine = Engine(Ledger(source.db), feeds.DemoVenue(), demo=True)

    async def workflow():
        await service.check()
        assert service.status(engine)["notify"]
        assert downloads == [(INSTALLED, TARGET)] and not engine.upgrade_pending
        service.dismiss(TARGET, "later")
        assert not service.status(engine)["notify"]
        now[0] += updates.INTERVAL - 1
        await service.check()
        assert len(checks) == 1 and not service.status(engine)["notify"]
        now[0] += 1
        await service.check()
        assert len(checks) == 2 and service.status(engine)["notify"]
        service.dismiss(TARGET, "skip")
        assert not service.status(engine)["notify"]
        upstream[0] = NEXT
        await service.check(manual=True)
        assert len(checks) == 3 and service.status(engine)["notify"]
        assert service.status(engine)["available"] == NEXT
        assert downloads[-1] == (INSTALLED, NEXT)
        with pytest.raises(updates.UpdateError, match="current update"):
            service.dismiss(TARGET, "skip")

    try:
        asyncio.run(workflow())
    finally:
        engine.ledger.conn.close()


def test_upgrade_waits_for_orders_open_positions_and_hidden_settlements(tmp_path, monkeypatch):
    db = tmp_path / "demo.sqlite"
    source = updates.UpdateSource(tmp_path, db)
    service = updates.Updates(source, installed=INSTALLED)
    service.available = TARGET
    engine = Engine(Ledger(db), feeds.DemoVenue(), demo=True)
    password = "test update passphrase"
    salt = bytes(16)
    credentials = {"salt": salt.hex(), "hash": auth.password_hash(password, salt).hex()}
    engine.state("paper")["positions"] = {"paper-round": {"end": 0, "hidden_pending": True}}
    engine.state("live")["positions"] = {"open-round": {"end": 4102444800}}
    engine.state("paper")["orders"] = {"pending": {"state": "working", "slug": "paper-round"}}
    engine.state("live")["orders"] = {"uncertain": {"state": "uncertain", "slug": "funded-round"}}
    engine.running["snipe"] = True
    engine.live_armed = True
    releases = []
    prepared = []

    async def restart(release):
        releases.append(release)

    def prepare(installed, target):
        prepared.append((installed, target))
        return tmp_path / "candidate"

    async def monitor():
        await asyncio.Future()

    monkeypatch.setattr(service, "monitor", monitor)
    monkeypatch.setattr(source, "prepare", prepare)
    app = create_app(db, demo=True, supplied_engine=engine, credentials=credentials, request_worker_restart=restart,
                     update_service=service)

    async def workflow():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        ) as client:
            start = "/api/updates/start"
            data = {"revision": TARGET}
            assert (await client.get("/api/updates")).status_code == 401
            assert (await client.post(start, json=data)).status_code == 401
            assert (await client.post("/login", data={"password": password}, headers={"Origin": ORIGIN})).status_code == 303
            session = (await client.get("/api/session")).json()
            assert session["can_check_updates"]
            headers = {"Origin": ORIGIN, "X-Roundline-Token": session["token"]}
            assert (await client.post(start, json=data)).status_code == 403
            assert (await client.post(start, json={"revision": NEXT}, headers=headers)).status_code == 409
            first = await client.post(start, json=data, headers=headers)
            assert first.status_code == 202
            assert first.json()["blockers"] == {"paper": {"positions": 1, "orders": 1},
                                                "live": {"positions": 1, "orders": 1}}
            assert engine.upgrade_pending
            for mode in ("paper", "live"):
                with pytest.raises(TradeError, match="upgrade is pending"):
                    engine.validate({"mode": mode, "slug": "new-round", "action": "buy"})
            assert (await client.post("/api/worker/restart", json={}, headers=headers)).status_code == 409
            assert (await client.post("/api/updates/cancel", json={}, headers=headers)).status_code == 200
            assert not engine.upgrade_pending and engine.running["snipe"] and engine.live_armed

            assert (await client.post(start, json=data, headers=headers)).status_code == 202
            async with engine.lock:
                engine.state("paper")["orders"]["pending"]["state"] = "canceled"
            await asyncio.sleep(0)
            assert not prepared and not releases
            assert (await client.get("/api/updates")).json()["phase"] == "waiting"
            async with engine.lock:
                engine.state("live")["orders"]["uncertain"]["state"] = "canceled"
            # Let the worker inspect each blocker independently.
            for mode in ("live", "paper"):
                await asyncio.sleep(1.1)
                assert service.phase == "waiting" and not prepared and not releases
                async with engine.lock:
                    engine.state(mode)["positions"].clear()
                    engine.state(mode)["blotter"].append({"fixture": "settled"})
                    engine.ledger.save(mode)
            await asyncio.wait_for(service.job, timeout=3)
            assert prepared == [(INSTALLED, TARGET)] and releases == [tmp_path / "candidate"]
            assert not any(engine.running.values()) and not engine.live_armed
            assert (await client.get("/api/updates")).json()["phase"] == "restarting"

    try:
        asyncio.run(workflow())
    finally:
        engine.ledger.conn.close()

    reopened = Ledger(db)
    try:
        for mode in ("paper", "live"):
            assert not reopened.data[mode]["positions"]
            assert reopened.data[mode]["blotter"][-1] == {"fixture": "settled"}
    finally:
        reopened.conn.close()


def init_git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def test_prepare_uses_committed_source_and_backs_up_the_original_ledger(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_git(repo, "init", "-b", "main")
    (repo / "code.txt").write_text("initial")
    init_git(repo, "add", "code.txt")
    init_git(repo, "-c", "user.name=Updater test", "-c", "user.email=test@example.com", "commit", "-m", "Initial")
    before = init_git(repo, "rev-parse", "HEAD")

    instance = tmp_path / "instance"
    instance.mkdir()
    clone = tmp_path / "clone"
    init_git(tmp_path, "clone", str(repo), str(clone))
    (clone / "UserData.json").write_bytes(b"credential fixture")
    (clone / "code.txt").write_text("local edit")
    (instance / "login.json").write_bytes(b"login fixture")
    db = instance / "terminal.sqlite"
    ledger = Ledger(db)
    ledger.data["paper"]["cash"] = "83.75"
    ledger.save("paper")
    ledger.data["live"]["blotter"].append({"fixture": "funded history"})
    ledger.save("live")

    (repo / "code.txt").write_text("approved revision")
    init_git(repo, "add", "code.txt")
    init_git(repo, "-c", "user.name=Updater test", "-c", "user.email=test@example.com", "commit", "-m", "Update")
    after = init_git(repo, "rev-parse", "HEAD")
    source = updates.UpdateSource(clone, db)
    run_tool = updates.run_tool
    commands = []

    def build(args, cwd, failure, **kwargs):
        if args[0] == "git":
            return run_tool(args, cwd, failure, **kwargs)
        commands.append((args, cwd))

    monkeypatch.setattr(source, "remote", lambda: str(repo))
    monkeypatch.setattr(updates, "run_tool", build)
    monkeypatch.setenv("ROUNDLINE_SECRET_KEY", "synthetic")
    try:
        assert source.latest_revision() == after
        assert not source.already_contains(before, after)
        service = updates.Updates(source, installed=before)
        asyncio.run(service.check())
        assert service.available == after and not commands and not source.home.exists()
        assert init_git(clone, "for-each-ref", "--format=%(objectname)", "refs/polysniper/updates") == after
        repo.rename(tmp_path / "offline")
        release = source.prepare(before, after)
        assert source.already_contains(after, before)
        assert (release / "code.txt").read_text() == "approved revision"
        assert {cwd for _, cwd in commands} == {release} and len(commands) == 4
        assert "ROUNDLINE_SECRET_KEY" not in updates.tool_env()
        assert init_git(clone, "rev-parse", "HEAD") == before
        assert (clone / "code.txt").read_text() == "local edit"
        assert (clone / "UserData.json").read_bytes() == b"credential fixture"
        assert (instance / "login.json").read_bytes() == b"login fixture"
        assert not (release / "UserData.json").exists()
        backup = release / "before-upgrade.sqlite"
        assert backup.stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(backup)) as saved:
            assert saved.execute("SELECT journal FROM ledger ORDER BY mode").fetchall() == ledger.conn.execute(
                "SELECT journal FROM ledger ORDER BY mode").fetchall()
        assert source.active_release() is None
        source.activate(release)
        assert source.active_release() == release
        assert os.access(db, os.W_OK)

        def fail_build(args, cwd, failure, **kwargs):
            if args[0] == "git":
                return run_tool(args, cwd, failure, **kwargs)
            raise updates.UpdateError(failure)

        monkeypatch.setattr(updates, "run_tool", fail_build)
        with pytest.raises(updates.UpdateError, match="Python environment"):
            source.prepare(before, after)
        assert list(source.home.glob(f"{after}-*")) == [release]
        assert source.active_release() == release
    finally:
        ledger.conn.close()


@pytest.mark.parametrize("fault", ["malformed", "missing", "permissions", "symlink"])
def test_invalid_active_release_never_silently_selects_checkout(tmp_path, fault):
    source = updates.UpdateSource(tmp_path, tmp_path / "demo.sqlite")
    assert source.active_release() is None
    release = source.home / (TARGET + "-abcdefgh")
    source.activate(release)
    marker = source.home / "active.json"
    if fault == "malformed":
        marker.write_text("{")
    elif fault == "permissions":
        release.mkdir()
        marker.chmod(0o644)
    elif fault == "symlink":
        release.symlink_to(tmp_path)
    with pytest.raises(updates.UpdateError):
        source.active_release()


def test_backup_rejects_incomplete_journal(tmp_path):
    db = tmp_path / "terminal.sqlite"
    source = updates.UpdateSource(tmp_path, db)
    ledger = Ledger(db)
    try:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM ledger WHERE mode = 'live'")
        with pytest.raises(updates.UpdateError, match="incomplete|complete trading journal"):
            source.backup_ledger(tmp_path)
    finally:
        ledger.conn.close()


def test_pre_upgrade_crash_preserves_reserves_settings_and_history(tmp_path):
    import json

    db = tmp_path / "terminal.sqlite"
    state = {"account": "fixture", "positions": {}, "orders": {}, "events": [], "cash": "50",
             "halt": False, "started": 1, "blotter": [{"pnl": "-1", "time": 5}], "spent_depth": {}}
    order = {"id": "pending", "slug": "round", "key": "BTC-15", "state": "submitting", "kind": "limit",
             "action": "buy", "side": "UP", "qty": "3", "limit": ".50", "filled": "0", "expiry": 600}
    funded = state | {"orders": {"pending": order}, "daily_loss_limit": "7", "allocation": "20"}
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE ledger (mode TEXT PRIMARY KEY, journal TEXT NOT NULL)")
        conn.executemany("INSERT INTO ledger VALUES (?, ?)", [("paper", json.dumps(state)), ("live", json.dumps(funded))])
    source = updates.UpdateSource(tmp_path, db)
    source.backup_ledger(tmp_path)
    for path in [db, tmp_path / "before-upgrade.sqlite"]:
        ledger = Ledger(path)
        try:
            engine = Engine(ledger, feeds.DemoVenue(), clock=lambda: 90)
            assert engine.state("paper") == state
            assert engine.state("live") == funded | {"halt": True, "orders": {"pending": order | {"state": "uncertain"}}}
            assert engine.metrics("live")["reserved"] > 0
            assert not engine.live_armed and engine.automation is None
        finally:
            ledger.conn.close()


def test_failed_download_retries_without_pausing_or_offering_install(tmp_path, monkeypatch):
    source = updates.UpdateSource(tmp_path, tmp_path / "demo.sqlite")
    service = updates.Updates(source, installed=INSTALLED)
    engine = SimpleNamespace(upgrade_pending=False)
    attempts = []
    now = [100]
    monkeypatch.setattr(updates, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(source, "latest_revision", lambda: TARGET)
    monkeypatch.setattr(source, "already_contains", lambda *_: False)

    def download(installed, target):
        attempts.append(target)
        if len(attempts) == 1:
            raise updates.UpdateError("Download failed")

    monkeypatch.setattr(source, "download", download)

    async def workflow():
        await service.check()
        assert service.check_error == "Download failed"
        assert not service.status(engine)["notify"]
        with pytest.raises(updates.UpdateError, match="Check again"):
            service.start(engine, TARGET, None)
        now[0] += updates.RETRY_INTERVAL - 1
        await service.check()
        assert attempts == [TARGET]
        now[0] += 1
        await service.check()
        assert attempts == [TARGET, TARGET] and service.available == TARGET
        assert not service.check_error and not engine.upgrade_pending and service.job is None
        async with service.check_lock:
            with pytest.raises(updates.UpdateError, match="Wait"):
                service.start(engine, TARGET, None)

    asyncio.run(workflow())


def test_upgrade_rechecks_exposure_and_journal_before_restart(tmp_path, monkeypatch):
    source = updates.UpdateSource(tmp_path, tmp_path / "demo.sqlite")
    service = updates.Updates(source, installed=INSTALLED)
    service.available = TARGET
    engine = Engine(Ledger(source.db), feeds.DemoVenue(), demo=True)
    releases = []

    async def restart(engine, release):
        releases.append(release)

    async def workflow():
        loop = asyncio.get_running_loop()
        appeared = asyncio.Event()

        def late_fill():
            engine.state("live")["positions"]["late"] = {"end": 0}
            appeared.set()

        def prepare(installed, revision):
            loop.call_soon_threadsafe(late_fill)
            return tmp_path

        monkeypatch.setattr(source, "prepare", prepare)
        service.start(engine, TARGET, restart)
        await asyncio.wait_for(appeared.wait(), timeout=2)
        async with asyncio.timeout(2):
            while service.phase == "preparing":
                await asyncio.sleep(0.01)
        assert service.phase == "waiting" and not releases and engine.upgrade_pending
        await service.check(manual=True)
        assert service.available == TARGET
        async with engine.lock:
            engine.state("live")["positions"].clear()
            engine.ledger.funded_save_failed = True
        await asyncio.wait_for(service.job, timeout=3)
        assert service.phase == "failed" and "journal" in service.failure
        assert not engine.upgrade_pending and not releases

    try:
        asyncio.run(workflow())
    finally:
        engine.ledger.conn.close()
