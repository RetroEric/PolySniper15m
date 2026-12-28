"""Entry point bundled with the frontend and Python runtime on Windows."""

import argparse
import asyncio
import os
import socket
import sys
import webbrowser
from pathlib import Path
from threading import Thread

import uvicorn

from terminal import auth
from terminal.app import ROOT, WorkerServer, create_app, default_data_dir


class DesktopServer(WorkerServer):
    def __init__(self, config, url, open_browser):
        super().__init__(config)
        self.url = url
        self.open_browser = open_browser

    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            print(f"PolySniper15m is running at {self.url}. Press Ctrl+C here to stop.", flush=True)
            if self.open_browser:
                Thread(target=webbrowser.open, args=(self.url,), daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="PolySniper15m desktop")
    parser.add_argument("--live", action="store_true", help="Use real market feeds and allow account connection")
    parser.add_argument("--no-browser", action="store_true", help="Print the local URL without opening a browser")
    parser.add_argument("--data-dir", type=Path, help="Override the default profile directory")
    parser.add_argument("--set-login", action="store_true", help="Replace the login for this profile and exit")
    parser.add_argument("--port", type=int, default=0, help="Local port (default: automatically selected)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if not all((ROOT / "dist" / file).is_file() for file in ("index.html", "status.html")):
        parser.error("The frontend is missing. Rebuild the application.")

    os.umask(0o077)
    host = "127.0.0.1"
    data_dir = args.data_dir or default_data_dir() / ("Desktop" if args.live else "Desktop Demo")
    if args.set_login:
        auth.configure(data_dir / "login.json")
        print("PolySniper15m login saved. Restart the worker to apply it.")
        return 0
    db = data_dir / ("terminal.sqlite" if args.live else "demo.sqlite")
    key_id = os.getenv("ROUNDLINE_KEY_ID") if args.live else None
    if args.live and os.getenv("ROUNDLINE_SECRET_KEY") and not key_id:
        parser.error("Set ROUNDLINE_KEY_ID when using ROUNDLINE_SECRET_KEY.")

    restart = False
    open_browser = not args.no_browser

    async def request_restart():
        nonlocal restart
        restart = True
        server.should_exit = True

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((host, args.port))
        except OSError:
            parser.exit(1, "Could not bind the local port. Close the other application or choose another port.\n")
        port = listener.getsockname()[1]
        url = f"http://{host}:{port}"
        while True:
            app = create_app(db, port=port, demo=not args.live, key_id=key_id,
                             request_worker_restart=request_restart, trusted_host=f"{host}:{port}", trusted_origin=url)
            server = DesktopServer(uvicorn.Config(
                app, host=host, port=port, access_log=False, server_header=False, proxy_headers=False,
                timeout_graceful_shutdown=3, http="h11", ws="none",
            ), url, open_browser)
            # Windows IOCP sockets cannot move to a new event loop on restart.
            with listener.dup() as worker_socket, asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(server.serve(sockets=[worker_socket]))
            if not server.started:
                return 1
            if not restart:
                return 0
            restart = open_browser = False
            signer = app.state.engine.venue.signer
            if signer is not None:
                key_id = signer.key_id


if __name__ == "__main__":
    raise SystemExit(main())
