"""Linked sources: outside systems KnowItAll2 reads on a schedule, without a model (docs/sources-design.md).

The owner's decision (2026-12-13): a user asks an agent to link any system that knows the infrastructure. The
agent has KnowItAll2 look at it (``probe`` and ``discover``), writes a plan (for any HTTP API, a recipe: which
requests to make and how their answers become records), tests it, and links it. From then on KnowItAll2 polls it
on its own and keeps what changed as knowledge. A plan is data, never code: connectors perform only reads, and
check every plan against what they can read. No development is needed to link a new kind of system.

Links live on the computer that polls them (``sources/links.json`` in the data home). A credential is typed by the
user into its own file beside it, or read at each use from the user's password manager or an environment variable
(``knowitall2 source credential``, see ``credentials``); agents never see it, and it never
enters the memory. Each read runs in its own process with a deadline, and a poll that does not finish changes
nothing. What a source reports is stored in the synced ``observations`` table, so every computer and the
server's dashboard show it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as _secrets
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from ..paths import data_home
from ..secrets import redact
from ..store import Store, scrub
from . import credentials
from .http import SourceError, auth_spec, certificate_fingerprint, echoed, secret_parts

FOLDER = "sources"
LINKS_FILE = "links.json"
STATUS_FILE = "status.json"
LOCK_FILE = "poll.lock"
LINKS_LOCK = "links.lock"
# An agent's tool call is stopped after 120 seconds (front.WORKER_TIMEOUT_SECONDS): probe and test end before
# that, and a tool's link runs its first poll in the background.
PROBE_SECONDS, TEST_SECONDS = 60, 90
MIN_INTERVAL, MAX_INTERVAL, DEFAULT_INTERVAL = 5, 24 * 60, 30
SNAPSHOT_CHARACTERS = 15_500   # a snapshot without its history; with it, below sync's 20,000-character limit
STORED_CHARACTERS = 19_500
HISTORY_KEPT = 12
HISTORY_LINE = 240
MAX_FIELD = 300
_ADDRESS_VALUE = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}|(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?"
                            r"|[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}(?:/\d{1,3})?")
# Kinds of known systems a device may be matched to: a service shares its host's address.
MATCH_KINDS = ("server", "device")
# Kinds of records that may be matched to them: a network or a project is never a server.
MATCHED_RECORDS = ("device", "server")


def _connectors() -> dict[str, Any]:
    from . import librenms, recipe

    return {found.type: found for found in (librenms.CONNECTOR, recipe.CONNECTOR)}


def connector(kind: str) -> Any:
    found = _connectors().get(kind)
    if found is None:
        raise SourceError(f"Unknown kind of source {kind!r}. Known: {', '.join(sorted(_connectors()))} (http "
                          "reads any HTTP API with a recipe).")
    return found


def folder() -> Path:
    return data_home() / FOLDER


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def label(item: dict[str, Any]) -> str:
    """What the Inventory calls a source: a recipe's label, the connector's name, or the link's name."""

    plan = item.get("plan") or {}
    return plan.get("label") or (connector(item["type"]).label if item["type"] != "http" else item["name"])


# --- links and credentials (this computer's own files) ---


def links() -> list[dict[str, Any]]:
    try:
        found = json.loads((folder() / LINKS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in found.get("links", []) if isinstance(item, dict)] if isinstance(found, dict) else []


def _save_links(items: list[dict[str, Any]]) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    path = folder() / LINKS_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"links": items}, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def link(link_id: str) -> dict[str, Any]:
    found = next((item for item in links() if item.get("id") == link_id), None)
    if found is None:
        raise SourceError(f"No linked source {link_id!r}. `knowitall2 source list` shows them.")
    return found


def _update(link_id: str, *, when: Any = None, before: Any = None, after: Any = None,
            **changes: Any) -> dict[str, Any]:
    """Change one link, under the links lock; with ``when``, only if ``when(link)`` still holds. ``before(link)``
    runs under the lock before the change (it may refuse it by raising), ``after(link)`` once it is saved."""

    with _links_lock() as lock:
        if not lock.held:
            raise SourceError("The list of links is busy; try again.")
        items = links()
        for item in items:
            if item.get("id") == link_id:
                if when is not None and not when(item):
                    return item
                if before is not None:
                    before(item)
                item.update(changes)
                _save_links(items)
                if after is not None:
                    after(item)
                return item
    raise SourceError(f"No linked source {link_id!r}.")


def _secret_path(link_id: str) -> Path:
    return folder() / f"{link_id}.secret"


def set_credential(link_id: str, secret: str) -> None:
    """Keep a typed credential in its own file, readable by this user only; never in the memory."""

    link(link_id)
    if not secret.strip():
        raise SourceError("The credential is empty.")
    if any(character in secret.strip() for character in "\r\n\0"):
        raise SourceError("The credential must be one line.")
    folder().mkdir(parents=True, exist_ok=True)
    path = _secret_path(link_id)

    def write(_: dict[str, Any]) -> None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secret.strip())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    # Written under the same lock as the change, so a source set at the same time cannot be undone by it.
    _update(link_id, before=write, credential={"from": "typed"}, credential_set=_now())


def set_credential_source(link_id: str, source: dict[str, Any], *, check: bool = False) -> dict[str, Any]:
    """Read the credential at each use from a command (the user's password manager) or an environment variable,
    instead of a typed copy. Only the command line calls this, never an agent's tool. With ``check``, a command is
    tried first, and nothing changes if it fails. The new source is recorded before the typed copy is deleted
    (under the same lock), and a link never falls back to a typed copy once it names another source."""

    item = link(link_id)
    found = credentials.checked(source)
    if check and found["from"] == "command":
        credentials.resolve({**item, "credential": found}, typed=None, cwd=folder(), check=True)
    failed: list[str] = []

    def drop_typed(_: dict[str, Any]) -> None:
        try:
            _secret_path(link_id).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(str(_secret_path(link_id)))

    item = _update(link_id, after=drop_typed, credential=found, credential_set=_now())
    if failed:
        raise SourceError(f"The credential is now {credentials.describe(item)}, but the typed copy in {failed[0]} "
                          "could not be deleted; delete it yourself.")
    return item


def check_credential(link_id: str) -> str:
    """Get the credential now, as a poll would, showing a command's own (redacted) error output; never the
    value. It runs in this terminal: the app's environment may differ (an environment variable especially)."""

    item = link(link_id)
    if not connector(item["type"]).needs_credential(item):
        return "this link does not sign in"
    _credential(item, check=True)
    return credentials.describe(item)


def _typed(item: dict[str, Any]) -> str:
    try:
        return _secret_path(item["id"]).read_text(encoding="utf-8").strip()
    except OSError:
        raise SourceError(f"No credential is set for {item['id']}. Ask the user to run "
                          f"`knowitall2 source credential {item['id']}` in a terminal.") from None


def _credential(item: dict[str, Any], *, seconds: float = credentials.COMMAND_SECONDS, check: bool = False) -> str:
    if not connector(item["type"]).needs_credential(item):
        return ""
    return credentials.resolve(item, typed=lambda: _typed(item), cwd=folder(), seconds=seconds, check=check)


def _has_credential(item: dict[str, Any]) -> None:
    """A credential is set (checked without reading it, which may run a command)."""

    if connector(item["type"]).needs_credential(item) and credentials.spec(item) is None:
        raise SourceError(f"No credential is set for {item['id']}. Ask the user to run "
                          f"`knowitall2 source credential {item['id']}` in a terminal.")


def add(kind: str, url: str, name: str = "", auth: Any = None, *, agent: bool = False) -> dict[str, Any]:
    """Register a source to link, and read its certificate: a self-signed one is pinned as it is now. Adding the
    same address again changes how it signs in (``auth``), for a web API; once a credential is set, only the user
    may change that (``agent`` calls cannot), so a credential is never sent in a way the user did not set up."""

    found = connector(kind)
    url = url.strip().rstrip("/")
    checked = auth_spec(auth) if kind == "http" else None
    for item in links():
        if item["type"] == kind and item["url"].casefold() == url.casefold():
            if checked is not None and auth is not None and checked != item.get("auth"):
                def refuse(current: dict[str, Any]) -> None:
                    # Checked under the lock that changes it: a credential set meanwhile is seen.
                    if agent and credentials.spec(current) is not None:
                        raise SourceError(f"{current['id']} already has a credential, so how it signs in is changed "
                                          f"only by the user: `knowitall2 source add {kind} {current['url']} --auth "
                                          "...` in a terminal.")

                return _update(item["id"], before=refuse, auth=checked)
            return item
    fingerprint, trusted = certificate_fingerprint(url)
    item = {
        "id": "src-" + _secrets.token_hex(4), "type": kind,
        "name": name.strip() or f"{found.label} at {_host(url)}",
        "url": url, "fingerprint": "" if trusted else fingerprint, "certificate": fingerprint,
        "plan": None, "added_at": _now(), "linked_at": None, "credential_set": None,
    }
    if checked is not None:
        item["auth"] = checked
    with _links_lock() as lock:
        if not lock.held:
            raise SourceError("The list of links is busy; try again.")
        _save_links([*links(), item])
    return item


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", url).split("/")[0]


def remove(store: Store, link_id: str) -> int:
    """Unlink a source: its credential is deleted, and what it reported is marked gone (it stays in the history)."""

    item = link(link_id)
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("A poll is running; try again in a minute.")
        with _links_lock() as links_held:
            if not links_held.held:
                raise SourceError("The list of links is busy; try again.")
            _save_links([entry for entry in links() if entry["id"] != link_id])
        try:
            _secret_path(link_id).unlink()
        except OSError:
            pass
        now = _now()
        gone = 0
        with store.transaction():
            for observed in store.observations(origin=item["id"]):
                if not observed["gone_at"]:
                    store.set_observation_gone(observed["id"], gone_at=now)
                    gone += 1
        _write_status(link_id, None)
    return gone


# --- reading in a separate process, with a deadline ---


def run_in_worker(item: dict[str, Any], operation: str, seconds: float, **extra: Any) -> Any:
    """One read of a source in its own process: whatever happens inside, it ends by the deadline."""

    started = time.monotonic()
    given = _credential(item, seconds=min(credentials.COMMAND_SECONDS, seconds / 2))
    seconds -= time.monotonic() - started   # getting the credential counts against the deadline
    request = {"item": item, "secret": given, "operation": operation, **extra}
    package = str(Path(__file__).resolve().parents[2])
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from knowitall2.sources.worker import main; raise SystemExit(main())")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, package], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
    except OSError as exc:
        raise SourceError(f"Could not start the reader: {exc.__class__.__name__}.") from None
    try:
        output, _ = process.communicate(json.dumps(request).encode("utf-8"), timeout=seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        minutes = seconds / 60
        raise SourceError(f"Reading {item['name']} took longer than "
                          f"{f'{minutes:g} minutes' if minutes >= 1 else f'{seconds:g} seconds'}, so it was "
                          "stopped and nothing was changed.") from None
    try:
        answer = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SourceError("The reader stopped without an answer.") from None
    if not answer.get("ok"):
        raise SourceError(_safe(str(answer.get("error") or "the source could not be read"), given))
    result = answer.get("result")
    if given and echoed(json.dumps(result, ensure_ascii=False), secret_parts(given, (item.get("auth") or {}).get(
            "type", "header"))):
        raise SourceError("The source's answer repeated the credential, so it was not used. Check what the "
                          "recipe reads.")
    return result


def _safe(message: str, secret: str = "") -> str:
    """A message fit to show and keep: never the credential, and redacted like anything a source says."""

    # The whole credential, and the password alone of a user:password (over-redacting a token is harmless).
    for part in secret_parts(secret, "basic"):
        message = message.replace(part, "[credential]")
    return _clean(message)


# --- scanning, testing and linking ---


def discover(store: Store, link_id: str) -> dict[str, Any]:
    """What the source offers to collect: for a connector in code, a scan with samples and a suggested plan; for a
    web API, how to write a recipe."""

    item = link(link_id)
    found_connector = connector(item["type"])
    reads = getattr(found_connector, "reads_to_discover", True)
    # A scan that reads the source runs in the worker, like every read: a deadline, and the same checks.
    found = _clean(run_in_worker(item, "discover", PROBE_SECONDS)) if reads else found_connector.discover(None)
    try:
        found["suggested_plan"] = found_connector.suggested_plan()
    except SourceError:
        pass
    found["link"] = {"id": item["id"], "name": item["name"], "type": item["type"], "url": item["url"],
                     "auth": item.get("auth")}
    _update(link_id, discovered_at=_now())
    return found


def probe(link_id: str, path: str, *, params: dict[str, Any] | None = None, form: str = "json",
          show: list[str] | None = None, items: str = "$") -> dict[str, Any]:
    """One GET of a web API, as structure and types, for writing a recipe. Nothing is stored."""

    item = link(link_id)
    if item["type"] != "http":
        raise SourceError("probe is for web API links (type http); use discover for this one.")
    return _clean(run_in_worker(item, "probe", PROBE_SECONDS, arguments={
        "path": path, "params": {str(key): str(value) for key, value in (params or {}).items()}, "format": form,
        "show": [str(value) for value in (show or [])], "items": items}))


def _checked(item: dict[str, Any], plan: Any) -> dict[str, Any]:
    checked = connector(item["type"]).check_plan(plan)
    interval = plan.get("interval_minutes", DEFAULT_INTERVAL) if isinstance(plan, dict) else DEFAULT_INTERVAL
    if isinstance(interval, bool) or not isinstance(interval, int) or not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise SourceError(f"interval_minutes must be a whole number from {MIN_INTERVAL} to {MAX_INTERVAL}.")
    checked["interval_minutes"] = interval
    return checked


def test(link_id: str, plan: Any) -> dict[str, Any]:
    """Run a recipe on a few items without storing anything: counts, sample records, and values that never fill."""

    item = link(link_id)
    found = connector(item["type"])
    if not hasattr(found, "test"):
        raise SourceError("test is for web API links (type http).")
    checked = _checked(item, plan)
    return _clean(run_in_worker(item, "test", TEST_SECONDS, plan=checked))


def set_plan(store: Store, link_id: str, plan: Any) -> "PollReport":
    """Check a plan, poll with it once, and only when that poll succeeds make it the link's plan: a plan that
    fails leaves the link as it was."""

    item = link(link_id)
    checked = _checked(item, plan)
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("Another poll is running; try again in a minute.")
        # A plan queued before this one is replaced by it; one queued while it runs is newer, and waits.
        report = _poll(store, link(link_id), plan=checked, pending=item.get("pending_id"))
    if report.error:
        raise SourceError(f"The plan was not saved: its first poll failed: {report.error}")
    return report


def queue_plan(link_id: str, plan: Any) -> dict[str, Any]:
    """Check a plan and leave its first poll to the app's loop (an agent's tool call is stopped after two
    minutes; a first poll may take longer). The plan becomes the link's plan only if that poll succeeds."""

    item = link(link_id)
    checked = _checked(item, plan)
    _has_credential(item)
    return _update(link_id, pending_plan=checked, pending_id=_secrets.token_hex(6), pending_at=_now(),
                   pending_error=None)


def request_poll(link_id: str) -> dict[str, Any]:
    """Ask the app's loop to poll a source at its next check, whatever its interval."""

    item = link(link_id)
    if not item.get("plan") and not item.get("pending_plan"):
        raise SourceError(f"{link_id} has no plan yet; link it first.")
    return _update(link_id, poll_requested=_now())


# --- polling ---


@dataclass
class PollReport:
    link: str
    devices: int = 0
    added: int = 0
    changed: int = 0
    gone: int = 0
    matched: int = 0
    unmatched: list = field(default_factory=list)
    kinds: dict = field(default_factory=dict)
    error: str | None = None

    def describe(self) -> str:
        if self.error:
            return f"{self.link}: could not be read, and nothing was changed: {self.error}"
        kinds = ", ".join(f"{count} {kind}{'s' if count != 1 else ''}" for kind, count in sorted(self.kinds.items()))
        return (f"{self.link}: {self.devices} records" + (f" ({kinds})" if kinds else "")
                + f", {self.matched} matched to known systems; {self.added} new, {self.changed} changed, "
                  f"{self.gone} gone.")


def status() -> dict[str, Any]:
    try:
        found = json.loads((folder() / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write_status(link_id: str, value: dict[str, Any] | None) -> None:
    found = status()
    if value is None:
        found.pop(link_id, None)
    else:
        found[link_id] = value
    folder().mkdir(parents=True, exist_ok=True)
    path = folder() / STATUS_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(found, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def due(now: float | None = None) -> list[dict[str, Any]]:
    """The linked sources whose interval has passed since their last poll (a failed one waits the interval too)."""

    moment = time.time() if now is None else now
    states = status()
    found = []
    for item in links():
        if item.get("pending_plan") or (item.get("poll_requested") and item.get("plan")):
            found.append(item)
            continue
        plan = item.get("plan")
        if not plan:
            continue
        last = (states.get(item["id"]) or {}).get("at")
        try:
            then = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() if last else 0
        except ValueError:
            then = 0
        if moment - then >= int(plan.get("interval_minutes") or DEFAULT_INTERVAL) * 60:
            found.append(item)
    return found


class _FileLock:
    """A lock the operating system holds for this process and releases when it ends, however it ends: no stale
    lock is ever left behind, and no two processes can both believe they hold it."""

    def __init__(self, name: str, *, wait: float = 0.0) -> None:
        self.path = folder() / name
        self.wait = wait
        self.handle: Any = None
        self.held = False

    def __enter__(self) -> "_FileLock":
        folder().mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.wait
        while True:
            handle = open(self.path, "a+b")
            try:
                _lock(handle)
                self.handle, self.held = handle, True
                return self
            except OSError:
                handle.close()
            if time.monotonic() >= deadline:
                return self
            time.sleep(0.05)

    def __exit__(self, *exc: Any) -> None:
        if self.handle is not None:
            try:
                _unlock(self.handle)
            except OSError:
                pass
            self.handle.close()
            self.handle, self.held = None, False


def _lock(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _Lock(_FileLock):
    """One poll at a time on this computer (the app's loop and a command may both try)."""

    def __init__(self) -> None:
        super().__init__(LOCK_FILE)


def _links_lock() -> _FileLock:
    """Changes to links.json one at a time: a queued plan never overwrites a poll's update, or the reverse."""

    return _FileLock(LINKS_LOCK, wait=15.0)


def poll_due(store: Store, *, now: float | None = None) -> list[PollReport]:
    """Poll every linked source that is due; nothing when another poll is running."""

    reports = []
    with _Lock() as lock:
        if not lock.held:
            return []
        for item in due(now):
            if item.get("pending_plan"):
                reports.append(_poll(store, item, plan=item["pending_plan"], pending=item.get("pending_id")))
            else:
                reports.append(_poll(store, item))
    return reports


def poll_one(store: Store, item: dict[str, Any]) -> PollReport:
    """Poll one source now (a queued plan's first poll, if it has one)."""

    with _Lock() as lock:
        if not lock.held:
            return PollReport(item["name"], error="another poll is running; try again in a minute")
        current = link(item["id"]) if link_exists(item["id"]) else item
        return _poll(store, current, plan=current.get("pending_plan") or None, pending=current.get("pending_id"))


def _poll(store: Store, item: dict[str, Any], *, plan: dict[str, Any] | None = None,
          pending: str | None = None) -> PollReport:
    """One poll, with the lock held: read everything, store what changed, and only then (for a new ``plan``)
    make it the link's plan. A poll that fails changes nothing; a new plan that fails is dropped, and the link
    keeps its plan and its status. A queued plan is cleared only if it is still the one queued (``pending``):
    a plan queued while this one was read waits for the next poll."""

    active = plan or item["plan"]
    report = PollReport(item["name"])
    started = _now()
    same = (lambda current: current.get("pending_id") == pending) if pending else None
    try:
        seconds = connector(item["type"]).deadline_minutes(active) * 60
        records = run_in_worker({**item, "plan": active}, "collect", seconds, plan=active)
        if not link_exists(item["id"]):
            raise SourceError("it was unlinked while it was read")
        previous = (link(item["id"]).get("plan"), link(item["id"]).get("linked_at"))
        if plan is not None:
            # Saved before the records are stored, and put back if they cannot be: the records and the plan
            # never disagree (a failure to save it leaves the database untouched).
            try:
                _update(item["id"], plan=plan, linked_at=_now())
            except OSError:
                raise SourceError("the plan could not be saved, so nothing was changed") from None
        try:
            _persist(store, {**item, "plan": active}, records, report, started)
        except BaseException:
            if plan is not None:
                _update(item["id"], plan=previous[0], linked_at=previous[1])
            raise
        if plan is not None and same:
            _update(item["id"], when=same, pending_plan=None, pending_id=None, pending_at=None, pending_error=None)
    except SourceError as exc:
        report = PollReport(item["name"], error=_safe(str(exc)))
    except Exception as exc:  # a bug never stops the app; it is reported like an unreadable source
        report = PollReport(item["name"], error=f"unexpected {exc.__class__.__name__}")
    if not link_exists(item["id"]):
        return report
    if link(item["id"]).get("poll_requested"):
        _update(item["id"], poll_requested=None)
    if plan is not None and report.error:
        if same:
            _update(item["id"], when=same, pending_plan=None, pending_id=None, pending_at=None,
                    pending_error={"at": started, "message": report.describe()})
        return report
    _write_status(item["id"], {"at": started, "ok": report.error is None, "message": report.describe(),
                               "devices": report.devices, "error": report.error})
    return report


def link_exists(link_id: str) -> bool:
    return any(item.get("id") == link_id for item in links())


def observation_id(link_id: str, key: str) -> str:
    return "obs-" + hashlib.sha256(f"{link_id}:{key}".encode("utf-8")).hexdigest()[:12]


def _clean(value: Any) -> Any:
    """Every string redacted, names included; what a source says is data, and a secret in it is not kept."""

    if isinstance(value, str):
        # A value that is wholly an address is not a secret: the filter read a bare MAC as "user:password".
        return value if _ADDRESS_VALUE.fullmatch(value) else redact(value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(str(key)): _clean(item) for key, item in value.items()}
    return value


def _canonical(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _fit(data: dict[str, Any], limit: int = SNAPSHOT_CHARACTERS) -> dict[str, Any]:
    """The snapshot within ``limit`` characters as JSON: the longest tables give up their last rows first, then
    the details go, then long values are shortened. The JSON itself is never cut."""

    data = json.loads(json.dumps(data))
    data["fields"] = {key: str(value)[:MAX_FIELD] for key, value in (data.get("fields") or {}).items()}
    while len(_canonical(data)) > limit:
        tables = data.get("tables") or {}
        longest = max(tables, key=lambda name: len(tables[name]["rows"]), default=None)
        if longest is not None and tables[longest]["rows"]:
            tables[longest]["rows"].pop()
            tables[longest]["truncated"] = True
        elif data.get("tables"):
            data["tables"] = {}
        elif data.get("details"):
            data["details"] = {}
        else:
            data["fields"] = {key: value[:80] for key, value in list(data["fields"].items())[:20]}
            if len(_canonical(data)) > limit:
                data["fields"] = {}
            break
    return data


def _changes(before: dict[str, Any], after: dict[str, Any], day: str) -> list[dict[str, str]]:
    """Dated lines for the fields that changed, such as "Operating system: linux 6.8 → linux 6.11"."""

    from ..learning.assets import FIELDS

    found = []
    old, new = before.get("fields") or {}, after.get("fields") or {}
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            label = FIELDS.get(key, ("", key.replace("_", " ").capitalize()))[1]
            text = f"{label}: {old.get(key) or 'none'} → {new.get(key) or 'none'}"
            found.append({"date": day, "text": text[:HISTORY_LINE]})
    return found


def _keys(text: str, *, short: bool = True) -> set[str]:
    value = text.strip().casefold()
    if not value:
        return set()
    found = {value}
    try:
        ip_address(value)
        return found
    except ValueError:
        pass
    if short and "." in value:
        found.add(value.split(".")[0])
    return {key for key in found if len(key) >= 3}


def match(identifiers: dict[str, list[str]], systems: list[dict[str, Any]], *, site: str = "") -> str | None:
    """The known system a device is, by name first and then by address, only when exactly one fits. A record with
    a site is matched by its full names only: a short name may repeat across sites."""

    short = not site
    names = set().union(*(_keys(name, short=short) for name in identifiers.get("names", [])))
    addresses = {item.strip().casefold() for item in identifiers.get("addresses", []) if item.strip()}
    by_name, by_address = set(), set()
    for system in systems:
        if system["kind"] not in MATCH_KINDS:
            continue
        own = set().union(*(_keys(name, short=short) for name in (system["name"], *system["aliases"])))
        if names & own:
            by_name.add(system["id"])
        if addresses & {alias.casefold() for alias in system["aliases"]}:
            by_address.add(system["id"])
    if len(by_name) == 1:
        return next(iter(by_name))
    if not by_name and len(by_address) == 1:
        return next(iter(by_address))
    return None


def _persist(store: Store, item: dict[str, Any], records: list[dict[str, Any]], report: PollReport, now: str) -> None:
    """Store a complete poll: what changed is written with a dated history line, what is unchanged only marks when
    it was seen (which is not synced), and what is missing is marked gone. Called only after the whole source
    was read."""

    systems = store.systems_list()
    seen = set()
    origin = item["id"]
    source_label = label(item)
    # A known system two records would both match (the same switch name at two sites) is matched to neither.
    matches = [match(record.get("identifiers") or {}, systems, site=_clean(str(record.get("site") or "")))
               if (record.get("kind") or "device") in MATCHED_RECORDS else None for record in records]
    counts: dict[str, int] = {}
    for found in matches:
        if found:
            counts[found] = counts.get(found, 0) + 1
    with store.transaction():
        existing = {row["id"]: row for row in store.observations(origin=origin)}
        for index, record in enumerate(records):
            # LibreNMS's records keep the ids they had before recipes named sets of records.
            observation = observation_id(origin, f"{record['set']}:{record['key']}" if record.get("set")
                                         else str(record["key"]))
            if observation in seen:
                continue
            seen.add(observation)
            report.devices += 1
            kind = record.get("kind") or "device"
            report.kinds[kind] = report.kinds.get(kind, 0) + 1
            site = _clean(str(record.get("site") or ""))
            system_id = matches[index] if matches[index] and counts[matches[index]] == 1 else None
            name = _clean(str(record["name"]))[:200]
            report.matched += system_id is not None
            if system_id is None and kind in MATCHED_RECORDS:
                report.unmatched.append(name)
            snapshot = {"fields": record.get("fields") or {}, "details": record.get("details") or {},
                        "tables": record.get("tables") or {}, "source_label": source_label,
                        "origin_name": item["name"]}
            if record.get("kind"):
                snapshot["kind"] = kind
            if site:
                snapshot["site"] = site
            snapshot = _fit(_clean(snapshot))
            before = existing.get(observation)
            previous = dict(before["data"]) if before else {}
            history = list(previous.pop("history", []) or [])
            if (before and not before["gone_at"] and _canonical(previous) == _canonical(snapshot)
                    and before["system_id"] == system_id and before["name"] == scrub(name)):
                store.set_observation_seen(observation, seen_at=now)
                continue
            if before:
                history = (_changes(previous, snapshot, now[:10]) + history)[:HISTORY_KEPT]
                report.changed += 1
            else:
                report.added += 1
            stored = {**snapshot, "history": history}
            while len(_canonical(stored)) > STORED_CHARACTERS and stored["history"]:
                stored["history"] = stored["history"][:-1]
            store.put_observation(observation_id=observation, source=item["type"], origin=origin, name=name,
                                  system_id=system_id, data=_canonical(stored), changed_at=now, seen_at=now)
        for observation, row in existing.items():
            if observation not in seen and not row["gone_at"]:
                store.set_observation_gone(observation, gone_at=now)
                report.gone += 1


def describe_report(report: PollReport, *, linked: bool = False) -> str:
    line = ("Linked and polled once. " if linked and not report.error else "") + report.describe()
    if report.unmatched and not report.error:
        line += (f" Devices not matched to a known system ({len(report.unmatched)}): "
                 + ", ".join(report.unmatched[:25]) + (" …" if len(report.unmatched) > 25 else "")
                 + ". They still appear in the Inventory as monitored devices.")
    if linked and not report.error and report.devices and report.changed * 2 > report.devices:
        line += " Most records changed since the last poll: if that repeats, a value changes every poll."
    return line


def describe_links(*, full: bool = True) -> str:
    """The links and their last poll; ``full`` (on this computer) shows a credential command in full, an agent sees
    only its program's name."""

    found = links()
    if not found:
        return "No sources are linked on this computer."
    states = status()
    lines = []
    for item in found:
        state = states.get(item["id"]) or {}
        plan = item.get("plan")
        needs = connector(item["type"]).needs_credential(item) if item["type"] in _connectors() else True
        where = (f"every {plan['interval_minutes']} min; last poll {state.get('at', 'never')}: "
                 f"{state.get('message', '')}") if plan else (
            "waiting for its credential" if needs and credentials.spec(item) is None else "added, not linked yet")
        if needs and credentials.spec(item) is not None:
            where = where.rstrip(" .") + f". Credential: {credentials.describe(item, full=full)}."
        if item.get("pending_plan"):
            where += (f" A new plan waits for its first poll (queued {item.get('pending_at')}; the KnowItAll2 app "
                      "polls within a minute, or run `knowitall2 source poll` with its id).")
        elif item.get("pending_error"):
            where += (f" The last new plan was not saved: its first poll failed "
                      f"({item['pending_error'].get('at')}): {item['pending_error'].get('message')}")
        lines.append(f"- {item['id']} {item['name']} ({item['type']}, {item['url']}): {where}")
    return "\n".join(lines)


# --- what the rest of KnowItAll2 reads ---


def for_system(store: Store, system_id: str) -> list[dict[str, Any]]:
    return [row for row in store.observations() if row["system_id"] == system_id and not row["gone_at"]]


def summary_line(row: dict[str, Any]) -> str:
    """One line for an agent: what a source reports about a record, as of when it last changed."""

    from ..learning.assets import FIELDS

    data = row["data"]
    fields = data.get("fields") or {}
    parts = [f"{FIELDS.get(key, ('', key.replace('_', ' ').capitalize()))[1]} {value}"
             for key, value in fields.items() if value]
    parts += [f"{label} {value}" for label, value in list((data.get("details") or {}).items())[:6] if value]
    source = data.get("source_label") or row["source"]
    what = data.get("kind") or ""
    where = f" at {data['site']}" if data.get("site") else ""
    return (f"{source} reports {what + ' ' if what and what != 'device' else ''}{row['name']}{where}: "
            + "; ".join(parts) + f" (polled, unchanged since {row['changed_at'][:10]}).")


def named(store: Store, query: str, system_ids: list[str]) -> list[dict[str, Any]]:
    """The observations a search names: those of the systems it names first, then records whose name, host name
    or address is in it, then records whose site and name both are."""

    words = {word.casefold() for word in re.findall(r"[\w.:/-]+", query) if len(word) >= 3}
    ranked = []
    for row in store.observations():
        if row["gone_at"]:
            continue
        fields = row["data"].get("fields") or {}
        keys = (_keys(row["name"]) | _keys(str(fields.get("hostname") or ""))
                | {part.strip().casefold() for part in str(fields.get("ip") or "").split(",") if part.strip()})
        if row["system_id"] in system_ids:
            ranked.append((0, row["name"].casefold(), row))
        elif words & keys:
            exact = row["name"].casefold() in words
            site = str(row["data"].get("site") or "").casefold()
            here = bool(site) and re.search(r"(?<![\w-])" + re.escape(site) + r"(?![\w-])", query.casefold()) is not None
            ranked.append(((1 if exact else 3) - (1 if here else 0), row["name"].casefold(), row))
    ranked.sort(key=lambda entry: entry[:2])
    return [row for _, _, row in ranked[:6]]
