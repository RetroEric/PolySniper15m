"""Compare expired funded holdings with the journal and signed exchange records."""

import argparse
import asyncio
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from terminal.engine import ACTIVE, D
from terminal.trade_context import execution_profile, local, pending_positions, read_snapshot
from terminal.venue import (CredentialError, ResolutionCheck, Signer, Venue, VenueError, epoch, num,
                            read_credentials, read_user_data, user_data_path, yes_side)

LOOKUP_ERRORS = (VenueError, ValueError, ArithmeticError, TypeError, KeyError, TimeoutError)
REBATE = "ACTIVITY_TYPE_TAKER_FEE_REBATE"


def account_signer(path, journal):
    user_data = user_data_path(path.parent)
    key_id = os.environ.get("ROUNDLINE_KEY_ID")
    credentials = (key_id, read_credentials(key_id, user_data=user_data)) if key_id else read_user_data(user_data)
    if not credentials:
        raise CredentialError("No saved account credentials are available")
    signer = Signer(*credentials)
    if not journal.get("account") or journal["account"] != signer.fingerprint:
        raise CredentialError("The saved credentials do not match the funded ledger")
    return signer


async def check_orders(venue, orders):
    counts = Counter()
    seen = set()
    for order in orders:
        filled = num(order.get("filled", 0))
        if not filled and order.get("state") not in ACTIVE:
            continue
        venue_id = order.get("venue_id")
        if not venue_id or venue_id in seen:
            counts["unidentified_or_duplicate"] += 1
            continue
        seen.add(venue_id)
        try:
            state, quantity, price, fees = await venue.get(order, venue_id)
        except LOOKUP_ERRORS:
            counts["unverified"] += 1
            continue
        if state in ACTIVE or quantity != filled or fees != num(order.get("fees", 0)):
            counts["state_quantity_or_fee_mismatch"] += 1
        elif abs(quantity * price - num(order.get("gross", 0))) > D(".01"):
            counts["gross_difference_over_one_cent"] += 1
        else:
            counts["matched"] += 1
    return dict(counts)


async def activities(venue, kind, *, slug=None):
    params = {"types": kind, "limit": 100}
    if slug is not None:
        params["marketSlug"] = slug
    cursors = set()
    while True:
        page = await venue.request("GET", "/v1/portfolio/activities", signed=True, params=params)
        for activity in page["activities"]:
            if activity["type"] == kind:
                yield activity
        if page.get("eof") is True:
            return
        cursor = page.get("nextCursor")
        if not cursor or cursor in cursors:
            raise ValueError("Account activity history is incomplete")
        cursors.add(cursor)
        params["cursor"] = cursor


async def trade_turnover(venue, slug, orders):
    known_ids = {o["venue_id"] for o in orders if o.get("venue_id")}
    seen = set()
    matched, outside = Counter(), Counter()
    async for activity in activities(venue, "ACTIVITY_TYPE_TRADE", slug=slug):
        trade = activity["trade"]
        if trade["marketSlug"] != slug or trade["state"] != "TRADE_STATE_NEW":
            continue
        if type(trade["isAggressor"]) is not bool:
            raise ValueError("Trade side is unverified")
        execution = trade["aggressorExecution" if trade["isAggressor"] else "passiveExecution"]
        if execution["id"] in seen:
            continue
        seen.add(execution["id"])
        order = execution["order"]
        if order["marketSlug"] != slug:
            raise ValueError("Trade did not match the requested market")
        side = {"ORDER_SIDE_BUY": "BID", "ORDER_SIDE_SELL": "ASK"}[order["side"]]
        counts = matched if order["id"] in known_ids else outside
        counts[side] += num(execution["lastShares"])
    return {"matched_order_turnover": dict(matched), "turnover_without_journal_order_id": dict(outside)}


async def verify_position(venue, position, orders):
    slug = position["slug"]
    qty = num(position["qty"])
    signed_qty = qty if position["side"] == "UP" else -qty
    turnover = Counter()
    for order in orders:
        filled = num(order.get("filled", 0))
        if filled > 0:
            turnover[yes_side(order)] += filled
    result = dict(journal_signed_quantity=signed_qty, journal_turnover=dict(turnover),
                  signed_order_checks=await check_orders(venue, orders))
    try:
        result["exchange_signed_quantity"] = await venue.net(slug)
        result["exchange_open_orders"] = len(await venue.open_ids(slug))
    except LOOKUP_ERRORS:
        result["exchange_holdings_status"] = "unverified"
    try:
        result["signed_trade_activity"] = await trade_turnover(venue, slug, orders)
    except LOOKUP_ERRORS:
        result["signed_trade_activity"] = None
    try:
        payout = await venue.settlement(slug)
        if payout is None:
            result["signed_settlement"] = "public_payout_unavailable"
        else:
            held_payout = payout if signed_qty > 0 else 1 - payout
            recovered = any(o.get("recovered") and o["action"] == "buy" and num(o.get("filled", 0)) > 0
                            for o in orders)
            check = await venue.check_resolution(slug, signed_qty, turnover["BID"], turnover["ASK"], held_payout,
                                                 recovered_entry=recovered)
            result.update(public_held_payout=held_payout, expected_credit_usd=qty * held_payout,
                          signed_settlement=check.name.lower(), signed_settlement_detail=check.value)
    except LOOKUP_ERRORS:
        result["signed_settlement"] = ResolutionCheck.UNAVAILABLE.name.lower()
    return result


async def rebate_credits(venue, start, end):
    """Report posted account credits separately from strategy P&L."""
    seen = set()
    statuses = Counter()
    amount = D(0)
    async for activity in activities(venue, REBATE):
        row = activity["accountBalanceChange"]
        stamp = epoch(row["createTime"])
        if not start <= stamp <= end or row["transactionId"] in seen:
            continue
        seen.add(row["transactionId"])
        status = row["status"]
        statuses[status] += 1
        if status == "ACCOUNT_BALANCE_CHANGE_STATUS_COMPLETED" and row["amount"]["currency"] == "USD":
            amount += num(row["amount"])
    return dict(from_et=local(start), through_et=local(end), posted_usd=amount,
                statuses=dict(statuses), attribution="account-wide, separate from journal P&L")


async def report(path, now, *, verify=False):
    journals, samples = read_snapshot(path, now, diagnostics=True)
    journal = journals["live"]
    orders = list(journal["orders"].values())
    pending = pending_positions(orders, journal["positions"].values(), now)
    latest = json.loads(samples[-1][1]) if samples else {}
    signed = {"scope": "journal_only", "account_taker_rebates": None}
    if verify:
        venue = Venue(account_signer(path, journal))
        market_orders = defaultdict(list)
        for order in orders:
            market_orders[order["slug"]].append(order)
        try:
            for p in pending:
                p.update(await verify_position(venue, p, market_orders[p["slug"]]))
            try:
                credits = await rebate_credits(venue, journal["started"], now)
            except LOOKUP_ERRORS:
                credits = None
            signed = dict(scope="signed_read_only", account_taker_rebates=credits)
        finally:
            await venue.http.aclose()
    return dict(as_of_et=local(now), latest_diagnostic_et=local(latest["time"]) if latest else None,
                funded_armed_at_diagnostic=latest.get("funded_armed"),
                working_orders=sum(o["state"] in ACTIVE for o in orders),
                unresolved_orders=sum(o["state"] in {"submitting", "uncertain"} or bool(o.get("lookup_missing"))
                                      for o in orders),
                pending_count=len(pending), pending_basis_usd=sum((num(p["basis"]) for p in pending), D(0)),
                pending=pending, execution_profile=execution_profile(orders), **signed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--verify-account", action="store_true",
                        help="Read signed fills, holdings, settlement and taker rebate activity")
    parser.add_argument("--summary", action="store_true", help="Omit market-level rows")
    args = parser.parse_args()
    try:
        result = asyncio.run(report(args.ledger, time.time(), verify=args.verify_account))
    except (OSError, sqlite3.Error, CredentialError, ValueError, KeyError) as exc:
        parser.exit(1, f"Reconciliation report unavailable ({type(exc).__name__}).\n")
    if args.summary:
        pending = result.pop("pending")
        result["journal_reasons"] = dict(Counter(r.get("settlement_issue", "unknown") for r in pending))
        if args.verify_account:
            result["signed_outcomes"] = dict(Counter(r["signed_settlement"] for r in pending))
            result["signed_order_outcomes"] = dict(sum((Counter(r["signed_order_checks"]) for r in pending), Counter()))
            result["trade_activity_unavailable"] = sum(r["signed_trade_activity"] is None for r in pending)
            result["rounds_with_unmatched_trade_turnover"] = sum(
                bool(r["signed_trade_activity"] and r["signed_trade_activity"]["turnover_without_journal_order_id"])
                for r in pending
            )
    print(json.dumps(result, default=str, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
