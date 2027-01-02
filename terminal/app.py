import argparse
import asyncio
import csv
import io
import ipaddress
import os
import secrets
import sys
import tempfile
import time
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from . import (
    auth,
    feeds,
    hypervisor,
    late_trend,
    late_trend_timing,
    stats_log,
    status,
    stock_sessions,
    trade_context,
    updates,
    volatility,
)
from .engine import (
    AUTO_CASH_OUT_PRICE,
    DEFAULT_FUNDED_LATE_TREND_PERCENT,
    DEFAULT_STRATEGY_SPREAD,
    ET,
    EXPOSURE,
    FUNDED_STRATEGIES,
    FUNDED_TESTS,
    LATE_TREND,
    LATE_TREND_CLOSE_BUFFER,
    LATE_TREND_CLOSE_CONFIDENCE,
    LATE_TREND_CONFIDENCE_RAMP_START,
    LATE_TREND_MAX_PRICE,
    LATE_TREND_OPEN_CONFIDENCE,
    LATE_TREND_STABLE_SECONDS,
    MARKET_KEYS,
    MAX_FUNDED_PER_BUY,
    MAX_FUNDED_EXPOSURE,
    MAX_LATE_TREND_START,
    MAX_STRATEGY_SPREAD,
    REPLAY_PAPER_SETTINGS,
    RETIRED_MARKET_KEYS,
    SIZING_TESTS,
    SNIPE,
    STRATEGIES,
    STRATEGY_PROFILES,
    D,
    Engine,
    Ledger,
    OffHours,
    TradeError,
    fee_total,
    jsonify,
    late_trend_threshold,
    quote_age,
    reference_regime,
    reference_window,
    usable_book,
    scheduled_strategy,
    validate_schedule,
)
from .status_context import SENTIMENT_INTERVAL, StatusContext
from .venue import (
    CredentialError,
    Signer,
    Venue,
    VenueError,
    levels_for,
    num,
    read_credentials,
    read_user_data,
    save_credentials,
    user_data_path,
)

if sys.platform == "win32":
    import msvcrt

    import pywintypes
    import win32file
    import winerror
else:
    import fcntl


ROOT = Path(__file__).resolve().parents[1]
Mode = Literal["paper", "live"]
Key = Literal["BTC-15", "ETH-15"]
FundedStrategyName = Literal["late_trend", "snipe"]
StrategyName = Literal[FundedStrategyName, "scalp", "range_scalp"]
BalancePercent = Annotated[Decimal, Field(ge=Decimal(".01"), le=Decimal(100), decimal_places=2)]
LossLimit = Annotated[Decimal, Field(ge=Decimal(".01"), max_digits=12, decimal_places=2)]
LateTrendStartTime = Annotated[int, Field(strict=True, ge=0, le=MAX_LATE_TREND_START)]
Probability = Annotated[Decimal, Field(gt=0, lt=1, max_digits=6, decimal_places=4)]
VenueId = Annotated[str, Field(min_length=1, max_length=150, pattern=r"^[a-zA-Z0-9_.:-]+$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Exits(Strict):
    stop: Probability | None = None
    take: Probability | None = None
    trail: Probability | None = None
    timed: int | None = Field(default=None, ge=3, le=120)

    @model_validator(mode="after")
    def thresholds(self):
        if self.stop is not None and self.take is not None and self.stop >= self.take:
            raise ValueError("Stop price must be below the take-profit price")
        return self


class SellDraft(Strict):
    mode: Mode
    slug: VenueId
    side: Literal["UP", "DOWN"]
    action: Literal["sell"]
    kind: Literal["immediate", "limit"] = "immediate"
    limit: Probability | None = None
    fraction: Literal["0.5", "1"] = "1"

    @model_validator(mode="after")
    def limit_required(self):
        if self.kind == "limit" and self.limit is None:
            raise ValueError("A resting limit requires a price")
        return self


class Confirm(Strict):
    token: str = Field(min_length=20, max_length=80)


class ManualDraft(Strict):
    mode: Mode
    slug: VenueId
    side: Literal["UP", "DOWN"]
    action: Literal["buy", "sell"]
    amount: Literal["2", "5", "10"]
    kind: Literal["immediate", "limit"] = "immediate"
    limit: Probability | None = None
    cashout: Literal["0.80", "0.85", "0.90", "0.95", "0.99"] | None = None
    rug_guard: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def order_terms(self):
        if (self.kind == "limit") != (self.limit is not None):
            raise ValueError("Only a limit order requires an explicit price")
        if self.action == "sell" and (self.cashout is not None or self.rug_guard):
            raise ValueError("Attach exit rules to buys, or update the held position")
        return self


class Gate(Strict):
    mode: Mode
    halt: bool


class DailyLossLimit(Strict):
    mode: Mode
    amount: LossLimit
    percent: BalancePercent | None = None
    rolling_24h: LossLimit | None = None
    rolling_72h: LossLimit | None = None


class TradeLimits(Strict):
    mode: Mode
    per_buy: Decimal = Field(ge=Decimal(".01"), le=MAX_FUNDED_PER_BUY, decimal_places=2)
    allocation: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    exposure_limit: Decimal | None = Field(default=None, ge=Decimal(".01"), le=MAX_FUNDED_EXPOSURE, decimal_places=2)

    @model_validator(mode="after")
    def allocation_is_funded(self):
        if self.mode == "paper" and (self.allocation is not None or self.exposure_limit is not None):
            raise ValueError("Allocation applies to Funded only")
        if self.mode == "paper" and self.per_buy > EXPOSURE:
            raise ValueError("Paper maximum per buy is $15")
        return self


class PaperEquity(Strict):
    amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2)


StrategySpread = Annotated[Decimal, Field(ge=Decimal(".01"), le=MAX_STRATEGY_SPREAD, decimal_places=2)]


class Strategy(Strict):
    name: StrategyName
    enabled: bool
    spread: StrategySpread | None = None


class PaperStrategySpread(Strict):
    spread: StrategySpread


class PaperKnnSettings(Strict):
    enabled: bool = Field(strict=True)
    margin: Decimal = Field(ge=0, le=1, decimal_places=4)


class LateTrendSize(Strict):
    percent: BalancePercent


class LateTrendStart(Strict):
    seconds: LateTrendStartTime | None = None
    automatic: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def require_manual_start(self):
        if not self.automatic and self.seconds is None:
            raise ValueError("Enter a manual Late Trend start or select Auto")
        return self


class LateTrendTest(Strict):
    enabled: bool


class VolatilityUpdate(Strict):
    mode: Mode
    settings: volatility.Settings
    authorization: Literal["ENABLE FUNDED VOLATILITY CASH-OUT"] | None = None


HypervisorReferenceBalance = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]


class HypervisorReferenceUpdate(Strict):
    reference_balance: HypervisorReferenceBalance | None


class EntrySchedule(Strict):
    schedule: dict[StrategyName, str] | None
    off_hours: OffHours | None = None


class FundedSchedule(EntrySchedule):
    schedule: dict[FundedStrategyName, str] | None


class FundedAutomationSettings(FundedSchedule):
    tests: set[str] = Field(default=None)
    knn_margin: Decimal | None = Field(default=None, ge=0, le=1, decimal_places=4)
    schedule: dict[FundedStrategyName, str] | None = None
    markets: set[Key] = Field(min_length=1, max_length=len(MARKET_KEYS))
    strategies: set[FundedStrategyName] = Field(min_length=1, max_length=len(FUNDED_STRATEGIES))
    # Resolve omitted session controls in the engine using the strategies and current
    # account ceiling. Explicit null is invalid for each of these three controls.
    budget: Decimal = Field(default=None, gt=0, le=MAX_FUNDED_PER_BUY, decimal_places=2)
    max_spread: StrategySpread = Field(default=None)
    hypervisor_cap: bool = Field(default=None, strict=True)
    max_orders: int | None = Field(ge=1, le=500)
    duration_minutes: int | None = Field(ge=1, le=1440)
    late_trend_edge_filter: bool = Field(default=False, strict=True)
    late_trend_percent: BalancePercent = DEFAULT_FUNDED_LATE_TREND_PERCENT
    late_trend_rug_test: bool = True
    late_trend_slow_reversal: bool = True
    late_trend_dynamic_sizing: bool = True
    hypervisor_reference_balance: HypervisorReferenceBalance | None = None
    late_trend_start_after: LateTrendStartTime | None = None
    late_trend_start_auto: bool | None = Field(default=None, strict=True)


class FundedAutomationArm(FundedAutomationSettings):
    confirmation: Literal["ARM FUNDED AUTOMATION"]


class FundedAutomationUpdate(FundedAutomationSettings):
    revision: str = Field(min_length=36, max_length=36)
    confirmation: Literal["UPDATE FUNDED AUTOMATION"]

    @model_validator(mode="after")
    def complete_settings(self):
        # Never silently substitute fresh-session defaults for an omitted control.
        required = {"budget", "max_spread", "hypervisor_cap", "hypervisor_reference_balance",
                    "tests", "knn_margin", "schedule", "off_hours"}
        if "late_trend" in self.strategies:
            required.update({"late_trend_percent", "late_trend_rug_test", "late_trend_slow_reversal",
                             "late_trend_dynamic_sizing", "late_trend_edge_filter"})
            if self.late_trend_start_auto is None:
                raise ValueError("Choose automatic or manual Late Trend timing")
            if not self.late_trend_start_auto and self.late_trend_start_after is None:
                raise ValueError("Include the manual Late Trend start time")
        if not required <= self.model_fields_set:
            raise ValueError("Review and submit all active funded settings")
        return self


class ExitUpdate(Strict):
    mode: Mode
    slug: VenueId
    exits: Exits


class Recover(Strict):
    venue_id: VenueId


class Account(Strict):
    key_id: VenueId
    secret_key: SecretStr | None = None

    @model_validator(mode="after")
    def secret_length(self):
        if self.secret_key is not None and len(self.secret_key.get_secret_value()) > 256:
            raise ValueError("Secret Key is too long")
        return self


def json_response(value, status=200):
    return Response(jsonify(value), status_code=status, media_type="application/json")


def bucket_candles(points, span=5):
    buckets = {}
    for stamp in sorted(points):
        point = points[stamp]
        bucket = stamp // span * span
        if bucket not in buckets:
            buckets[bucket] = {**point, "time": bucket}
        else:
            row = buckets[bucket]
            row["high"] = max(row["high"], point["high"])
            row["low"] = min(row["low"], point["low"])
            row["close"] = point["close"]
    return list(buckets.values())[-200:]


def jarvis_watch(market, history, book, now):
    """Paper display only. Compare rolling index moves with the favored outcome."""
    if not profile_open(market, now):
        return {"reason": "Waiting for an active round"}
    until = min(market["start"] + 360, market["end"])
    if now >= until:
        return {"reason": "Opening six minutes ended"}
    result = {"until": until, "reason": "Need a fresh two-sided book"}
    if not usable_book(book, now) or late_trend.market_midpoint(book) is None:
        return result
    bid, bid_qty = book["bid"][0]
    ask, ask_qty = book["ask"][0]
    if not 0 < bid < ask < 1 or min(bid_qty, ask_qty) <= 0:
        return result
    index = late_trend.up_probability(history, market.get("target"), market["end"], now)
    up = late_trend.market_adjusted_probability(index, (ask + bid) / 2)
    if up is None:
        return {**result, "reason": "Need target and fresh index volatility"}
    if up == D(".5"):
        return {**result, "reason": "No favored side"}
    side = "UP" if up > D(".5") else "DOWN"
    win = late_trend.side_probability(up, side)
    price, size = levels_for(book, side, "buy")[0]
    quantity = max(D(1), num(market["minimum"]))
    cost = price + fee_total([(quantity, price)]) / quantity
    latest = max(t for t in history if t <= now)

    def direction(seconds):
        anchor = next((t for t in range(latest - seconds, latest - seconds - 6, -1) if t in history), None)
        if anchor is None:
            return None
        move = num(history[latest]["close"]) - num(history[anchor]["close"])
        return "UP" if move > 0 else "DOWN" if move < 0 else "FLAT"

    short, long = direction(900), direction(2400)
    checks = [
        (ask - bid <= DEFAULT_STRATEGY_SPREAD, "Spread above 2¢"),
        (size >= quantity, "Insufficient offer size"),
        (win - cost >= late_trend.MIN_EDGE, "Net edge below 1¢"),
        (short and long, "Waiting for index history"),
        (short == long == side, "Trends disagree with forecast"),
    ]
    return {**result, "reason": next((msg for ok, msg in checks if not ok), None),
            "expires": min(latest + 5, now - quote_age(book, now) + 5),
            "side": side, "win": win, "price": price, "quantity": quantity,
            "spread": ask - bid, "edge": win - cost, "room": 1 - cost,
            "short": short, "long": long}


def blotter_stats(state):
    rows = state["blotter"]
    # Only the win rate resets. Fees and strategy totals always cover the full journal.
    win_from = slice(state.get("win_rate_reset_index", 0), None).indices(len(rows))[0]
    wins = 0
    fees = D(0)
    groups = {}
    for index, row in enumerate(rows):
        pnl = num(row["pnl"])
        fees += num(row["fees"])
        if index >= win_from and pnl > 0:
            wins += 1
        ident = (row["key"], row["source"])
        if ident not in groups:
            groups[ident] = {"key": row["key"], "source": row["source"], "count": 0, "pnl": D(0)}
        group = groups[ident]
        group["count"] += 1
        group["pnl"] += pnl
    return {"count": len(rows) - win_from, "wins": wins, "fees": fees, "groups": list(groups.values())}


def snapshot(engine, mode, key):
    state = engine.state(mode)
    now = engine.clock()
    slug = engine.active.get(key)
    market = engine.markets.get(slug)
    automatic_start = engine.late_trend_start_auto(mode)
    timing = engine.late_trend_timing_selection(market) if automatic_start else None
    book = engine.books.get(slug)
    asset, minutes = key.split("-")
    history = engine.reference.get(asset, {})
    last = max(history, default=0)
    prices = reference_window(history, last) if -1 <= now - last <= 5 else []
    depth = {}
    for side in ("UP", "DOWN"):
        depth[side] = {action: levels_for(book, side, action)[:8] if book else []
                       for action in ("buy", "sell")}
    active_order_slugs = {order["slug"] for order in engine.active_orders(mode)}
    positions = [{**p, "exits": engine.position_exits(p), "mark": engine.mark(p), "pending": now >= p["end"],
                  "settlement": engine.position_settlement(mode, p, now=now, has_active_order=p["slug"] in active_order_slugs),
                  "volatility": engine.volatility_status(mode, p),
                  "exit_bid": engine.position_exit_bid(p) if p["key"] in RETIRED_MARKET_KEYS else None} for p in state["positions"].values()
                 if not (p.get("hidden_pending") and now >= p["end"])]
    metrics = engine.metrics(mode)
    research = mode == "paper" and key == late_trend.MARKET
    fresh = bool(book and profile_open(market, now) and usable_book(book, now))
    risk = None
    if hypervisor.supported(market):
        sample = engine.hypervisor_sample(market)
        entries = {}
        for side in ("UP", "DOWN"):
            fraction, reason = hypervisor.entry(sample, side, "entry")
            entries[side] = {"fraction": fraction, "reason": reason}
        risk = {"sample": sample, "entries": entries, "paper_enabled": engine.state("paper").get("hypervisor_enabled", False),
                "paper_reference_balance": engine.paper_hypervisor_reference_balance()}
    names = FUNDED_STRATEGIES if mode == "live" else STRATEGIES
    preset = engine.state("live").get("schedule_preset")
    # Dropping just the retired slots would silently extend another strategy's hours.
    review_times = None
    if preset and set(preset).difference(FUNDED_STRATEGIES):
        review_times = {name: preset[name] for name in FUNDED_STRATEGIES if name in preset}
        preset = None
    off_hours = engine.off_hours(mode)
    signals = engine.signals
    if mode == "live":
        signals = {**engine.signals, **engine.funded_signals} if engine.automation is None else engine.funded_signals
    return {
        "now": now, "mode": mode, "demo": engine.demo, "key": key, "market": market,
        "markets": {k: engine.markets.get(engine.active.get(k)) for k in MARKET_KEYS},
        "book": {"age": max(0, quote_age(book, now)), "source": book["source"], "volume": book["volume"],
                 "fresh": fresh} if book else None,
        "jarvis": jarvis_watch(market, history, book, now) if research else None,
        "hypervisor": risk, "funded_hypervisor_supported": True,
        "depth": depth, "candles": bucket_candles(history),
        "reference": {"last": history[last]["close"], "age": max(0, now - last),
                      "move": history[last]["close"] - history[last - 30]["close"] if last - 30 in history else None}
                     if last else None,
        "reference_regime": reference_regime(prices) if prices else None,
        "mrea": engine.ledger.mrea(asset, int(minutes), now),
        "tradevisor": engine.ledger.tradevisor(asset, int(minutes), now),
        "tape": list(engine.tape.get(slug, []))[:25], "positions": positions,
        "auto_cash_out_price": AUTO_CASH_OUT_PRICE,
        "volatility_settings": engine.volatility_settings[mode].model_dump(),
        "orders": sorted(state["orders"].values(), key=lambda o: (o["state"] == "uncertain", o["created"]),
                         reverse=True)[:80],
        "blotter": state["blotter"][-100:][::-1], "events": state["events"][-80:][::-1],
        "stats": {**metrics, **blotter_stats(state), "started": state["started"]},
        "signals": [signals[key, name] for name in names
                    if (key, name) in signals and signals[key, name]["slug"] == slug],
        "funded_schedule_preset": preset, "funded_schedule_review": review_times,
        "off_hours": off_hours.model_dump(), "off_hours_percent": off_hours.percent_at(now),
        "paper_schedule": engine.state("paper").get("schedule"),
        "paper_scheduled": scheduled_strategy(engine.state("paper").get("schedule"), engine.clock()),
        "strategies": {name: engine.running[name] for name in names}, "spread": engine.spread,
        "funded_tests": sorted(FUNDED_TESTS),
        "paper_knn": engine.paper_knn_status() if mode == "paper" else None,
        "per_order_limit": engine.per_buy_limit(mode), "funded_allocation": engine.funded_allocation(),
        "max_per_buy_setting": MAX_FUNDED_PER_BUY if mode == "live" else EXPOSURE,
        "exposure_limit": engine.exposure_limit(mode),
        "can_edit_paper_equity": mode == "paper",
        "paper_loss_recovery": engine.strategy_test("paper", "loss_recovery"),
        "recovery_deficits": engine.recovery_deficits(mode, key),
        "paper_snipe_recovery": engine.state("paper").get("snipe_recovery", False),
        "paper_snipe_trend": engine.state("paper").get("snipe_trend", False),
        "paper_snipe_edge_filter": engine.state("paper").get("snipe_edge_filter", False),
        "paper_snipe_runner": engine.state("paper").get("snipe_runner", False),
        "paper_snipe_scale": engine.state("paper").get("snipe_scale", False),
        "paper_late_trend_percent": engine.paper_late_trend_percent(),
        "paper_late_trend_rug_test": engine.late_trend_rug_test("paper"),
        "paper_late_trend_slow_reversal": engine.paper_slow_reversal(),
        "paper_late_trend_momentum": engine.paper_late_trend_momentum(),
        "paper_late_trend_offer_band": engine.strategy_test("paper", "late_trend_offer_band"),
        "paper_late_trend_risk_cap": engine.strategy_test("paper", "late_trend_risk_cap"),
        "paper_late_trend_loss_pause": engine.strategy_test("paper", "late_trend_loss_pause"),
        "paper_late_trend_cap_only": engine.strategy_test("paper", "late_trend_cap_only"),
        "paper_late_trend_hedge": engine.paper_late_trend_hedge(),
        "paper_late_trend_filter": engine.paper_late_trend_filter(),
        "paper_late_trend_dynamic_sizing": engine.paper_late_trend_dynamic_sizing(),
        "funded_late_trend_dynamic_sizing_supported": True,
        "late_trend_offer_ceiling": LATE_TREND_MAX_PRICE,
        "late_trend_model": late_trend.MODEL,
        "late_trend_stability": {
            "min_confidence": late_trend_threshold(market["end"] - now) if market and minutes == "15" else None,
            "open_confidence": LATE_TREND_OPEN_CONFIDENCE,
            "close_confidence": LATE_TREND_CLOSE_CONFIDENCE,
            "ramp_start_remaining": LATE_TREND_CONFIDENCE_RAMP_START,
            "seconds": LATE_TREND_STABLE_SECONDS,
            "opens_after": engine.late_trend_start_after(mode, market),
            "max_opens_after": MAX_LATE_TREND_START,
            "manual_opens_after": engine.late_trend_manual_start(mode),
            "automatic": automatic_start,
            "auto_default": late_trend_timing.DEFAULT,
            "auto_min": late_trend_timing.STARTS[0],
            "auto_max": late_trend_timing.STARTS[-1],
            "auto_neighbors": timing[1] if timing else None,
            "closes_with_remaining": LATE_TREND_CLOSE_BUFFER,
        },
        "late_trend_decision": engine.late_trend_decision(market, totals=metrics) if research and market else None,
        "late_trend_decisions": list(decision_rows(engine, round_limit=6)) if research else [],
        "funded_automation": engine.funded_automation_status(),
        "alerts": engine.ledger.alerts(), "relay": engine.relay_status,
        "halt": state["halt"] or (mode == "live" and not engine.live_armed),
        "account": {"connected": engine.venue.signer is not None, "buying_power": engine.account,
                    "balance": engine.account_balance, "private_stream": engine.private_online},
        "note": engine.feed_note,
    }


def decision_rows(engine, *, round_limit=-1, full=False):
    orders = {order["slug"]: {key: order.get(key) for key in (
                  "side", "state", "filled", "qty", "limit", "submitted_at", "late_trend_sizing")}
              for order in engine.state("paper")["orders"].values()
              if order["source"] == LATE_TREND and order["key"] == late_trend.MARKET and order["action"] == "buy"}
    for row in engine.ledger.late_trend.rows(round_limit):
        if not full:
            row.pop("book", None)
        yield {**row, "paper_order": orders.get(row["slug"])}


def profile_open(market, now):
    return bool(market and market["start"] <= now < market["end"])


class UpgradeRevision(BaseModel):
    revision: str = Field(pattern=r"^[a-f0-9]{40}$")


class UpgradeNotice(UpgradeRevision):
    choice: Literal["skip", "later"]


def create_app(db: Path, *, port=8787, demo=False, recording=None, key_id=None, supplied_engine=None, credentials=None,
               request_worker_restart=None, trusted_host=None, trusted_origin=None, knn_margin=None,
               update_service=None, activate_release=None):
    trusted_host = trusted_host or os.environ.get("ROUNDLINE_TRUSTED_HOST", f"127.0.0.1:{port}")
    origin = trusted_origin or os.environ.get("ROUNDLINE_TRUSTED_ORIGIN", f"http://127.0.0.1:{port}")
    csrf = secrets.token_urlsafe(32)
    setup_token = secrets.token_urlsafe(32)
    login_file = db.parent / "login.json"
    login_required = supplied_engine is None or credentials is not None
    if credentials is None and login_required:
        credentials = auth.load_login(login_file)
    origin_url = urlsplit(origin)
    secure = origin_url.scheme == "https"
    if secure and (not origin_url.hostname or origin_url.username is not None or origin != f"https://{trusted_host}"
                   or origin_url.path or origin_url.query or origin_url.fragment):
        raise ValueError("Set the trusted HTTPS origin to the exact terminal host and optional port.")
    loopback_origin = (
        origin_url.hostname in {"127.0.0.1", "::1"}
        and origin == f"http://{trusted_host}"
        and origin_url.username is None
        and not (origin_url.path or origin_url.query or origin_url.fragment)
    )
    if login_required and not secure and not loopback_origin:
        raise ValueError("PolySniper15m login requires HTTPS for non-loopback origins.")
    if login_required and not loopback_origin:
        if credentials is None:
            raise ValueError("Complete PolySniper15m setup on the local browser before enabling remote access.")
        if credentials.get("kind") == "pin":
            raise ValueError("Remote access requires a PolySniper15m password. Run --set-login to replace the PIN.")
    cookie = "roundline_login"
    sessions = {}
    login_lock = asyncio.Lock()
    next_login = 0.0
    user_data = user_data_path(db.parent) if login_required and not demo else None

    def signed_in(request):
        return not login_required or sessions.get(request.cookies.get(cookie), 0) > time.monotonic()

    def local_browser(request):
        return loopback_origin and request.client is not None and request.client.host in {"127.0.0.1", "::1"}

    def sign_in(request, destination):
        now = time.monotonic()
        for token, expiry in list(sessions.items()):
            if expiry <= now:
                del sessions[token]
        sessions.pop(request.cookies.get(cookie), None)
        token = secrets.token_urlsafe(32)
        sessions[token] = now + 12 * 3600
        response = RedirectResponse(destination, status_code=303)
        response.set_cookie(cookie, token, max_age=12 * 3600, httponly=True, samesite="strict", secure=secure)
        return response

    def after_login(request):
        if demo or credentials is None or "username" in credentials:
            return "/"
        live = request.app.state.engine.state("live")
        return "/" if live["account"] or live.get("account_setup_skipped") else "/setup/account"

    async def form_fields(request, *names):
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            raise HTTPException(415, "Unsupported form encoding")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 8192:
                raise HTTPException(413, "Request too large")
            data.extend(chunk)
        fields = parse_qs(data.decode(), keep_blank_values=True, max_num_fields=len(names),
                          strict_parsing=True, errors="strict")
        values = []
        for name in names:
            value, = fields[name]
            values.append(value)
        return values

    @asynccontextmanager
    async def lifespan(app):
        db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with db.with_suffix(".lock").open("a+b") as db_lock:
            if sys.platform == "win32":
                try:
                    win32file.LockFile(msvcrt.get_osfhandle(db_lock.fileno()), 0, 0, 1, 0)
                except pywintypes.error as exc:
                    if exc.winerror != winerror.ERROR_LOCK_VIOLATION:
                        raise
                    raise RuntimeError("Another PolySniper15m process owns this ledger") from exc
            else:
                try:
                    fcntl.flock(db_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("Another PolySniper15m process owns this ledger") from exc
            venue = feeds.DemoVenue() if demo else Venue()
            engine = supplied_engine or Engine(Ledger(db), venue, demo=demo, recording=recording, knn_margin=knn_margin)
            app.state.engine = engine
            app.state.status_history = status.StatusHistory(engine.ledger.conn)
            app.state.stats_log = stats_log.StatsLog(engine.ledger.conn, getattr(update_service, "installed", None))
            app.state.status_context = StatusContext(engine.ledger.conn, engine.clock, demo=engine.demo)
            if not demo and (credentials is not None or not login_required):
                try:
                    startup_id = key_id
                    if not startup_id and user_data is not None and not os.getenv("ROUNDLINE_SECRET_KEY"):
                        saved = await asyncio.to_thread(read_user_data, user_data, startup_only=True)
                        startup_id = saved[0] if saved else None
                    if startup_id:
                        engine.account_expected = True
                        await connect_account(engine, startup_id, user_data=user_data)
                except (TradeError, CredentialError) as exc:
                    engine.account_expected = True
                    engine.event("live", f"Account connection unavailable: {exc}")
                    engine.ledger.save("live")
            tasks = []
            research_venue = None
            status_venue = None
            context_client = None
            if not supplied_engine:
                # Calendar generation can take several seconds on a cold cache.
                await asyncio.to_thread(stock_sessions.adjacent_events, engine.clock())

                async def warm_calendar():
                    await asyncio.to_thread(stock_sessions.warm_next_month, engine.clock())

                tasks.append(asyncio.create_task(feeds.cycle(engine, warm_calendar, "Stock session calendar", 3600)))
                tasks.append(asyncio.create_task(app.state.stats_log.run(engine)))
                async def capture_prices():
                    engine.capture_prices()

                tasks.append(asyncio.create_task(feeds.cycle(engine, capture_prices, "Hypervisor price journal", hypervisor.INTERVAL,
                                                             error_interval=10)))
                async def maintain_with_heartbeat():
                    try:
                        await engine.maintain()
                    except Exception:
                        engine.maintenance_seen = None
                        raise
                    engine.maintenance_seen = engine.clock()

                tasks.append(asyncio.create_task(feeds.cycle(engine, maintain_with_heartbeat, "Trade worker",
                                                             lambda: 0.25 if engine.snipe_enabled() else 0.7)))
                if demo:
                    tasks.append(asyncio.create_task(feeds.cycle(engine, lambda: feeds.demo_tick(engine), "Demo", 1)))
                else:
                    loops = [(lambda key=k: feeds.discover(engine, key), "Market discovery", 3) for k in MARKET_KEYS]
                    loops += [(lambda key=k: feeds.book(engine, key), f"{k} book",
                               lambda key=k: 1 if engine.snipe_enabled(key) else 2) for k in MARKET_KEYS]
                    loops += [(lambda: feeds.references(engine), "Reference prices", 1),
                              (lambda: feeds.retired_books(engine), "Books for retired positions", 2),
                              (lambda: feeds.relay_pull(engine), "Alert relay", 4)]
                    tasks += [asyncio.create_task(feeds.cycle(engine, fn, label, seconds, error_interval=15 if label != "Alert relay" else None))
                              for fn, label, seconds in loops]
                    tasks += [asyncio.create_task(fn(engine)) for fn in (feeds.market_stream, feeds.private_stream)]
                if not demo:
                    research_venue = Venue()
                    status_venue = Venue()
                    context_client = httpx.AsyncClient(timeout=7)
                    tasks.append(asyncio.create_task(app.state.status_history.run(engine, status_venue)))
                    tasks.extend(asyncio.create_task(app.state.status_context.run(context_client, provider, interval))
                                 for provider, interval in (("news", 300), ("sentiment", SENTIMENT_INTERVAL), ("jewish", 86400)))
                tasks.append(asyncio.create_task(feeds.cycle(
                    engine, lambda: feeds.record_settlements(engine, research_venue=research_venue),
                    "Settlement recording", 8)))
            try:
                if activate_release is not None:
                    tasks.append(asyncio.create_task(activate_release()))
                if update_service is not None and not demo:
                    tasks.append(asyncio.create_task(update_service.monitor()))
                yield
            finally:
                engine.restarting = True
                if update_service is not None and update_service.job is not None:
                    tasks.append(update_service.job)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if hasattr(venue, "http"):
                    await venue.http.aclose()
                if research_venue is not None:
                    await research_venue.http.aclose()
                if status_venue is not None:
                    await status_venue.http.aclose()
                if context_client is not None:
                    await context_client.aclose()
                if not supplied_engine:
                    engine.ledger.conn.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        nonlocal credentials
        if request.headers.get("host") != trusted_host:
            return json_response({"error": "Use the configured terminal URL"}, 403)
        path = request.url.path
        if path in {"/healthz", "/readyz"} and request.method in {"GET", "HEAD"}:
            ready = path == "/healthz" or not status.readiness_issues(request.app.state.engine)
            return Response(status_code=204 if ready else 503, headers={"Cache-Control": "no-store"})
        if login_required and credentials is None:
            # Demo and the regular worker can share the same login file.
            credentials = auth.load_login(login_file)
        is_form = path in {"/login", "/logout", "/setup", "/setup/account", "/setup/account/skip"}
        if path not in {"/login", "/logout", "/setup"} and not signed_in(request):
            if path in {"/", "/status", "/setup/account"} and request.method in {"GET", "HEAD"}:
                destination = "/setup" if credentials is None else "/login"
                if path == "/setup/account" and credentials is not None:
                    destination = "/login?setup=1"
                return RedirectResponse(destination, status_code=303, headers={"Cache-Control": "no-store"})
            return json_response({"error": "Sign in to PolySniper15m first"}, 401)
        if request.method not in ("GET", "HEAD") and is_form:
            form_origin = request.headers.get("origin")
            same_origin_navigation = (
                form_origin in (None, "null") and request.headers.get("sec-fetch-site") == "same-origin"
            )
            if form_origin != origin and not same_origin_navigation:
                return json_response({"error": "Invalid terminal origin"}, 403)
        if request.method not in ("GET", "HEAD") and not is_form and (
            request.headers.get("origin") != origin
            or not secrets.compare_digest(request.headers.get("x-roundline-token", ""), csrf)
            or not request.headers.get("content-type", "").startswith("application/json")
        ):
            return json_response({"error": "Invalid terminal session"}, 403)
        if request.app.state.engine.restarting and request.method not in ("GET", "HEAD") and request.url.path != "/api/worker/restart":
            return json_response({"error": "The PolySniper15m worker is restarting."}, 503)
        length = request.headers.get("content-length", "0")
        if not length.isdecimal() or len(length) > 6 or int(length) > 8192:
            return json_response({"error": "Invalid terminal request length"}, 413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store" if login_required or path.startswith("/api") else "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/setup")
    async def setup(request: Request):
        if not login_required or credentials is not None:
            return RedirectResponse("/", status_code=303)
        if not local_browser(request):
            raise HTTPException(403, "Open the local PolySniper15m URL to create your login.")
        return HTMLResponse(auth.setup_login_page(setup_token))

    @app.post("/setup")
    async def create_login(request: Request):
        nonlocal credentials
        if not login_required or credentials is not None:
            return RedirectResponse("/", status_code=303)
        if not local_browser(request):
            raise HTTPException(403, "Open the local PolySniper15m URL to create your login.")
        try:
            password, confirmation, token = await form_fields(request, "password", "confirmation", "token")
        except (KeyError, ValueError):
            message = "Enter and confirm your PIN or password."
            return HTMLResponse(auth.setup_login_page(setup_token, message), status_code=400)
        if not secrets.compare_digest(token.encode(), setup_token.encode()):
            raise HTTPException(403, "Reload the setup page and try again.")
        if password != confirmation:
            return HTMLResponse(auth.setup_login_page(setup_token, "The PIN or password entries must match."), status_code=400)
        if not auth.is_pin(password) and not 12 <= len(password) <= 256:
            message = "Choose a 4-digit PIN or a password of 12 to 256 characters."
            return HTMLResponse(auth.setup_login_page(setup_token, message), status_code=400)
        async with login_lock:
            if credentials is not None:
                return RedirectResponse("/", status_code=303)
            try:
                credentials = await asyncio.to_thread(auth.save_login, login_file, password)
            except FileExistsError:
                credentials = auth.load_login(login_file)
                return RedirectResponse("/login", status_code=303)
            except OSError:
                message = "PolySniper15m could not save your login. Check the data directory permissions and try again."
                return HTMLResponse(auth.setup_login_page(setup_token, message), status_code=503)
            return sign_in(request, after_login(request))

    @app.get("/login")
    async def login(request: Request, setup: bool = False):
        if login_required and credentials is None:
            return RedirectResponse("/setup", status_code=303)
        destination = "/setup/account" if setup and not demo else after_login(request)
        if signed_in(request):
            return RedirectResponse(destination, status_code=303)
        return HTMLResponse(auth.login_page(username_required="username" in credentials,
                                            pin=credentials.get("kind") == "pin", setup=setup))

    @app.post("/login")
    async def authenticate(request: Request, setup: bool = False):
        nonlocal next_login
        if credentials is None:
            return RedirectResponse("/setup" if login_required else "/", status_code=303)
        username_required = "username" in credentials
        pin = credentials.get("kind") == "pin"
        if pin and not local_browser(request):
            raise HTTPException(403, "Open the local PolySniper15m URL to sign in with a PIN.")

        def failed(message, status_code):
            return HTMLResponse(auth.login_page(message, username_required=username_required, pin=pin, setup=setup),
                                status_code=status_code)

        secret_label = "PIN" if pin else ("username or password" if username_required else "password")
        try:
            if username_required:
                username, password = await form_fields(request, "username", "password")
            else:
                password, = await form_fields(request, "password")
                username = ""
        except (ValueError, KeyError):
            return failed("Complete the sign-in form.", 400)
        valid_length = auth.is_pin(password) if pin else 12 <= len(password) <= 256
        if len(username) > 64 or not valid_length:
            return failed(f"Invalid {secret_label}.", 401)
        async with login_lock:
            if time.monotonic() < next_login:
                return failed("Wait a moment before trying again.", 429)
            digest = await asyncio.to_thread(auth.password_hash, password, bytes.fromhex(credentials["salt"]))
            valid_user = secrets.compare_digest(username.encode(), credentials.get("username", "").encode())
            if not (secrets.compare_digest(digest.hex(), credentials["hash"]) and valid_user):
                next_login = time.monotonic() + 2
                return failed(f"Invalid {secret_label}.", 401)
            return sign_in(request, "/setup/account" if setup and not demo else after_login(request))

    @app.post("/logout")
    async def logout(request: Request):
        sessions.pop(request.cookies.get(cookie), None)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(cookie, secure=secure, httponly=True, samesite="strict")
        return response

    @app.exception_handler(TradeError)
    @app.exception_handler(VenueError)
    @app.exception_handler(updates.UpdateError)
    async def rejected(_request, exc):
        return json_response({"error": str(exc)}, 502 if isinstance(exc, VenueError) else 409)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        if request.url.path == "/api/account":
            return json_response({"error": "Enter a valid Polymarket US Key ID and an optional Secret Key."}, 422)
        return await request_validation_exception_handler(request, exc)

    def service(request: Request):
        return request.app.state.engine

    E = Annotated[Engine, Depends(service)]

    @asynccontextmanager
    async def mutate(engine):
        async with engine.lock:
            # A request can queue behind the restart after passing the middleware check.
            if engine.restarting:
                raise HTTPException(503, "The PolySniper15m worker is restarting.")
            yield

    async def saved_key_id(*, environment=False):
        if user_data is None:
            return None
        if os.getenv("ROUNDLINE_SECRET_KEY"):
            return os.getenv("ROUNDLINE_KEY_ID") if environment else None
        try:
            saved = await asyncio.to_thread(read_user_data, user_data)
        except CredentialError:
            return None
        return saved[0] if saved else None

    @app.get("/setup/account")
    async def setup_account(engine: E):
        if user_data is None or engine.demo:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(auth.setup_account_page(csrf, saved_key_id=await saved_key_id(environment=True)))

    @app.post("/setup/account")
    async def save_setup_account(request: Request, engine: E):
        if user_data is None or engine.demo:
            return RedirectResponse("/", status_code=303)
        saved_id = await saved_key_id(environment=True)
        try:
            entered_id, secret, token = await form_fields(request, "key_id", "secret_key", "token")
            if not secrets.compare_digest(token.encode(), csrf.encode()):
                raise HTTPException(403, "Reload the setup page and try again.")
            body = Account(key_id=entered_id.strip(), secret_key=secret.strip() or None)
            if body.secret_key is None and body.key_id != saved_id:
                raise ValueError
        except (KeyError, ValueError):
            message = "Enter the matching Polymarket US Key ID and Secret Key."
            return HTMLResponse(auth.setup_account_page(csrf, message, saved_key_id=saved_id), status_code=400)

        try:
            async with mutate(engine):
                encoded = body.secret_key.get_secret_value() if body.secret_key else None
                await connect_account(engine, body.key_id, encoded, user_data=user_data,
                                      remember=True, connect_on_startup=True)
        except TradeError as exc:
            return HTMLResponse(auth.setup_account_page(csrf, str(exc), saved_key_id=saved_id), status_code=409)
        return RedirectResponse("/", status_code=303)

    @app.post("/setup/account/skip")
    async def skip_setup_account(request: Request, engine: E):
        try:
            token, = await form_fields(request, "token")
        except (KeyError, ValueError):
            raise HTTPException(400, "Reload the setup page and try again.") from None
        if not secrets.compare_digest(token.encode(), csrf.encode()):
            raise HTTPException(403, "Reload the setup page and try again.")
        if user_data is not None and not engine.demo:
            async with mutate(engine):
                engine.state("live")["account_setup_skipped"] = True
                engine.ledger.save("live")
        return RedirectResponse("/", status_code=303)

    @app.get("/api/session")
    async def session(engine: E):
        return {"token": csrf, "login_required": login_required,
                "can_restart_worker": request_worker_restart is not None,
                "can_check_updates": update_service is not None,
                "saved_key_id": None if engine.demo else await saved_key_id()}

    def stop_for_restart(engine, reason):
        engine.stop_funded_automation(reason)
        engine.restarting = True
        engine.live_armed = False
        engine.running = dict.fromkeys(STRATEGIES, False)

    @app.post("/api/worker/restart", status_code=202)
    async def restart_worker(engine: E, background: BackgroundTasks):
        if request_worker_restart is None:
            raise HTTPException(503, "Worker restart is unavailable for this launch.")
        async with engine.lock:
            if engine.upgrade_pending:
                raise updates.UpdateError("An upgrade is already managing the worker restart.")
            if not engine.restarting:
                stop_for_restart(engine, "Worker restart requested")
                background.add_task(request_worker_restart)
        return {"restarting": True}

    if update_service is not None:
        async def restart_for_upgrade(engine, release):
            stop_for_restart(engine, "Worker upgrade requested")
            await request_worker_restart(release)

        @app.get("/api/updates")
        async def update_status(engine: E):
            return update_service.status(engine)

        @app.post("/api/updates/check")
        async def check_updates(engine: E):
            await update_service.check(manual=True)
            return update_service.status(engine)

        @app.post("/api/updates/notice")
        async def update_notice(body: UpgradeNotice, engine: E):
            async with mutate(engine):
                try:
                    update_service.dismiss(body.revision, body.choice)
                except OSError as exc:
                    raise updates.UpdateError("Could not save your update reminder on this server.") from exc
            return update_service.status(engine)

        @app.post("/api/updates/start", status_code=202)
        async def start_upgrade(body: UpgradeRevision, engine: E):
            async with mutate(engine):
                if request_worker_restart is None:
                    raise updates.UpdateError("Worker restart is unavailable for this launch.")
                update_service.start(engine, body.revision, restart_for_upgrade)
            return update_service.status(engine)

        @app.post("/api/updates/cancel")
        async def cancel_upgrade(engine: E):
            async with mutate(engine):
                update_service.cancel(engine)
            return update_service.status(engine)

    @app.get("/api/state")
    async def state(engine: E, mode: Mode = "paper", key: Key = "BTC-15"):
        return json_response(snapshot(engine, mode, key))

    @app.get("/api/status/live")
    async def status_live(request: Request, engine: E, mode: Mode = "live"):
        return json_response(status.live(engine, request.app.state.status_history, mode))

    @app.get("/api/status/history")
    async def status_history(request: Request, engine: E, hours: int = 24, mode: Mode = "live"):
        if hours not in status.RANGES:
            raise HTTPException(422, "Use 1, 4, 12, 24, 72, or 168 hours.")
        store = request.app.state.stats_log if mode == "paper" else request.app.state.status_history
        return json_response(status.history(engine, store, hours, mode))

    @app.get("/api/status/context")
    async def status_context(request: Request):
        return json_response(request.app.state.status_context.snapshot())

    context_lock = asyncio.Lock()

    @app.get("/api/trade-context.zip")
    async def download_trade_context(engine: E):
        if context_lock.locked():
            raise HTTPException(429, "A trade context export is already running")
        async with context_lock:
            path = engine.ledger.conn.execute("PRAGMA database_list").fetchone()[2]
            now = engine.clock()
            revision = getattr(update_service, "installed", None)
            archive = await asyncio.to_thread(trade_context.build, Path(path), now, engine.demo, revision)
        stamp = datetime.fromtimestamp(now, ET).strftime("%Y%m%d-%H%M%S%z")
        return Response(archive, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="polysniper-context-{stamp}.zip"'})

    @app.get("/api/stats-log")
    async def diagnostic_stats(request: Request, engine: E, hours: int = 24):
        if not 1 <= hours <= 168:
            raise HTTPException(422, "Hours must be between 1 and 168.")
        return json_response({"interval_seconds": stats_log.INTERVAL, "retention_days": 7,
                              "samples": request.app.state.stats_log.read(engine.clock(), hours)})

    @app.get("/api/stream")
    async def stream(request: Request, engine: E, mode: Mode = "paper", key: Key = "BTC-15"):
        async def publish():
            while not engine.restarting and signed_in(request) and not await request.is_disconnected():
                yield f"data: {jsonify(snapshot(engine, mode, key))}\n\n"
                await asyncio.sleep(1)
        return StreamingResponse(publish(), media_type="text/event-stream")

    @app.post("/api/preview")
    async def preview(body: SellDraft, engine: E):
        async with mutate(engine):
            try:
                return json_response(await engine.preview(body.model_dump(exclude_none=True)))
            except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
                raise TradeError(str(exc)) from exc

    @app.post("/api/confirm")
    async def confirm(body: Confirm, engine: E):
        async with mutate(engine):
            try:
                return json_response(await engine.confirm(body.token))
            except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
                raise TradeError(str(exc)) from exc

    @app.post("/api/manual/preview")
    async def manual_preview(body: ManualDraft, engine: E):
        async with mutate(engine):
            try:
                return json_response(await engine.manual_preview(body.model_dump(exclude_none=True)))
            except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
                raise TradeError(str(exc)) from exc

    @app.post("/api/gate")
    async def gate(body: Gate, engine: E):
        generation = engine.pause_generation
        if body.mode == "live" and body.halt:
            engine.pause_funded_entries()
        async with mutate(engine):
            if body.mode == "live" and body.halt:
                await engine.cancel_paused_funded_entries()
                if engine.ledger.funded_save_failed:
                    raise TradeError("Entries paused in memory. Journal write failed. Verify open orders at the exchange.")
            elif body.mode == "live" and generation != engine.pause_generation:
                raise TradeError("Funded entries paused while the request was waiting")
            else:
                await engine.halt(body.mode, body.halt)
        return {"ok": True}

    @app.post("/api/daily-loss-limit")
    async def daily_loss_limit(body: DailyLossLimit, engine: E):
        async with mutate(engine):
            # Older clients omit optional limits. Only an explicit null removes one.
            percent = body.percent if "percent" in body.model_fields_set else engine.state(body.mode).get("daily_loss_percent")
            rolling = {name: getattr(body, f"rolling_{name}") for name in ("24h", "72h")
                       if f"rolling_{name}" in body.model_fields_set}
            engine.set_daily_loss_limit(body.mode, body.amount, percent=percent, rolling=rolling)
        return {"ok": True}

    @app.post("/api/paper-equity")
    async def paper_equity(body: PaperEquity, engine: E):
        async with mutate(engine):
            engine.set_paper_equity(body.amount)
        return {"ok": True}

    @app.post("/api/trade-limits")
    async def trade_limits(body: TradeLimits, engine: E):
        async with mutate(engine):
            engine.set_trade_limits(body.mode, body.per_buy, body.allocation, body.exposure_limit)
        return {"ok": True}

    @app.post("/api/account/refresh")
    async def refresh_account(engine: E):
        async with mutate(engine):
            await engine.refresh_funded_balance()
        return {"ok": True}

    @app.post("/api/funded-daily-pnl/reset")
    async def reset_funded_daily_pnl(engine: E):
        async with mutate(engine):
            engine.reset_funded_daily_pnl()
        return {"ok": True}

    @app.post("/api/display/{mode}/clear-pending-positions")
    async def clear_pending_positions(mode: Mode, engine: E):
        async with mutate(engine):
            for position in engine.state(mode)["positions"].values():
                if position["end"] <= engine.clock():
                    position["hidden_pending"] = True
            engine.event(mode, "Pending positions hidden from Positions & exits")
            engine.ledger.save(mode)
        return {"ok": True}

    @app.post("/api/settlements/{mode}/retry")
    async def retry_settlements(mode: Mode, engine: E):
        async with mutate(engine):
            queued = engine.retry_expired_positions(mode)
        return {"queued": queued}

    @app.post("/api/display/{mode}/reset-win-rate")
    async def reset_win_rate(mode: Mode, engine: E):
        async with mutate(engine):
            state = engine.state(mode)
            state["win_rate_reset_index"] = len(state["blotter"])
            engine.event(mode, "Win rate display reset")
            engine.ledger.save(mode)
        return {"ok": True}

    @app.post("/api/funded-automation/arm")
    async def arm_funded_automation(body: FundedAutomationArm, engine: E):
        generation = engine.disarm_generation
        async with mutate(engine):
            if generation != engine.disarm_generation:
                raise TradeError("Funded automation stopped while the request was waiting")
            await engine.arm_funded_automation(**body.model_dump(exclude={"confirmation"}))
            return json_response(engine.funded_automation_status())

    @app.post("/api/funded-automation/update")
    async def update_funded_automation(body: FundedAutomationUpdate, engine: E):
        async with mutate(engine):
            await engine.arm_funded_automation(**body.model_dump(exclude={"confirmation"}))
            return json_response(engine.funded_automation_status())

    @app.post("/api/funded-automation/disarm")
    async def disarm_funded_automation(engine: E):
        engine.stop_funded_automation("Stopped by the operator")
        async with mutate(engine):
            await engine.cancel_paused_funded_entries()
            return json_response(engine.funded_automation_status())

    @app.post("/api/cancel/{mode}/{order_id}")
    async def cancel(mode: Mode, order_id: VenueId, engine: E):
        async with mutate(engine):
            await engine.cancel(mode, order_id)
        return {"ok": True}

    @app.post("/api/recover/{order_id}")
    async def recover(order_id: VenueId, body: Recover, engine: E):
        async with mutate(engine):
            order = engine.state("live")["orders"].get(order_id)
            if not order or order["state"] != "uncertain" or not engine.venue.signer:
                raise TradeError("Only an unresolved funded order can be reconciled")
            try:
                await engine.reconcile(order, body.venue_id)
            except TradeError:
                raise
            except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
                raise TradeError("Exchange order does not match the recorded intent") from exc
        return {"ok": True}

    @app.post("/api/exits")
    async def exits(body: ExitUpdate, engine: E):
        async with mutate(engine):
            position = engine.state(body.mode)["positions"].get(body.slug)
            if not position or position["end"] <= engine.clock():
                raise TradeError("No open position for these exit rules")
            position["exits"] = body.exits.model_dump(exclude_none=True)
            if position["source"] == SNIPE:
                position["snipe_custom_exits"] = True
            position["high"] = "0"
            engine.event(body.mode, f"Exit rules updated for {position['key']}")
            engine.ledger.save(body.mode)
        return {"ok": True}

    def save_schedule(engine, mode, body):
        validate_schedule(body.schedule)
        state = engine.state(mode)
        state["schedule_preset" if mode == "live" else "schedule"] = body.schedule
        if body.off_hours is not None:
            state["off_hours"] = body.off_hours.model_dump(mode="json")
        hours = engine.off_hours(mode)
        sizing = f"{hours.start}–{hours.end} at {hours.percent}%" if hours.enabled else "off"
        label = "Funded schedule preset" if mode == "live" else "Daily entry schedule"
        engine.event(mode, f"{label} (ET) · {body.schedule or 'off'} · Off-hours sizing {sizing}")
        engine.ledger.save(mode)

    @app.post("/api/funded-schedule-preset")
    async def funded_schedule_preset(body: FundedSchedule, engine: E):
        async with mutate(engine):
            if engine.automation is not None:
                raise TradeError("Stop funded automation before changing the saved schedule")
            save_schedule(engine, "live", body)
        return {"ok": True}

    @app.post("/api/paper-schedule")
    async def paper_schedule(body: EntrySchedule, engine: E):
        async with mutate(engine):
            save_schedule(engine, "paper", body)
        return {"ok": True}

    @app.post("/api/strategy")
    async def strategy(body: Strategy, engine: E):
        async with mutate(engine):
            if body.spread is not None:
                engine.set_paper_strategy_spread(body.spread)
            engine.set_paper_strategy(body.name, body.enabled)
            engine.event("paper", f"{body.name.replace('_', ' ').title()} {'enabled' if body.enabled else 'paused'} in paper")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-strategy-spread")
    async def paper_strategy_spread(body: PaperStrategySpread, engine: E):
        async with mutate(engine):
            engine.set_paper_strategy_spread(body.spread)
        return {"ok": True}

    @app.post("/api/paper-knn")
    async def paper_knn(body: PaperKnnSettings, engine: E):
        async with mutate(engine):
            engine.set_paper_knn(body.enabled, body.margin)
            return engine.paper_knn_status()

    @app.post("/api/paper-hypervisor")
    async def paper_hypervisor(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["hypervisor_enabled"] = body.enabled
            engine.event("paper", f"Trade hypervisor {'enabled' if body.enabled else 'disabled'} for BTC and ETH paper strategies")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-late-trend-risk-cap")
    async def paper_late_trend_risk_cap(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["late_trend_risk_cap"] = body.enabled
            engine.event("paper", f"Late Trend 10% risk cap {'enabled' if body.enabled else 'disabled'} for new buys")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-late-trend-loss-pause")
    async def paper_late_trend_loss_pause(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["late_trend_loss_pause"] = body.enabled
            engine.event("paper", f"Late Trend loss pause {'enabled' if body.enabled else 'disabled'} for new buys")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-late-trend-cap-only")
    async def paper_late_trend_cap_only(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["late_trend_cap_only"] = body.enabled
            engine.event("paper", f"Late Trend entry cap only {'enabled' if body.enabled else 'disabled'} for new rounds")
            engine.ledger.save("paper")
        return {"ok": True}

    async def paper_sizing_test(engine, name, label, enabled):
        async with mutate(engine):
            state = engine.state("paper")
            if enabled and any(state.get(other) for other in SIZING_TESTS - {name}):
                raise TradeError("Choose only one Snipe sizing test or loss recovery")
            state[name] = enabled
            engine.event("paper", f"{label} {'enabled' if enabled else 'disabled'} for new Paper entries")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-loss-recovery")
    async def paper_loss_recovery(body: LateTrendTest, engine: E):
        return await paper_sizing_test(engine, "loss_recovery", "Loss recovery sizing", body.enabled)

    @app.post("/api/paper-snipe-recovery")
    async def paper_snipe_recovery(body: LateTrendTest, engine: E):
        return await paper_sizing_test(engine, "snipe_recovery", "Snipe recovery sizing", body.enabled)

    @app.post("/api/paper-snipe-trend")
    async def paper_snipe_trend(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["snipe_trend"] = body.enabled
            engine.event("paper", f"Snipe trend filter {'enabled' if body.enabled else 'disabled'} for Paper entries")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-snipe-edge-filter")
    async def paper_snipe_edge_filter(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.state("paper")["snipe_edge_filter"] = body.enabled
            engine.event("paper", f"Snipe after-fee filter {'enabled' if body.enabled else 'disabled'} for Paper entries")
            engine.ledger.save("paper")
        return {"ok": True}

    @app.post("/api/paper-snipe-runner")
    async def paper_snipe_runner(body: LateTrendTest, engine: E):
        return await paper_sizing_test(engine, "snipe_runner", "Snipe runner", body.enabled)

    @app.post("/api/paper-snipe-scale")
    async def paper_snipe_scale(body: LateTrendTest, engine: E):
        return await paper_sizing_test(engine, "snipe_scale", "Snipe scale-in test", body.enabled)

    @app.post("/api/paper-hypervisor-reference")
    async def paper_hypervisor_reference(body: HypervisorReferenceUpdate, engine: E):
        async with mutate(engine):
            engine.set_paper_hypervisor_reference_balance(body.reference_balance)
        return {"ok": True}

    @app.post("/api/paper-late-trend-size")
    async def paper_late_trend_size(body: LateTrendSize, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_percent(body.percent)
        return {"ok": True}

    @app.post("/api/paper-late-trend-start")
    async def paper_late_trend_start(body: LateTrendStart, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_start(body.seconds, automatic=body.automatic)
        return {"ok": True}

    @app.post("/api/paper-late-trend-filter")
    async def paper_late_trend_filter(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_filter(body.enabled)
        return {"ok": True}

    @app.post("/api/paper-late-trend-rug-test")
    async def paper_late_trend_rug_test(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_rug_test(body.enabled)
        return {"ok": True}

    @app.post("/api/paper-late-trend-slow-reversal")
    async def paper_late_trend_slow_reversal(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_slow_reversal(body.enabled)
        return {"ok": True}

    @app.post("/api/paper-late-trend-momentum")
    async def paper_late_trend_momentum(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_momentum(body.enabled)
        return {"ok": True}

    @app.post("/api/paper-late-trend-offer-band")
    async def paper_late_trend_offer_band(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_offer_band(body.enabled)
        return {"ok": True}

    @app.post("/api/paper-late-trend-hedge")
    async def paper_late_trend_hedge(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_hedge(body.enabled)
        return {"ok": True}

    @app.post("/api/volatility-cash-out")
    async def volatility_cash_out(body: VolatilityUpdate, engine: E):
        async with mutate(engine):
            if body.mode == "live" and body.settings.enabled and body.authorization is None:
                raise TradeError("Explicit funded volatility cash-out authorization is required")
            engine.set_volatility(body.mode, body.settings)
            return json_response(engine.volatility_settings[body.mode].model_dump())

    @app.post("/api/paper-late-trend-dynamic-sizing")
    async def paper_late_trend_dynamic_sizing(body: LateTrendTest, engine: E):
        async with mutate(engine):
            engine.set_paper_late_trend_dynamic_sizing(body.enabled)
        return {"ok": True}

    @app.post("/api/account")
    async def account(body: Account, engine: E):
        async with mutate(engine):
            secret = body.secret_key.get_secret_value().strip() if body.secret_key else None
            saved = await connect_account(engine, body.key_id, secret, user_data=user_data, remember=user_data is not None)
        return {"ok": True, "saved": bool(saved)}

    @app.get("/api/blotter.csv")
    async def export(engine: E, mode: Mode = "paper"):
        buffer = io.StringIO()
        columns = ["time_et", "slug", "key", "side", "qty", "entry", "exit", "fees", "pnl", "source", "reason",
                   "held_seconds"]
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in engine.state(mode)["blotter"]:
            writer.writerow({**row, "time_et": datetime.fromtimestamp(row["time"], ET).isoformat()})
        return Response(buffer.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="roundline-{mode}-blotter.csv"'})

    @app.get("/api/hypervisor-prices.ndjson")
    async def export_prices(engine: E):
        through = engine.ledger.conn.execute("SELECT coalesce(max(id), 0) FROM hypervisor_prices").fetchone()[0]

        async def lines():
            after = 0
            while after < through:
                page = list(engine.ledger.prices.rows(after, through))
                if not page:
                    break
                for row in page:
                    yield jsonify(row) + "\n"
                after = page[-1]["id"]
                await asyncio.sleep(0)

        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Content-Disposition": 'attachment; filename="hypervisor-prices.ndjson"'})

    @app.get("/api/late-trend-decisions.ndjson")
    async def export_decisions(engine: E):
        async def lines():
            for row in decision_rows(engine, full=True):
                yield jsonify(row) + "\n"

        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Content-Disposition": 'attachment; filename="roundline-late-trend-decisions.ndjson"'})

    @app.get("/", response_model=None)
    async def root():
        index = ROOT / "dist/index.html"
        if not index.is_file():
            raise HTTPException(503, "Build the frontend with npm run build")
        return FileResponse(index)

    @app.get("/status", response_model=None)
    async def status_page():
        page = ROOT / "dist/status.html"
        if not page.is_file():
            raise HTTPException(503, "Build the frontend with npm run build")
        return FileResponse(page)

    app.mount("/assets", StaticFiles(directory=ROOT / "dist/assets", check_dir=False), name="assets")
    return app


async def connect_account(engine, key_id, secret=None, *, user_data=None, remember=False, connect_on_startup=False):
    if engine.demo:
        raise TradeError("Funded accounts are unavailable in the offline walkthrough")
    if engine.venue.signer is not None:
        if engine.venue.signer.key_id != key_id:
            raise TradeError("Restart the terminal to change credentials")
        if not secret and not remember:
            return False
    encoded = secret
    try:
        if not encoded and user_data is not None:
            encoded = await asyncio.to_thread(read_credentials, key_id, user_data=user_data)
        signer = Signer(key_id, encoded) if encoded else await asyncio.to_thread(Signer.saved, key_id)
    except CredentialError as exc:
        raise TradeError(str(exc)) from None
    except ValueError:
        raise TradeError("Copy the Key ID from the Polymarket US developer portal.") from None
    state = engine.state("live")
    if state["account"] and state["account"] != signer.fingerprint:
        raise TradeError("The funded journal is bound to another API key")
    try:
        balance = await engine.venue.balance(signer=signer)
    except VenueError as exc:
        if exc.status == 401:
            raise TradeError("Polymarket US rejected the key pair. Check that the Key ID and Secret Key come from the same US API key.") from None
        if exc.status == 403:
            raise TradeError("Polymarket US denied account access. Check your account approval and API key status.") from None
        if exc.status == 429:
            raise TradeError("Polymarket US is rate limiting requests. Wait briefly and try connecting again.") from None
        raise TradeError("Polymarket US could not complete the signed balance check. Try again shortly.") from None
    except (ValueError, KeyError, ArithmeticError, TypeError):
        raise TradeError("Polymarket US responded, but USD buying power is unavailable for the account.") from None
    saved = False
    if secret or (remember and encoded):
        try:
            saved = await asyncio.to_thread(save_credentials, key_id, encoded, user_data=user_data,
                                            connect_on_startup=connect_on_startup)
        except CredentialError as exc:
            raise TradeError(str(exc)) from None
    if not state["account"]:
        state["started"] = engine.clock()
    state["account"] = signer.fingerprint
    engine.event("live", "Polymarket US signed balance check succeeded")
    engine.ledger.save("live")
    engine.venue.signer = signer
    engine.retry_expired_positions("live")
    engine.update_account_balance(balance)
    return saved


def default_data_dir() -> Path:
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        return (local if local.is_absolute() else Path.home() / "AppData/Local") / "Roundline"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Roundline"
    data_home = os.environ.get("XDG_DATA_HOME", "")
    base = Path(data_home) if data_home and Path(data_home).is_absolute() else Path.home() / ".local/share"
    return base / "roundline"


class WorkerServer(uvicorn.Server):
    def handle_exit(self, sig, frame):
        # Reject new dispatches immediately, including during Uvicorn's connection drain.
        engine = getattr(self.config.app.state, "engine", None)
        if engine is not None:
            engine.restarting = True
        super().handle_exit(sig, frame)


def command_line():
    parser = argparse.ArgumentParser(description="PolySniper15m · Unix trading terminal")
    parser.add_argument("--demo", action="store_true", help="Run the isolated synthetic walkthrough")
    parser.add_argument("--port", type=int)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (keep loopback when using SSH tunnel)")
    parser.add_argument("--lan", metavar="IP", help="Enable HTTPS on this host's specific LAN IPv4 address")
    parser.add_argument("--tls-cert", type=Path, help="PEM certificate for --lan")
    parser.add_argument("--tls-key", type=Path, help="PEM private key for --lan")
    parser.add_argument("--key-id", default=os.getenv("ROUNDLINE_KEY_ID"), help="Connect using saved or environment credentials on startup")
    parser.add_argument("--record", type=Path, help="Write normalized market frames as JSONL")
    parser.add_argument("--replay", type=Path, help="Replay recorded market data as an isolated paper run")
    parser.add_argument("--replay-baseline", action="store_true", help="Replay with the prior paper Scalping rules")
    parser.add_argument("--replay-strategy", choices=STRATEGIES, help="Replay a single paper strategy")
    comparisons = parser.add_mutually_exclusive_group()
    comparisons.add_argument("--compare-late-trend", action="store_true",
                             help="Compare BTC 15m baseline and after-fee filter")
    comparisons.add_argument("--compare-late-trend-sizing", choices=("BTC-15", "ETH-15"),
                             help="Compare fixed and dynamic paper Late Trend sizing for one market")
    parser.add_argument("--paper-knn-margin", type=float, metavar="USD",
                        help="Enable paper KNN take profit with this minimum advantage per contract")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    parser.add_argument("--set-login", action="store_true", help="Set or replace the terminal login")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.paper_knn_margin is not None and not 0 <= args.paper_knn_margin <= 1:
        parser.error("--paper-knn-margin must be between 0 and 1")
    if (args.replay_baseline or args.replay_strategy) and not args.replay:
        parser.error("--replay-baseline and --replay-strategy require --replay")
    comparing = args.compare_late_trend or args.compare_late_trend_sizing is not None
    if comparing and (not args.replay or args.replay_baseline or args.replay_strategy):
        parser.error("Late Trend comparisons require --replay and run their own two paper strategies")
    os.umask(0o077)
    login_file = args.data_dir / "login.json"
    if args.set_login:
        auth.configure(login_file)
        print("PolySniper15m login saved. Restart the worker to apply it.")
        return
    if args.replay:
        if comparing:
            try:
                print(jsonify(compare_late_trend(args.replay, sizing_market=args.compare_late_trend_sizing)))
            except TradeError as exc:
                parser.error(str(exc))
        else:
            run_replay(args.replay, baseline=args.replay_baseline, strategy=args.replay_strategy, knn_margin=args.paper_knn_margin)
        return
    if not args.demo and os.getenv("ROUNDLINE_SECRET_KEY") and (
            not args.key_id or os.getenv("ROUNDLINE_KEY_ID") != args.key_id):
        parser.error("Environment credentials require a matching ROUNDLINE_KEY_ID and ROUNDLINE_SECRET_KEY.")
    port = args.port or (8786 if args.demo else 8787)
    name = "demo" if args.demo else "terminal"
    lan_host = lan_origin = None
    if args.lan:
        try:
            address = ipaddress.IPv4Address(args.lan)
            if not address.is_private or address.is_loopback or address.is_unspecified or address.is_link_local:
                raise ValueError
        except ValueError:
            parser.error("--lan requires a private, non-loopback IPv4 address assigned to this host.")
        if args.host != "127.0.0.1" or not args.tls_cert or not args.tls_key:
            parser.error("--lan requires --tls-cert and --tls-key and cannot be combined with --host.")
        if os.getenv("ROUNDLINE_TRUSTED_HOST") or os.getenv("ROUNDLINE_TRUSTED_ORIGIN"):
            parser.error("Unset ROUNDLINE_TRUSTED_HOST and ROUNDLINE_TRUSTED_ORIGIN when using --lan.")
        args.host = str(address)
        lan_host = f"{address}:{port}"
        lan_origin = f"https://{lan_host}"
    elif args.tls_cert or args.tls_key:
        parser.error("--tls-cert and --tls-key require --lan.")
    if not args.lan and args.host not in {"127.0.0.1", "::1"} and urlsplit(os.getenv("ROUNDLINE_TRUSTED_ORIGIN", "")).scheme != "https":
        parser.error("Use a loopback bind or configure an HTTPS trusted origin.")
    db = args.data_dir / (name + ".sqlite")
    deployment = updates.UpdateSource(Path(os.getenv(updates.SOURCE_ENV, str(ROOT))), db)
    release_name = os.getenv(updates.RELEASE_ENV, "")
    managed = updates.RELEASE.fullmatch(release_name)
    if managed is None or ROOT != deployment.home / release_name:
        deployment = updates.UpdateSource(ROOT, db)
        managed = None
        try:
            active = deployment.active_release()
            if active is not None:
                deployment.exec_release(active, sys.argv[1:])
        except (updates.UpdateError, OSError):
            parser.error("Cannot launch the saved release. Check the active release and instance paths before restarting.")

    restart = False
    upgrade_release = None

    async def request_worker_restart(release=None):
        nonlocal restart, upgrade_release
        restart = True
        upgrade_release = release
        server.should_exit = True

    async def activate_release():
        while not server.started or app.state.engine.maintenance_seen is None:
            await asyncio.sleep(0.05)
        try:
            if deployment.active_release() != ROOT:
                deployment.activate(ROOT)
        except (updates.UpdateError, OSError):
            print("Could not save the active release for future launches.", file=sys.stderr, flush=True)

    app = create_app(db, port=port, demo=args.demo, recording=args.record,
                     key_id=args.key_id, request_worker_restart=request_worker_restart,
                     trusted_host=lan_host, trusted_origin=lan_origin, knn_margin=args.paper_knn_margin,
                     update_service=updates.Updates(deployment, installed=managed[1] if managed else None),
                     activate_release=activate_release if managed else None)
    server = WorkerServer(uvicorn.Config(
        app, host=args.host, port=port, access_log=False, server_header=False, timeout_graceful_shutdown=3,
        ssl_certfile=str(args.tls_cert) if args.lan else None, ssl_keyfile=str(args.tls_key) if args.lan else None,
    ))
    if lan_origin:
        print(f"LAN access: {lan_origin} (HTTPS; use this exact URL)", flush=True)
    server.run()
    if not server.started:
        raise SystemExit("PolySniper15m startup failed. Review worker logs before restarting.")
    if restart:
        args_to_add = []
        signer = app.state.engine.venue.signer
        if signer is not None and signer.key_id != args.key_id:
            args_to_add = ["--key-id", signer.key_id]
        if upgrade_release is not None:
            try:
                deployment.exec_release(upgrade_release, [*sys.argv[1:], *args_to_add])
            except OSError:
                print("Could not launch the upgrade. Restarting the previous release.", file=sys.stderr, flush=True)
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:], *args_to_add])


def run_replay(path, *, baseline=False, strategy=None, knn_margin=None):
    clock = [time.time()]

    def clock_set(timestamp):
        clock[0] = timestamp

    with tempfile.TemporaryDirectory(prefix="roundline-replay-") as work:
        ledger = Ledger(Path(work) / "replay.sqlite", paper_defaults=REPLAY_PAPER_SETTINGS)
        engine = Engine(ledger, feeds.DemoVenue(), demo=True, clock=lambda: clock[0],
                        paper_scalp_guard=not baseline, late_trend_journal=False, knn_margin=knn_margin)
        engine.running.update(dict.fromkeys((strategy,) if strategy else STRATEGY_PROFILES, True))
        try:
            coverage = feeds.ReplayCoverage()
            payouts = asyncio.run(feeds.replay(path, engine, clock_set, coverage=coverage))
            print(jsonify({"metrics": engine.metrics("paper"), "blotter": engine.state("paper")["blotter"],
                           "decisions": engine.state("paper")["events"],
                           "coverage": coverage.report(engine, payouts)}))
        finally:
            engine.ledger.conn.close()


def compare_late_trend(path, *, sizing_market=None):
    market = sizing_market or late_trend.MARKET
    recording = path.stat()
    with tempfile.TemporaryDirectory(prefix="roundline-late-trend-") as work, ExitStack() as connections:
        baseline, baseline_payouts = replay_late_trend_arm(path, Path(work) / "baseline.sqlite", market=market,
                                                         journal=sizing_market is None)
        connections.callback(baseline.ledger.conn.close)
        variant, variant_payouts = replay_late_trend_arm(path, Path(work) / "variant.sqlite", market=market,
                                                       edge=sizing_market is None, dynamic=sizing_market is not None)
        connections.callback(variant.ledger.conn.close)
        current = path.stat()
        if ((recording.st_ino, recording.st_size, recording.st_mtime_ns)
                != (current.st_ino, current.st_size, current.st_mtime_ns)
                or baseline_payouts != variant_payouts or baseline.late_trend_eligible != variant.late_trend_eligible):
            raise TradeError("The replay arms saw different market data or eligible rounds. Compare a completed recording.")
        eligible = baseline.late_trend_eligible
        settled = eligible & baseline_payouts.keys()
        baseline_result = late_trend_metrics(baseline, settled)
        variant_result = late_trend_metrics(variant, settled)
        result = {
            "market": market, "model": late_trend.MODEL,
            "eligible_rounds": len(eligible), "settled_eligible_rounds": len(settled),
            "unsettled_eligible_rounds": len(eligible - settled),
            "baseline": baseline_result,
            "net_pnl_change": variant_result["net_pnl"] - baseline_result["net_pnl"],
        }
        if sizing_market is not None:
            return {**result, "dynamic_sizing": variant_result}
        return {**result, "edge_filter": variant_result, "minimum_edge": late_trend.MIN_EDGE,
                "forecast_calibration": late_trend.calibration(baseline.ledger.late_trend.rows())}


def replay_late_trend_arm(path, db, *, market, edge=False, dynamic=False, journal=False, slow=False, rug=False):
    clock = [0.]

    def clock_set(timestamp):
        clock[0] = timestamp

    engine = Engine(Ledger(db, paper_defaults=REPLAY_PAPER_SETTINGS), feeds.DemoVenue(), demo=True,
                    clock=lambda: clock[0], late_trend_journal=journal,
                    late_trend_comparison_market=market)
    engine.running[LATE_TREND] = True
    engine.state("paper")["late_trend_edge_filter"] = edge
    engine.state("paper")["late_trend_dynamic_sizing"] = dynamic
    engine.state("paper")["late_trend_slow_reversal"] = slow
    engine.state("paper")["late_trend_rug_test"] = rug
    try:
        return engine, asyncio.run(feeds.replay(path, engine, clock_set))
    except BaseException:
        engine.ledger.conn.close()
        raise


def late_trend_metrics(engine, settled):
    state = engine.state("paper")
    orders = [order for order in state["orders"].values() if order["slug"] in settled and order["action"] == "buy"]
    rows = [row for row in state["blotter"] if row["slug"] in settled]
    filled = sum(num(order["filled"]) > 0 for order in orders)
    full = sum(num(order["filled"]) == num(order["qty"]) for order in orders)
    entry_cost = sum((num(order["gross"]) + num(order["fees"]) for order in orders), D(0))
    reduced = sum(num(order["late_trend_sizing"]["budget"]) < num(order["late_trend_sizing"]["base_budget"])
                  for order in orders)
    net = peak = drawdown = D(0)
    for row in rows:
        net += num(row["pnl"])
        peak = max(net, peak)
        drawdown = max(drawdown, peak - net)
    return {
        "attempted_rounds": len(orders), "filled_rounds": filled, "fully_filled_rounds": full,
        "fill_rate": filled / len(orders) if orders else None,
        "reduced_size_rounds": reduced, "filled_entry_cost": entry_cost,
        "net_pnl_per_dollar_spent": net / entry_cost if entry_cost else None,
        "net_pnl": net, "net_pnl_per_eligible_round": net / len(settled) if settled else None,
        "max_realized_drawdown": drawdown, "open_positions_at_end": len(state["positions"]),
        "fees": sum((num(row["fees"]) for row in rows), D(0)),
    }


if __name__ == "__main__":
    command_line()
