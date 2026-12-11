"""Run behind the Caddy configuration in this directory, with a dedicated queue token."""
import hmac
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from terminal.webhooks import message_adapter

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
path = Path(os.environ.get("ROUNDLINE_RELAY_DB", "relay.sqlite"))


def database():
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(descriptor)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, received REAL, payload TEXT, acked INTEGER DEFAULT 0)")
    return db


def authenticate(value):
    token = os.getenv("ROUNDLINE_RELAY_TOKEN", "")
    if len(token) < 32 or not hmac.compare_digest((value or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


@app.post("/tradingview", status_code=202)
async def webhook(request: Request):
    # The loopback listener trusts this marker only from the provided Caddy route.
    if request.headers.get("x-roundline-tradingview") != "verified":
        raise HTTPException(403, "Unverified TradingView origin")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > 4096:
            raise HTTPException(413, "Payload too large")
        payload.extend(chunk)
    try:
        alert = message_adapter.validate_json(payload)
    except ValueError:
        raise HTTPException(422, "Invalid alert") from None
    now = time.time()
    if abs(now - alert.timestamp) > 300:
        raise HTTPException(422, "Alert timestamp must be current")
    db = database()
    try:
        with db:
            db.execute("DELETE FROM queue WHERE received < ?", (now - 7 * 86400,))
            row = db.execute("SELECT COUNT(*) FROM queue WHERE acked = 0").fetchone()
            if row[0] >= 5000:
                raise HTTPException(503, "Alert queue is full")
            db.execute("INSERT OR IGNORE INTO queue (id, received, payload) VALUES (?, ?, ?)",
                       (alert.id, now, alert.model_dump_json()))
    finally:
        db.close()
    return {"accepted": True}


@app.get("/queue")
def queue(authorization: Annotated[str | None, Header()] = None):
    authenticate(authorization)
    db = database()
    try:
        rows = db.execute("SELECT payload FROM queue WHERE acked = 0 ORDER BY received LIMIT 100")
        return JSONResponse({"alerts": [json.loads(row[0]) for row in rows]}, headers={"Cache-Control": "no-store"})
    finally:
        db.close()


class Ack(BaseModel):
    ids: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(max_length=100)


@app.post("/ack")
def acknowledge(body: Ack, authorization: Annotated[str | None, Header()] = None):
    authenticate(authorization)
    db = database()
    try:
        with db:
            db.executemany("UPDATE queue SET acked = 1 WHERE id = ?", ((value,) for value in body.ids))
    finally:
        db.close()
    return {"accepted": True}
