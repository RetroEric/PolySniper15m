import asyncio

import httpx
import pytest

from terminal.monitor import MESSAGES, Monitor, configuration, probe

ORIGIN = httpx.URL("https://worker.example")
HOOK = httpx.URL("https://alerts.example/private-token")


def test_probe_and_delivery_retry(capsys):
    sent = []
    readings = iter([503, 503, 204, 503, 503, 503, 503, 503, 204, 204, 204])

    def handler(request):
        if request.url == HOOK:
            assert request.method == "POST"
            sent.append(request.content.decode())
            return httpx.Response(302 if len(sent) == 1 else 200, headers={"location": "https://other.example"})
        assert request.method == "HEAD" and request.url.host == "worker.example"
        return httpx.Response(204 if request.url.path == "/healthz" else next(readings))

    async def check():
        monitor = Monitor()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for i in range(11):
                await monitor.observe(client, HOOK, await probe(client, ORIGIN))
                assert len(sent) == sum(i >= j for j in (5, 6, 9))

    asyncio.run(check())
    assert sent[0] == sent[1] and MESSAGES["unready"] in sent[0]
    assert MESSAGES["ready"] in sent[2]
    assert "private-token" not in capsys.readouterr().err


def test_health_timeout_and_escalation():
    sent = []

    def handler(request):
        if request.url == HOOK:
            sent.append(request.content.decode())
            return httpx.Response(204)
        assert request.url.path == "/healthz"
        raise httpx.ReadTimeout("offline")

    async def check():
        monitor = Monitor()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for state in ["unready"] * 3 + [await probe(client, ORIGIN)] * 3 + ["unready", "ready", "ready"]:
                await monitor.observe(client, HOOK, state)

    asyncio.run(check())
    assert len(sent) == 3
    assert all(MESSAGES[state] in message for state, message in zip(("unready", "unreachable", "ready"), sent))


def test_configuration(monkeypatch):
    monkeypatch.setenv("POLYSNIPER_MONITOR_ORIGIN", "http://127.0.0.1:8787")
    monkeypatch.setenv("POLYSNIPER_MONITOR_WEBHOOK", str(HOOK))
    assert configuration()[1] == HOOK
    for origin, hook in [("http://worker.example", str(HOOK)), (str(ORIGIN), "http://alerts.example/private-token"),
                         ("https://worker.example/path", str(HOOK))]:
        monkeypatch.setenv("POLYSNIPER_MONITOR_ORIGIN", origin)
        monkeypatch.setenv("POLYSNIPER_MONITOR_WEBHOOK", hook)
        with pytest.raises(SystemExit) as error:
            configuration()
        assert "private-token" not in str(error.value)
