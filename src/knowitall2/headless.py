"""One foreground worker per persistent Linux client home. No desktop setup or login."""

from __future__ import annotations

import os
import shutil
import signal
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from . import connected
from .agents import adapter_for, probe_server, server_launch
from .files import write_text_atomic
from .hooks import maybe_start_learner
from .learning.state import LockBusy, RunLock, waiting_lock
from .paths import data_home, database_path
from .server import API_VERSION
from .store import TRACK_KEY, Store

PROGRAMS = {"codex": "codex", "claude-code": "claude"}


class Problem(Exception):
    """Only fixed, non-sensitive diagnostics may be printed to container logs."""


def address() -> str:
    url = os.environ.get("KNOWITALL2_SERVER", "").strip().rstrip("/")
    parts = urlsplit(url)
    if (not parts.hostname or parts.username is not None or parts.query or parts.fragment
            or parts.scheme not in ("http", "https")):
        raise Problem("Set KNOWITALL2_SERVER to the server URL without credentials or query parameters.")
    if parts.scheme == "http" and os.environ.get("KNOWITALL2_ALLOW_HTTP") != "1":
        raise Problem("Use HTTPS or explicitly allow HTTP on an isolated network.")
    return url


def profile(url: str) -> connected.Connection | None:
    current = connected.load()
    if current is None:
        if connected.is_connected() or any((connected.folder() / "keys").glob("*.key")):
            raise Problem("Incomplete connection. Restore the profile or revoke the partial join and use a "
                          "fresh home with new codes. Preserve the old home.")
    elif current.address != url:
        raise Problem("The saved server differs from KNOWITALL2_SERVER. Use a separate home.")
    elif not database_path().is_file():
        raise Problem("Missing connected database. Restore the complete home.")
    return current


def codes_for(current: connected.Connection | None) -> dict[str, str]:
    codes = {}
    for name in PROGRAMS:
        if current and name in current.keys:
            continue
        if (connected.folder() / "keys" / f"{name}.key").exists():
            raise Problem(f"Unreadable {name} key. Restore the profile.")
        directory = Path(os.environ.get("KNOWITALL2_JOIN_DIR", "/run/secrets"))
        try:
            code = (directory / name).read_text(encoding="utf-8").strip()
        except OSError:
            code = ""
        if not code or code in codes.values():
            raise Problem(f"Supply a separate one-use code file for {name}.")
        codes[name] = code
    return codes


def check_agents(*, timeout: float = 5) -> None:
    launch = server_launch()
    for name, program in PROGRAMS.items():
        adapter = adapter_for(name)
        if not shutil.which(program) or not adapter.installed() or not all(c.ok for c in adapter.checks(launch)):
            raise Problem(f"Check the {name} installation and registration.")
    if not probe_server(launch, timeout=timeout).ok:
        raise Problem("Local MCP handshake failed.")


def setup_agents() -> None:
    codex, claude = adapter_for("codex"), adapter_for("claude-code")
    codex.home.mkdir(parents=True, exist_ok=True)
    claude.config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with claude.config_path.open("x", encoding="utf-8") as file:
            file.write("{}\n")
    except FileExistsError:
        pass
    launch = server_launch()
    for adapter in (codex, claude):
        adapter.preflight(launch)
    for adapter in (codex, claude):
        adapter.setup(launch)
    check_agents(timeout=20)


def initialize(url: str, *, worker: bool = False) -> None:
    current = profile(url)
    codes = codes_for(current)
    with closing(Store.open(database_path())) as store:
        if current and store.get_meta(TRACK_KEY) != "1":
            raise Problem("Shared change tracking is missing. Restore the complete home.")
        if not current and (store.get_meta(TRACK_KEY) or connected.local_memories(store)):
            raise Problem("Use an empty home. Resolve existing local memories separately before connecting.")

        write_text_atomic(data_home() / "headless.profile", "1\n")
        try:
            setup_agents()
        except Exception:
            if not worker or codes:
                raise
            # Existing identities and tracking are independent of the CLI files.
            print("Agent setup needs repair. Continuing sync. Check headless ready.", file=sys.stderr)
        for name, code in codes.items():
            try:
                connected.connect(store, url, name, code, upload=False)
            except connected.ConnectError:
                raise Problem(f"Could not join {name}. Check connectivity and supply a fresh code if spent.") from None


def registration(url: str) -> connected.Connection:
    current = profile(url)
    if not current or not all(name in current.keys for name in PROGRAMS):
        raise Problem("Missing agent registration.")
    if len({current.keys[name] for name in PROGRAMS}) != len(PROGRAMS):
        raise Problem("Expected distinct registrations for Codex and Claude Code.")
    return current


def worker_lock() -> Path:
    return data_home() / "headless.lock"


def health(url: str, *, ready: bool) -> None:
    heartbeat = data_home() / "headless.until"
    if not RunLock(worker_lock()).busy() or not heartbeat.is_file() or float(heartbeat.read_text()) < time.time():
        raise Problem("The headless worker is stopped or overdue.")
    current = registration(url)
    with closing(Store.open_read_only(database_path())) as store:
        if store.get_meta(TRACK_KEY) != "1":
            raise Problem("Shared change tracking is missing.")
    if ready:
        check_agents()
        status = connected.read_status()
        if not status.get("last_success") or status.get("problem") or status.get("unresolved_rejections"):
            raise Problem("Sync needs attention.")
        for name in PROGRAMS:
            remote = connected.client_for(current, name, exact=True, timeout=3)
            try:
                if remote.hello().get("api") != API_VERSION:
                    raise Problem("Incompatible server API.")
            except connected.RemoteError:
                raise Problem(f"Cannot reach the server as {name}. Check connectivity and registration.") from None


def run(url: str, interval: int, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            registration(url)
            with closing(Store.open(database_path())) as store:
                if store.get_meta(TRACK_KEY) != "1":
                    raise Problem("Shared change tracking is missing.")
                for name in PROGRAMS:
                    report = connected.sync_now(store, agent=name)
                    if report.status != 401:  # a revoked key must not strand the other agent
                        break
            if report.problem_kind == "store":
                raise Problem("Local storage failed during sync.")
            if report.problem:
                print("Sync unavailable. Local changes stay queued.", file=sys.stderr)
            write_text_atomic(data_home() / "headless.until", str(time.time() + interval + 120))
        except Exception:
            # An exec session shares the container lifetime. Never end it for a
            # failed pass. Leave the last heartbeat to expire on repeated errors.
            print("Local sync pass failed. Retrying at the next interval.", file=sys.stderr)
        else:
            try:
                maybe_start_learner()  # applies saved consent, throttle and learner lock
            except Exception:
                print("Background worker could not start. Check learning status.", file=sys.stderr)
        stop.wait(interval)


def main(action: str, interval: int) -> int:
    try:
        if not 5 <= interval <= 300:
            raise Problem("Choose an interval between 5 and 300 seconds.")
        url = address()
        if action in ("live", "ready"):
            health(url, ready=action == "ready")
            return 0
        if sys.platform != "linux" or os.geteuid() == 0:
            raise Problem("Run headless setup as a non-root Linux user.")
        os.umask(0o077)
        with waiting_lock(worker_lock(), timeout=3):
            (data_home() / "headless.until").unlink(missing_ok=True)
            initialize(url, worker=action == "run")
            registration(url)
            if action == "run":
                stop = threading.Event()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(sig, lambda *_: stop.set())
                run(url, interval, stop)
        return 0
    except LockBusy:
        print("Another headless worker owns this home.", file=sys.stderr)
    except Problem as exc:
        print(str(exc), file=sys.stderr)
    except Exception as exc:
        # Native diagnostics can include URLs, config excerpts or response bodies.
        print(f"Headless {action} failed ({type(exc).__name__}). Check profile files and permissions.",
              file=sys.stderr)
    return 1
