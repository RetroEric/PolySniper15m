"""Market-context feeds kept independent of the trading worker."""

import asyncio
import json
import os
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

ET = ZoneInfo("America/New_York")

# NYSE core-session holiday calendar, published through 2028.
NYSE_HOLIDAYS = {
    "New Year's Day": ("2026-01-01", "2027-01-01"),
    "Martin Luther King Jr. Day": ("2026-01-19", "2027-01-18", "2028-01-17"),
    "Washington's Birthday": ("2026-02-16", "2027-02-15", "2028-02-21"),
    "Good Friday": ("2026-04-03", "2027-03-26", "2028-04-14"),
    "Memorial Day": ("2026-05-25", "2027-05-31", "2028-05-29"),
    "Juneteenth": ("2026-06-19", "2027-06-18", "2028-06-19"),
    "Independence Day": ("2026-07-03", "2027-07-05", "2028-07-04"),
    "Labor Day": ("2026-09-07", "2027-09-06", "2028-09-04"),
    "Thanksgiving": ("2026-11-26", "2027-11-25", "2028-11-23"),
    "Christmas Day": ("2026-12-25", "2027-12-24", "2028-12-25"),
}
NYSE_CLOSED = {day: name for name, dates in NYSE_HOLIDAYS.items() for day in dates}
NYSE_EARLY = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"}
NYSE_START, NYSE_END = date(2026, 1, 1), date(2028, 12, 31)
FED_END = date(2030, 12, 31)


def federal_reserve_holidays(year):
    def weekday_date(month, day, weekday):
        first = date(year, month, day)
        return first + timedelta(days=(weekday - first.weekday()) % 7)

    holidays = {
        weekday_date(1, 15, 0): "Martin Luther King Jr. Day",
        weekday_date(2, 15, 0): "Washington's Birthday",
        weekday_date(5, 25, 0): "Memorial Day",
        weekday_date(9, 1, 0): "Labor Day",
        weekday_date(10, 8, 0): "Columbus Day",
        weekday_date(11, 22, 3): "Thanksgiving",
    }
    for month, day, name in [(1, 1, "New Year's Day"), (6, 19, "Juneteenth"), (7, 4, "Independence Day"),
                             (11, 11, "Veterans Day"), (12, 25, "Christmas Day")]:
        actual = date(year, month, day)
        if actual.weekday() == 6:
            holidays[actual + timedelta(days=1)] = name + " (observed)"
        elif actual.weekday() < 5:
            holidays[actual] = name
    return holidays


def session_windows(now):
    sessions = []
    for name, zone, opens, closes in (
        ("Tokyo", ZoneInfo("Asia/Tokyo"), time(8), time(17)),
        ("London", ZoneInfo("Europe/London"), time(7, 30), time(15, 30)),
        ("New York", ET, time(9, 30), time(16)),
    ):
        today = datetime.fromtimestamp(now, zone).date()
        active, transition = False, None
        for offset in range(8):
            day = today + timedelta(days=offset)
            date_key = day.isoformat()
            if name == "New York" and not NYSE_START <= day <= NYSE_END:
                break
            if day.weekday() >= 5 or name == "New York" and date_key in NYSE_CLOSED:
                continue
            close_at = time(13) if name == "New York" and date_key in NYSE_EARLY else closes
            start = datetime.combine(day, opens, zone).timestamp()
            end = datetime.combine(day, close_at, zone).timestamp()
            if start <= now < end:
                active, transition = True, end
                break
            if now < start:
                transition = start
                break
        sessions.append({"name": name, "active": active, "next": transition,
                         "covered": name != "New York" or NYSE_START <= today <= NYSE_END})
    return sessions


def url(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme == "https" and parsed.hostname and parsed.username is None else None
    except ValueError:
        return None


def instant(value):
    if isinstance(value, (float, int)) and 0 < value < 4_102_444_800:
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            return dt.timestamp() if dt.tzinfo is not None else None
        except ValueError:
            pass
    return None


def news_items(payload):
    items = []
    for row in payload["results"]:
        if not isinstance(row, dict):
            continue
        published = instant(row.get("published_at"))
        if not published or not isinstance(row.get("title"), str) or not row["title"].strip():
            continue
        source = row.get("source") or {}
        source = source if isinstance(source, dict) else {}
        publisher = source.get("title") or row.get("domain") or source.get("domain")
        slug = row.get("slug")
        fallback = None
        if isinstance(slug, str) and slug and all(c.isascii() and (c.isalnum() or c == "-") for c in slug):
            if str(row.get("id", "")).isdecimal():
                fallback = f"https://cryptopanic.com/news/{row['id']}/{slug}/"
        link = url(row.get("url")) or url(row.get("original_url")) or fallback
        items.append({"title": row["title"].strip()[:500], "publisher": publisher if isinstance(publisher, str) else None,
                      "published": published, "url": link, "id": str(row.get("id") or "")})
    if payload["results"] and not items:
        raise ValueError("CryptoPanic returned no usable headlines")
    unique = []
    for item in sorted(items, key=lambda item: item["published"], reverse=True):
        if not any(item["title"].casefold() == row["title"].casefold() or any(
            item[k] and item[k] == row[k] for k in ("id", "url")
        ) for row in unique):
            unique.append(item)
        if len(unique) == 5:
            break
    return unique


SENTIMENT_INTERVAL = 12 * 60 * 60
SENTIMENT_MAX_AGE = 24 * 60 * 60


class StatusContext:
    def __init__(self, conn, clock, demo=False):
        self.conn = conn
        self.clock = clock
        self.demo = demo
        self.news_key = os.environ.get("CRYPTOPANIC_AUTH_TOKEN")
        self.news_plan = os.environ.get("CRYPTOPANIC_API_PLAN", "developer")
        self.pro_key = os.environ.get("COINGECKO_PRO_API_KEY")
        self.demo_key = os.environ.get("COINGECKO_DEMO_API_KEY")
        self.failures = set()
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS status_feeds (
                    name TEXT PRIMARY KEY, fetched REAL NOT NULL, payload TEXT NOT NULL
                )
            """)

    def configured(self, name):
        if name == "news":
            return bool(self.news_key) and self.news_plan in {"developer", "growth", "enterprise"}
        if name == "sentiment":
            return bool(self.pro_key or self.demo_key)
        return True

    def cached(self, name, freshness):
        row = self.conn.execute("SELECT fetched, payload FROM status_feeds WHERE name = ?", (name,)).fetchone()
        fetched, data = (row[0], json.loads(row[1])) if row else (None, None)
        if name == "sentiment":
            age = self.clock() - fetched if fetched is not None else None
            usable = row and -5 <= age <= SENTIMENT_MAX_AGE and not self.demo
            if usable:
                status = "Cached" if name in self.failures or not self.configured(name) else "Current"
            else:
                status = ("Offline" if self.demo else "Stale" if row else
                          "Setup required" if not self.configured(name) else
                          "Unavailable" if name in self.failures else "Loading")
            return {"status": status, "fetched": fetched, "data": data}
        status = "Offline" if self.demo else "Setup required" if not self.configured(name) else "Loading"
        if status == "Loading":
            if row:
                status = "Stale" if name in self.failures or self.clock() - fetched > freshness else "Current"
            elif name in self.failures:
                status = "Unavailable"
        return {"status": status, "fetched": fetched, "data": data}

    async def fetch(self, client, name):
        if name == "news":
            response = await client.get(f"https://cryptopanic.com/api/{self.news_plan}/v2/posts/",
                                        params={"auth_token": self.news_key, "public": "true"})
            response.raise_for_status()
            return news_items(response.json())
        if name == "sentiment":
            kind = "pro" if self.pro_key else "demo"
            host = "pro-api" if self.pro_key else "api"
            response = await client.get(f"https://{host}.coingecko.com/api/v3/global",
                                        headers={f"x-cg-{kind}-api-key": self.pro_key or self.demo_key})
            response.raise_for_status()
            row = response.json()["data"]["fear_and_greed_index"]
            value, sentiment = row["value"], row["sentiment"]
            if type(value) is not int or not 0 <= value <= 100 or not isinstance(sentiment, str):
                raise ValueError("CoinGecko returned an invalid index")
            return {"value": value, "sentiment": sentiment.replace("_", " ").capitalize(),
                    "observed": instant(row.get("timestamp") or row.get("updated_at"))}

        month = name.removeprefix("jewish:")
        response = await client.get("https://www.hebcal.com/hebcal", params={
            "cfg": "json", "v": "1", "year": month[:4], "month": month[5:], "i": "off",
            "maj": "on", "min": "on", "mod": "on", "mf": "on", "nx": "on",
        })
        response.raise_for_status()
        return [{"date": event["date"], "title": event["title"], "category": "Jewish observance"}
                for event in response.json()["items"] if event["category"] == "holiday"
                and event["date"].startswith(month)]

    async def run(self, client, provider, interval):
        if self.demo or not self.configured(provider):
            return
        delay = 15
        while True:
            now = self.clock()
            name = f"jewish:{datetime.fromtimestamp(now, ET):%Y-%m}" if provider == "jewish" else provider
            cached = self.cached(name, interval + 30)
            if provider == "sentiment":
                last = self.conn.execute("SELECT fetched FROM status_feeds WHERE name = ?", ("sentiment_attempt",)).fetchone()
                # Older installations have no attempt record. Their last success was also an attempt.
                last_attempt = last[0] if last else cached["fetched"]
                if last_attempt is not None and now - last_attempt < SENTIMENT_INTERVAL:
                    await asyncio.sleep(min(SENTIMENT_INTERVAL - (now - last_attempt), 300))
                    continue
                with self.conn:
                    self.conn.execute("INSERT OR REPLACE INTO status_feeds VALUES (?, ?, ?)",
                                      ("sentiment_attempt", now, "{}"))
            age = now - cached["fetched"] if cached["fetched"] is not None else interval
            if provider != "sentiment" and name not in self.failures and age < interval:
                await asyncio.sleep(min(interval - age, 300))
                continue
            try:
                data = await self.fetch(client, name)
                with self.conn:
                    self.conn.execute("INSERT OR REPLACE INTO status_feeds VALUES (?, ?, ?)",
                                      (name, self.clock(), json.dumps(data)))
                self.failures.discard(name)
                delay = 15
                await asyncio.sleep(min(interval, 300))
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                # Provider errors can include signed URLs. Store only the health state.
                self.failures.add(name)
                await asyncio.sleep(min(SENTIMENT_INTERVAL, 300) if provider == "sentiment" else delay)
                delay = min(delay * 2, 300)

    def snapshot(self):
        now = self.clock()
        today = datetime.fromtimestamp(now, ET).date()
        month = today.isoformat()[:7]
        jewish = self.cached(f"jewish:{month}", 86430)
        events = list(jewish["data"] or [])
        if NYSE_START <= today <= NYSE_END:
            events.extend({"date": day, "title": title, "category": "NYSE closure"}
                          for day, title in NYSE_CLOSED.items() if day.startswith(month))
            events.extend({"date": day, "title": "Closes at 1:00 p.m. ET", "category": "NYSE early close"}
                          for day in NYSE_EARLY if day.startswith(month))
        if date(2026, 1, 1) <= today <= FED_END:
            events.extend({"date": day.isoformat(), "title": title, "category": "Federal Reserve Bank holiday"}
                          for day, title in federal_reserve_holidays(today.year).items() if day.month == today.month)
        return {"now": now, "month": month, "sessions": session_windows(now), "jewish": jewish,
                "nyse_coverage": NYSE_END.isoformat(), "fed_coverage": FED_END.isoformat(),
                "events": sorted(events, key=lambda row: (row["date"], row["category"])),
                "sentiment": self.cached("sentiment", SENTIMENT_MAX_AGE), "news": self.cached("news", 330)}
