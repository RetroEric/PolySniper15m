"""Dashboard projections, balance refresh and history for Paper and Funded."""

import asyncio
import time
from collections import defaultdict
from decimal import Decimal

from .engine import (
    FUNDED_MARKET_KEYS, LATE_TREND, LATE_TREND_CLOSE_BUFFER, MARKET_KEYS, elapsed_label, reserved_buys,
    scheduled_strategy, usable_book,
)
from .venue import AccountBalance, VenueError, num

SAMPLE_SECONDS = 300
RANGES = (1, 4, 12, 24, 72, 168)
ZERO = Decimal(0)


class StatusHistory:
    def __init__(self, conn):
        self.conn = conn
        self.failed = False
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS status_balances (
                    account TEXT NOT NULL, bucket INTEGER NOT NULL, time REAL NOT NULL,
                    balance TEXT, buying_power TEXT NOT NULL, worker_ok INTEGER,
                    PRIMARY KEY (account, bucket)
                )
            """)

    def save(self, account, now, balance, heartbeat):
        with self.conn:
            self.conn.execute("""
                INSERT INTO status_balances VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (account, int(now // SAMPLE_SECONDS), now,
                  str(balance.current_balance) if balance.current_balance is not None else None,
                  str(balance.buying_power), None if heartbeat is None else int(now - heartbeat <= 15)))
            self.conn.execute("DELETE FROM status_balances WHERE bucket < ?", (int(now // SAMPLE_SECONDS) - 30 * 288,))

    def latest(self, account):
        row = self.conn.execute("""
            SELECT time, balance, buying_power FROM status_balances
            WHERE account = ? ORDER BY bucket DESC LIMIT 1
        """, (account,)).fetchone()
        return dict(zip(("time", "balance", "buying_power"), row)) if row else None

    def points(self, account, start, end):
        rows = self.conn.execute("""
            SELECT bucket, time, balance, worker_ok FROM status_balances
            WHERE account = ? AND bucket BETWEEN ? AND ? AND time BETWEEN ? AND ? ORDER BY bucket
        """, (account, int(start // SAMPLE_SECONDS), int(end // SAMPLE_SECONDS), start, end))
        return [dict(zip(("bucket", "time", "value", "worker_ok"), row)) for row in rows]

    async def sample(self, engine, reader):
        signer = engine.venue.signer
        if engine.demo or signer is None or signer.fingerprint != engine.state("live")["account"]:
            return
        generation = engine.balance_generation
        try:
            balance = await reader.balance(signer=signer)
            if signer is not engine.venue.signer or signer.fingerprint != engine.state("live")["account"]:
                return
            # Share the five-minute signed read with the terminal. Never overwrite a
            # newer private-stream, manual or pre-order balance with a slower reply.
            if generation == engine.balance_generation:
                engine.update_account_balance(balance)
            else:
                balance = AccountBalance(engine.account, engine.account_balance)
            self.save(signer.fingerprint, engine.clock(), balance, engine.maintenance_seen)
            self.failed = False
        except (VenueError, TimeoutError, ValueError, KeyError, ArithmeticError, TypeError):
            self.failed = True

    async def run(self, engine, reader):
        while True:
            # Account connection can occur after startup, including from the settings page.
            if engine.venue.signer is None:
                await asyncio.sleep(5)
                continue
            await self.sample(engine, reader)
            await asyncio.sleep(SAMPLE_SECONDS - engine.clock() % SAMPLE_SECONDS)


def history(engine, store, hours, mode="live"):
    now = engine.clock()
    start = now - hours * 3600
    journal = engine.state(mode)
    account = journal.get("account")
    coverage = journal["started"] if mode == "paper" or account else None
    rows = sorted((row for row in journal["blotter"] if row["time"] <= now), key=lambda row: row["time"])
    if rows:
        coverage = min(coverage or rows[0]["time"], rows[0]["time"])
    profit_start = max(start, coverage) if coverage is not None else None
    profit = [{"time": profit_start, "value": ZERO}] if profit_start is not None and profit_start <= now else []
    total = ZERO
    for row in rows:
        if profit_start is not None and row["time"] >= profit_start:
            total += num(row["pnl"])
            profit.append({"time": row["time"], "value": total})
    if profit:
        profit.append({"time": now, "value": total})

    week_start = max(now - 168 * 3600, coverage) if coverage is not None else None
    week = [num(row["pnl"]) for row in rows if week_start is not None and row["time"] >= week_start]
    cumulative = peak = drawdown = ZERO
    for value in week:
        cumulative += value
        peak = max(peak, cumulative)
        drawdown = max(drawdown, peak - cumulative)
    rating = "Insufficient data"
    if week:
        rating = "Profitable" if cumulative > 0 else "Losing" if cumulative < 0 else "Flat"
    day_start = now - 86400
    return {
        "mode": mode, "start": start, "end": now,
        "balances": (store.paper_equity_points(max(start, coverage), now, SAMPLE_SECONDS) if mode == "paper"
                     else store.points(account, start, now)),
        "profit": profit, "profit_start": profit_start,
        "day": sum((num(row["pnl"]) for row in rows if row["time"] >= day_start), ZERO)
        if coverage is not None and coverage <= day_start else None,
        "performance": {"start": week_start, "end": now, "rating": rating, "count": len(week),
                        "pnl": cumulative if week else None, "drawdown": drawdown if week else None},
    }


def round_activity(engine, session, journal, orders, now, *, paper_strategies=None):
    paper = paper_strategies is not None
    positions = journal["positions"]
    blotter = defaultdict(list)
    for row in journal["blotter"]:
        blotter[row["slug"]].append(row)
    pending = defaultdict(list)
    for order in orders:
        pending[order["slug"]].append(order)
    skips = {}
    for event in journal["events"]:
        if event.get("decision") == "skipped":
            skips[event["slug"]] = event

    keys = set(session.markets if session else MARKET_KEYS if paper else FUNDED_MARKET_KEYS)
    rounds = {slug: key for key, slug in engine.active.items() if key in keys}
    rounds.update((order["slug"], order["key"]) for order in orders)
    rounds.update((slug, position["key"]) for slug, position in positions.items())
    for slug, event in skips.items():
        if (session and event.get("session") == session.id
                and event["key"] in keys and event["end"] <= now < event["end"] + 300
                and slug not in blotter):
            rounds.setdefault(slug, event["key"])

    activity = []
    for slug, key in sorted(rounds.items(), key=lambda item: item[1]):
        current = engine.active.get(key) == slug
        market = engine.markets.get(slug, {})
        position = positions.get(slug)
        skip = skips.get(slug)
        end = market.get("end") or (position or {}).get("end") or (skip or {}).get("end")
        details = None
        order = next((row for row in pending[slug] if unresolved(row)), None)
        if order:
            end = end or order.get("end")
            cutoff_start = end if end is not None else order.get("created")
            if cutoff_start is not None and now >= cutoff_start + 600:
                continue
            label, details = "Awaiting reconciliation", order["state"]
        elif pending[slug]:
            label, details = "Order pending", pending[slug][0]["state"]
        elif position:
            settlement = engine.position_settlement("paper" if paper else "live", position, now=now, has_active_order=False)
            label = settlement["status"] if settlement else "Position open"
            if label == "Awaiting account reconciliation" and now >= position["end"] + 600:
                continue
            details = f"{position['side']} · {position['qty']} contracts"
            if settlement:
                details += f" · {settlement['detail']}"
        elif blotter[slug]:
            label, details = "Position closed", blotter[slug][-1]["reason"]
        elif (session and skip and skip.get("session") == session.id and end is not None
              and (now >= end or session.strategies == {LATE_TREND} and now >= end - LATE_TREND_CLOSE_BUFFER)):
            label, details = "Entry missed", skip["message"]
        elif not current or end is not None and end <= now:
            label = "Round ended"
        elif paper_strategies:
            signal = max((s for (market_key, name), s in engine.signals.items()
                          if market_key == key and name in paper_strategies and s["slug"] == slug),
                         default=None, key=lambda s: s["time"])
            label = "Waiting for entry"
            details = signal["status"] if signal else None
            if paper_strategies == {LATE_TREND} and market:
                opening = engine.late_trend_start_after("paper", market)
                if now < market["start"] + opening:
                    label, details = "Waiting for Late Trend", f"Scans from {elapsed_label(opening)} elapsed"
                elif now >= market["end"] - LATE_TREND_CLOSE_BUFFER:
                    label, details = "Entry window closed", None
        elif session and key in session.markets and engine.live_armed and not journal["halt"]:
            label = "Waiting for entry"
            signal = max((s for s in engine.funded_signals.values() if s["slug"] == slug),
                         default=None, key=lambda s: s["time"])
            details = signal["status"] if signal else None
        else:
            label = "Monitoring"
        activity.append({"key": key, "slug": slug, "start": market.get("start"), "end": end,
                         "current": current and (end is None or now < end), "status": label,
                         "has_position": position is not None, "detail": details})
    for key in sorted(keys - {row["key"] for row in activity if row["current"]}):
        if key not in engine.active or not any(row["key"] == key for row in activity):
            activity.append({"key": key, "slug": None, "start": None, "end": None, "current": False,
                             "status": "Waiting for market", "has_position": False, "detail": None})
    return sorted(activity, key=lambda row: (row["key"], not row["current"]))


def unresolved(order):
    return order["state"] in {"uncertain", "submitting"} or bool(order.get("lookup_missing"))


def readiness_issues(engine, mode="live"):
    """Local checks only. No venue requests and no wait for the trading lock."""
    issues = []
    now = engine.clock()
    if engine.restarting:
        issues.append("Worker restarting")
    if engine.maintenance_seen is None or not 0 <= now - engine.maintenance_seen <= 15:
        issues.append("Waiting for a successful maintenance cycle")
    if mode == "live" and engine.ledger.funded_save_failed:
        issues.append("Funded journal write failed. Restart and reconcile before resuming")
    if getattr(engine.venue, "blocked_until", 0) > time.monotonic():
        issues.append("Exchange rate limit in effect")
    if mode == "live":
        journal = engine.state("live")
        orders = engine.active_orders("live")
        if engine.venue.signer is None and (engine.account_expected or orders or journal["positions"]):
            issues.append("Funded account disconnected")
        if any(o["state"] == "uncertain" or o.get("lookup_missing") for o in orders):
            issues.append("Funded order awaiting reconciliation")
        if any(o.get("cancel_pending") for o in orders):
            issues.append("Funded entry cancellation awaiting confirmation")
        if any(p.get("settlement_pending") for p in journal["positions"].values()):
            issues.append("Funded settlement awaiting account verification")
    for key in MARKET_KEYS if mode == "paper" else FUNDED_MARKET_KEYS:
        slug = engine.active.get(key)
        market, book = engine.markets.get(slug), engine.books.get(slug)
        if (not market or not market["start"] <= now < market["end"] or not usable_book(book, now)
                or now - book["time"] > 5 or not book.get("bid") or not book.get("ask")):
            issues.append(f"{key} needs a fresh two-sided book")
        asset = key.split("-")[0]
        latest = max(engine.reference.get(asset, {}), default=None)
        if latest is None or not -1 <= now - latest <= 5:
            issues.append(f"{asset} reference unavailable or stale")
    return issues


def activity_log(journal, orders):
    result = []
    for event in journal["events"]:
        message = event["message"]
        key = event.get("key") or next((key for key in MARKET_KEYS if message.startswith(key + " ")), None)
        lowered = message.lower()
        severity = "Warning" if any(word in lowered for word in ("waiting", "skipped", "unavailable", "stopped")) else "Info"
        if any(word in lowered for word in ("failed", "error", "uncertain", "http 404", "rejected")):
            severity = "Error"
        result.append({"time": event["time"], "key": key, "severity": severity, "message": message,
                       "slug": event.get("slug")})
    for row in journal["blotter"][-100:]:
        result.append({"time": row["time"], "key": row["key"], "severity": "Info",
                       "message": f"{row['side']} · {row['reason']}", "slug": row["slug"],
                       "detail": f"{row['qty']} contracts · Net P&L ${num(row['pnl']):.2f} · Fees ${num(row['fees']):.2f}"})
    for row in orders:
        result.append({"time": row["created"], "key": row["key"], "severity": "Warning" if unresolved(row) else "Info",
                       "message": f"{row['action'].title()} · {row['state']}", "slug": row["slug"],
                       "detail": f"{row['side']} · {row['filled']}/{row['qty']} filled"})
    return sorted(result, key=lambda event: event["time"], reverse=True)[:250]


def live(engine, store, mode="live"):
    now = engine.clock()
    seen = engine.maintenance_seen
    journal = engine.state(mode)
    orders = engine.active_orders(mode)
    summary = {
        "mode": mode, "now": now, "demo": engine.demo, "heartbeat": seen,
        "readiness_issues": readiness_issues(engine, mode),
        "worker": "Restarting" if engine.restarting else "Starting" if seen is None else "Online" if 0 <= now - seen <= 15 else "Stale",
        "positions": len(journal["positions"]), "unresolved": sum(unresolved(row) for row in orders),
        "logs": activity_log(journal, orders),
    }
    if mode == "paper":
        metrics = engine.metrics(mode)
        enabled = [name for name, running in engine.running.items() if running]
        scheduled = scheduled_strategy(journal.get("schedule"), now)
        scanning = {name for name in enabled if scheduled in (None, name)}
        gate = ("Paused" if journal["halt"] else "Daily loss limit reached" if metrics["daily_loss_reached"]
                else "Daily risk budget exhausted" if not metrics["daily_risk_remaining"]
                else "Outside schedule" if enabled and not scanning else "Open")
        if gate != "Open":
            scanning.clear()
        return {
            **summary, "gate": gate, "strategies": enabled, "scheduled": scheduled,
            "basis": metrics["exposure"] - metrics["reserved"], "reserved": metrics["reserved"],
            "account": {"time": now, "balance": metrics["equity"], "cash": metrics["cash"],
                        "buying_power": metrics["available"]},
            "rounds": round_activity(engine, None, journal, orders, now, paper_strategies=scanning),
        }
    session = engine.automation
    active = session if session and (session.expires is None or session.expires > now) else None
    basis = sum((num(p["basis"]) for p in journal["positions"].values()), ZERO)
    reserved = reserved_buys(orders)
    account = store.latest(journal.get("account"))
    if engine.account is not None and (account is None or engine.account_seen > account["time"]):
        # The regular worker can obtain a newer balance while reconciling or placing orders.
        account = {"time": engine.account_seen, "balance": engine.account_balance, "buying_power": engine.account}
    return {
        **summary,
        "gate": "Halted" if journal["halt"] else "Armed" if engine.live_armed else "Disarmed",
        "session": {"started": active.started, "expires": active.expires} if active else None,
        "session_reason": "Session expired" if session and active is None else engine.automation_reason,
        "basis": basis, "reserved": reserved, "account": account,
        "account_connected": engine.venue.signer is not None, "balance_failed": store.failed,
        "rounds": round_activity(engine, active, journal, orders, now),
    }
