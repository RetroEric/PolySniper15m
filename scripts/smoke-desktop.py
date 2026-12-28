"""Exercise the desktop entry point or bundled executable in an isolated demo."""

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit


def request(origin, path, *, fields=None, cookie=None, token=None):
    address = urlsplit(origin)
    connection = http.client.HTTPConnection(address.hostname, address.port, timeout=3)
    headers = {"Origin": origin}
    if fields is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["X-Roundline-Token"] = token
        headers["Content-Type"] = "application/json"
    try:
        connection.request("GET" if fields is None else "POST", path,
                           body=None if fields is None else json.dumps(fields) if token else urlencode(fields), headers=headers)
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def smoke(command, work):
    env = {key: value for key, value in os.environ.items() if not key.startswith("ROUNDLINE_")}
    log = work / "worker.log"

    def start():
        with log.open("wb") as output:
            return subprocess.Popen(
                [*command, "--no-browser", "--data-dir", str(work)],
                cwd=work, env=env, stdout=output, stderr=subprocess.STDOUT,
            )

    def ready(worker):
        for _ in range(240):
            if worker.poll() is not None:
                break
            content = log.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"running at (http://127\.0\.0\.1:\d+)\.", content)
            if match:
                origin = match[1]
                try:
                    if request(origin, "/readyz")[0] == 204:
                        return origin
                except OSError:
                    pass
            time.sleep(0.25)
        raise RuntimeError(log.read_text(encoding="utf-8", errors="replace"))

    worker = start()
    try:
        origin = ready(worker)
        assert request(origin, "/api/state")[0] == 401
        status, _, page = request(origin, "/setup")
        assert status == 200
        token = re.search(rb'name="token" value="([^"]+)"', page)[1].decode()
        status, headers, _ = request(origin, "/setup", fields={"token": token, "password": "4192", "confirmation": "4192"})
        assert status == 303
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, _, page = request(origin, "/", cookie=cookie)
        assert status == 200
        asset = re.search(rb'src="(/assets/[^"]+)"', page)[1].decode()
        assert request(origin, asset, cookie=cookie)[0] == 200
        assert request(origin, "/status", cookie=cookie)[0] == 200

        # A second worker on a different port still cannot open the same ledger.
        other = subprocess.run([*command, "--no-browser", "--data-dir", str(work)],
                               cwd=work, env=env, capture_output=True, timeout=60)
        assert other.returncode != 0 and b"owns this ledger" in other.stdout + other.stderr, (
            f"Second worker exited with {other.returncode}: "
            f"{(other.stdout + other.stderr).decode(errors='replace')}"
        )
        assert request(origin, "/readyz")[0] == 204

        # Restart through the normal UI endpoint, including reload of the saved login.
        data = json.loads(request(origin, "/api/session", cookie=cookie)[2])
        assert request(origin, "/api/worker/restart", fields={}, cookie=cookie, token=data["token"])[0] == 202
        for _ in range(240):
            try:
                if request(origin, "/api/state", cookie=cookie)[0] == 401 and request(origin, "/readyz")[0] == 204:
                    break
            except OSError:
                pass
            if worker.poll() is not None:
                raise RuntimeError(log.read_text(encoding="utf-8", errors="replace"))
            time.sleep(0.25)
        else:
            raise RuntimeError("Desktop restart did not finish.")
        assert request(origin, "/login", fields={"password": "4192"})[0] == 303
        if sys.platform == "win32":
            assert not (work / "login.json").read_bytes().startswith(b"{")
        assert (work / "demo.sqlite").is_file()
        assert not (work / "terminal.sqlite").exists()
    finally:
        if worker.poll() is None:
            # Kill the entire one-file launcher tree on Windows so extracted DLLs are released.
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/f", "/t", "/pid", str(worker.pid)], capture_output=True)
            else:
                worker.terminate()
        worker.wait(timeout=15)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="polysniper-desktop-") as directory:
        smoke(sys.argv[1:], Path(directory))
    print("Desktop demo, protected login, bundled assets, ledger exclusion and restart verified.")
