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

from ..files import read_text, write_text_atomic
from ..paths import data_home
from ..secrets import redact
from ..store import Store, scrub
from . import credentials, evidence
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
CHANGES_KEPT = 50   # each link's recent changes (who and when), shown on the server's page
COMMAND_LINE = "the command line"
# How each field changes when a source does not say (docs/source-identity-design.md, "Changing state"): state keeps
# its latest value and since when, a list changes once two polls agree, and everything else is spec.
FIELD_CLASSES = {"status": "state", "other_addresses": "list"}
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


def links(*, to_change: bool = False) -> list[dict[str, Any]]:
    """The linked sources; none when there is no list or it cannot be read now. ``to_change``: for a caller that
    saves the list again; a list that exists but cannot be read is then an error, never an empty one."""

    try:
        found = json.loads(read_text(folder() / LINKS_FILE))
    except (FileNotFoundError, ValueError):
        return []
    except OSError as exc:
        if to_change:
            raise SourceError(f"The list of links could not be read ({type(exc).__name__}); nothing was changed.") \
                from None
        return []
    return [item for item in found.get("links", []) if isinstance(item, dict)] if isinstance(found, dict) else []


def _save_links(items: list[dict[str, Any]]) -> None:
    write_text_atomic(folder() / LINKS_FILE, json.dumps({"links": items}, indent=1))


def polls_here() -> bool:
    """Whether this KnowItAll2 polls linked sources: the server does, and a computer without a server does; a
    computer connected to a server never does (the owner, 2026-12-15: linked sources run on the server only)."""

    from .. import connected

    return not connected.is_connected()


def _must_poll_here() -> None:
    if not polls_here():
        raise SourceError("This computer shares its memory through a KnowItAll2 server, which polls linked sources "
                          "for every computer. Link the system on the server: `knowitall2 source ...` in the "
                          "server's container.")


def link(link_id: str) -> dict[str, Any]:
    found = next((item for item in links() if item.get("id") == link_id), None)
    if found is None:
        raise SourceError(f"No linked source {link_id!r}. `knowitall2 source list` shows them.")
    return found


def _update(link_id: str, *, when: Any = None, before: Any = None, after: Any = None,
            note: tuple[str, str] | None = None, **changes: Any) -> dict[str, Any]:
    """Change one link, under the links lock; with ``when``, only if ``when(link)`` still holds. ``before(link)``
    runs under the lock before the change (it may refuse it by raising), ``after(link)`` once it is saved. A
    ``note`` (who, what) is added to the link's recent changes, which the server's page shows."""

    with _links_lock() as lock:
        if not lock.held:
            raise SourceError("The list of links is busy; try again.")
        items = links(to_change=True)
        for item in items:
            if item.get("id") == link_id:
                if when is not None and not when(item):
                    return item
                if before is not None:
                    before(item)
                item.update(changes)
                if note is not None:
                    item["changes"] = _noted(item, *note)
                _save_links(items)
                if after is not None:
                    after(item)
                return item
    raise SourceError(f"No linked source {link_id!r}.")


def _noted(item: dict[str, Any], by: str, what: str) -> list[dict[str, str]]:
    added = {"at": _now(), "by": _clean(" ".join(str(by or COMMAND_LINE).split()))[:80],
             "what": _clean(str(what))[:300]}
    kept = [earlier for earlier in (item.get("changes") or []) if isinstance(earlier, dict)]
    return [*kept, added][-CHANGES_KEPT:]


def _secret_path(link_id: str) -> Path:
    return folder() / f"{link_id}.secret"


def set_credential(link_id: str, secret: str, *, by: str = COMMAND_LINE) -> None:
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
    # Each credential typed in is told apart (``typed`` is new each time), so what was found about the account
    # it signs in as (``rights``) never carries over to another one typed later, even within the same second.
    _update(link_id, before=write, credential={"from": "typed", "typed": _secrets.token_hex(6)},
            credential_set=_now(), config_rev=_secrets.token_hex(6),
            note=(by, "credential typed in (never shown)"))


def set_credential_source(link_id: str, source: dict[str, Any], *, check: bool = False,
                          by: str = COMMAND_LINE) -> dict[str, Any]:
    """Read the credential at each use from a command (the user's password manager) or an environment variable,
    instead of a typed copy. Only the command line calls this, never an agent's tool. With ``check``, a command is
    tried first, and nothing changes if it fails. The new source is recorded before the typed copy is deleted
    (under the same lock), and a link never falls back to a typed copy once it names another source."""

    item = link(link_id)
    found = credentials.checked(source)
    if check and found["from"] == "command":
        with credential_turn():
            credentials.resolve({**item, "credential": found}, typed=None, cwd=folder(), check=True)
    failed: list[str] = []

    def drop_typed(_: dict[str, Any]) -> None:
        try:
            _secret_path(link_id).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(str(_secret_path(link_id)))

    item = _update(link_id, after=drop_typed, credential=found, credential_set=_now(), config_rev=_secrets.token_hex(6),
                   note=(by, f"credential now {credentials.describe({**item, 'credential': found}, full=False)}"))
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


CREDENTIAL_WAIT = 25.0


def _credential(item: dict[str, Any], *, seconds: float = credentials.COMMAND_SECONDS, check: bool = False,
                wait: float = CREDENTIAL_WAIT) -> str:
    """The link's credential, read now: one read at a time on this computer (a password manager's helper may serve
    only one, and polls and live reads both need it). Waiting for another (at most ``wait`` seconds) does not
    shorten the ``seconds`` the read itself may take."""

    if not connector(item["type"]).needs_credential(item):
        return ""
    with credential_turn(wait=wait):
        return credentials.resolve(item, typed=lambda: _typed(item), cwd=folder(), seconds=seconds, check=check)


class credential_turn:
    """This process's turn to read a credential (every process on the computer takes it)."""

    def __init__(self, *, wait: float = CREDENTIAL_WAIT) -> None:
        self.lock = _FileLock("credential.lock", wait=max(0.0, wait))

    def __enter__(self) -> "credential_turn":
        if not self.lock.__enter__().held:
            raise SourceError("Another read of a credential did not finish in time; try again in a minute.")
        return self

    def __exit__(self, *exc: Any) -> None:
        self.lock.__exit__(*exc)


def link_slot(link_id: str, *, wait: float) -> "_FileLock":
    """One poll or live read of a link at a time, across every process here."""

    return _FileLock(f"link-{re.sub(r'[^A-Za-z0-9-]', '', link_id)}.lock", wait=wait)


def serves_reads(store: Store) -> bool:
    """Whether live reads run here: on a KnowItAll2 server only (the owner, 2026-12-15: links live there), not on
    a computer of its own or one connected to a server."""

    if not polls_here():
        return False
    found = store.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'server_connections'").fetchone()
    return found is not None


def _has_credential(item: dict[str, Any]) -> None:
    """A credential is set (checked without reading it, which may run a command)."""

    if connector(item["type"]).needs_credential(item) and credentials.spec(item) is None:
        raise SourceError(f"No credential is set for {item['id']}. Ask the user to run "
                          f"`knowitall2 source credential {item['id']}` in a terminal.")


def add(kind: str, url: str, name: str = "", auth: Any = None, *, agent: bool = False,
        by: str = COMMAND_LINE) -> dict[str, Any]:
    """Register a source to link, and read its certificate: a self-signed one is pinned as it is now. Adding the
    same address again changes how it signs in (``auth``), for a web API; once a credential is set, only the user
    may change that (``agent`` calls cannot), so a credential is never sent in a way the user did not set up."""

    found = connector(kind)
    _must_poll_here()
    url = url.strip().rstrip("/")
    _plain_address(url)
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

                return _update(item["id"], before=refuse, auth=checked, config_rev=_secrets.token_hex(6),
                               note=(by, f"sign-in changed to {checked.get('type')}"))
            return item
    fingerprint, trusted = certificate_fingerprint(url)
    item = {
        "id": "src-" + _secrets.token_hex(4), "type": kind,
        "name": name.strip() or f"{found.label} at {_host(url)}",
        "url": url, "fingerprint": "" if trusted else fingerprint, "certificate": fingerprint,
        "plan": None, "added_at": _now(), "linked_at": None, "credential_set": None,
    }
    item["changes"] = _noted(item, by, f"link added for {url}")
    if checked is not None:
        item["auth"] = checked
    with _links_lock() as lock:
        if not lock.held:
            raise SourceError("The list of links is busy; try again.")
        _save_links([*links(to_change=True), item])
    return item


def _plain_address(url: str) -> None:
    """An address holds no credential: a user or password before the host, or a query, would be kept and shown
    with the link. The credential is set on its own (``knowitall2 source credential``)."""

    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc or parts.query or \
            parts.fragment:
        raise SourceError("Give the address without a user, password or query (such as https://nms.example.net); "
                          "the credential is set on its own with `knowitall2 source credential`.")


def shown_address(url: str) -> str:
    """An address as the server's page shows it: never a user, password or query, even on a link made before
    they were refused."""

    from urllib.parse import urlsplit

    parts = urlsplit(str(url or ""))
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    return f"{parts.scheme}://{host}{parts.path}" if parts.scheme else ""


def note_account(link_id: str, account: str, *, bound: str | None = None) -> None:
    """Keep the mark of the credential a read used (``rights.mark``), so what was found about the account is void
    once another credential is read; with ``bound``, only for the link as the read found it (a read that began
    before the link changed never writes over the newer link's mark)."""

    from . import rights

    if not link_exists(link_id) or link(link_id).get("account_mark") == account:
        return
    _update(link_id, account_mark=account,
            when=(lambda current: rights.bound(current) == bound) if bound is not None else None)


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", url).split("/")[0].rsplit("@", 1)[-1]


def remove(store: Store, link_id: str) -> int:
    """Unlink a source: its credential is deleted, and what it reported is marked gone (it stays in the history)."""

    item = link(link_id)
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("A poll is running; try again in a minute.")
        with _links_lock() as links_held:
            if not links_held.held:
                raise SourceError("The list of links is busy; try again.")
            _save_links([entry for entry in links(to_change=True) if entry["id"] != link_id])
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


def run_in_worker(item: dict[str, Any], operation: str, seconds: float, *, account: list[str] | None = None,
                  expect_account: str | None = None, before_send: Any = None, gate: Any = None,
                  **extra: Any) -> Any:
    """One read of a source in its own process: whatever happens inside, it ends by the deadline. The mark of the
    credential it read with is kept with the link (and put in ``account``), never the credential.

    ``gate``: the worker signs in and checks what it can of the account first, then waits; ``gate()`` runs here
    (it raises to stop) and only then is the request itself sent (a live read: nothing is asked of the source
    after the question, the link or the record changed)."""

    from . import rights

    started = time.monotonic()
    given = ""
    if connector(item["type"]).needs_credential(item):
        # Waiting for another credential read, and the read itself, each have their own allowance within the
        # deadline: once it is this one's turn, the read may take what is left but 15 s for the request itself (or
        # half, if that is more), at most 30 s.
        wait = min(CREDENTIAL_WAIT, max(0.0, seconds - credentials.COMMAND_SECONDS - 5))
        with credential_turn(wait=wait):
            left = seconds - (time.monotonic() - started)
            allowance = min(credentials.COMMAND_SECONDS, max(left / 2, left - 15))
            if allowance < 1:
                raise SourceError("There was no time left to read the credential; try again in a minute.")
            given = credentials.resolve(item, typed=lambda: _typed(item), cwd=folder(), seconds=allowance)
    if given:
        used = rights.mark(given)
        if account is not None:
            account.append(used)
        note_account(item["id"], used, bound=rights.bound(item))
        if expect_account is not None and used != expect_account:
            raise SourceError(f"{item['name']}'s credential is no longer the one whose account was checked (a token "
                              "or password was replaced, or another account), so nothing was read. Its account is "
                              "checked again; ask again after that.")
    elif expect_account is not None:
        raise SourceError(f"{item['name']} has no credential to read with.")
    if before_send is not None:
        before_send()   # everything the caller checked still holds, now that the credential is in hand
    seconds -= time.monotonic() - started   # getting the credential counts against the deadline
    request = {"item": item, "secret": given, "operation": operation, "gate": gate is not None, **extra}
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
        if gate is None:
            output, _ = process.communicate(json.dumps(request).encode("utf-8"), timeout=seconds)
        else:
            output = _gated(process, json.dumps(request).encode("utf-8"), gate, time.monotonic() + seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        if gate is None:
            process.communicate()
        else:
            process.wait()   # its pipes are read by the gate's own reader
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


GATE = b"KNOWITALL2-GATE"


def _gated(process: Any, request: bytes, gate: Any, deadline: float) -> bytes:
    """Talk to a worker that waits at its gate: send the request, wait for it to say it is ready, run ``gate``,
    and tell it to go on (or to stop, if ``gate`` raised: the worker then sends nothing more to the source)."""

    import queue
    import threading

    lines: "queue.Queue[bytes]" = queue.Queue()

    def reader() -> None:
        lines.put(process.stdout.readline())
        lines.put(process.stdout.read())

    threading.Thread(target=reader, daemon=True).start()
    try:
        process.stdin.write(request + b"\n")
        process.stdin.flush()
    except OSError:
        pass   # the worker already stopped; its answer says why

    def take() -> bytes:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired("worker", 0)
        try:
            return lines.get(timeout=left)
        except queue.Empty:
            raise subprocess.TimeoutExpired("worker", left) from None

    first = take()
    if first.strip() != GATE:
        rest = take()   # the worker answered without reaching its gate (it failed first)
        _close(process)
        process.wait(timeout=max(0.1, deadline - time.monotonic()))
        return first + rest
    try:
        gate()
    except BaseException:
        try:
            process.stdin.write(b"STOP\n")
            process.stdin.close()
        except OSError:
            pass
        try:   # it stops on its own and closes the session it opened; stopped if it does not, shortly
            process.wait(timeout=min(5.0, max(0.1, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        try:
            lines.get(timeout=2)   # the reader's end of the output, so its pipe can be closed
        except queue.Empty:
            pass
        _close(process)
        raise
    if time.monotonic() >= deadline:   # the checks took the read's whole time: it is not sent late
        _close(process)
        process.kill()
        process.wait()
        raise subprocess.TimeoutExpired("worker", 0)
    try:
        process.stdin.write(b"GO\n")
        process.stdin.close()
    except OSError:
        pass
    output = take()
    process.wait(timeout=max(0.1, deadline - time.monotonic()))
    _close(process)
    return output


def _close(process: Any) -> None:
    """Close the worker's pipes once its reader has read everything."""

    for pipe in (process.stdin, process.stdout):
        try:
            pipe.close()
        except (OSError, ValueError):
            pass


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


def set_plan(store: Store, link_id: str, plan: Any, *, by: str = COMMAND_LINE) -> "PollReport":
    """Check a plan, poll with it once, and only when that poll succeeds make it the link's plan: a plan that
    fails leaves the link as it was."""

    item = link(link_id)
    _must_poll_here()
    if item.get("enabled") is False:
        raise SourceError(f"{link_id} is disabled (staged); enable it once no other computer polls it.")
    checked = _checked(item, plan)
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("Another poll is running; try again in a minute.")
        # A plan queued before this one is replaced by it; one queued while it runs is newer, and waits.
        report = _poll(store, link(link_id), plan=checked, pending=item.get("pending_id"), by=by)
    if report.error:
        raise SourceError(f"The plan was not saved: its first poll failed: {report.error}")
    return report


def queue_plan(link_id: str, plan: Any, *, by: str = COMMAND_LINE) -> dict[str, Any]:
    """Check a plan and leave its first poll to the app's loop (an agent's tool call is stopped after two
    minutes; a first poll may take longer). The plan becomes the link's plan only if that poll succeeds."""

    item = link(link_id)
    _must_poll_here()
    checked = _checked(item, plan)
    _has_credential(item)
    return _update(link_id, pending_plan=checked, pending_id=_secrets.token_hex(6), pending_at=_now(),
                   pending_error=None, pending_by=_clean(" ".join(str(by or COMMAND_LINE).split()))[:80])


def set_scope(link_id: str, scope: str, *, by: str = COMMAND_LINE) -> dict[str, Any]:
    """The network a link's addresses belong to: two sources mapped to one scope may corroborate each other's
    MAC and address pairs (docs/source-identity-design.md). Only the user sets it, from the command line."""

    value = " ".join(str(scope or "").split())[:60]
    if value and not re.fullmatch(r"[\w .-]+", value):
        raise SourceError("A scope is a short name such as home or office-lan.")
    return _update(link_id, scope=value, note=(by, f"network scope set to {value or '(none)'}"))


def review_identifiers(link_id: str, *, accept: bool = False, by: str = COMMAND_LINE) -> str:
    """What a recipe reads as identifiers, in plain words; with ``accept``, the owner's review of it, for the
    current plan only (a changed plan needs a new review). Built-in connectors are reviewed with their code."""

    from . import identity

    item = link(link_id)
    plan = item.get("plan")
    if not plan:
        raise SourceError(f"{link_id} has no plan yet; link it first.")
    if item["type"] != "http":
        return f"{item['name']} uses the built-in {label(item)} connector; its identifiers are reviewed with its code."
    lines = [f"{item['name']} reads these as identifiers:"]
    for record in plan.get("records") or []:
        types = (record.get("identifiers") or {}).get("types") or {}
        pairs = (record.get("identifiers") or {}).get("pairs") or []
        said = [f"{kind} from {', '.join('{' + expression + '}' for expression in expressions)}"
                for kind, expressions in sorted(types.items())]
        said += [f"MAC {{{pair['mac']}}} with addresses {{{pair['ip']}}} of each {pair['from']} item"
                 for pair in pairs]
        said += [f"sightings: MAC {{{entry['mac']}}} seen at {{{entry['ip']}}} in each "
                 f"{entry['from'] or 'record'} item (never the record's own identity)"
                 for entry in (record.get("identifiers") or {}).get("sightings") or []]
        if record.get("form"):
            said.append(f"form from {', '.join(record['form'])}")
        lines.append(f"- {record['set']}: " + ("; ".join(said) if said else "names and addresses only (weak)"))
    revision = identity.revision(plan)
    if accept:
        _update(link_id, identifiers_reviewed=revision, note=(by, f"identifiers reviewed for plan {revision}"))
        lines.append(f"Recorded as reviewed for this plan ({revision}); it shows from the next poll.")
    elif item.get("identifiers_reviewed") == revision:
        lines.append("You reviewed this plan's identifiers.")
    else:
        lines.append(f"Not reviewed yet: run `knowitall2 source review {link_id} --accept` if each is what it says.")
    return "\n".join(lines)


# --- moving links to the server (docs/source-identity-design.md, "Where links live") ---

_EXPORTED = ("id", "type", "name", "url", "fingerprint", "certificate", "plan", "auth", "added_at", "linked_at",
             "scope", "identifiers_reviewed")


def export_link(link_id: str) -> dict[str, Any]:
    """A link as the server needs it, without its credential: the same id, so what it reported keeps its ids."""

    item = link(link_id)
    return {key: item[key] for key in _EXPORTED if key in item}


def import_link(data: Any, *, by: str = COMMAND_LINE) -> dict[str, Any]:
    """Stage a link exported from another computer: disabled, without a credential, not polled. It is enabled
    (``set_enabled``) only once the computer that polled it has stopped, so the two never both poll it."""

    _must_poll_here()
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not re.fullmatch(r"src-[0-9a-f]{8}",
                                                                                              data["id"]):
        raise SourceError("That is not an exported link (knowitall2 source export <id>).")
    kind = data.get("type")
    connector(kind)
    url = str(data.get("url") or "").strip().rstrip("/")
    if not re.match(r"^https?://", url):
        raise SourceError("The exported link has no address.")
    _plain_address(url)
    plan = _checked(data, data["plan"]) if data.get("plan") else None
    item = {key: data[key] for key in _EXPORTED if key in data}
    item.update(url=url, plan=plan, enabled=False, credential_set=None, imported_at=_now())
    item["changes"] = _noted(item, by, "link imported (disabled)")
    if kind == "http":
        item["auth"] = auth_spec(data.get("auth"))
    with _links_lock() as lock:
        if not lock.held:
            raise SourceError("The list of links is busy; try again.")
        for existing in links():
            if existing["id"] == item["id"]:
                raise SourceError(f"{item['id']} is already linked here.")
            if existing["type"] == kind and existing["url"].casefold() == url.casefold():
                raise SourceError(f"{url} is already linked here as {existing['id']}; one link per system.")
        _save_links([*links(to_change=True), item])
    return item


def set_enabled(link_id: str, enabled: bool, *, by: str = COMMAND_LINE) -> dict[str, Any]:
    item = link(link_id)
    if enabled:
        _must_poll_here()
        if not item.get("plan"):
            raise SourceError(f"{link_id} has no plan yet.")
        _has_credential(item)
    return _update(link_id, enabled=bool(enabled), note=(by, "polling enabled" if enabled else "polling disabled"))


def handover(store: Store, link_id: str) -> str:
    """Stop polling a link on this computer once the server has it: the link and its typed credential go, and what
    it reported stays as it is (unlike ``remove``, nothing is marked gone: the server polls it now)."""

    from .. import sync

    item = link(link_id)
    if polls_here():
        raise SourceError("This computer has no KnowItAll2 server, so it keeps polling its links; handover is for "
                          "a computer whose links move to its server.")
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("A poll is running; try again in a minute.")
        with _links_lock() as links_held:
            if not links_held.held:
                raise SourceError("The list of links is busy; try again.")
            _save_links([entry for entry in links(to_change=True) if entry["id"] != link_id])
        try:
            _secret_path(link_id).unlink()
        except OSError:
            pass
        _write_status(link_id, None)
    unsent = sum(1 for table, _ in sync.unsent_keys(store) if table == "observations")
    return (f"{item['name']} is no longer polled here; the server polls it. "
            + (f"{unsent} of its changes are still to be sent: let this computer sync before the server starts "
               "polling it." if unsent else "Nothing of it is waiting to be sent."))


def request_poll(link_id: str) -> dict[str, Any]:
    """Ask the app's loop to poll a source at its next check, whatever its interval."""

    item = link(link_id)
    _must_poll_here()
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
        found = json.loads(read_text(folder() / STATUS_FILE))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write_status(link_id: str, value: dict[str, Any] | None) -> None:
    found = status()
    if value is None:
        found.pop(link_id, None)
    else:
        found[link_id] = value
    write_text_atomic(folder() / STATUS_FILE, json.dumps(found, indent=1))


def due(now: float | None = None) -> list[dict[str, Any]]:
    """The linked sources whose interval has passed since their last poll (a failed one waits the interval too)."""

    moment = time.time() if now is None else now
    if not polls_here():
        return []
    states = status()
    found = []
    for item in links():
        if item.get("enabled") is False:
            continue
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
        _check_rights(now)
    return reports


def _check_rights(now: float | None = None) -> None:
    """Ask each system that can say what its link's account may do, when due (``rights.due``); one at a time,
    after the polls, under the poll lock (so credential reads never overlap)."""

    from . import rights

    if not polls_here():
        return
    for item in links():
        if rights.due(item, now):
            try:
                rights.check(item["id"], locked=True)
            except (SourceError, OSError):
                pass   # recorded as unknown by the check itself where it could be; tried again later


def rights_due(now: float | None = None) -> bool:
    """Whether a link's account should be checked now (``rights.due``): the loops then call ``poll_due`` even
    when no poll is due."""

    from . import rights

    return polls_here() and any(rights.due(item, now) for item in links())


def poll_one(store: Store, item: dict[str, Any]) -> PollReport:
    """Poll one source now (a queued plan's first poll, if it has one)."""

    if not polls_here():
        return PollReport(item["name"], error="this computer shares its memory through a KnowItAll2 server, which "
                                              "polls linked sources")
    if item.get("enabled") is False:
        return PollReport(item["name"], error="it is disabled; `knowitall2 source enable` starts polling it")
    with _Lock() as lock:
        if not lock.held:
            return PollReport(item["name"], error="another poll is running; try again in a minute")
        current = link(item["id"]) if link_exists(item["id"]) else item
        return _poll(store, current, plan=current.get("pending_plan") or None, pending=current.get("pending_id"))


def _poll(store: Store, item: dict[str, Any], *, plan: dict[str, Any] | None = None,
          pending: str | None = None, by: str | None = None) -> PollReport:
    """One poll with the link's slot held (a live read of it finishes first, within its deadline)."""

    from .lookups import SECONDS

    with link_slot(item["id"], wait=SECONDS + 5) as slot:
        if not slot.held:
            return PollReport(item["name"], error="a live read of it did not finish; it is polled next time")
        # The link as it is now: it may have been disabled or removed while this poll waited for its turn.
        if not link_exists(item["id"]):
            return PollReport(item["name"], error="it was unlinked")
        current = link(item["id"])
        if current.get("enabled") is False:
            return PollReport(item["name"], error="it was disabled")
        return _poll_held(store, current, plan=plan, pending=pending, by=by)


def _poll_held(store: Store, item: dict[str, Any], *, plan: dict[str, Any] | None = None,
               pending: str | None = None, by: str | None = None) -> PollReport:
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
        collected = run_in_worker({**item, "plan": active}, "collect", seconds, plan=active)
        records = collected.get("records") or [] if isinstance(collected, dict) else collected
        incomplete = collected.get("incomplete") or [] if isinstance(collected, dict) else []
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
        state = status().get(item["id"]) or {}
        poll = int(state.get("poll") or 0) + 1
        attempt = int(state.get("attempt") or 0) + 1
        try:
            _persist(store, {**item, "plan": active}, records, report, started, poll=poll, attempt=attempt,
                     incomplete=incomplete)
        except BaseException:
            if plan is not None:
                _update(item["id"], plan=previous[0], linked_at=previous[1])
            raise
        if plan is not None:
            who = by or item.get("pending_by") or COMMAND_LINE
            _update(item["id"], note=(who, f"plan saved after its first poll ({connector(item['type']).label})"))
        if plan is not None and same:
            _update(item["id"], when=same, pending_plan=None, pending_id=None, pending_at=None, pending_error=None,
                    pending_by=None)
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
            _update(item["id"], when=same, pending_plan=None, pending_id=None, pending_at=None, pending_by=None,
                    pending_error={"at": started, "message": report.describe()})
        entry = dict(status().get(item["id"]) or {})
        entry["attempt"] = int(entry.get("attempt") or 0) + 1   # a failed attempt breaks "two polls in a row"
        _write_status(item["id"], entry)
        return report
    # Complete polls, and every attempt: two polls "in a row" are two attempts in a row (a failure between them
    # starts the count again).
    previous = status().get(item["id"]) or {}
    polls = int(previous.get("poll") or 0) + (report.error is None)
    attempts = int(previous.get("attempt") or 0) + 1
    _write_status(item["id"], {"at": started, "ok": report.error is None, "message": report.describe(),
                               "devices": report.devices, "error": report.error, "poll": polls,
                               "attempt": attempts})
    if report.error is not None:
        _heartbeat_error(store, item, report.error, started)
    return report


def _heartbeat_error(store: Store, item: dict[str, Any], error: str, now: str) -> None:
    """A failed poll shows on the link's heartbeat (only when its error changes), never as a fresh poll."""

    from . import identity

    try:
        with store.transaction():
            identity.record_heartbeat(store, item, label=label(item), plan=identity.revision(item.get("plan")),
                                      poll=0, now=now, coverage={}, failing=[], error=error)
    except Exception:  # the heartbeat never hides the poll's own error
        pass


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


def _changes(before: dict[str, Any], after: dict[str, Any], day: str, *,
             classes: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Dated lines for the spec fields that changed, such as "Operating system: linux 6.8 → linux 6.11". State
    (up or down) and lists (other addresses) keep their latest value only: an outage is not history."""

    from ..learning.assets import FIELDS

    classes = FIELD_CLASSES if classes is None else classes
    found = []
    old, new = before.get("fields") or {}, after.get("fields") or {}
    for key in sorted(set(old) | set(new)):
        if classes.get(key, "spec") != "spec":
            continue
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


def _persist(store: Store, item: dict[str, Any], records: list[dict[str, Any]], report: PollReport, now: str,
             *, poll: int = 1, attempt: int | None = None, incomplete: list[str] | None = None) -> None:
    """Store a complete poll: what changed is written, what is unchanged only marks when it was seen (which is not
    synced), and what is missing is marked gone. Called only after the whole source was read.

    A state field (status) keeps its latest value and since when; only spec fields write history lines. A list
    field (other addresses) changes only once two polls in a row agree. A part of a record the source could not
    read keeps what it said before. Beside each snapshot, its binding, identifiers and relations are kept
    (``identity``), and the link's heartbeat is written last, in the same transaction."""

    from . import identity

    systems = store.systems_list()
    seen = set()
    origin = item["id"]
    source_label = label(item)
    plan_revision = identity.revision(item.get("plan"))
    attempt = poll if attempt is None else attempt
    interval = int((item.get("plan") or {}).get("interval_minutes") or DEFAULT_INTERVAL)
    gap = max(identity.MAX_GAP_SECONDS, 3 * interval * 60)
    unfinished = set(incomplete or [])
    # A known system two records would both match (the same switch name at two sites) is matched to neither.
    matches = [match(record.get("identifiers") or {}, systems, site=_clean(str(record.get("site") or "")))
               if (record.get("kind") or "device") in MATCHED_RECORDS else None for record in records]
    counts: dict[str, int] = {}
    for found in matches:
        if found:
            counts[found] = counts.get(found, 0) + 1
    coverage: dict[str, int] = {}
    failing: set[str] = set()
    binding_of: dict[tuple[str, str], str] = {}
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
            record_set = str(record.get("set") or "devices")
            coverage[record_set] = coverage.get(record_set, 0) + 1
            site = _clean(str(record.get("site") or ""))
            system_id = matches[index] if matches[index] and counts[matches[index]] == 1 else None
            name = _clean(str(record["name"]))[:200]
            report.matched += system_id is not None
            if system_id is None and kind in MATCHED_RECORDS:
                report.unmatched.append(name)
            before = existing.get(observation)
            unread = record.get("unavailable") if isinstance(record.get("unavailable"), dict) else {}
            available = [entry for entry in record.get("evidence") or []
                         if isinstance(entry, dict) and entry.get("part", "") not in unread]
            # Which machine this is comes first: a replacement (a new generation) inherits nothing of the machine
            # it replaces, neither its fields, history and state times nor the values waiting for a second poll.
            binding = identity.record_binding(store, origin, record, observation, now, available=available,
                                              plan=plan_revision)
            replaced = bool(binding.get("replaced"))
            if replaced and before is not None:
                # The machine it replaces keeps its record and history, as a record of its own that is no longer
                # reported, bound to its own (now inactive) generation.
                old = binding["replaced"]
                kept = observation_id(origin, f"{observation}#gen{old['generation']}")
                store.put_observation(observation_id=kept, source=before["source"], origin=origin,
                                      name=before["name"], system_id=before["system_id"],
                                      data=_canonical(before["data"]), changed_at=before["changed_at"],
                                      seen_at=before["seen_at"] or now)
                store.set_observation_gone(kept, gone_at=now)
                identity._upsert(store, "source_bindings", {**old, "observation_id": kept, "updated_at": now})
            previous = dict(before["data"]) if before and not replaced else {}
            history = list(previous.pop("history", []) or [])
            known = before is not None and not before["gone_at"] and not replaced
            fields = dict(record.get("fields") or {})
            tables = dict(record.get("tables") or {})
            failing |= set(unread)
            kept_fields = _clean(previous.get("fields") or {}) if known else {}
            kept_tables = previous.get("tables") or {} if known else {}
            carried: set[str] = set()
            for part in unread.values():
                for field_name in (part or {}).get("fields", []):
                    carried.add(field_name)
                    if field_name in kept_fields:
                        fields[field_name] = kept_fields[field_name]
                    else:
                        fields.pop(field_name, None)
                for table in (part or {}).get("tables", []):
                    if table in kept_tables:
                        tables[table] = kept_tables[table]
                    else:
                        tables.pop(table, None)
            classes = {**FIELD_CLASSES, **{key: value for key, value in (record.get("classes") or {}).items()
                                           if value in ("spec", "state", "list")}}
            waiting = identity.pending(store, observation) if known else {}
            for field_name, field_class in sorted(classes.items()):
                if field_class != "list" or not known or field_name in carried:
                    continue
                if field_name.startswith("table:"):
                    # A table that lists what comes and goes (a device's addresses) waits for two polls too.
                    table = field_name[len("table:"):]
                    pending_key = "list:" + field_name
                    new_table = _canonical(_clean(tables.get(table) or {}))
                    if new_table == _canonical(kept_tables.get(table) or {}):
                        if pending_key in waiting:
                            identity.drop_pending(store, observation, pending_key)
                    elif identity.confirmed(waiting.get(pending_key), new_table, poll=attempt, plan=plan_revision,
                                            now=now, gap=gap):
                        identity.drop_pending(store, observation, pending_key)
                    else:
                        identity.set_pending(store, observation, pending_key, value=new_table, poll=attempt,
                                             plan=plan_revision, now=now)
                        if table in kept_tables:
                            tables[table] = kept_tables[table]
                        else:
                            tables.pop(table, None)
                    continue
                pending_key = "list:" + field_name
                new, old = str(fields.get(field_name) or ""), str(kept_fields.get(field_name) or "")
                if _clean(new) == old:
                    if pending_key in waiting:
                        identity.drop_pending(store, observation, pending_key)
                    continue
                if identity.confirmed(waiting.get(pending_key), new, poll=attempt, plan=plan_revision, now=now,
                                      gap=gap):
                    identity.drop_pending(store, observation, pending_key)
                    continue
                identity.set_pending(store, observation, pending_key, value=new, poll=attempt, plan=plan_revision,
                                     now=now)
                if old:
                    fields[field_name] = old
                else:
                    fields.pop(field_name, None)
            since = dict(previous.get("since") or {}) if known else {}
            for field_name, field_class in classes.items():
                if field_class == "state" and field_name in fields and (
                        field_name not in since or kept_fields.get(field_name) != _clean(str(fields[field_name]))):
                    since[field_name] = now
            since = {key: value for key, value in since.items() if key in fields and classes.get(key) == "state"}
            snapshot = {"fields": fields, "details": record.get("details") or {}, "tables": tables,
                        "source_label": source_label, "origin_name": item["name"]}
            if since:
                snapshot["since"] = dict(sorted(since.items()))
            if unread:
                # What this poll could not read, so what came from it is known to be from an earlier poll.
                snapshot["unread"] = sorted(unread)
            if record.get("kind"):
                snapshot["kind"] = kind
            if site:
                snapshot["site"] = site
            if record.get("form") in evidence.FORMS:
                snapshot["form"] = record["form"]
            snapshot = _fit(_clean(snapshot))
            unchanged = (known and _canonical(previous) == _canonical(snapshot)
                         and before["system_id"] == system_id and before["name"] == scrub(name))
            if not unchanged:
                if before and not replaced:
                    history = (_changes(previous, snapshot, now[:10], classes=classes) + history)[:HISTORY_KEPT]
                    report.changed += 1
                else:
                    report.added += 1
                stored = {**snapshot, "history": history}
                while len(_canonical(stored)) > STORED_CHARACTERS and stored["history"]:
                    stored["history"] = stored["history"][:-1]
                store.put_observation(observation_id=observation, source=item["type"], origin=origin, name=name,
                                      system_id=system_id, data=_canonical(stored), changed_at=now, seen_at=now)
            identity.record_identifiers(store, binding, record, now, poll=attempt, plan=plan_revision, gap=gap,
                                        new_generation=replaced)
            binding_of[(str(record.get("set") or ""), str(record["key"]))] = binding["id"]
        identity.record_relations(store, origin, records, binding_of, now)
        # Gone only when a complete poll of a set this plan still reads no longer reports a record last seen under
        # this same plan: a changed filter, a dropped set, or a set not read whole proves nothing. What is kept but
        # not seen is listed in the heartbeat, so it is never joined on.
        plan_sets = {str(spec.get("set") or "devices") for spec in (item.get("plan") or {}).get("records") or []} \
            or {"devices"}
        current = {row["observation_id"]: row for row in identity.bindings(store, origin) if row["inactive_at"] is None}
        unseen = []
        for observation, row in existing.items():
            if observation in seen or row["gone_at"]:
                continue
            binding_row = current.get(observation)
            record_set = (binding_row or {}).get("record_set") or "devices"
            if (binding_row is None or binding_row.get("revision") != plan_revision or record_set in unfinished
                    or record_set not in plan_sets):
                unseen.append(observation)
                continue
            store.set_observation_gone(observation, gone_at=now)
            report.gone += 1
        for record_set in unfinished:
            failing.add(f"set:{record_set}")
        identity.record_heartbeat(store, item, label=source_label, plan=plan_revision, poll=poll, now=now,
                                  coverage={"sets": dict(sorted(coverage.items())), "unseen": sorted(unseen)[:500],
                                            "unseen_count": len(unseen)}, failing=sorted(failing))


def describe_report(report: PollReport, *, linked: bool = False) -> str:
    line = ("Linked and polled once. " if linked and not report.error else "") + report.describe()
    if report.unmatched and not report.error:
        line += (f" Devices not matched to a known system ({len(report.unmatched)}): "
                 + ", ".join(report.unmatched[:25]) + (" …" if len(report.unmatched) > 25 else "")
                 + ". They still appear in the Inventory as monitored devices.")
    if linked and not report.error and report.devices and report.changed * 2 > report.devices:
        line += " Most records changed since the last poll: if that repeats, a value changes every poll."
    return line


def _expected_notes(item: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The link's notes that a machine is normally off, for the server's page, or why they cannot be shown."""

    from . import expected

    try:
        return _clean(expected.for_link(item["id"])), None
    except SourceError as exc:
        return [], _clean(str(exc))
    except Exception as exc:  # the notes never cost the page its linked systems
        return [], f"KnowItAll2's notes could not be read ({exc.__class__.__name__})."


def _offered(item: dict[str, Any]) -> list[dict[str, Any]]:
    from . import lookups

    try:
        return lookups.offered(item)
    except SourceError:
        return []


def overview() -> list[dict[str, Any]]:
    """Each link as the server's page shows it: what it is, its last poll, what its account may do, and its recent
    changes. Never a credential or where one is kept beyond its kind."""

    from . import reads, rights

    found = status()
    shown = []
    for item in links():
        state = found.get(item["id"]) or {}
        record = rights.current(item)
        try:
            kind = label(item)
        except SourceError:
            kind = item.get("type")
        name = re.sub(r"[^\s/@]+:[^\s/@]+@", "", _clean(str(item.get("name") or "")))
        shown.append({
            "id": item["id"], "name": name, "label": kind, "type": item.get("type"),
            "url": shown_address(item.get("url")), "enabled": item.get("enabled") is not False,
            "linked": bool(item.get("plan")),
            "interval_minutes": (item.get("plan") or {}).get("interval_minutes"),
            "last_poll": state.get("at"), "ok": state.get("ok"), "error": state.get("error"),
            "rights": {"status": record.get("status"), "words": _clean(rights.describe(record)),
                       "checks_itself": rights.checks_itself(item)},
            "changes": [{key: _clean(str(entry.get(key) or "")) for key in ("at", "by", "what")}
                        for entry in reversed(item.get("changes") or []) if isinstance(entry, dict)][:10],
            "lookups": _offered(item),
            "expected": _expected_notes(item)[0],
            "expected_error": _expected_notes(item)[1],
            "reads": reads.recent(item["id"], limit=10),
            "read_counts": reads.counts(item["id"]),
        })
    return shown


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
        if plan:
            from . import rights

            where = where.rstrip(" .") + f". Account: {rights.describe(rights.current(item))}."
        lines.append(f"- {item['id']} {item['name']} ({item['type']}, {item['url']}): {where}")
    return "\n".join(lines)


# --- what the rest of KnowItAll2 reads ---


def for_system(store: Store, system_id: str) -> list[dict[str, Any]]:
    """What linked sources report about a known system: the records of the machine the resolver attached to it
    (docs/source-identity-design.md, phase 2), and records that are not machines, matched by name when polled."""

    return _observed_for(store, [system_id]).get(system_id, [])


def _observed_for(store: Store, system_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    from . import resolve

    wanted = set(system_ids)
    found: dict[str, list[dict[str, Any]]] = {}
    with store.snapshot():
        resolution = resolve.view(store)
        current = {row["id"]: row for row in store.observations() if not row["gone_at"]}
        for system_id in wanted:
            machine = resolution.for_system(system_id)
            if machine is not None:
                found[system_id] = [current[member.observation["id"]] for member in machine.members
                                    if member.observation["id"] in current]
        machines = set(resolution.observation_machine)
        for row in current.values():
            if row["id"] not in machines and row["system_id"] in wanted:
                found.setdefault(row["system_id"], []).append(row)
    return found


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
    named_rows = {row["id"] for rows in _observed_for(store, list(system_ids)).values() for row in rows}
    for row in store.observations():
        if row["gone_at"]:
            continue
        fields = row["data"].get("fields") or {}
        keys = (_keys(row["name"]) | _keys(str(fields.get("hostname") or ""))
                | {part.strip().casefold() for part in str(fields.get("ip") or "").split(",") if part.strip()})
        if row["id"] in named_rows:
            ranked.append((0, row["name"].casefold(), row))
        elif words & keys:
            exact = row["name"].casefold() in words
            site = str(row["data"].get("site") or "").casefold()
            here = bool(site) and re.search(r"(?<![\w-])" + re.escape(site) + r"(?![\w-])", query.casefold()) is not None
            ranked.append(((1 if exact else 3) - (1 if here else 0), row["name"].casefold(), row))
    ranked.sort(key=lambda entry: entry[:2])
    return [row for _, _, row in ranked[:6]]
