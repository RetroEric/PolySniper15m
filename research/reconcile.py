"""Compare funded holdings and active orders with the journal and signed exchange records."""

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
        if state != order["state"] or quantity != filled or fees != num(order.get("fees", 0)):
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


def signed_quantity(position):
    qty = num(position["qty"])
    return qty if position["side"] == "UP" else -qty


async def check_market(venue, slug, orders, signed_qty, *, expired=False):
    working = [o for o in orders if o["state"] in ACTIVE]
    known = {o["venue_id"] for o in working if o.get("venue_id")}
    result = dict(journal_signed_quantity=signed_qty)
    try:
        actual = await venue.net(slug)
        result["exchange_signed_quantity"] = actual
        # A settled market can already be flat while the journal awaits credit verification.
        if expired and actual == 0:
            result["quantity_check"] = "flat_after_expiry"
        else:
            result["quantity_check"] = "matched" if actual == signed_qty else "mismatch"
    except LOOKUP_ERRORS:
        result["exchange_holdings_status"] = result["quantity_check"] = "unverified"
    try:
        open_ids = await venue.open_ids(slug)
        result.update(exchange_open_orders=len(open_ids), missing_open_ids=len(known - open_ids),
                      unexpected_open_ids=len(open_ids - known))
        if len(known) != len(working):
            result["open_orders_check"] = "unidentified_or_duplicate"
        else:
            result["open_orders_check"] = "matched" if open_ids == known else "mismatch"
    except LOOKUP_ERRORS:
        result["open_orders_check"] = "unverified"
        result["exchange_holdings_status"] = "unverified"
    result["signed_order_checks"] = await check_orders(venue, orders)
    return result


async def verify_position(venue, position, orders):
    slug = position["slug"]
    signed_qty = signed_quantity(position)
    qty = abs(signed_qty)
    turnover = Counter()
    for order in orders:
        filled = num(order.get("filled", 0))
        if filled > 0:
            turnover[yes_side(order)] += filled
    result = await check_market(venue, slug, orders, signed_qty, expired=True)
    result["journal_turnover"] = dict(turnover)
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
    positions = journal["positions"]
    pending = pending_positions(orders, positions.values(), now)
    market_orders = defaultdict(list)
    current_slugs = set(positions)
    for order in orders:
        market_orders[order["slug"]].append(order)
        if order["state"] in ACTIVE:
            current_slugs.add(order["slug"])
    current_slugs.difference_update(p["slug"] for p in pending)
    current = [
        dict(slug=slug, journal_signed_quantity=signed_quantity(positions[slug]) if slug in positions else D(0),
             working_orders=sum(o["state"] in ACTIVE for o in market_orders[slug]))
        for slug in sorted(current_slugs)
    ]
    latest = json.loads(samples[-1][1]) if samples else {}
    signed = {"scope": "journal_only", "account_taker_rebates": None}
    if verify:
        venue = Venue(account_signer(path, journal))
        try:
            for row in current:
                slug = row["slug"]
                row.update(await check_market(venue, slug, market_orders[slug], row["journal_signed_quantity"]))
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
                current_market_count=len(current), current_markets=current,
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
        current = result.pop("current_markets")
        result["journal_reasons"] = dict(Counter(r.get("settlement_issue", "unknown") for r in pending))
        if args.verify_account:
            result["signed_outcomes"] = dict(Counter(r["signed_settlement"] for r in pending))
            markets = current + pending
            result["quantity_checks"] = dict(Counter(r["quantity_check"] for r in markets))
            result["open_orders_checks"] = dict(Counter(r["open_orders_check"] for r in markets))
            outcomes = Counter()
            for row in markets:
                outcomes.update(row["signed_order_checks"])
            result["signed_order_outcomes"] = dict(outcomes)
            result["trade_activity_unavailable"] = sum(r["signed_trade_activity"] is None for r in pending)
            result["rounds_with_unmatched_trade_turnover"] = sum(
                bool(r["signed_trade_activity"] and r["signed_trade_activity"]["turnover_without_journal_order_id"])
                for r in pending
            )
    print(json.dumps(result, default=str, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
