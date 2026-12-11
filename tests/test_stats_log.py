import asyncio
from types import SimpleNamespace

import httpx

from terminal import stats_log
from terminal.app import create_app
from terminal.auth import password_hash
from terminal.engine import Engine, Ledger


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
