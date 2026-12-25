"""One-click updates of the server itself, for a server whose image has an updater beside it (App Updates).

The updater is a separate container, the only one that can reach Docker. The server never can: it asks by
writing a small file in the ``updates`` folder of its data, and reads there what the updater did. The image says
that it has an updater with a product file; without one, everything here is off and the server is updated by hand.

What the server reads from an update gateway is only what the dashboard shows. The updater reads the release
again itself, checks its signature with the keys in the image it runs, and takes nothing from the request but the
version: a gateway that lies here can show a wrong version, never have one installed.

The data also carries a layout marker, the database schema it is in, written before a newer version upgrades it.
The updater uses it to tell whether going back to the earlier version needs the earlier data too.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import urlsplit

from .. import __version__, journal
from ..files import write_text_atomic
from ..journal import utc_now
from ..memory import MemoryInputError
from ..store import SCHEMA_VERSION

PRODUCT_FILE = Path("/etc/app-updates/product.json")
LAYOUT_FILE = "data-layout.json"
SETTINGS_FILE, REQUEST_FILE, STATUS_FILE, TOKEN_FILE = (
    "update-settings.json", "update-request.json", "update-status.json", "update-token")

CHECK_DELAY_SECONDS = 20
CHECK_SECONDS = 6 * 60 * 60
CHECK_RETRY_SECONDS = 15 * 60
FETCH_SECONDS = 15
MAX_POINTER_BYTES = 16 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_SHARED_BYTES = 64 * 1024
MAX_NOTES = 8000
MAX_MESSAGE = 1200
# The updater says it is alive every ten seconds, except while it works: a download may take half an hour.
UPDATER_QUIET_SECONDS = 90
UPDATER_WORK_SECONDS = 60 * 60
UPDATER_STEP_SECONDS = 5
# How long a request the updater has taken counts as under way before its status names it (it checks a backup first).
UPDATER_TAKING_SECONDS = 120

_VERSION = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:-rc\.([1-9]\d{0,5}))?")
_CHANNELS = ("stable", "beta")
_STATES = ("idle", "working", "installed", "failed", "rolled_back", "reverted")


class UpdateError(Exception):
    """A release that cannot be read, in words for the dashboard."""


def version_key(text: Any) -> tuple[int, int, int, int, int] | None:
    """A version as something to compare (a release candidate comes before its release), or None for anything else."""

    match = _VERSION.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    major, minor, patch, candidate = match.groups()
    return int(major), int(minor), int(patch), int(candidate is None), int(candidate or 0)


def newer(version: Any, than: Any) -> bool:
    left, right = version_key(version), version_key(than)
    return left is not None and right is not None and left > right


def write_layout(home: Path, *, opened: bool) -> None:
    """Record the layout the data is in: before this version opens and perhaps upgrades it, and again once it has.

    Before, the marker is only raised: a newer version's data is refused when the database opens, and its marker
    stays true. Once the database is open its layout is known, and a marker left too high (an older database put
    back by hand) is corrected: the updater would otherwise see no change when it has to bring back earlier data."""

    path = home / LAYOUT_FILE
    layout = read_layout(home)
    if not path.is_symlink() and (layout == SCHEMA_VERSION or layout > SCHEMA_VERSION and not opened):
        return
    write_text_atomic(path, json.dumps({"layout": SCHEMA_VERSION}) + "\n", follow_links=False)


def read_layout(home: Path) -> int:
    layout = _read_object(home / LAYOUT_FILE).get("layout")
    return layout if type(layout) is int and layout > 0 else 0


def _read_object(path: Path) -> dict[str, Any]:
    """A small JSON object from a file, or an empty one: another program writes these, so nothing is assumed."""

    try:
        with open(path, "rb") as stream:
            data = stream.read(MAX_SHARED_BYTES + 1)
        found = json.loads(data) if len(data) <= MAX_SHARED_BYTES else None
    except (OSError, ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _text(value: Any, limit: int) -> str:
    """Text another program wrote, cut to ``limit`` and safe to send on (half a surrogate pair is not)."""

    return value[:limit].encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else ""


def _origins(value: Any) -> list[str]:
    """The update gateways' addresses that may be read: https, or http on this machine itself (tests)."""

    found = []
    for item in value if isinstance(value, list) else []:
        try:
            parts = urlsplit(item)
            host = parts.hostname
            local = parts.scheme == "http" and host in ("127.0.0.1", "::1")
        except (TypeError, ValueError, AttributeError):
            continue
        if host and (parts.scheme == "https" or local) and not (parts.username or parts.query or parts.fragment
                                                                 or parts.path.strip("/")):
            found.append(f"{parts.scheme}://{parts.netloc}")
    return found[:8]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class SelfUpdate:
    """What the dashboard shows about updating this server, and the two things it can ask the updater to do."""

    def __init__(self, home: Path, product_file: Path | None = None, *, clock: Callable[[], str] = utc_now) -> None:
        self.home = home
        self.clock = clock
        self._lock = threading.Lock()
        self._checking = threading.Lock()
        self._asking = threading.Lock()
        self._offer: dict[str, Any] | None = None
        self._checked_at: str | None = None
        self._error: str | None = None
        self._asked: dict[str, Any] | None = None
        path = product_file or Path(os.environ.get("KNOWITALL2_UPDATE_PRODUCT") or PRODUCT_FILE)
        product = _read_object(path)
        self.product = product.get("product") if isinstance(product.get("product"), str) else None
        self.gateways = _origins(product.get("gateways"))
        named = product.get("updates_dir")
        folder = PurePosixPath(named if isinstance(named, str) and named else "updates")
        # The updater must look at the marker written here, or it could keep data an earlier version cannot read.
        self.enabled = (bool(self.product and self.gateways) and product.get("data_layout_file") == LAYOUT_FILE
                        and not folder.is_absolute() and ".." not in folder.parts)
        self.folder = home / folder
        if not self.enabled and path.exists():
            journal.problem("server", f"the product file {path} cannot be used, so this server cannot update itself")

    def mark_layout(self, *, opened: bool) -> None:
        """Write the layout marker; only a server with an updater, about to upgrade its data, cannot do without."""

        try:
            write_layout(self.home, opened=opened)
        except OSError as exc:
            if self.enabled and read_layout(self.home) != SCHEMA_VERSION:
                raise
            journal.problem("server", f"the data layout marker {LAYOUT_FILE} could not be written: {exc}")

    # Looking for a new version

    def _source(self) -> tuple[list[str], str]:
        """The gateways and channel an administrator chose in the settings file, or the image's own and stable."""

        path = self.folder / SETTINGS_FILE
        if not os.path.lexists(path):
            return self.gateways, "stable"
        settings = _read_object(path)
        named, channel = settings.get("origins") or [], settings.get("channel")
        origins = _origins(named)
        # The updater refuses settings it cannot follow; offering a version from elsewhere would then only fail.
        if settings.get("schema") != 1 or channel not in _CHANNELS or not isinstance(named, list) or len(origins) != len(named):
            raise UpdateError(f"{SETTINGS_FILE} in the updates folder cannot be used")
        return origins or self.gateways, channel

    def _fetch(self, address: str, limit: int) -> dict[str, Any] | None:
        """One JSON object from a gateway; None when it has none."""

        headers = {"User-Agent": f"{self.product}-update/1"}
        try:
            token = (self.folder / TOKEN_FILE).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            token = ""
        if token.isascii() and token.isprintable() and token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(urllib.request.Request(address, headers=headers), timeout=FETCH_SECONDS) as response:
                data = response.read(limit + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return None
            raise UpdateError(f"the gateway answered {exc.code}") from None
        except Exception as exc:  # a name that does not resolve, a certificate, a dropped connection
            raise UpdateError(f"the gateway did not answer ({getattr(exc, 'reason', None) or type(exc).__name__})") from None
        try:
            found = json.loads(data) if len(data) <= limit else None
        except (ValueError, RecursionError):
            found = None
        if not isinstance(found, dict):
            raise UpdateError("the gateway's answer cannot be read")
        return found

    def _latest(self, origin: str, channel: str) -> dict[str, Any] | None:
        pointer = self._fetch(f"{origin}/v1/channels/{channel}", MAX_POINTER_BYTES)
        if pointer is None:
            return None
        version = pointer.get("version")
        if version_key(version) is None or pointer.get("channel") != channel:
            raise UpdateError("the gateway's answer cannot be read")
        manifest = self._fetch(f"{origin}/v1/releases/{version}/{channel}/manifest.json", MAX_MANIFEST_BYTES)
        if manifest is None:
            raise UpdateError(f"the gateway does not have version {version} yet")
        expected = (self.product, channel, version, pointer.get("sequence"))
        if tuple(manifest.get(key) for key in ("product", "channel", "version", "sequence")) != expected:
            raise UpdateError("the gateway's release does not match its channel")
        return {"version": version, "channel": channel,
                "notes": _text(manifest.get("notes"), MAX_NOTES), "released": _text(manifest.get("released"), 40) or None}

    def check(self) -> None:
        """Ask the gateways, in order, what the newest release is."""

        if not self.enabled:
            return
        with self._checking:
            offer, error, answered = None, None, False
            try:
                origins, channel = self._source()
            except UpdateError as exc:
                origins, channel, error = [], "", str(exc)
            for origin in origins:
                try:
                    offer = self._latest(origin, channel)
                except UpdateError as exc:
                    error = error or f"{urlsplit(origin).hostname}: {exc}"
                    continue
                answered = True
                if offer is not None:
                    break
            with self._lock:
                self._checked_at = self.clock()
                self._error = None if answered else error
                if answered:
                    self._offer = offer

    def watch(self, stopping: threading.Event) -> None:
        """Check soon after the start and then every few hours, until the server stops."""

        wait: float = CHECK_DELAY_SECONDS
        while not stopping.wait(wait):
            try:
                self.check()
                wait = CHECK_RETRY_SECONDS if self._error else CHECK_SECONDS
            except Exception as exc:  # never let looking for an update stop the server
                journal.problem("server", f"looking for a server update failed: {type(exc).__name__}: {exc}")
                wait = CHECK_SECONDS

    # What the dashboard shows

    def _seconds_since(self, moment: Any) -> float | None:
        try:
            then = datetime.fromisoformat(str(moment).replace("Z", "+00:00"))
            now = datetime.fromisoformat(self.clock().replace("Z", "+00:00"))
            return (now - (then if then.tzinfo else then.replace(tzinfo=timezone.utc))).total_seconds()
        except ValueError:
            return None

    def view(self) -> dict[str, Any] | None:
        """This server's update state, or None when it has no updater."""

        if not self.enabled:
            return None
        status = _read_object(self.folder / STATUS_FILE)
        state = status.get("state") if status.get("state") in _STATES else "idle"
        quiet = self._seconds_since(status.get("heartbeat_at"))
        # While it works the updater only writes when a step starts, both times together. A later sign of life means
        # that it was cut off (the power, a kill), started again and left its last step as it was.
        since_step = self._seconds_since(status.get("updated_at"))
        if state == "working" and None not in (quiet, since_step) and since_step - quiet > UPDATER_STEP_SECONDS:
            state = "interrupted"
        limit = UPDATER_WORK_SECONDS if state == "working" else UPDATER_QUIET_SECONDS
        running = quiet is not None and quiet <= limit
        try:
            requested = (self.folder / REQUEST_FILE).is_file()
        except OSError:
            requested = False
        asked = self._asked
        if asked and status.get("request_id") != asked["id"]:
            since = self._seconds_since(asked["requested_at"])
            requested = requested or since is not None and since <= UPDATER_TAKING_SECONDS
        point = status.get("rollback") if isinstance(status.get("rollback"), dict) else {}
        back = point.get("version") if version_key(point.get("version")) and point.get("version") != __version__ else None
        with self._lock:
            offer, checked_at, error = self._offer, self._checked_at, self._error
        last = None
        if state not in ("idle", "working"):
            at = status.get("updated_at")
            last = {"state": state, "message": _text(status.get("message"), MAX_MESSAGE),
                    "version": status.get("version") if version_key(status.get("version")) else None,
                    "from": status.get("from") if version_key(status.get("from")) else None,
                    "at": at if self._seconds_since(at) is not None else None}
        return {
            "version": __version__,
            "available": offer if offer and newer(offer["version"], __version__) else None,
            "checked_at": checked_at, "check_failed": error,
            "updater": running,
            "requested": requested,
            "working": {"step": _text(status.get("step"), 40), "message": _text(status.get("message"), MAX_MESSAGE)}
            if state == "working" and running else None,
            "last": last,
            "back": {"version": back, "restores_data": point.get("layout") != read_layout(self.home)} if back else None,
        }

    # Asking the updater

    def request(self, action: str, version: Any, *, by: str) -> dict[str, Any]:
        """Ask the updater to install the offered version, or to go back to the one it keeps."""

        with self._asking:  # one request at a time, from however many open pages
            return self._request(action, version, by=by)

    def _request(self, action: str, version: Any, *, by: str) -> dict[str, Any]:
        shown = self.view()
        if shown is None:
            raise MemoryInputError("This server has no updater, so it is updated by hand.")
        if shown["working"] or shown["requested"]:
            raise MemoryInputError("An update of this server is already under way.")
        if not shown["updater"]:
            raise MemoryInputError("This server's updater is not running, so nothing can be updated from here.")
        if action == "install":
            if not shown["available"] or shown["available"]["version"] != version:
                raise MemoryInputError("That version is not on offer any more. Check again.")
            channel = shown["available"]["channel"]
        elif action == "rollback":
            if not shown["back"] or shown["back"]["version"] != version:
                raise MemoryInputError("There is no such version to go back to.")
            channel = ""
        else:
            raise MemoryInputError("Ask to install a version or to go back to one.")
        request = {"id": secrets.token_hex(8), "action": action, "version": version, "channel": channel,
                   "requested_by": by[:100], "requested_at": self.clock()}
        try:
            write_text_atomic(self.folder / REQUEST_FILE, json.dumps(request, indent=2) + "\n", follow_links=False)
        except OSError as exc:
            raise MemoryInputError(f"The request could not be written: {exc.strerror or exc}") from None
        self._asked = request
        return request
