"""The KnowItAll2 app: a local web page that shows what KnowItAll2 knows and does.

``knowitall2 app`` starts a private local server for this user at
http://127.0.0.1:4190/ and opens it in a browser tab. The server keeps
running when the tab closes, so the page can be bookmarked; the Start menu's
background entry starts it when the user signs in. Opening the app again
while it runs opens another tab on the same server, and a newer version of
KnowItAll2 replaces a server an older one started.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import __version__, journal
from ..files import write_text_atomic
from ..paths import data_home
from ..remote import direct_opener
from .server import KEY_HEADER, AppServer
from .window import open_window

INSTANCE_FILE = "app-window.json"
# The app's address stays the same, so a bookmark keeps working; the server's own port is 4191.
DEFAULT_PORT = 4190
REPLACE_WAIT_SECONDS = 10


def run(*, show_window: bool = True, port: int | None = None, background: bool = False) -> int:
    """Open the app, starting its server here if none runs; returns when this process's server stops.

    ``background`` starts the server without opening a tab (at sign-in).
    """

    existing = running_instance()
    if existing is not None and existing.get("version") != __version__:
        _replace(existing)
        existing = None
    if existing is not None:
        url = _window_url(existing["port"], existing["key"])
        if background:
            return 0
        if show_window and open_window(url):
            _finish_shortcut()
        elif sys.stdout is not None:
            print(f"KnowItAll2 is already open at {url}")
        return 0
    try:
        server = _start_server(port)
    except OSError as exc:
        journal.problem("app", f"could not start the app's server: {exc}")
        if sys.stdout is not None:
            print(f"knowitall2: could not start the app: {exc}", file=sys.stderr)
        return 1
    url = _window_url(server.port, server.key)
    instance = instance_path()
    try:
        write_text_atomic(instance, json.dumps({"pid": os.getpid(), "port": server.port, "key": server.key,
                                                "version": __version__}) + "\n")
        if os.name != "nt":
            instance.chmod(0o600)
    except OSError as exc:
        journal.problem("app", f"could not record the running app: {exc}")
    opened = show_window and not background and open_window(url)
    if opened or background:
        threading.Thread(target=_finish_shortcut, daemon=True, name="knowitall2-shortcut").start()
    if sys.stdout is not None:
        where = "in your browser" if opened else f"at {url}"
        print(f"KnowItAll2 is open {where}\nBookmark http://127.0.0.1:{server.port}/ to come back to it; "
              "it keeps running in the background.", flush=True)
    try:
        server.serve()
    except KeyboardInterrupt:
        pass
    finally:
        _forget_instance(server.port)
        from .api import stop_workers

        stop_workers()   # a count of waiting chats still running ends with the server
    return 0


def _start_server(port: int | None) -> AppServer:
    """The app's server at its usual address; on another free port when something else holds that one."""

    key = secrets.token_urlsafe(24)
    if port:
        return AppServer(key, port=port)
    try:
        return AppServer(key, port=DEFAULT_PORT)
    except OSError as exc:
        journal.problem("app", f"port {DEFAULT_PORT} is taken by another program ({exc}); the app runs on another "
                               "port until it is free, so a bookmark to it will not work meanwhile")
        return AppServer(key, port=0)


def _replace(existing: dict) -> None:
    """Ask a server an older (or newer) KnowItAll2 started to stop, and wait until its port is free."""

    request = urllib.request.Request(
        f"http://127.0.0.1:{existing['port']}/api/stop", data=b"{}", method="POST",
        headers={KEY_HEADER: existing["key"], "Content-Type": "application/json"},
    )
    try:
        with direct_opener().open(request, timeout=3):
            pass
    except (OSError, urllib.error.URLError):
        return   # an older server without /api/stop; it is found again below and opened as it is
    deadline = time.monotonic() + REPLACE_WAIT_SECONDS
    while time.monotonic() < deadline and running_instance() is not None:
        time.sleep(0.2)
    journal.record_standalone("settings", f"Restarted the app's server for version {__version__}",
                              outcome="restarted", agent="app")


def ensure_running() -> str | None:
    """After setup or an update: the app's server runs in the background, at this version.

    So the bookmark works at once, without opening the app first or signing
    out and in. A running server of another version is replaced; when none
    runs, one starts if the user has the sign-in entry (it was not removed).
    """

    from ..update import FINISHING_ENV
    from .shortcut import launcher_path, load_state

    existing = running_instance()
    if existing is not None and existing.get("version") == __version__:
        return None
    if existing is None and load_state().get("startup") != "created":
        return None
    if existing is not None:
        _replace(existing)
    launcher = launcher_path()
    if not launcher.is_file():
        return None
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    command = [str(windowless if windowless.is_file() else python), str(launcher), "--background"]
    environment = os.environ.copy()
    # The new server outlives the update and must observe future update locks.
    environment.pop(FINISHING_ENV, None)
    options: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                     "close_fds": True, "cwd": str(data_home()), "env": environment}
    if sys.platform == "win32":
        options["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                    | subprocess.CREATE_NO_WINDOW)
    else:
        options["start_new_session"] = True
    subprocess.Popen(command, **options)
    if existing is not None:
        return "restarted the app's server for this version, so its bookmark shows the new version"
    return f"started the app in the background: open http://127.0.0.1:{DEFAULT_PORT}/ in your browser and bookmark it"


def _finish_shortcut() -> None:
    """Add the app to the Start menu if setup could only put it on the desktop.

    Opened from the desktop, the app runs outside any app package, so the
    Start menu shortcut it writes is real. It never slows the window.
    """

    from .shortcut import install

    try:
        changes = install(from_app=True)
    except Exception as exc:
        journal.problem("app", f"could not add KnowItAll2 to the Start menu: {exc}")
        return
    for change in changes:
        journal.record_standalone("settings", change[0].upper() + change[1:], outcome="shortcut", agent="app")


def instance_path() -> Path:
    return data_home() / INSTANCE_FILE


def running_instance() -> dict | None:
    """The app server that is already running for this user, if it answers, with its version."""

    try:
        details = json.loads(instance_path().read_text(encoding="utf-8"))
        port, key = int(details["port"]), str(details["key"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping", headers={KEY_HEADER: key})
    try:
        # Never through a system proxy, which would answer for this computer and see the app's key.
        with direct_opener().open(request, timeout=2) as response:
            answer = json.loads(response.read())
            if answer.get("ok"):
                return {"port": port, "key": key, "version": answer.get("version")}
    except (OSError, ValueError, urllib.error.URLError):
        pass
    return None


def _window_url(port: int, key: str) -> str:
    # The page needs no key: the plain address is the one to bookmark.
    return f"http://127.0.0.1:{port}/"


def _forget_instance(port: int) -> None:
    try:
        if json.loads(instance_path().read_text(encoding="utf-8")).get("port") == port:
            instance_path().unlink()
    except (OSError, ValueError):
        pass
