import asyncio
import base64
import json
import re

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from terminal import app
from terminal.venue import Venue

BASE = "http://127.0.0.1:8787"
ORIGIN = {"Origin": BASE}


def form_token(response):
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return re.search(r'name="token" value="([^"]+)"', response.text)[1]


@pytest.fixture
def offline_worker(monkeypatch):
    async def idle(*_args, **_kwargs):
        pass

    for module, name in (
        (app.feeds, "cycle"), (app.feeds, "market_stream"), (app.feeds, "private_stream"),
        (app.stats_log.StatsLog, "run"), (app.status.StatusHistory, "run"), (app.StatusContext, "run"),
    ):
        monkeypatch.setattr(module, name, idle)
    monkeypatch.setattr(app.stock_sessions, "adjacent_events", lambda _: None)
    for name in ("ROUNDLINE_KEY_ID", "ROUNDLINE_SECRET_KEY", "ROUNDLINE_CREDENTIAL_DIR",
                 "ROUNDLINE_TRUSTED_HOST", "ROUNDLINE_TRUSTED_ORIGIN"):
        monkeypatch.delenv(name, raising=False)

    def use_exchange(handler):
        def venue():
            return Venue(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

        monkeypatch.setattr(app, "Venue", venue)

    return use_exchange


def test_browser_setup_verifies_account_and_reconnects_after_restart(tmp_path, offline_worker):
    db = tmp_path / "terminal.sqlite"
    login_file = tmp_path / "login.json"
    user_data = tmp_path / "UserData.json"
    pin = "0137"
    key = Ed25519PrivateKey.generate()
    secret = base64.b64encode(key.private_bytes_raw()).decode()
    powered = False
    checks = []

    def exchange(request):
        assert request.method == "GET"
        assert request.url.path == "/v1/account/balances"
        assert request.headers["X-PM-Access-Key"] == "test-key"
        stamp = request.headers["X-PM-Timestamp"]
        key.public_key().verify(base64.b64decode(request.headers["X-PM-Signature"]),
                                f"{stamp}GET/v1/account/balances".encode())
        checks.append(powered)
        if not powered:
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"balances": [{"currency": "USD", "buyingPower": 25}]})

    offline_worker(exchange)

    async def workflow():
        nonlocal powered
        worker = app.create_app(db)
        transport = httpx.ASGITransport(app=worker)
        async with worker.router.lifespan_context(worker), httpx.AsyncClient(transport=transport, base_url=BASE) as browser:
            assert (await browser.get("/")).headers["location"] == "/setup"
            assert (await browser.get("/api/state")).status_code == 401
            page = await browser.get("/setup")
            assert 'name="username"' not in page.text
            token = form_token(page)
            account_form = {"key_id": "test-key", "secret_key": secret, "token": token}
            assert (await browser.post("/setup/account", data=account_form, headers=ORIGIN)).status_code == 401

            form = {"password": pin, "confirmation": pin, "token": token}
            assert (await browser.post("/setup", data=form)).status_code == 403
            assert (await browser.post("/setup", data={**form, "token": "invalid"}, headers=ORIGIN)).status_code == 403
            assert (await browser.post("/setup", data={**form, "confirmation": "1234"}, headers=ORIGIN)).status_code == 400
            remote = httpx.ASGITransport(app=worker, client=("192.168.0.2", 10000))
            async with httpx.AsyncClient(transport=remote, base_url=BASE) as other_browser:
                assert (await other_browser.post("/setup", data=form, headers=ORIGIN)).status_code == 403
            assert not login_file.exists()

            created = await browser.post("/setup", data=form, headers=ORIGIN)
            assert created.headers["location"] == "/setup/account"
            assert "HttpOnly" in created.headers["set-cookie"]
            assert login_file.stat().st_mode & 0o777 == 0o600
            record = json.loads(login_file.read_text())
            assert set(record) == {"kind", "salt", "hash"} and record["kind"] == "pin"
            assert (await browser.post("/setup", data=form, headers=ORIGIN)).headers["location"] == "/"
            assert json.loads(login_file.read_text()) == record

            page = await browser.get("/setup/account")
            assert "https://polymarket.us/developer" in page.text
            token = form_token(page)
            assert token != form["token"]
            account_form["token"] = token
            rejected = await browser.post("/setup/account", data=account_form, headers=ORIGIN)
            assert rejected.status_code == 409 and "rejected the key pair" in rejected.text
            assert secret not in rejected.text and not user_data.exists()
            powered = True
            saved = await browser.post("/setup/account", data=account_form, headers=ORIGIN)
            assert saved.headers["location"] == "/"
            assert user_data.stat().st_mode & 0o777 == 0o600
            assert checks == [False, True]

        with pytest.raises(ValueError, match="requires a PolySniper15m password"):
            app.create_app(db, trusted_host="roundline.example", trusted_origin="https://roundline.example")

        restarted = app.create_app(db)
        transport = httpx.ASGITransport(app=restarted)
        async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(transport=transport, base_url=BASE) as browser:
            assert checks == [False, True, True]
            assert (await browser.get("/")).headers["location"] == "/login"
            page = await browser.get("/login")
            assert 'inputmode="numeric"' in page.text and 'name="username"' not in page.text
            assert (await browser.post("/login", data={"password": pin}, headers=ORIGIN)).headers["location"] == "/"
            engine = restarted.state.engine
            assert engine.venue.signer.key_id == "test-key"
            assert not engine.live_armed and engine.automation is None

    asyncio.run(workflow())


def test_browser_password_setup_resumes_and_can_skip_account(tmp_path, offline_worker):
    offline_worker(lambda request: pytest.fail(f"Unexpected exchange request: {request.url.path}"))
    db = tmp_path / "terminal.sqlite"
    password = "test-only passphrase"

    async def workflow():
        worker = app.create_app(db)
        async with worker.router.lifespan_context(worker), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=worker), base_url=BASE,
        ) as browser:
            token = form_token(await browser.get("/setup"))
            created = await browser.post("/setup", headers=ORIGIN,
                                         data={"password": password, "confirmation": password, "token": token})
            assert created.headers["location"] == "/setup/account"

        for destination in ("/setup/account", "/"):
            worker = app.create_app(db, trusted_host="roundline.example", trusted_origin="https://roundline.example")
            async with worker.router.lifespan_context(worker), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=worker), base_url="https://roundline.example",
                headers={"Origin": "https://roundline.example"},
            ) as browser:
                page = await browser.get("/login")
                assert 'name="username"' not in page.text and "Password" in page.text
                session = await browser.post("/login", data={"password": password})
                assert session.headers["location"] == destination and "Secure" in session.headers["set-cookie"]
                if destination == "/setup/account":
                    token = form_token(await browser.get(destination))
                    skipped = await browser.post("/setup/account/skip", data={"token": token})
                    assert skipped.headers["location"] == "/"
        assert not (tmp_path / "UserData.json").exists()

    asyncio.run(workflow())


@pytest.mark.parametrize("origin", ["https://wrong.example", "https://terminal.example/path",
                                    "https://user@terminal.example", "https://terminal.example?x=1"])
def test_rejects_inconsistent_trusted_origin(tmp_path, origin):
    with pytest.raises(ValueError, match="exact terminal host"):
        app.create_app(tmp_path / "demo.sqlite", demo=True, credentials={"kind": "password"},
                       trusted_host="terminal.example", trusted_origin=origin)


def test_demo_lock_excludes_second_worker_and_releases_on_shutdown(tmp_path, offline_worker):
    db = tmp_path / "demo.sqlite"

    async def workflow():
        first = app.create_app(db, demo=True)
        second = app.create_app(db, demo=True)
        async with first.router.lifespan_context(first):
            with pytest.raises(RuntimeError, match="owns this ledger"):
                async with second.router.lifespan_context(second):
                    pytest.fail("Second worker started")
        async with second.router.lifespan_context(second):
            assert not second.state.engine.live_armed
        assert not (tmp_path / "terminal.sqlite").exists()

    asyncio.run(workflow())


def test_data_directory_defaults_are_portable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "custom"))
    monkeypatch.setattr(app.sys, "platform", "darwin")
    assert app.default_data_dir() == tmp_path / "Library/Application Support/Roundline"
    monkeypatch.setattr(app.sys, "platform", "linux")
    assert app.default_data_dir() == tmp_path / "custom/roundline"
    monkeypatch.setenv("XDG_DATA_HOME", "relative")
    assert app.default_data_dir() == tmp_path / ".local/share/roundline"


@pytest.mark.parametrize("case", ["missing_id", "bad_port", "damaged_release"])
def test_configuration_errors_stop_before_worker_start(tmp_path, monkeypatch, capsys, case):
    import os

    args = ["terminal", "--data-dir", str(tmp_path)]
    monkeypatch.delenv("ROUNDLINE_KEY_ID", raising=False)
    monkeypatch.delenv("ROUNDLINE_SECRET_KEY", raising=False)
    monkeypatch.delenv("ROUNDLINE_UPDATE_RELEASE", raising=False)
    if case == "missing_id":
        monkeypatch.setenv("ROUNDLINE_SECRET_KEY", "sensitive-fixture")
        message = "matching ROUNDLINE_KEY_ID"
    elif case == "bad_port":
        args += ["--demo", "--port", "65536"]
        message = "--port must be"
    else:
        args += ["--demo"]
        source = app.updates.UpdateSource(app.ROOT, tmp_path / "demo.sqlite")
        source.ensure_home()
        (source.home / "active.json").write_text("invalid")
        message = "Cannot launch the saved release"
    monkeypatch.setattr(app.sys, "argv", args)
    monkeypatch.setattr(app, "create_app", lambda *_a, **_kw: pytest.fail("Started worker"))
    previous = os.umask(0o077)
    try:
        with pytest.raises(SystemExit) as exc:
            app.command_line()
    finally:
        os.umask(previous)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert message in err and "sensitive-fixture" not in err
    assert not list(tmp_path.glob("*.sqlite"))
