"""Prepare GitHub revisions in isolated directories and restart with the same instance paths."""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from contextlib import closing
from pathlib import Path

INTERVAL = 24 * 60 * 60
RETRY_INTERVAL = 15 * 60
REPOSITORY = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)RetroEric/PolySniper15m(?:\.git)?",
    re.IGNORECASE,
)
REVISION = re.compile(r"[a-f0-9]{40}")
RELEASE = re.compile(r"([a-f0-9]{40})-[a-z0-9_]{8}")
SOURCE_ENV = "ROUNDLINE_UPDATE_CHECKOUT"
RELEASE_ENV = "ROUNDLINE_UPDATE_RELEASE"
RUN_APP = "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module('terminal.app', run_name='__main__')"
SMOKE_APP = """
import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0, sys.argv[1])
from terminal.app import create_app
from terminal.status import readiness_issues

async def main():
    with TemporaryDirectory() as path:
        app = create_app(Path(path) / "demo.sqlite", demo=True)
        async with app.router.lifespan_context(app):
            engine = app.state.engine
            assert engine.demo and engine.venue.signer is None and not engine.live_armed
            async with asyncio.timeout(20):
                while readiness_issues(engine):
                    await asyncio.sleep(0.1)
            for page in ("index.html", "status.html"):
                assert (Path(sys.argv[1]) / "dist" / page).is_file()

asyncio.run(main())
"""
log = logging.getLogger(__name__)


class UpdateError(Exception):
    pass


def tool_env(*, git=False):
    names = {
        "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "TZ",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "UV_CACHE_DIR",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
        "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy",
    }
    if git:
        names.update({"SSH_AUTH_SOCK", "GIT_ASKPASS", "SSH_ASKPASS", "GH_TOKEN", "GITHUB_TOKEN"})
    env = {name: os.environ[name] for name in names if name in os.environ}
    if git:
        env.update(GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes", GCM_INTERACTIVE="never")
    return env


def run_tool(args, cwd, failure, *, timeout=15, stdout=subprocess.PIPE, git=False):
    try:
        return subprocess.run(args, cwd=cwd, env=tool_env(git=git), stdout=stdout, stderr=subprocess.DEVNULL,
                              check=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(failure) from exc


def save_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def load_json(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class UpdateSource:
    def __init__(self, source, db):
        self.source = source.resolve()
        self.db = db.resolve()
        key = hashlib.sha256(os.fsencode(self.source)).hexdigest()[:16]
        self.home = self.db.parent / f".polysniper-updates-{self.db.stem}-{key}"

    def ensure_home(self):
        self.home.mkdir(mode=0o700, exist_ok=True)
        info = self.home.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise UpdateError("The upgrade directory must be private and owned by the worker user.")

    def active_release(self):
        if not self.home.exists():
            return None
        self.ensure_home()
        marker = self.home / "active.json"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise UpdateError("The active release marker must be an owner-only file.")
        name = load_json(marker).get("release")
        if not isinstance(name, str) or not RELEASE.fullmatch(name):
            raise UpdateError("Invalid active release marker.")
        release = self.home / name
        if release.is_symlink() or not release.is_dir():
            raise UpdateError("The active release directory is missing or invalid.")
        return release

    def activate(self, release):
        self.ensure_home()
        save_json(self.home / "active.json", {"release": release.name})

    def exec_release(self, release, args):
        executable = release / ".venv/bin/python"
        env = os.environ | {SOURCE_ENV: str(self.source), RELEASE_ENV: release.name}
        os.execve(executable, [str(executable), "-I", "-c", RUN_APP, str(release), *args], env)

    def git(self, *args, failure, timeout=15, stdout=subprocess.PIPE):
        return run_tool(["git", "-C", str(self.source), *args], self.source, failure,
                        timeout=timeout, stdout=stdout, git=True)

    def original_revision(self):
        failure = "Web upgrades require a Git clone of the PolySniper15m GitHub repository."
        top = self.git("rev-parse", "--show-toplevel", failure=failure)
        if Path(os.fsdecode(top).strip()).resolve() != self.source:
            raise UpdateError(failure)
        revision = self.git("rev-parse", "HEAD", failure=failure).decode().strip()
        if not REVISION.fullmatch(revision):
            raise UpdateError(failure)
        return revision

    def remote(self):
        failure = "Set the Git clone’s origin to the PolySniper15m GitHub repository to check for updates."
        url = self.git("remote", "get-url", "origin", failure=failure).decode().strip()
        if not REPOSITORY.fullmatch(url):
            raise UpdateError(failure)
        return url

    def latest_revision(self):
        failure = "Could not check GitHub. Check the server’s network and GitHub credentials, then try again."
        output = self.git("ls-remote", "--exit-code", self.remote(), "refs/heads/main", failure=failure).decode().split()
        if len(output) != 2 or not REVISION.fullmatch(output[0]) or output[1] != "refs/heads/main":
            raise UpdateError(failure)
        return output[0]

    def already_contains(self, installed, latest):
        if installed == latest:
            return True
        try:
            self.git("merge-base", "--is-ancestor", latest, installed, failure="Unknown or newer revision.")
        except UpdateError:
            return False
        return True

    def download(self, installed, target):
        # Pin the fetched objects against Git garbage collection without changing HEAD
        # or running any code from the candidate before the operator opts in.
        key = hashlib.sha256(os.fsencode(self.db)).hexdigest()[:16]
        ref = f"refs/polysniper/updates/{key}"
        url = self.remote()
        self.git("fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", url, target,
                 failure="Git could not download this revision. Check the server’s GitHub credentials.", timeout=120)
        self.git("merge-base", "--is-ancestor", installed, target,
                 failure="GitHub main does not advance the installed revision. Review the checkout history before upgrading.")
        self.git("update-ref", ref, target, failure="Could not retain the downloaded update in the Git clone.")

    def prepare(self, installed, target):
        self.ensure_home()
        self.git("merge-base", "--is-ancestor", installed, target,
                 failure="The downloaded update is unavailable or invalid. Check for updates again.")
        release = Path(tempfile.mkdtemp(prefix=f"{target}-", dir=self.home))
        try:
            with tempfile.TemporaryFile() as archive:
                self.git("archive", "--format=tar", target, stdout=archive,
                         failure="Git could not package the selected revision.", timeout=120)
                archive.seek(0)
                with tarfile.open(fileobj=archive) as source:
                    for member in source:
                        if any(part.lower().startswith("backup-") for part in Path(member.name).parts):
                            continue
                        if not (member.isfile() or member.isdir()):
                            raise UpdateError("The upgrade source contains an unsupported file type.")
                        source.extract(member, release, filter="data")

            run_tool(["uv", "sync", "--locked", "--no-dev", "--python", "3.11"], release,
                     "The new Python environment could not be built.", timeout=240)
            run_tool(["npm", "ci", "--no-audit", "--no-fund", "--include=dev"], release,
                     "The new frontend dependencies could not be installed.", timeout=240)
            run_tool(["npm", "run", "build"], release, "The new frontend could not be built.", timeout=120)
            run_tool([str(release / ".venv/bin/python"), "-I", "-c", SMOKE_APP, str(release)], release,
                     "The new release could not start with an isolated demo ledger.", timeout=60)
            self.backup_ledger(release)
        except Exception:
            shutil.rmtree(release)
            raise
        return release

    def backup_ledger(self, release):
        target = release / "before-upgrade.sqlite"
        with target.open("xb"):
            target.chmod(0o600)
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as current:
            with closing(sqlite3.connect(target)) as backup:
                current.backup(backup)
                if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise UpdateError("The ledger backup failed SQLite verification.")
                rows = dict(backup.execute("SELECT mode, journal FROM ledger"))
                for mode in ("paper", "live"):
                    record = json.loads(rows.get(mode, "null"))
                    if not isinstance(record, dict) or not all(
                            isinstance(record.get(key), dict) for key in ("positions", "orders")):
                        raise UpdateError("The ledger backup is missing a complete trading journal.")


class Updates:
    def __init__(self, source, installed=None):
        self.source = source
        self.installed = installed
        self.available = None
        self.checked_at = None
        self.check_error = None
        self.phase = "idle"
        self.failure = None
        self.job = None
        self.check_lock = asyncio.Lock()
        self.last_attempt = -float("inf")

    def status(self, engine):
        choice = load_json(self.source.home / "notice.json") if self.available else {}
        remind_at = choice.get("remind_at")
        dismissed = choice.get("revision") == self.available and (
            choice.get("skip") is True or (isinstance(remind_at, (int, float)) and time.time() < remind_at))
        return {
            "installed": self.installed, "available": self.available, "checking": self.check_lock.locked(),
            "checked_at": self.checked_at, "check_error": self.check_error, "phase": self.phase,
            "notify": bool(self.available and not dismissed), "failure": self.failure,
            "blockers": self.blockers(engine) if self.phase == "waiting" else {},
        }

    def check_delay(self):
        interval = RETRY_INTERVAL if self.check_error else INTERVAL
        return interval - (time.monotonic() - self.last_attempt)

    async def check(self, *, manual=False):
        if self.phase in {"waiting", "preparing", "restarting"}:
            return
        if self.check_lock.locked():
            async with self.check_lock:
                return
        async with self.check_lock:
            if not manual and self.check_delay() > 0:
                return
            self.last_attempt = time.monotonic()
            try:
                if self.installed is None:
                    self.installed = await asyncio.to_thread(self.source.original_revision)
                latest = await asyncio.to_thread(self.source.latest_revision)
                contained = await asyncio.to_thread(self.source.already_contains, self.installed, latest)
                if not contained:
                    await asyncio.to_thread(self.source.download, self.installed, latest)
                self.available = None if contained else latest
                self.failure = None
                self.phase = "idle"
                self.check_error = None
                self.checked_at = time.time()
            except (UpdateError, OSError, ValueError) as exc:
                self.check_error = str(exc) if isinstance(exc, UpdateError) else "Could not check for updates."
                self.available = None

    async def monitor(self):
        while True:
            await self.check()
            # Manual checks can move the retry deadline while the monitor sleeps.
            await asyncio.sleep(60)

    def dismiss(self, revision, choice):
        if revision != self.available:
            raise UpdateError("Check for the current update before choosing a reminder.")
        self.source.ensure_home()
        save_json(self.source.home / "notice.json", {"revision": revision, "skip": choice == "skip",
                                                     "remind_at": time.time() + INTERVAL})

    @staticmethod
    def blockers(engine):
        now = engine.clock()

        def expired(position):
            end = position.get("end")
            return type(end) in (int, float) and 0 < end <= now

        return {
            mode: {
                "positions": sum(not expired(p) for p in engine.state(mode)["positions"].values()),
                "orders": len(engine.active_orders(mode)),
            }
            for mode in ("paper", "live")
        }

    # The API calls start and cancel under the engine lock.
    def start(self, engine, revision, restart):
        if self.phase in {"waiting", "preparing", "restarting"}:
            raise UpdateError("An upgrade is already in progress.")
        if self.check_lock.locked():
            raise UpdateError("Wait for the current update check to finish.")
        if revision != self.available or self.installed is None:
            raise UpdateError("Check again to find the current update.")
        self.phase, self.failure = "waiting", None
        engine.upgrade_pending = True
        self.job = asyncio.create_task(self.upgrade(engine, revision, restart))

    def cancel(self, engine):
        if self.phase != "waiting":
            raise UpdateError("An upgrade can be canceled while waiting for trades to finish.")
        self.job.cancel()
        self.phase = "idle"
        engine.upgrade_pending = False

    async def upgrade(self, engine, revision, restart):
        try:
            release = None
            while True:
                async with engine.lock:
                    if engine.ledger.funded_save_failed:
                        raise UpdateError("Funded journal write failed. Review and reconcile before upgrading.")
                    if any(counts["positions"] or counts["orders"] for counts in self.blockers(engine).values()):
                        self.phase = "waiting"
                    elif release is None:
                        self.phase = "preparing"
                    else:
                        await restart(engine, release)
                        self.phase = "restarting"
                        return
                if self.phase == "waiting":
                    await asyncio.sleep(1)
                else:
                    release = await asyncio.to_thread(self.source.prepare, self.installed, revision)
        except Exception as exc:
            if not isinstance(exc, UpdateError):
                log.error("Upgrade preparation failed (%s)", type(exc).__name__)
            async with engine.lock:
                self.failure = str(exc) if isinstance(exc, UpdateError) else "Could not prepare the upgrade or back up the ledger."
                self.phase = "failed"
                engine.upgrade_pending = False
