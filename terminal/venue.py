from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect

PUBLIC = "https://gateway.polymarket.us"
PRIVATE = "https://api.polymarket.us"
DPAPI_UI_FORBIDDEN = 0x1
SAFE_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,150}\Z")
TIF = {"limit": "TIME_IN_FORCE_GOOD_TILL_DATE", "immediate": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"}
STATES = {
    "ORDER_STATE_NEW": "working", "ORDER_STATE_PENDING_NEW": "submitted",
    "ORDER_STATE_PENDING_RISK": "submitted", "ORDER_STATE_PENDING_CANCEL": "working",
    "ORDER_STATE_PARTIALLY_FILLED": "partial", "ORDER_STATE_FILLED": "filled",
    "ORDER_STATE_CANCELED": "canceled", "ORDER_STATE_REJECTED": "rejected",
    "ORDER_STATE_EXPIRED": "expired",
}


class ResolutionCheck(StrEnum):
    CONFIRMED = "Settlement verified"
    MISSING = "No matching settlement activity was found in the funded account."
    POSITION_MISMATCH = "Exchange position or trade totals differ from the journal."
    CREDIT_MISMATCH = "Account credit differs from the expected settlement amount."
    UNAVAILABLE = "Funded account settlement activity could not be verified."


def num(value) -> Decimal:
    if isinstance(value, dict):
        if value.get("currency", "USD") != "USD":
            raise ValueError("Unexpected currency")
        value = value["value"]
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Unexpected numeric value")
    return result


def epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Missing venue time zone")
    return parsed.timestamp()


def segment(value: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise ValueError("Invalid venue identifier")
    return value


class VenueError(Exception):
    def __init__(self, message, *, status=0, reasons=()):
        super().__init__(message)
        self.status = status
        self.reasons = set(reasons)

    @property
    def definite_rejection(self):
        return self.status < 500 and self.status not in {408, 429} and "ORDER_OUTCOME_UNKNOWN" not in self.reasons and (
            self.status in {401, 403, 404, 405, 415, 422}
            or bool(self.reasons & {
                "INSUFFICIENT_FUNDS", "POST_ONLY_WOULD_CROSS",
                "ORD_REJECT_REASON_INSUFFICIENT_CREDIT_LIMIT", "ORD_REJECT_REASON_INVALID_PRICE_INCREMENT",
                "ORD_REJECT_REASON_INCORRECT_QUANTITY", "ORD_REJECT_REASON_UNKNOWN_MARKET",
            })
        )


class SendBlocked(VenueError):
    """Local checks failed before handing a request to the HTTP client."""

    definite_rejection = True


def retry_delay(value, fallback):
    """Honor both HTTP Retry-After formats without sleeping inside the trade lock."""
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(int(value))
        else:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:
                return fallback
            seconds = until.timestamp() - time.time()
        return max(seconds, fallback)
    except (ValueError, TypeError, OverflowError, OSError):
        return fallback


class CredentialError(ValueError):
    pass


@dataclass(frozen=True)
class AccountBalance:
    buying_power: Decimal
    current_balance: Decimal | None = None


@dataclass(frozen=True)
class OrderPlacement:
    id: str
    final_report: tuple[str, Decimal, Decimal, Decimal] | None = None


def parse_account_balance(row):
    buying_power = num(row["buyingPower"])
    if buying_power < 0:
        raise ValueError("USD buying power is invalid")
    balance = row.get("currentBalance")
    return AccountBalance(buying_power, num(balance) if balance is not None else None)


def credential_path(key_id: str) -> Path:
    """Use one private file per account, independent of desktop keyring services."""
    configured = os.environ.get("ROUNDLINE_CREDENTIAL_DIR")
    config_home = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(config_home) if config_home and Path(config_home).is_absolute() else Path.home() / ".config"
    directory = Path(configured).expanduser() if configured else base / "roundline" / "credentials"
    return directory / (segment(key_id) + ".key")


def user_data_path(data_dir: Path) -> Path:
    configured = os.environ.get("ROUNDLINE_CREDENTIAL_DIR")
    directory = Path(configured).expanduser() if configured else data_dir
    return directory / "UserData.json"


def protect_private_content(content: str) -> bytes:
    encoded = content.encode("utf-8")
    if sys.platform != "win32":
        return encoded
    import pywintypes
    import win32crypt

    try:
        return win32crypt.CryptProtectData(encoded, None, None, None, None, DPAPI_UI_FORBIDDEN)
    except pywintypes.error as exc:
        raise OSError("Windows could not protect the private file.") from exc


def read_private_file(path: Path) -> str:
    if sys.platform == "win32":
        import pywintypes
        import win32crypt

        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Expected a regular private file.")
            blob = stream.read(16385)
        if len(blob) > 16384:
            raise OSError("Invalid protected private file size.")
        try:
            _, encoded = win32crypt.CryptUnprotectData(blob, None, None, None, DPAPI_UI_FORBIDDEN)
        except pywintypes.error as exc:
            raise OSError("Windows could not open the private file for this user.") from exc
        return encoded.decode("utf-8")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CredentialError("The saved credential must be an owner-only regular file (chmod 600).")
        return stream.read(4096)


def read_user_data(path: Path, *, startup_only=False) -> tuple[str, str] | None:
    try:
        record = json.loads(read_private_file(path))
        key_id = segment(record["key_id"])
        secret = record["secret_key"]
        if not isinstance(secret, str) or not 0 < len(secret.strip()) <= 256:
            raise ValueError("Invalid saved secret")
        if startup_only and record.get("connect_on_startup") is not True:
            return None
        return key_id, secret
    except FileNotFoundError:
        return None
    except CredentialError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise CredentialError("PolySniper15m could not read UserData.json. Check the file or enter the key pair again.") from None


def read_credentials(key_id: str, *, user_data: Path | None = None) -> str:
    segment(key_id)
    secret = os.environ.get("ROUNDLINE_SECRET_KEY")
    if secret:
        if os.environ.get("ROUNDLINE_KEY_ID") != key_id:
            raise CredentialError("ROUNDLINE_KEY_ID must match the requested account when ROUNDLINE_SECRET_KEY is set.")
        return secret.strip()
    if user_data is not None:
        saved = read_user_data(user_data)
        if saved is not None and saved[0] == key_id:
            return saved[1]
    try:
        return read_private_file(credential_path(key_id)).strip()
    except FileNotFoundError:
        raise CredentialError("No secret is saved for this key ID. Enter the Secret Key once to save it.") from None
    except (OSError, UnicodeError):
        raise CredentialError("PolySniper15m could not read the saved credential. Check its path and permissions.") from None


def save_credentials(key_id: str, encoded: str, *, user_data: Path | None = None, connect_on_startup=False) -> bool:
    # Validate before writing; the caller verifies this pair with the exchange first.
    Signer(key_id, encoded)
    if os.environ.get("ROUNDLINE_SECRET_KEY"):
        if read_credentials(key_id) != encoded.strip():
            raise CredentialError("Update the worker's environment credentials and restart to change this key.")
        return False
    path = user_data if user_data is not None else credential_path(key_id)
    content = encoded.strip()
    if user_data is not None:
        record = {"key_id": key_id, "secret_key": content}
        if not connect_on_startup:
            try:
                previous = read_user_data(user_data, startup_only=True)
                connect_on_startup = previous is not None and previous[0] == key_id
            except CredentialError:
                pass
        if connect_on_startup:
            record["connect_on_startup"] = True
        content = json.dumps(record)
    restricted_dir = user_data is None or bool(os.environ.get("ROUNDLINE_CREDENTIAL_DIR"))
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            sys.platform != "win32"
            and (info.st_uid != os.getuid() or info.st_mode & (0o077 if restricted_dir else 0o022))
        ):
            raise CredentialError("The credential directory must be owned by this user and have private write permissions.")
        fd, temporary = tempfile.mkstemp(prefix=".credential-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(protect_private_content(content + "\n"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        raise CredentialError("The exchange verified the key, but PolySniper15m could not save it. Check credential directory permissions.") from None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
    return True


class Signer:
    def __init__(self, key_id: str, secret: str):
        self.key_id = segment(key_id)
        try:
            material = base64.b64decode(secret.strip(), validate=True)
        except ValueError:
            raise CredentialError("Paste the base64 Secret Key from the Polymarket US developer portal.") from None
        if len(material) not in {32, 64}:
            raise CredentialError("The Secret Key has an unexpected length. Copy the full key from Polymarket US.")
        self.key = Ed25519PrivateKey.from_private_bytes(material[:32])
        self.fingerprint = hashlib.sha256(self.key.public_key().public_bytes_raw()).hexdigest()

    @classmethod
    def saved(cls, key_id: str):
        return cls(key_id, read_credentials(key_id))

    def headers(self, method: str, path: str):
        stamp = str(time.time_ns() // 1_000_000)
        signature = self.key.sign(f"{stamp}{method}{path}".encode())
        return {
            "X-PM-Access-Key": self.key_id,
            "X-PM-Timestamp": stamp,
            "X-PM-Signature": base64.b64encode(signature).decode(),
        }


class Venue:
    def __init__(self, signer: Signer | None = None, client=None):
        self.signer = signer
        self.http = client or httpx.AsyncClient(timeout=7, follow_redirects=False)
        self.throttle = asyncio.Lock()
        self.next_request = 0.0
        self.blocked_until = 0.0
        self.backoff = 0

    async def request(self, method, path, *, signed=False, signer=None, params=None, payload=None, key=None,
                      observed=False, deadline=None, before_send=None):
        headers = {"Accept": "application/json", "User-Agent": "Roundline/0.1"}
        if signed:
            signer = signer or self.signer
            if signer is None:
                raise VenueError("Polymarket US account is disconnected")
        while True:
            async with self.throttle:
                clock = time.monotonic()
                wait = max(self.next_request, self.blocked_until) - clock
                if deadline is not None and time.time() + max(wait, 0) >= deadline:
                    # Preserve an active exchange cooldown even when it outlasts this order.
                    raise SendBlocked("Order deadline passed before sending", status=429 if self.blocked_until > clock else 0,
                                      reasons={"LOCAL_DEADLINE_PASSED"})
                if self.blocked_until > clock:
                    # Let exits, operator controls and reconciliation take their next turn.
                    raise SendBlocked("Exchange rate limit in effect. Request not sent", status=429)
                if wait <= 0:
                    self.next_request = clock + 0.22
                    break
            await asyncio.sleep(wait)
        if before_send is not None:
            before_send()
            if deadline is not None and time.time() >= deadline:
                raise SendBlocked("Order deadline passed before sending", reasons={"LOCAL_DEADLINE_PASSED"})
        if signed:
            headers.update(signer.headers(method, path))
        if key:
            headers["Idempotency-Key"] = key
        try:
            # Bound total time as well as HTTPX's individual I/O timeouts.
            async with asyncio.timeout(10):
                response = await self.http.request(
                    method, (PRIVATE if signed else PUBLIC) + path, headers=headers, params=params, json=payload,
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise VenueError(f"{method} {path} did not return a usable response") from exc
        if response.status_code == 429:
            self.backoff = min(30, max(1, self.backoff * 2))
            retry = response.headers.get("Retry-After", "")
            delay = retry_delay(retry, self.backoff)
            self.blocked_until = max(self.blocked_until, time.monotonic() + delay)
        elif response.is_success and clock >= self.blocked_until:
            self.backoff = 0
        try:
            data = json.loads(response.content, parse_float=Decimal) if response.content else {}
        except (ValueError, UnicodeError):
            data = {}
        if not isinstance(data, dict) or not response.is_success:
            reasons = [
                detail["reason"] for detail in data.get("details", [])
                if isinstance(detail, dict) and isinstance(detail.get("reason"), str)
            ] if isinstance(data, dict) and isinstance(data.get("details"), list) else []
            raise VenueError(f"{method} {path} returned HTTP {response.status_code}",
                             status=response.status_code, reasons=reasons)
        if observed:
            received = time.time()
            cache_age = max(0, int(response.headers.get("Age", "0")))
            server_time = parsedate_to_datetime(response.headers["Date"]).timestamp() if "Date" in response.headers else received
            return data, min(received - cache_age, server_time)
        return data

    async def discover(self, asset, minutes):
        horizon = "1h" if minutes == 60 else f"{minutes}m"
        cadence = f"{asset.lower()}-updown-{horizon}"
        boundary = int(time.time()) // (60 * minutes) * (60 * minutes)
        timestamp = datetime.fromtimestamp(boundary, timezone.utc).strftime("%Y-%m-%d-%H%Mz")
        try:
            data = await self.request("GET", f"/v1/events/slug/{cadence}-{timestamp}")
            match = self.find_round([data["event"]], asset, minutes)
            if match:
                return match
        except VenueError as exc:
            if exc.status != 404:
                raise
        data = await self.request("GET", "/v1/search", params={"query": f"{asset} Up or Down {horizon}", "limit": 10})
        return self.find_round(data.get("events", []), asset, minutes)

    @staticmethod
    def find_round(events, asset, minutes):
        expected_index = {"BTC": "BRTI", "ETH": "ETHUSD_RTI"}[asset]
        horizon = "1h" if minutes == 60 else f"{minutes}m"
        now = time.time()
        for event in events:
            if event.get("seriesSlug") != f"{asset.lower()}-updown-{horizon}":
                continue
            for row in event.get("markets", []):
                terms = row.get("assetPriceTerms") or {}
                asset_id = terms.get("asset") or {}
                if (terms.get("marketType") != "ASSET_PRICE_MARKET_TYPE_UP_DOWN"
                    or asset_id.get("symbol") != asset.lower()
                    or terms.get("indexSymbol") != expected_index or terms.get("horizon") != horizon):
                    continue
                try:
                    start, end = epoch(terms["windowStart"]), epoch(terms["windowEnd"])
                    outcomes = row.get("outcomes")
                    if isinstance(outcomes, str):
                        outcomes = json.loads(outcomes)
                    if (not start <= now < end or end - start != minutes * 60
                        or outcomes not in (["Yes", "No"], ["Up", "Down"])
                        or row.get("active") is not True or row.get("closed") is not False
                        or row.get("acceptingOrders") is False):
                        continue
                    return {
                        "slug": segment(row["slug"]), "asset": asset, "minutes": minutes,
                        "start": start, "end": end, "index": expected_index,
                        "target": str(num(terms["priceToBeat"])),
                        "tick": str(num(row["orderPriceMinTickSize"])),
                        "step": str(num(row.get("sizeIncrement") or row["minimumTradeQty"])),
                        "minimum": str(num(row["minimumTradeQty"])),
                    }
                except (KeyError, ArithmeticError, TypeError, ValueError):
                    continue
        return None

    async def book(self, slug, *, fresh=False):
        # The public gateway caches the ordinary book URL for up to 30 seconds.
        params = {"_": int(time.time())} if fresh else None
        data, observed = await self.request("GET", f"/v1/markets/{segment(slug)}/book", params=params, observed=True)
        return parse_book(data["marketData"], slug, source="REST", observed=observed)

    async def reference(self, seconds):
        data = await self.request("GET", "/v1/asset-prices/history", params=[
            ("assets", "crypto:btc"), ("assets", "crypto:eth"), ("from", int(time.time()) - seconds),
            ("to", 0), ("bucket", "ASSET_PRICE_BUCKET_1S"),
        ])
        return {
            row["asset"]["symbol"].upper(): [
                {"time": int(c["timestamp"]), **{k: float(num(c[k])) for k in ("open", "high", "low", "close")}}
                for c in row["candles"] if int(c["tickCount"]) > 0
            ]
            for row in data["series"] if row["asset"]["symbol"] in {"btc", "eth"} and row.get("currency") == "USD"
        }

    async def settlement(self, slug):
        try:
            data = await self.request("GET", f"/v1/markets/{segment(slug)}/settlement")
        except VenueError as exc:
            if exc.status == 404:
                return None
            raise
        if data.get("slug") != slug:
            raise ValueError("Settlement market mismatch")
        payout = num(data["settlement"])
        if not 0 <= payout <= 1:
            raise ValueError("Invalid settlement payout")
        return payout

    async def confirmed_resolution(self, slug, signed_qty, bought, sold, payout):
        """Verify account ownership, turnover and cash credit before releasing basis."""
        return await self.check_resolution(slug, signed_qty, bought, sold, payout) == ResolutionCheck.CONFIRMED

    async def _activity_history(self, slug, activity_type):
        """Return complete market history, distinguishing empty from unverifiable."""
        params = {"marketSlug": segment(slug), "types": activity_type, "limit": 100}
        rows, seen = [], set()
        for _ in range(5):
            page = await self.request("GET", "/v1/portfolio/activities", signed=True, params=params)
            if not isinstance(page, dict) or not isinstance(page.get("activities"), list):
                return None
            rows.extend(page["activities"])
            cursor = page.get("nextCursor")
            eof = page.get("eof", False)
            if type(eof) is not bool:
                return None
            if eof:
                return rows if cursor in (None, "") else None
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
                return None
            seen.add(cursor)
            params["cursor"] = cursor
        return None

    async def check_resolution(self, slug, signed_qty, bought, sold, payout, *, recovered_entry=False,
                               require_zero_open=False):
        activities = await self._activity_history(slug, "ACTIVITY_TYPE_POSITION_RESOLUTION")
        if activities is None:
            return ResolutionCheck.UNAVAILABLE
        row = None
        for activity in activities:
            candidate = activity["positionResolution"]
            if candidate["marketSlug"] != slug:
                continue
            if row is not None:
                return ResolutionCheck.UNAVAILABLE
            row = candidate
        if row is None:
            return ResolutionCheck.MISSING
        before, after = row["beforePosition"], row["afterPosition"]
        if require_zero_open and num(before["bodPositionDecimal"]) != 0:
            return ResolutionCheck.POSITION_MISMATCH
        remote_qty = num(before["netPositionDecimal"])
        remote_bought, remote_sold = num(before["qtyBoughtDecimal"]), num(before["qtySoldDecimal"])
        matches_turnover = (remote_qty, remote_bought, remote_sold) == (signed_qty, bought, sold)
        if recovered_entry and not matches_turnover:
            # An order verified by ID can share a payout with outside entries on the same side.
            # Require the entire account position to have gone straight from entry to settlement.
            opening_position = before.get("bodPositionDecimal")
            matches_turnover = (opening_position is not None and num(opening_position) == 0 and (
                (0 < signed_qty == bought < remote_qty == remote_bought and sold == remote_sold == 0)
                or (0 < -signed_qty == sold < -remote_qty == remote_sold and bought == remote_bought == 0)))
        if not matches_turnover or num(after["netPositionDecimal"]) != 0:
            return ResolutionCheck.POSITION_MISMATCH
        base = (num(before["baseCost"]) if before.get("baseCost") is not None
                else num(before["cost"]) - num(before.get("fees") or 0))
        credit = num(after["realized"]) - num(before["realized"]) + base
        if abs(credit - abs(remote_qty) * payout) <= Decimal(".0001"):
            return ResolutionCheck.CONFIRMED
        return ResolutionCheck.CREDIT_MISMATCH

    async def outside_fills(self, slug):
        """Read complete account-side execution history or reject the entire batch."""
        activities = await self._activity_history(slug, "ACTIVITY_TYPE_TRADE")
        if activities is None:
            raise ValueError("Incomplete trade history")
        fills = {}
        for activity in activities:
            trade = activity["trade"]
            if (trade["marketSlug"] != slug or trade["state"] != "TRADE_STATE_NEW"
                    or type(trade["isAggressor"]) is not bool):
                raise ValueError("Unverified trade")
            execution = trade["aggressorExecution" if trade["isAggressor"] else "passiveExecution"]
            order = execution["order"]
            key = segment(execution["id"])
            qty, price = num(execution["lastShares"]), num(execution["lastPx"])
            fees = num(execution["commissionNotionalCollected"])
            if (key in fills or order["marketSlug"] != slug or qty <= 0 or not 0 < price < 1
                    or fees < 0 or order["side"] not in ("ORDER_SIDE_BUY", "ORDER_SIDE_SELL")):
                raise ValueError("Inconsistent execution")
            stamp = execution.get("transactTime") or trade.get("transactTime") or trade.get("createTime")
            fills[key] = (segment(order["id"]), order["side"] == "ORDER_SIDE_BUY", qty, price, fees,
                          epoch(stamp) if stamp else None)
        return fills

    async def reconcile_outside(self, position, orders, payout, check):
        """Attribute only one-way additions or reductions of an expired app holding."""
        slug, up = position["slug"], position["side"] == "UP"
        quantity = num(position["qty"])
        known = {}
        unfilled = set()
        for order in orders:
            if not num(order["filled"]):
                unfilled.add(order.get("venue_id"))
                continue
            key = segment(order["venue_id"])
            if key in known or order["side"] != position["side"]:
                return None
            known[key] = order
        if not known or await self.net(slug) or await self.open_ids(slug):
            return None
        fills = await self.outside_fills(slug)
        totals = {key: [Decimal(0)] * 3 for key in known}
        bought = sold = added = reduced = gross = fees = Decimal(0)
        outside, app_times, sale_times = [], [], []
        for execution_id, (key, bid, qty, price, fee, stamp) in fills.items():
            if bid:
                bought += qty
            else:
                sold += qty
            value = qty * (price if up else 1 - price)
            if key in unfilled:
                return None
            if key in known:
                if bid != (yes_side(known[key]) == "BID"):
                    return None
                total = totals[key]
                total[0] += qty
                total[1] += value
                total[2] += fee
                app_times.append(stamp)
            else:
                outside.append(execution_id)
                if bid == up:
                    added += qty
                else:
                    reduced += qty
                    gross += value
                    fees += fee
                    sale_times.append(stamp)
        for key, order in known.items():
            if totals[key] != [num(order[field]) for field in ("filled", "gross", "fees")]:
                return None
        if all(order["action"] == "buy" for order in known.values()):
            entry = sum(total[1] for total in totals.values())
            basis = entry + sum(total[2] for total in totals.values())
            if entry != num(position["entry_gross"]) or basis != num(position["basis"]):
                return None
        net = bought - sold if up else sold - bought
        if not outside or net != quantity + added - reduced or reduced > quantity:
            return None
        # Outside entries mixed with sales make ownership of the remaining lots ambiguous.
        if added and (reduced or any(o["action"] != "buy" for o in known.values())):
            return None
        if reduced and (None in app_times or None in sale_times or max(app_times) >= min(sale_times)
                        or max(sale_times) > position["end"]):
            return None
        if net:
            result = await self.check_resolution(slug, net if up else -net, bought, sold, payout,
                                                 require_zero_open=True)
            if result != ResolutionCheck.CONFIRMED:
                return None
        elif check != ResolutionCheck.MISSING:
            return None
        return reduced, gross, fees, outside

    async def balance(self, *, signer=None):
        data = await self.request("GET", "/v1/account/balances", signed=True, signer=signer)
        rows = [row for row in data["balances"] if row["currency"] == "USD"]
        if len(rows) != 1:
            raise ValueError("USD buying power is unavailable")
        return parse_account_balance(rows[0])

    async def net(self, slug):
        data = await self.request("GET", "/v1/portfolio/positions", signed=True, params={"market": segment(slug)})
        if data.get("eof") is not True or not isinstance(data.get("positions"), dict):
            raise ValueError("Venue positions response is incomplete")
        positions = data["positions"]
        if not positions:
            return Decimal(0)
        row = positions.get(slug)
        if len(positions) != 1 or not isinstance(row, dict) or row.get("marketSlug", slug) != slug:
            raise ValueError("Venue returned an unrelated or invalid position")
        return num(row.get("netPositionDecimal", row.get("netPosition")))

    async def open_ids(self, slug):
        return {segment(row["id"]) for row in await self.open_orders(slug)}

    async def open_orders(self, slug):
        data = await self.request("GET", "/v2/orders/open", signed=True, params={"slugs": segment(slug)})
        if data.get("nextCursor") or data.get("eof") is False or not isinstance(data.get("orders"), list):
            raise ValueError("Venue orders response is incomplete")
        if any(not isinstance(row, dict) or row.get("marketSlug") != slug for row in data["orders"]):
            raise ValueError("Venue returned an unrelated working order")
        return data["orders"]

    async def find_order_id(self, order):
        slug = segment(order["slug"])
        candidates = set()
        for row in await self.open_orders(slug):
            if self.order_terms_match(order, row):
                candidates.add(segment(row["id"]))

        params = {"marketSlug": slug, "types": "ACTIVITY_TYPE_TRADE", "limit": 100}
        cursors = set()
        for _ in range(5):
            page = await self.request("GET", "/v1/portfolio/activities", signed=True, params=params)
            for activity in page["activities"]:
                trade = activity.get("trade") or {}
                aggressor = trade.get("isAggressor")
                if trade.get("marketSlug") != slug or type(aggressor) is not bool:
                    continue
                execution = "aggressorExecution" if aggressor else "passiveExecution"
                row = (trade.get(execution) or {}).get("order") or {}
                if row.get("type") != "ORDER_TYPE_LIMIT" or trade.get("state") != "TRADE_STATE_NEW":
                    continue
                snapshot = {
                    **row, "side": {"ORDER_SIDE_BUY": "BID", "ORDER_SIDE_SELL": "ASK"}.get(row.get("side")),
                    "time_in_force": row.get("tif"),
                    "create_time_ms": int(epoch(row["createTime"]) * 1000) if row.get("createTime") else None,
                    "good_till_time_ms": int(epoch(row["goodTillTime"]) * 1000) if row.get("goodTillTime") else None,
                }
                if self.order_terms_match(order, snapshot):
                    candidates.add(segment(row["id"]))
            if len(candidates) > 1:
                return None
            if page.get("eof") is True:
                return next(iter(candidates), None)
            cursor = page.get("nextCursor")
            if not cursor or cursor in cursors:
                break
            cursors.add(cursor)
            params["cursor"] = cursor
        return None

    async def preview(self, order, manual=True):
        price = yes_price(order)
        side = "LONG" if order["side"] == "UP" else "SHORT"
        intent = f"ORDER_INTENT_{order['action'].upper()}_{side}"
        body = {
            "marketSlug": order["slug"], "type": "ORDER_TYPE_LIMIT",
            "price": {"value": str(price), "currency": "USD"}, "quantity": float(num(order["qty"])),
            "tif": TIF[order["kind"]], "intent": intent,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_MANUAL" if manual else "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }
        if order["kind"] == "limit":
            body["goodTillTime"] = utc(order["expiry"])
        if order.get("post_only"):
            body["participateDontInitiate"] = True
        data = await self.request("POST", "/v1/order/preview", signed=True, payload={"request": body})
        row = data["order"]
        if (row["marketSlug"] != order["slug"] or row["intent"] != intent or row.get("tif") != body["tif"]
            or num(row["price"]) != price or num(row["quantity"]) != num(order["qty"])
            or (order["kind"] == "limit" and epoch(row["goodTillTime"]) != order["expiry"])):
            raise ValueError("Venue preview did not match the order")
        if row.get("state") in {"ORDER_STATE_REJECTED", "ORDER_STATE_EXPIRED"}:
            raise ValueError("Venue declined the order preview")
        return str(num(row["commissionNotionalTotalCollected"])) if row.get("commissionNotionalTotalCollected") else None

    async def place(self, order, *, before_send=None):
        expiry = order["expiry"]
        body = {
            "marketSlug": order["slug"], "side": yes_side(order),
            "price": {"value": str(yes_price(order)), "currency": "USD"},
            "quantity": order["qty"], "time_in_force": TIF[order["kind"]],
        }
        if order["kind"] == "limit":
            body["expiration_time_ms"] = str(int(expiry * 1000))
        if order.get("post_only"):
            body["post_only"] = True
        response = await self.request("POST", "/v2/orders", signed=True, payload=body, key=order["id"],
                                      deadline=min(expiry, order.get("send_by", expiry)), before_send=before_send)
        venue_id = segment(response["id"])
        executions = response.get("executions")
        if isinstance(executions, list) and executions and not response.get("pending"):
            try:
                report = self.parse_order({**order, "venue_id": venue_id}, venue_id, executions[-1]["order"])
                if report[0] in {"filled", "canceled", "expired", "rejected"}:
                    return OrderPlacement(venue_id, report)
            except (ValueError, KeyError, ArithmeticError, TypeError):
                pass  # Keep the acknowledged ID and reconcile when the snapshot is incomplete.
        return OrderPlacement(venue_id)

    async def get(self, order, venue_id):
        data = await self.request("GET", f"/v2/order/{segment(venue_id)}", signed=True)
        return self.parse_order(order, venue_id, data["order"])

    @staticmethod
    def order_terms_match(order, row):
        sent = order.get("submitted_at", order["created"])
        raw_created = row.get("create_time_ms") or row.get("insert_time_ms")
        created = int(raw_created) / 1000 if raw_created else None
        cutoff = order["expiry"] if order["kind"] == "immediate" else min(order["expiry"], sent + 15)
        return (row["marketSlug"] == order["slug"] and row["side"] == yes_side(order)
                and row.get("time_in_force") == TIF[order["kind"]]
                and num(row["price"]) == yes_price(order) and num(row["quantity"]) == num(order["qty"])
                and (order["kind"] != "limit" or int(row["good_till_time_ms"]) == int(order["expiry"] * 1000))
                and (bool(order.get("venue_id")) if created is None else sent - 3 <= created <= cutoff + 5))

    @classmethod
    def parse_order(cls, order, venue_id, row):
        if row["id"] != venue_id or not cls.order_terms_match(order, row):
            raise ValueError("Venue order did not match the recorded request")
        filled = num(row["cumQuantity"])
        price = num(row["avgPx"]) if filled else Decimal(0)
        if filled and order["side"] == "DOWN":
            price = 1 - price
        fees = num(row["commissionNotionalTotalCollected"]) if row.get("commissionNotionalTotalCollected") else Decimal(0)
        status = STATES[row["state"]]
        quantity = num(order["qty"])
        if (not 0 <= filled <= quantity or (status == "filled" and filled != quantity)
                or (filled and not 0 < price < 1)):
            raise ValueError("Invalid cumulative fill")
        return status, filled, price, fees

    async def cancel(self, order):
        await self.request("POST", f"/v1/order/{segment(order['venue_id'])}/cancel", signed=True,
                           payload={"marketSlug": order["slug"]})

    async def stream(self, channel, subscriptions):
        path = f"/v1/ws/{channel}"
        async with connect("wss://api.polymarket.us" + path, additional_headers=self.signer.headers("GET", path),
                           open_timeout=7, max_size=4_000_000) as socket:
            for name, slugs in subscriptions:
                await socket.send(json.dumps({"subscribe": {
                    "requestId": name, "subscriptionType": "SUBSCRIPTION_TYPE_" + name, "marketSlugs": slugs,
                }}))
            async for message in socket:
                yield json.loads(message, parse_float=Decimal)


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def yes_side(order):
    return "BID" if (order["side"] == "UP") == (order["action"] == "buy") else "ASK"


def yes_price(order):
    return num(order["limit"]) if order["side"] == "UP" else 1 - num(order["limit"])


def parse_book(raw, slug, *, source, observed=None):
    if raw.get("marketSlug") != slug:
        raise ValueError("Received an unrelated order book")

    def levels(rows, reverse):
        parsed = [(num(row["px"]), num(row["qty"])) for row in rows]
        aggregated = {}
        for price, size in parsed:
            if 0 < price < 1 and size > 0:
                aggregated[price] = aggregated.get(price, 0) + size
        return sorted(aggregated.items(), reverse=reverse)

    bids = levels(raw.get("bids", []), True)
    asks = levels(raw.get("offers", []), False)
    if bids and asks and bids[0][0] >= asks[0][0]:
        raise ValueError("Crossed or locked book")
    return {
        "slug": slug, "bid": bids, "ask": asks, "open": raw["state"] == "MARKET_STATE_OPEN",
        "time": epoch(raw["transactTime"]), "source": source,
        "observed": time.time() if observed is None else observed,
        "volume": str(num((raw.get("stats") or {}).get("sharesTraded") or 0)),
    }


def levels_for(book, side, action):
    if side == "UP":
        return book["ask" if action == "buy" else "bid"]
    return [(1 - price, size) for price, size in book["bid" if action == "buy" else "ask"]]
