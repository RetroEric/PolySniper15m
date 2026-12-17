"""Independent worker probes and outbound JSON webhook notifications."""

import argparse
import asyncio
import os
import sys

import httpx

MESSAGES = {
    "unreachable": "Worker health check failed. Check the host, network and exchange orders.",
    "unready": "Worker responded but readiness failed. Check Status & Account.",
    "ready": "Worker recovered. Health and readiness checks passed.",
    "test": "Test notification from the independent worker monitor.",
}


def configuration():
    try:
        origin = httpx.URL(os.environ["POLYSNIPER_MONITOR_ORIGIN"])
        webhook = httpx.URL(os.environ["POLYSNIPER_MONITOR_WEBHOOK"])
        if (not origin.host or origin.userinfo or origin.raw_path != b"/" or origin.fragment
                or not (origin.scheme == "https" or
                        (origin.scheme == "http" and origin.host in {"127.0.0.1", "::1", "localhost"}))
                or webhook.scheme != "https" or not webhook.host or webhook.userinfo or webhook.fragment):
            raise ValueError
    except (KeyError, ValueError, httpx.InvalidURL):
        raise SystemExit("Set POLYSNIPER_MONITOR_ORIGIN and POLYSNIPER_MONITOR_WEBHOOK "
                         "to a valid worker origin and HTTPS webhook URL.") from None
    return origin, webhook


async def request_ok(client, method, url, **kwargs):
    try:
        async with asyncio.timeout(5):
            async with client.stream(method, url, **kwargs) as response:
                return response.status_code == 204 if method == "HEAD" else response.is_success
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, ValueError):
        return False


async def probe(client, origin):
    if not await request_ok(client, "HEAD", origin.join("/healthz")):
        return "unreachable"
    if not await request_ok(client, "HEAD", origin.join("/readyz")):
        return "unready"
    return "ready"


async def notify(client, webhook, state):
    delivered = await request_ok(client, "POST", webhook,
                                 json={"text": "PolySniper15m: " + MESSAGES[state]})
    print(f"Notification {state}: {'accepted' if delivered else 'failed'}", file=sys.stderr, flush=True)
    return delivered


class Monitor:
    def __init__(self):
        self.last_sent = "ready"
        self.failures = self.successes = 0
        self.pending = None

    async def observe(self, client, webhook, state):
        # Alternating health and readiness failures still constitute a sustained outage.
        if state == "ready":
            self.failures = 0
            self.successes += 1
            if self.successes >= 2 and self.last_sent != "ready":
                self.pending = "ready"
        else:
            self.successes = 0
            self.failures += 1
            if self.pending == "ready":
                self.pending = None
            if self.failures >= 3 and (self.last_sent == "ready" or
                                       (self.last_sent == "unready" and state == "unreachable")):
                self.pending = state
        if self.pending and await notify(client, webhook, self.pending):
            self.last_sent = self.pending
            self.pending = None


async def run(test):
    origin, webhook = configuration()
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        if test:
            print("Worker probe:", await probe(client, origin))
            return 0 if await notify(client, webhook, "test") else 1
        monitor = Monitor()
        while True:
            await monitor.observe(client, webhook, await probe(client, origin))
            await asyncio.sleep(15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="Probe once and send a test notification")
    try:
        sys.exit(asyncio.run(run(parser.parse_args().test)))
    except KeyboardInterrupt:
        pass
