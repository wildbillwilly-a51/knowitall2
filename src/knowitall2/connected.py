"""A computer connected to a KnowItAll2 server: connecting, and keeping its copy and the server in step.

The computer keeps its own full copy of the shared memory, and every part of
KnowItAll2 reads and writes that copy as it always has. While connected, the
database notes each change to a shared table (``sync``), and a sync:

1. fetches what changed on the server since the last fetch, leaving alone any
   row this computer changed and has not sent yet;
2. sends its changes; when the server keeps a newer version the computer takes
   it, while refused local edits stay quarantined for explicit recovery;
3. sends the briefings and recalls made here, for the server's use counts.

A sync runs in its own detached process (``knowitall2 sync``), started by
:func:`nudge` after saves, at session start, and when the last fetch is a
minute old; and inline before and after learning. One runs at a time; a
nudge during a sync asks it to go round once more. When the server cannot
be reached, nothing waits on it: unsent changes stay noted and go next time.

State lives in ``server/`` in the data home:
- ``connection.json``: the server's address;
- ``keys/<agent>.key``: each connected agent's key, readable only by the
  user, never shown or stored anywhere else;
- ``status.json``: when the server was last reached, and any problem;
- ``sync-run.lock``, ``sync.again``, ``last-start``: one sync at a time.

Any connected agent's key can send the computer's changes: they share one
copy, and each memory says which agent saved it. Removing one agent on the
server stops it talking to the server; removing all of a computer's agents
cuts the computer off.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import journal, sync
from .files import is_file, read_text, write_text_atomic
from .learning.state import LockBusy, RunLock
from .paths import data_home, database_path
from .remote import HistoryChanged, HistoryLost, RemoteClient, RemoteError
from .server import API_VERSION
from .store import SYNCED_TABLES, Store, StoreError

PULL_EVERY_SECONDS = 60
BATCH = 500
MAX_PAGES = 100
ROUNDS = 3
# A sync that keeps trying and has not worked for this long is not working, whatever the server's hello says.
STUCK_SECONDS = 60 * 60
USAGE_CURSOR_KEY = "sync.usage_cursor"
LEASE_NAME = "maintenance"
LEASE_SECONDS = 3 * 60 * 60


class ConnectError(RuntimeError):
    """Connecting could not be done, said in plain words."""


@dataclass(frozen=True)
class Connection:
    address: str
    keys: dict[str, str]

    def key_for(self, agent: str | None, *, exact: bool = False) -> tuple[str, str] | None:
        """This agent's key, or (unless ``exact``) another connected agent's on this computer: (agent, key). A
        live read uses ``exact``: the server logs it as the agent that asked, never as another."""

        if agent and agent in self.keys:
            return agent, self.keys[agent]
        if exact:
            return None
        for name in sorted(self.keys):
            return name, self.keys[name]
        return None


def folder() -> Path:
    return data_home() / "server"


def is_connected() -> bool:
    return is_file(folder() / "connection.json")


def _agent_file(agent: str) -> str:
    return re.sub(r"[^a-z0-9-]", "", agent.lower())[:40] or "agent"


def load() -> Connection | None:
    """This computer's connection, or None when its memory is kept only here."""

    try:
        settings = json.loads(read_text(folder() / "connection.json"))
    except (OSError, ValueError):
        return None
    address = settings.get("address") if isinstance(settings, dict) else None
    if not isinstance(address, str) or not address:
        return None
    keys = {}
    for path in sorted((folder() / "keys").glob("*.key")):
        try:
            key = read_text(path).strip()
        except (OSError, ValueError):
            continue
        if key:
            keys[path.stem] = key
    return Connection(address, keys)


def _private(path: Path) -> None:
    if sys.platform != "win32":
        os.chmod(path, 0o600 if path.is_file() else 0o700)


def save_key(agent: str, key: str) -> None:
    keys = folder() / "keys"
    keys.mkdir(parents=True, exist_ok=True)
    _private(folder())
    _private(keys)
    path = keys / f"{_agent_file(agent)}.key"
    write_text_atomic(path, key + "\n")
    _private(path)


def normalize_address(address: str) -> str:
    address = address.strip().rstrip("/")
    if not re.match(r"^https?://[^/\s]+", address, re.IGNORECASE):
        raise ConnectError("the server's address must start with http:// or https://, such as https://kia.example.lan")
    return address


def plain_http_warning(address: str) -> str | None:
    """A warning when keys and memories would cross a network unencrypted; None when that is not a concern."""

    parts = urlsplit(address)
    if parts.scheme.lower() != "http":
        return None
    host = (parts.hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        found = ipaddress.ip_address(host)
    except ValueError:
        return (f"{address} uses plain http://, so this computer's key and memories travel unencrypted. That is "
                "fine on your own network; anywhere else, put the server behind HTTPS.")
    if found.is_private or found.is_loopback or found.is_link_local:
        return None
    return (f"{address} uses plain http:// to a public address, so this computer's key and memories travel "
            "unencrypted. Put the server behind HTTPS.")


def local_memories(store: Store) -> int:
    return int(store.connection.execute("SELECT COUNT(*) FROM records WHERE status = 'active'").fetchone()[0])


def client_for(connection: Connection, agent: str | None, *, timeout: float = 5.0,
               exact: bool = False) -> RemoteClient | None:
    found = connection.key_for(agent, exact=exact)
    if found is None:
        return None
    return RemoteClient(connection.address, key=found[1], agent=found[0], timeout=timeout)


# --- Syncing ---


@dataclass
class SyncReport:
    sent: int = 0
    received: int = 0
    refused: int = 0
    unresolved: int = 0
    uses: int = 0
    skipped: bool = False
    resent: bool = False  # the server's memory went back, so everything here was sent again
    # Why (``sync.resend_reason``): "went_back", or "unproven" (a first check after an update; nothing was lost).
    resent_reason: str | None = None
    problem: str | None = None
    # What kind of problem: "unreachable" (no answer), "refused" (the server answered with an error), "data" (the
    # server sent something this computer could not use) or "store" (this computer's memory store failed).
    problem_kind: str | None = None
    set_aside: int = 0  # rows from the server this computer could not use yet (``sync.set_aside``)
    status: int | None = None
    details: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if self.skipped:
            return "A sync is already running; it will pick this up."
        if self.problem:
            return f"Could not sync with the KnowItAll2 server: {self.problem}"
        parts = [f"sent {self.sent} change(s)", f"received {self.received}"]
        if self.refused:
            parts.append(f"{self.refused} refused by the server")
        if self.unresolved:
            parts.append(f"{self.unresolved} unresolved rejection(s); use `knowitall2 sync --rejections`")
        if not self.resent:
            again = ""
        elif self.resent_reason == "unproven":
            again = (" This computer could not yet show that it and the server agree on what was synced (its first "
                     "sync since an update), so it sent its memories once for the server to check; the server "
                     "keeps one copy of each, and nothing was lost.")
        else:
            again = (" The server's memory had gone back (a backup put back, or a new start), so this computer sent "
                     "all its memories again.")
        return "Synced with the KnowItAll2 server: " + ", ".join(parts) + "." + again


class SyncLock(RunLock):
    """One sync at a time on this computer: the learner's kind of lock, on its own file.

    Not ``sync.lock``, which earlier versions created and deleted: during an update, syncs of the two never mix.
    """

    def __init__(self) -> None:
        super().__init__(folder() / "sync-run.lock")


def _history_context(store: Store, remote: RemoteClient) -> None:
    if callable(getattr(remote, "use_history", None)):
        remote.use_history(sync.history(store))


def pull(store: Store, remote: RemoteClient) -> int:
    """Fetch and apply what changed on the server, leaving rows with unsent changes here alone.

    Returns how many rows here changed. Pages go by each row's newest
    change, so a memory can come a page before its project: it waits for the
    page its project is on, and the saved cursor stays behind it until then,
    so a sync cut short fetches it again.

    A row this version cannot save (one a newer server shares), and a row
    still waiting for a row it belongs to when the last page is in, are set
    aside whole (``sync.set_aside``) and tried again at every fetch, so the
    cursor moves on past them and nothing is lost (review 2026-10-24, F-12).
    """

    received = 0
    since = sync.cursor(store)
    held: list[dict[str, Any]] = []
    hold: list[int] = []  # behind rows left alone for an unsent change here (F-11b)
    retry = [entry["change"] for entry in sync.set_aside(store) if sync.still_wanted(store, entry["change"])]
    again = {id(change) for change in retry}  # set aside before: their old numbers never hold the cursor back
    aside: dict[tuple[Any, Any], dict[str, Any]] = {}  # what stays set aside, by (table, key)

    def name(item: dict[str, Any]) -> tuple[Any, Any]:
        return item.get("table"), item.get("key")

    for _ in range(MAX_PAGES):
        _history_context(store, remote)
        page = remote.changes(since, limit=BATCH)
        fetched = list(page.get("changes", []))
        newer = {name(item) for item in fetched}
        items, unusable = sync.usable(store, [item for item in [*retry, *held] if name(item) not in newer] + fetched)
        retry = []
        held = sync.without_parents(store, items)
        waiting = {id(item) for item in held}
        since = int(page.get("next", since))
        last = not page.get("more")
        for item in items:
            aside.pop(name(item), None)  # saved now, or a newer version came
        for item, reason in unusable:
            aside[name(item)] = {"change": item, "reason": reason, "at": journal.utc_now()}
        for item in held:
            # Every page is in: a row still waiting belongs to one the server has not shared, or one set aside.
            if last or id(item) in again:
                parents = sync.parents_of(sync.table_for(item.get("table")), item.get("row") or {})
                aside[name(item)] = {"change": item, "at": journal.utc_now(), "reason": "waits for " + ", ".join(
                    f"{table} {key}" for table, key in parents) + ", which has not arrived"}
        behind = [item["seq"] - 1 for item in held
                  if isinstance(item.get("seq"), int) and not (last or id(item) in again)]
        # What is set aside is saved with the cursor that moves past it.
        received += sync.apply_pulled(store, [item for item in items if id(item) not in waiting],
                                      cursor=min([since, *behind]), hold=hold, set_aside=list(aside.values()),
                                      history=page.get("history"))
        if last:
            break
    return received


def _fit(operations: list[dict[str, Any]], columns: dict[str, list[str]]) -> list[dict[str, Any]]:
    """Leave out what an older server does not know: columns it lacks, and tables it does not share."""

    if not columns:
        return operations
    fitted = []
    for operation in operations:
        known = columns.get(operation["table"])
        if known is None:
            continue
        if "row" in operation:
            operation = {**operation, "row": {name: value for name, value in operation["row"].items() if name in known}}
        fitted.append(operation)
    return fitted


def _days_ago(days: int) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def push(store: Store, remote: RemoteClient, columns: dict[str, list[str]]) -> tuple[int, int]:
    """Send this computer's changes; returns (accepted, refused)."""

    sent = refused = 0
    waiting: set[tuple[str, str]] = set()  # rows left for the next sync; the pages go on past them
    for _ in range(MAX_PAGES):
        pending = sync.pending_operations(store, limit=BATCH, skip=waiting)
        if not pending:
            break
        if columns:  # a table an older server does not share stays noted for a newer one
            waiting.update((item["table"], item["key"]) for item in pending if item["table"] not in columns)
        # A row whose parent the server refused would be refused too, every sync, and keep a sync starting after
        # every tool call (review 2026-10-24, F-13): it is kept with the refusals, and goes again with its parent.
        orphans = [(operation, parent) for operation in pending if isinstance(operation.get("row"), dict)
                   and (parent := sync.refused_parent(store, SYNCED_TABLES[operation["table"]], operation["row"]))]
        if orphans:
            with store.transaction():
                for operation, parent in orphans:
                    sync.quarantine(store, operation, f"the server refused the {parent[0]} row it belongs to "
                                                      f"({parent[1]})", waits_for=parent)
                    sync.settle_turn_writes(store, operation, "refused")
                sync.acknowledge(store, [operation for operation, _ in orphans])
            set_aside = {id(operation) for operation, _ in orphans}
            pending = [operation for operation in pending if id(operation) not in set_aside]
        # A change that waits for another (a memory's retirement for its replacement's change, a receipt for the
        # change it was written with): set aside with it when that one was refused or overridden, held back
        # until it is settled otherwise.
        with store.transaction():
            blocked, held = sync.unmet_dependencies(store, pending)
            for operation, needed, waits in blocked:
                sync.quarantine(store, operation, f"the change of {needed[0]} {needed[1]} it depends on was not "
                                                  "accepted by the server", waits_for=needed[:2], waits_seq=needed[2],
                                waits=waits)
                sync.settle_turn_writes(store, operation, "refused")
            if blocked:
                sync.acknowledge(store, [operation for operation, _, _ in blocked])
        skipped = {id(operation) for operation, _, _ in blocked} | {id(operation) for operation in held}
        pending = [operation for operation in pending if id(operation) not in skipped]
        sync.drop_met_after(store, pending)
        operations = _fit(pending, columns)
        if not operations:
            # Only what waits for changes not in this sync is left: it goes at a later sync.
            waiting.update((operation["table"], operation["key"]) for operation in held)
            if held or blocked:
                continue
            continue
        _history_context(store, remote)
        answer = remote.push(operations)
        settled, server_rows, seen, rejected, accepted = [], [], [], [], []
        outcomes: list[tuple[dict[str, Any], str, dict[str, Any] | None]] = []   # how each change settled (F5, F8)
        refused_now: set[tuple[str, str]] = set()  # refused in this batch, so a later row of it can follow suit
        before = len(waiting)
        for operation, result in zip(operations, answer.get("results", [])):
            outcome = result.get("result")
            if outcome not in {"applied", "duplicate", "kept_newer", "rejected"}:
                raise sync.SyncError("the server returned an unknown result; local changes remain pending")
            if outcome == "rejected" and result.get("retry") and isinstance(operation.get("row"), dict) and (
                    parent := sync.refused_parent(store, SYNCED_TABLES[operation["table"]], operation["row"],
                                                  also=refused_now)):
                refused_now.add((operation["table"], operation["key"]))
                settled.append(operation)
                rejected.append((operation, f"the server refused the {parent[0]} row it belongs to ({parent[1]})",
                                 parent))
                continue
            if (outcome == "rejected" and result.get("retry") and result.get("code") == "missing_successor"
                    and isinstance(operation.get("row"), dict)
                    and not sync.successor_present(store, operation["row"])):
                # The memory that replaces it is not here either, so it can never be sent: retried, it would
                # wait at every sync for ever.
                settled.append(operation)
                refused += 1
                rejected.append((operation, result.get("reason") or "the memory that replaces it is not on the "
                                 "server and not here", None))
                continue
            if outcome == "rejected" and result.get("retry"):
                # Such as a memory whose project the server does not have yet: the project, when it is here,
                # is noted to go now (it may never have been), and the memory goes at the next sync.
                waiting.add((operation["table"], operation["key"]))
                if result.get("code") == "invalid_base":
                    with store.transaction():
                        store.connection.execute("DELETE FROM sync_seen WHERE tbl = ? AND key = ?",
                                                 (operation["table"], operation["key"]))
                if isinstance(operation.get("row"), dict):
                    sync.note_parents(store, SYNCED_TABLES[operation["table"]], operation["row"])
                continue
            settled.append(operation)
            if outcome == "rejected":
                refused += 1
                refused_now.add((operation["table"], operation["key"]))
                rejected.append((operation, result.get("reason", "server refused the change"), None))
                journal.problem("sync", f"the server refused a change to {operation['table']} {operation['key']}: "
                                        f"{result.get('reason')}")
                continue  # retain local content; the server's rejected version is not an accepted replacement
            else:
                sent += 1
                accepted.append(operation)
                if (outcome == "kept_newer" and operation["table"] == "records" and "base" not in operation
                        and isinstance(operation.get("row"), dict) and isinstance(result.get("row"), dict)
                        and operation["row"].get("status") == "active" and result["row"].get("status") != "active"):
                    # Sent with no base it could prove (after the server's history was put back): the server's
                    # version wins and this copy follows it, so say so; the memory can be brought back.
                    journal.problem("sync", f"the server kept memory {operation['key']} {result['row'].get('status')} "
                                            "over this computer's active copy; restore it if it should stay")
                outcomes.append((operation, "overridden" if outcome == "kept_newer" else "accepted",
                                 result.get("row") if isinstance(result.get("row"), dict) else None))
            if isinstance(result.get("row"), dict):
                # "applied" with a row: the server took the version sent and holds it normalized (its own use
                # counts, a stronger label it keeps); it is still that version, built on what it was sent with.
                server_rows.append({"table": operation["table"], "key": operation["key"], "op": "upsert",
                                    "row": result["row"], "seq": result.get("seq"), "token": result.get("token"),
                                    "sent": outcome == "applied"})
            elif (outcome == "kept_newer" and result.get("deleted") is True and isinstance(result.get("seq"), int)
                  and not isinstance(result["seq"], bool)):
                # The server deleted the row after the version this change came from: the change belonged to
                # that version, so the row goes here too (unless changed here again since; that change is
                # refused the same way until the delete is applied).
                server_rows.append({"table": operation["table"], "key": operation["key"], "op": "delete",
                                    "seq": result["seq"], "token": result.get("token")})
            elif outcome == "applied" and isinstance(result.get("seq"), int) and not isinstance(result["seq"], bool):
                # The server's number for the version sent (older servers leave it out), so this row's next
                # change is based on it even when another agent's key sends it.
                seen.append((operation["table"], operation["key"], result["seq"], result.get("token"),
                             operation.get("op")))
        # One transaction: a change counts as settled only together with the server's version of it, so a
        # failure between the two never leaves a version here that the server turned down.
        with store.transaction():
            sync.keep_history(store, answer.get("history"))
            for operation, reason, parent in rejected:
                sync.quarantine(store, operation, reason, waits_for=parent)
                sync.settle_turn_writes(store, operation, "refused")
            for operation in accepted:
                sync.clear_rejections(store, operation)
            for operation, outcome, kept in outcomes:
                sync.settle_turn_writes(store, operation, outcome, kept)
            sync.forget_settled(store, before=_days_ago(30))
            sync.acknowledge(store, settled, seen=seen)
            if server_rows:  # a row changed here again since it was sent is left alone, as in a pull
                sync.apply_pulled(store, server_rows)
        if not settled and len(waiting) == before:  # the server answered none of them
            break
    return sent, refused


def push_usage(store: Store, remote: RemoteClient) -> int:
    """Send the briefings and recalls made here since the last time."""

    prefix = sync.source_id(store)
    added = 0
    for _ in range(MAX_PAGES):
        try:
            last = int(store.get_meta(USAGE_CURSOR_KEY) or 0)
        except ValueError:
            last = 0
        rows = store.connection.execute(
            "SELECT seq, at, operation, agent, project_id, query, result_ids FROM usage WHERE seq > ? "
            "ORDER BY seq LIMIT ?", (last, BATCH),
        ).fetchall()
        if not rows:
            break
        uses = [{"op_id": f"{prefix}-u-{row[0]}", "at": row[1], "operation": row[2], "agent": row[3],
                 "project_id": row[4], "query": row[5], "result_ids": json.loads(row[6])[:100]} for row in rows]
        added += int(remote.usage(uses).get("added", 0))
        store.set_meta(USAGE_CURSOR_KEY, str(rows[-1][0]))
    return added


def _again() -> bool:
    """Whether something asked for another round while this sync ran (and forget that it did)."""

    path = folder() / "sync.again"
    if path.exists():
        path.unlink(missing_ok=True)
        return True
    return False


def write_status(report: SyncReport, *, pending: bool) -> None:
    path = folder() / "status.json"
    try:
        status = json.loads(read_text(path))
        if not isinstance(status, dict):
            status = {}
    except (OSError, ValueError):
        status = {}
    now = journal.utc_now()
    status["last_attempt"] = now
    if report.problem:
        if not status.get("problem") or not status.get("failing_since"):
            status["failing_since"] = now  # the first try of this run of failures
        status.update(problem=report.problem, problem_status=report.status, problem_kind=report.problem_kind)
    else:
        status.update(last_success=now, problem=None, problem_status=None, problem_kind=None, failing_since=None)
    status["unsent"] = pending
    status["unresolved_rejections"] = report.unresolved
    status["set_aside"] = report.set_aside
    try:
        write_text_atomic(path, json.dumps(status, indent=2) + "\n")
    except OSError:
        pass


def read_status() -> dict[str, Any]:
    try:
        status = json.loads(read_text(folder() / "status.json"))
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def sync_now(store: Store, *, agent: str | None = None, remote: RemoteClient | None = None) -> SyncReport:
    """One sync with the server, unless another is running; never raises for the server's sake."""

    report = SyncReport()
    connection = load()
    if connection is None:
        report.problem = "this computer is not connected to a KnowItAll2 server"
        return report
    remote = remote or client_for(connection, agent)
    if remote is None:
        report.problem = "no agent on this computer has a key for the server yet"
        return report
    try:
        with SyncLock():
            try:
                for recovery in range(ROUNDS):
                    try:
                        # Each retry discards in-flight page state and starts
                        # from the durable witness, including acknowledged pushes.
                        remote.history_enabled = True
                        _history_context(store, remote)
                        hello = remote.hello()
                        remote.history_enabled = hello.get("history_tokens") == 1
                        columns = hello.get("columns") or {}
                        if not remote.history_enabled:
                            # A server that no longer keeps history (an older version put back) is synced as
                            # before history, with every base kept; its epoch and newest change still show a
                            # database put back.
                            sync.forget_history(store)
                        reason = sync.resend_reason(store, hello)
                        if reason is not None:
                            sync.send_everything_again(store, forget_before=_days_ago(30))
                            report.resent = True
                            # One that went back in any round decides what the user is told.
                            if report.resent_reason != "went_back":
                                report.resent_reason = reason
                        sync.keep_epoch(store, hello)
                        # Mixed versions: what an older version here skipped is fetched again, and what went to an
                        # older server without its new columns is sent again.
                        sync.refetch_after_upgrade(store)
                        sync.resend_for_new_server_columns(store, columns)
                        for _ in range(ROUNDS):
                            report.received += pull(store, remote)
                            sent, refused = push(store, remote, columns)
                            report.sent, report.refused = report.sent + sent, report.refused + refused
                            if sent:
                                report.received += pull(store, remote)
                            report.uses += push_usage(store, remote)
                            if not _again():
                                break
                        break
                    except HistoryLost:
                        # Nothing was applied: go on as before history, keeping every base.
                        sync.forget_history(store)
                        if recovery == ROUNDS - 1:
                            raise RemoteError("the server stopped keeping history during sync; sync will retry "
                                              "later") from None
                    except HistoryChanged:
                        sync.send_everything_again(store, forget_before=_days_ago(30))
                        report.resent, report.resent_reason = True, "went_back"
                        if recovery == ROUNDS - 1:
                            raise RemoteError("the server's history kept changing; sync will retry later") from None
            except RemoteError as exc:
                report.problem, report.status = str(exc), exc.status
                # A proxy's 502, 503 or 504 says the server itself is not answering.
                report.problem_kind = "unreachable" if exc.status in (None, 502, 503, 504) else "refused"
                if exc.status == 401:
                    journal.problem("sync", "the server no longer accepts this computer's key: the agent may "
                                            "have been removed on the server's page")
            except sync.SyncError as exc:
                report.problem = f"the server sent something this computer could not use: {exc}"
                report.problem_kind = "data"
                journal.problem("sync", report.problem)
            except sqlite3.Error as exc:
                report.problem = f"the memory store on this computer failed during the sync: {exc}"
                report.problem_kind = "store"
                journal.problem("sync", report.problem)
    except LockBusy:
        (folder() / "sync.again").touch()
        report.skipped = True
        return report
    report.unresolved = len(sync.rejections(store))
    report.set_aside = len(sync.set_aside(store))
    write_status(report, pending=sync.has_pending(store))
    if not report.problem:
        from .device import send as send_report

        send_report(remote)   # what this computer is doing, for the server's dashboard; never raises
        from .update_check import maybe_update

        maybe_update()   # a new version, or the server's request to update, starts it in the background; never raises
    if report.sent or report.received or report.refused or report.resent:
        journal.record(store, "sync", report.describe(), outcome="problem" if report.problem or report.unresolved else "ok",
                       agent=remote.agent, details={"sent": report.sent, "received": report.received,
                                                    "refused": report.refused})
    return report


def nudge(agent: str | None, *, store: Store | None = None, pull: bool = True,
          launcher: Callable[..., object] = subprocess.Popen, now: float | None = None) -> bool:
    """Start a sync in the background when this computer is connected and one is due; never raises.

    Due: this computer has unsent changes, or (``pull``) the last start was
    over a minute ago. Cheap when not connected: one file check.
    """

    try:
        if not is_connected():
            return False
        moment = time.time() if now is None else now
        stamp = folder() / "last-start"
        try:
            pull_due = pull and moment - stamp.stat().st_mtime >= PULL_EVERY_SECONDS
        except OSError:
            pull_due = pull
        if not pull_due and not _has_changes(store):
            return False
        if SyncLock().busy():
            (folder() / "sync.again").touch()
            return False
        from .hooks import _detached_options, _learner_environment

        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        log = open(folder() / "last-sync.log", "w", encoding="utf-8")
        try:
            launcher(
                [sys.executable, "-B", "-P", "-m", "knowitall2", "sync", "--quiet",
                 *(["--agent", agent] if agent else [])],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(data_home()),
                env=_learner_environment(), close_fds=True, **_detached_options(),
            )
        finally:
            log.close()
        return True
    except Exception as exc:
        journal.problem("sync", f"a sync could not start: {type(exc).__name__}: {exc}")
        return False


def _has_changes(store: Store | None) -> bool:
    """Whether this computer has changes to send; read on the store opened only to read, so a hook never waits
    on another process's write lock (review 2026-10-24, F-25). A store that cannot be read says no: the
    minute's fetch still starts a sync."""

    if store is not None:
        return sync.has_pending(store)
    try:
        opened = Store.open_read_only(database_path())
    except StoreError:
        return False
    try:
        return sync.has_pending(opened)
    except sqlite3.Error:
        return False
    finally:
        opened.close()


class Turn:
    """This computer's turn at tidying up the shared memory (``maintenance_turn``); true while it has one.

    ``still_ours`` is asked before each step that calls a model or changes the memory: it renews the turn once
    half of it has passed, and is false once the turn is gone, so a long tidy-up never goes on after another
    computer may have taken over.
    """

    def __init__(self, granted: bool, *, remote: Any = None, grant: str | None = None, home: Path | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.granted, self.remote, self.grant, self.home, self._clock = granted, remote, grant, home, clock
        self.renewed_at = clock()
        # Kept when the turn ends without its changes confirmed on the server (``working`` without
        # ``published``, or ``hold_until_it_runs_out``), whatever ended it, an error included: the lease then
        # runs out on its own, and this computer's ordinary syncs send them meanwhile, before another computer
        # can plan.
        self.keep = False
        self.unpublished = False

    def working(self) -> None:
        """The turn may change the memory from now on: it is let go only once ``published``."""
        self.unpublished = True

    def published(self) -> None:
        self.unpublished = False

    def hold_until_it_runs_out(self) -> None:
        self.keep = True

    def __bool__(self) -> bool:
        return self.granted

    def renew(self) -> bool:
        """Hold the same turn for another ``LEASE_SECONDS``; false (and the turn is over) when it cannot."""

        if not self.granted:
            return False
        if self.remote is None:
            return True   # not connected: the turn is this computer's alone
        try:
            answer = self.remote.lease(LEASE_NAME, seconds=LEASE_SECONDS, grant=self.grant)
        except RemoteError:
            answer = {}
        self.granted = bool(answer.get("granted"))
        if self.granted:
            self.renewed_at = self._clock()
        return self.granted

    def still_ours(self) -> bool:
        if not self.granted:
            return False
        if self.remote is None or self._clock() - self.renewed_at < LEASE_SECONDS / 2:
            return True
        return self.renew()


_turns: list[Turn] = []   # the turns held now by this process, innermost last


@contextmanager
def maintenance_turn() -> Iterator[Turn]:
    """Whether this computer may tidy up the memory now: always when not connected; when connected,
    only while it holds the server's maintenance lease (and not at all when the server cannot be reached,
    so two computers working offline never both tidy up)."""

    connection = load()
    if connection is None:
        turn = Turn(True, home=folder())
        _turns.append(turn)
        try:
            yield turn
        finally:
            _turns.remove(turn)
        return
    remote = client_for(connection, None)
    answer: dict[str, Any] = {}
    if remote is not None:
        try:
            answer = remote.lease(LEASE_NAME, seconds=LEASE_SECONDS, want_grant=True)
        except RemoteError:
            answer = {}
    grant = answer.get("grant") if isinstance(answer.get("grant"), str) else None
    turn = Turn(bool(answer.get("granted")), remote=remote, grant=grant, home=folder())
    taken = turn.granted
    _turns.append(turn)
    try:
        yield turn
    finally:
        _turns.remove(turn)
        if taken and remote is not None and not (turn.keep or turn.unpublished):
            try:
                remote.lease(LEASE_NAME, release=True, grant=grant)
            except RemoteError:
                pass


def renew_maintenance_turn() -> bool:
    """Hold the maintenance lease for another ``LEASE_SECONDS``, between the steps of a long tidy-up.

    True while this computer still holds the same turn (``Turn.renew``), or when not connected.
    """

    home = folder()
    turn = next((turn for turn in reversed(_turns) if turn.home == home), None)
    if turn is not None:
        return turn.renew()
    connection = load()
    if connection is None:
        return True
    remote = client_for(connection, None)
    try:
        return remote is not None and bool(remote.lease(LEASE_NAME, seconds=LEASE_SECONDS).get("granted"))
    except RemoteError:
        return False


def share_quietly(store: Store, *, agent: str | None = None) -> SyncReport | None:
    """A sync for the learner and other background work: nothing when not connected, never raises."""

    if not is_connected():
        return None
    try:
        return sync_now(store, agent=agent)
    except (StoreError, sqlite3.Error, OSError) as exc:
        journal.problem("sync", f"the sync failed: {type(exc).__name__}: {exc}")
        try:
            if store.connection.in_transaction:  # the caller goes on with this store; never leave it locked
                store.connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return None


# --- Connecting and disconnecting ---


def connect(
    store: Store, address: str, agent: str, code: str, *, upload: bool, replace: bool = False,
    remote_factory: Callable[..., RemoteClient] = RemoteClient,
) -> dict[str, Any]:
    """Connect one agent on this computer to a server with its join code.

    The first agent connects the computer: changes are noted from now on;
    this computer's memory is noted as changed, to be sent, when ``upload``
    (the server keeps one copy of anything it already has), or set aside
    when ``replace`` (a backup of the database is kept beside it); then a
    first sync sends what is noted and fetches the server's memory. What it
    does not finish stays noted, and a later sync carries on. A later agent
    only gets its own key. Nothing changes here unless the server accepts the
    join code.
    """

    address = normalize_address(address)
    existing = load()
    if existing is not None and existing.address != address:
        raise ConnectError(f"this computer is already connected to {existing.address}; disconnect it first")
    remote = remote_factory(address, agent=agent)
    try:
        health = remote.health()
        if health.get("api") != API_VERSION:
            raise ConnectError(
                f"the server speaks version {health.get('api')} of KnowItAll2's sharing and this computer "
                f"version {API_VERSION}; update whichever is older (the server is KnowItAll2 {health.get('version')})"
            )
        joined = remote.join(code)
    except RemoteError as exc:
        raise ConnectError(str(exc)) from None
    save_key(agent, joined["key"])
    report: dict[str, Any] = {"agent": agent, "connection": joined.get("connection"), "first": existing is None,
                              "uploaded": 0, "received": 0}
    if existing is not None:
        return report
    with store.transaction():
        store.connection.execute("DELETE FROM changes")
        store.connection.execute("DELETE FROM sync_seen")
        sync.archive_rejections(store)
        # A new id for the operations sent from now on, so the answers the server keeps for an earlier
        # connection's operations are never taken for this one's.
        store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.SOURCE_KEY,))
        store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.EPOCH_KEY,))
        store.set_meta(sync.CURSOR_KEY, "0")
        # Fetched from the start under this version: nothing skipped to fetch again after it.
        from .store import SCHEMA_VERSION
        store.set_meta(sync.FETCHED_SCHEMA_KEY, str(SCHEMA_VERSION))
        store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.SERVER_COLUMNS_KEY,))
        store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.HISTORY_KEY,))
        store.connection.execute("DELETE FROM sync_replay")
        last_use = store.connection.execute("SELECT COALESCE(MAX(seq), 0) FROM usage").fetchone()[0]
        store.set_meta(USAGE_CURSOR_KEY, str(last_use))
    if replace and not upload:
        report["backup"] = str(set_aside(store))
    sync.set_tracking(store, True)
    # Sent as ordinary changes, parents first. Without ``upload``, the projects this computer already had go
    # too, so memories saved here under them can follow.
    with store.transaction():
        for name in SYNCED_TABLES if upload else ("projects",):
            if name not in sync.SERVER_WRITTEN_TABLES:
                sync.note_all(store, name)
    # Last: only a computer that notes its changes counts as connected, so a failure above (such as a database
    # held by another process) leaves it as it was, and running the command again connects it in full.
    write_text_atomic(folder() / "connection.json",
                      json.dumps({"address": address, "connected_at": journal.utc_now()}, indent=2) + "\n")
    try:
        _history_context(store, remote)
        hello = remote.hello()
        remote.history_enabled = hello.get("history_tokens") == 1
        sent, refused = push(store, remote, hello.get("columns") or {})
        if upload:
            report["uploaded"], report["refused"] = sent, refused
        report["received"] = pull(store, remote)
    except RemoteError as exc:
        report["problem"] = str(exc)
    except sync.SyncError as exc:
        report["problem"] = f"the server sent something this computer could not use: {exc}"
        journal.problem("sync", report["problem"])
    except sqlite3.Error as exc:
        report["problem"] = f"the memory store on this computer failed during the first sync: {exc}"
        journal.problem("sync", report["problem"])
    return report


# What "use only the server's memory" clears here. Projects stay: their folders on this computer belong to them.
_SET_ASIDE = ("record_notes", "question_stages", "agent_tasks", "reviews", "questions", "records", "systems")


def set_aside(store: Store) -> Path:
    """Back the database up beside itself, then clear the shared memory here so the server's takes its place.

    Each backup has its own name, so connecting this way again never overwrites the memories set aside before.
    """

    base = f"knowitall2.pre-server-backup-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    path = database_path().with_name(f"{base}.db")
    number = 2
    while path.exists():
        path = database_path().with_name(f"{base}-{number}.db")
        number += 1
    target = sqlite3.connect(str(path))
    try:
        store.connection.backup(target)
    finally:
        target.close()
    with store.transaction():
        for name in _SET_ASIDE:
            store.connection.execute(f"DELETE FROM {name}")
    return path


def remove_agent(store: Store, agent: str) -> bool:
    """Forget one agent's key here; when it was the last, the computer keeps its memory here only again.

    Returns True when the computer was disconnected.
    """

    (folder() / "keys" / f"{_agent_file(agent)}.key").unlink(missing_ok=True)
    connection = load()
    if connection is not None and not connection.keys:
        disconnect(store)
        return True
    return False


def describe_status(*, check: bool = True, timeout: float = 3.0) -> tuple[bool, list[str]]:
    """Plain lines about this computer's sharing, and whether all is well; asks the server when ``check``."""

    connection = load()
    if connection is None:
        return True, ["This computer keeps its memory here only; it is not connected to a KnowItAll2 server."]
    lines = [f"Connected to the KnowItAll2 server at {connection.address}."]
    agents = ", ".join(sorted(connection.keys)) or "none"
    lines.append(f"Agents here with a key: {agents}.")
    healthy = bool(connection.keys)
    status = read_status()
    if status.get("last_success"):
        lines.append(f"Last synced: {status['last_success']}.")
    if status.get("unsent"):
        lines.append("Some changes made here have not reached the server yet; they are sent at the next sync.")
    if status.get("unresolved_rejections"):
        healthy = False
        lines.append(f"{status['unresolved_rejections']} rejected change(s) need attention; use knowitall2 sync --rejections.")
    if status.get("set_aside"):
        lines.append(f"{status['set_aside']} row(s) from the server are set aside until this computer can use them "
                     "(an update of KnowItAll2 usually lets them in); they are tried again at every sync.")
    # The last sync's own problem is always shown, even when the server answers now: reachable is not working
    # (review 2026-10-24, R3 group fix 4).
    if status.get("problem"):
        lines.append(f"The last sync did not work: {status['problem']}")
        if sync_stuck(status):
            healthy = False
            since = status.get("last_success")
            lines.append(("No sync has worked since " + since if since else "No sync has worked for over an hour")
                         + ", though it keeps trying; run knowitall2 sync to see the error.")
    warning = plain_http_warning(connection.address)
    if warning:
        lines.append(f"Note: {warning}")
    if not connection.keys:
        lines.append("No agent here has a key. Connect one with a join code from the server's page.")
    if check and connection.keys:
        remote = client_for(connection, None, timeout=timeout)
        assert remote is not None
        try:
            hello = remote.hello()
            lines.append(f"The server answers: KnowItAll2 {hello.get('version')}, {hello.get('memories')} memories.")
            if hello.get("api") != API_VERSION:
                healthy = False
                lines.append(f"The server speaks version {hello.get('api')} of KnowItAll2's sharing and this computer "
                             f"version {API_VERSION}; update whichever is older.")
        except RemoteError as exc:
            healthy = False
            if exc.status == 401:
                lines.append("The server no longer accepts this computer's key: the agent was removed on the "
                             "server's page. Make a new join code there and run: knowitall2 server connect")
            else:
                lines.append(f"The server cannot be reached right now ({exc}). Memories saved here wait and are "
                             "sent when it is back.")
    return healthy, lines


def sync_stuck(status: dict[str, Any], *, now: float | None = None) -> bool:
    """Whether syncing is not working: every try for an hour has failed, the last one included.

    The hour runs from the first failed try since the last sync that worked (or, in a status file from before
    that was kept, from the last sync that worked).
    """

    if not status.get("problem"):
        return False
    start = _seconds(status.get("failing_since")) or _seconds(status.get("last_success"))
    moment = time.time() if now is None else now
    return start is not None and moment - start >= STUCK_SECONDS


def _seconds(stamp: object) -> float | None:
    from datetime import datetime, timezone

    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def disconnect(store: Store) -> None:
    """Keep this computer's memory here only again: its copy stays, the keys and noted changes go."""

    sync.set_tracking(store, False)
    with store.transaction():
        store.connection.execute("DELETE FROM changes")
        store.connection.execute("DELETE FROM sync_seen")
        store.connection.execute("DELETE FROM sync_replay")
        sync.archive_rejections(store)
        store.connection.execute("DELETE FROM meta WHERE key IN (?, ?, ?)",
                                 (sync.CURSOR_KEY, USAGE_CURSOR_KEY, sync.HISTORY_KEY))
    keys = folder() / "keys"
    for path in keys.glob("*.key"):
        path.unlink(missing_ok=True)
    for name in ("connection.json", "status.json", "sync.again", "last-start"):
        (folder() / name).unlink(missing_ok=True)


# --- The command ---


def run_command(arguments: argparse.Namespace) -> int:
    """``knowitall2 sync``: sync with the server now."""

    resolving = any(getattr(arguments, name, None) for name in ("rejections", "retry_rejected", "dismiss_rejected"))
    if not is_connected() and not resolving:
        if not arguments.quiet:
            print("This computer keeps its memory here only; it is not connected to a KnowItAll2 server.")
        return 0
    try:
        store = Store.open(database_path())
    except StoreError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    try:
        if resolving:
            if getattr(arguments, "rejections", False):
                print(json.dumps([{key: value for key, value in item.items() if key != "operation"}
                                  for item in sync.rejections(store)], indent=2))
                archived = json.loads(store.get_meta(sync.ARCHIVED_REJECTIONS_KEY) or "[]")
                if archived:
                    print("Archived refusals from earlier connections (not retried):")
                    print(json.dumps([{key: value for key, value in item.items() if key != "operation"}
                                      for item in archived], indent=2))
            else:
                identifier = arguments.retry_rejected or arguments.dismiss_rejected
                with SyncLock():
                    sync.resolve_rejection(store, identifier, retry=bool(arguments.retry_rejected))
                    status = read_status()
                    status["unresolved_rejections"] = len(sync.rejections(store))
                    write_text_atomic(folder() / "status.json", json.dumps(status, indent=2) + "\n")
                print("Rejection resolved locally; the next sync will send the correction or fetch the server version.")
            return 0
        report = sync_now(store, agent=arguments.agent)
    except sync.SyncError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    except LockBusy:
        print("A sync is running; no rejection was changed. Retry when it finishes.")
        return 1
    finally:
        store.close()
    print(report.describe())
    return 1 if report.problem and not arguments.quiet else 0
