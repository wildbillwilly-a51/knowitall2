"""One-click updates of the server itself, for a server whose image has an updater beside it (App Updates).

The updater is a separate container, the only one that can reach Docker. The server never can: it asks by
writing a small file in the ``updates`` folder of its data, and reads there what the updater did. The image says
that it has an updater with a product file; without one, everything here is off and the server is updated by hand.

What the server reads from an update gateway is only what the dashboard shows. The updater reads the release
again itself, checks its signature with the keys in the image it runs, and takes nothing from the request but the
version: a gateway that lies here can show a wrong version, never have one installed.

Where updates come from is the administrator's choice, on the dashboard: an update gateway, with a key if it asks
for one, or a public GitHub repository, which never sees the key.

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
MAX_KEY = 2048
MAX_ADDRESSES = 8
# Where a public GitHub repository keeps its channels and manifests (App Updates, release/github.go).
GITHUB_FILES = "https://raw.githubusercontent.com"
GITHUB_BRANCH = "app-updates"
# The updater says it is alive every ten seconds, except while it works: a download may take half an hour.
UPDATER_QUIET_SECONDS = 90
UPDATER_WORK_SECONDS = 60 * 60
UPDATER_STEP_SECONDS = 5
# How long a request the updater has taken counts as under way before its status names it (it checks a backup first).
UPDATER_TAKING_SECONDS = 120

_VERSION = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:-rc\.([1-9]\d{0,5}))?")
_CHANNELS = ("stable", "beta")
_HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?")
_GITHUB_PATH = re.compile(r"/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<repository>[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")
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


def _origin(value: Any) -> str | None:
    """An address updates may come from, written the one way the updater does, or None.

    A gateway is https and a host, or http on this machine itself (tests). A GitHub repository is its address."""

    try:
        parts = urlsplit(value.strip())
        host, port = parts.hostname, parts.port
        local = parts.scheme == "http" and host in ("127.0.0.1", "::1")
    except (TypeError, ValueError, AttributeError):
        return None
    if (not host or not (parts.scheme == "https" or local) or "@" in parts.netloc or parts.query or parts.fragment
            or not _HOST.fullmatch(parts.netloc) or re.search(r"[\s,]", value.strip())):
        return None
    if host in ("github.com", "www.github.com"):
        path = _GITHUB_PATH.fullmatch(parts.path)
        if path is None or port is not None or not path["repository"].strip("."):
            return None
        return f"https://github.com/{path['owner']}/{path['repository']}".lower()
    return None if parts.path.strip("/") else f"{parts.scheme}://{parts.netloc.lower()}"


def _origins(value: Any) -> list[str]:
    """The addresses in a list that updates may come from, each once."""

    found = [origin for item in (value if isinstance(value, list) else []) if (origin := _origin(item))]
    return list(dict.fromkeys(found))[:MAX_ADDRESSES]


def _on_github(origin: str) -> bool:
    return origin.startswith("https://github.com/")


def _channel_address(origin: str, channel: str) -> str:
    if _on_github(origin):
        return f"{GITHUB_FILES}{urlsplit(origin).path}/{GITHUB_BRANCH}/updates/channels/{channel}.json"
    return f"{origin}/v1/channels/{channel}"


def _manifest_address(origin: str, version: str, channel: str) -> str:
    if _on_github(origin):
        return f"{GITHUB_FILES}{urlsplit(origin).path}/{GITHUB_BRANCH}/updates/releases/{version}/{channel}/manifest.json"
    return f"{origin}/v1/releases/{version}/{channel}/manifest.json"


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
        self._source_changes = 0
        path = product_file or Path(os.environ.get("KNOWITALL2_UPDATE_PRODUCT") or PRODUCT_FILE)
        product = _read_object(path)
        self.product = product.get("product") if isinstance(product.get("product"), str) else None
        self.gateways = _origins(product.get("gateways"))
        named = product.get("updates_dir")
        folder = PurePosixPath(named if isinstance(named, str) and named else "updates")
        # The updater must look at the marker written here, or it could keep data an earlier version cannot read.
        # An image may name no address of its own: then nothing is looked for until someone chooses one.
        own = product.get("gateways", [])
        usable = isinstance(own, list) and all(map(_origin, own))
        self.enabled = (bool(self.product and usable) and product.get("data_layout_file") == LAYOUT_FILE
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

    def _key(self) -> str:
        """The key for a gateway that asks for one, or ""."""

        try:
            key = (self.folder / TOKEN_FILE).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return ""
        return key if key.isascii() and key.isprintable() else ""

    def _source_and_key(self) -> tuple[list[str], str, str]:
        """The addresses, the channel and the key that belongs to them.

        The files change one at a time, the key last: with the same addresses before and after it, the key is theirs."""

        for _ in range(5):
            source, key = self._source(), self._key()
            if self._source() == source:
                return *source, key
        raise UpdateError("the address is being changed; check again")

    def _fetch(self, origin: str, address: str, limit: int, key: str) -> dict[str, Any] | None:
        """One JSON object from a gateway or GitHub, which never gets the key; None when it has none."""

        headers = {"User-Agent": f"{self.product}-update/1"}
        key = "" if _on_github(origin) else key
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(urllib.request.Request(address, headers=headers), timeout=FETCH_SECONDS) as response:
                data = response.read(limit + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return None
            if exc.code in (401, 403) and not _on_github(origin):
                raise UpdateError("it did not accept the key" if key else "it asks for a key") from None
            raise UpdateError(f"it answered {exc.code}") from None
        except Exception as exc:  # a name that does not resolve, a certificate, a dropped connection
            raise UpdateError(f"it did not answer ({getattr(exc, 'reason', None) or type(exc).__name__})") from None
        try:
            found = json.loads(data) if len(data) <= limit else None
        except (ValueError, RecursionError):
            found = None
        if not isinstance(found, dict):
            raise UpdateError("its answer cannot be read")
        return found

    def _latest(self, origin: str, channel: str, key: str) -> dict[str, Any] | None:
        pointer = self._fetch(origin, _channel_address(origin, channel), MAX_POINTER_BYTES, key)
        if pointer is None:
            return None
        version = pointer.get("version")
        if version_key(version) is None or pointer.get("channel") != channel:
            raise UpdateError("its answer cannot be read")
        manifest = self._fetch(origin, _manifest_address(origin, version, channel), MAX_MANIFEST_BYTES, key)
        if manifest is None:
            raise UpdateError(f"it does not have version {version} yet")
        expected = (self.product, channel, version, pointer.get("sequence"))
        if tuple(manifest.get(name) for name in ("product", "channel", "version", "sequence")) != expected:
            raise UpdateError("its release does not match its channel")
        return {"version": version, "channel": channel,
                "notes": _text(manifest.get("notes"), MAX_NOTES), "released": _text(manifest.get("released"), 40) or None}

    def check(self) -> None:
        """Ask the gateways, in order, what the newest release is."""

        if not self.enabled:
            return
        with self._checking:
            offer, error, answered = None, None, False
            with self._lock:
                changes = self._source_changes
            try:
                # Read once: a key entered while this check runs is for the new address, not for the ones asked here.
                origins, channel, key = self._source_and_key()
            except UpdateError as exc:
                origins, channel, key, error = [], "", "", str(exc)
            for origin in origins:
                try:
                    offer = self._latest(origin, channel, key)
                except UpdateError as exc:
                    error = error or f"{urlsplit(origin).netloc}: {exc}"
                    continue
                answered = True
                if offer is not None:
                    break
            with self._lock:
                if changes != self._source_changes:
                    return  # this is the answer of the address before; a check of the new one follows
                if not origins and error is None:
                    self._checked_at = self._error = self._offer = None
                    return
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
            "source": self._source_view(),
            "updater": running,
            "requested": requested,
            "working": {"step": _text(status.get("step"), 40), "message": _text(status.get("message"), MAX_MESSAGE)}
            if state == "working" and running else None,
            "last": last,
            "back": {"version": back, "restores_data": point.get("layout") != read_layout(self.home)} if back else None,
        }

    # Choosing where updates come from

    def _source_view(self) -> dict[str, Any]:
        """The addresses in use, whether the administrator chose them, and whether a key is kept (never the key)."""

        try:
            origins, _ = self._source()
        except UpdateError:
            origins = []
        chosen = bool(_read_object(self.folder / SETTINGS_FILE).get("origins"))
        return {"addresses": origins, "chosen": chosen, "own": self.gateways, "key": bool(self._key())}

    def choose_source(self, addresses: Any, key: Any = None) -> None:
        """Take updates from these addresses (none: the image's own) from now on.

        ``key`` is for a gateway that asks for one: None keeps the one there is while the addresses stay the same,
        and "" forgets it. A key is never carried over to another address."""

        if not self.enabled:
            raise MemoryInputError("This server has no updater, so it is updated by hand.")
        named = [part for part in re.split(r"[\s,]+", addresses) if part] if isinstance(addresses, str) else None
        if named is None or not (key is None or isinstance(key, str)):
            raise MemoryInputError("Give an address, and a key only as text.")
        if len(named) > MAX_ADDRESSES:
            raise MemoryInputError(f"At most {MAX_ADDRESSES} addresses.")
        for item in named:
            if _origin(item) is None:
                raise MemoryInputError(f"{item[:200]} cannot be used. Give an update server, like https://updates.example.com, "
                                       "or a GitHub repository, like https://github.com/owner/repository.")
        origins = _origins(named)
        key = key.strip() if key is not None else None
        if key and (len(key) > MAX_KEY or not key.isascii() or not key.isprintable() or " " in key):
            raise MemoryInputError("That is not a key: it is one line of letters, digits and signs.")
        if key and origins and all(map(_on_github, origins)):
            raise MemoryInputError("GitHub takes no key. Leave it empty.")
        with self._asking:
            shown = self.view()
            if shown["working"] or shown["requested"]:
                raise MemoryInputError("An update of this server is under way. Change this when it is done.")
            settings = _read_object(self.folder / SETTINGS_FILE)
            channel = settings.get("channel") if settings.get("channel") in _CHANNELS else "stable"
            before = self._source_view()
            if key is None and (before["addresses"] != (origins or self.gateways)):
                key = ""
            try:
                # The old key goes first and the new one comes last: no moment pairs a key with another address.
                if key is not None:
                    (self.folder / TOKEN_FILE).unlink(missing_ok=True)
                if origins or channel != "stable":
                    write_text_atomic(self.folder / SETTINGS_FILE, json.dumps(
                        {"schema": 1, "channel": channel, "origins": origins}, indent=2) + "\n", follow_links=False)
                else:
                    (self.folder / SETTINGS_FILE).unlink(missing_ok=True)
                if key:
                    write_text_atomic(self.folder / TOKEN_FILE, key + "\n", follow_links=False)
            except OSError as exc:
                raise MemoryInputError(f"The address could not be saved: {exc.strerror or exc}") from None
            with self._lock:
                self._source_changes += 1
                self._offer = self._checked_at = self._error = None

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
