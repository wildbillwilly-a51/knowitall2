"""What the server exchanges with computers: changes in and out, usage, the lease, and full copies.

The server has the final word on what it accepts:

- It checks every row like a computer would (``sync.check_row``) and screens
  new or changed free text for secrets again (``sync.screen_row``).
- A new memory that another computer already saved is kept as replaced by
  the first one, so one memory stays one memory.
- A row exactly as the server already has it (such as a computer sending
  its whole memory again on reconnecting) is accepted and changes nothing.
- When another agent changed a row since the sender last saw it, the newer
  version wins by the row's own time, and the disagreement is kept in
  ``server_conflicts``. A version's time counts for no later than a few
  minutes after the server got it, so a computer whose clock runs ahead
  cannot win every later disagreement.
- A deletable row's delete is a boundary between its versions: a change
  based on a version from before the row's last delete loses to it, whether
  the row is gone or was made again since (``kept_newer``, with the row as
  it is, or ``deleted``). Each key's last delete outlives the daily tidy.
- An operation sent twice gets its first answer again. An applied one says
  the row's change number on the server (``seq``), so the sender's next
  change of it is based on that version, whichever agent's key sends it.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from ..quotes import same_statement_text
from ..store import BY_KEY, ERASED_REASON, SYNCED_TABLES, Store, SyncedTable
from ..sync import (SERVER_WRITTEN_TABLES, SyncError, check_key, check_row, delete_row, parent_links, read_row, screen_row, stamp,
                    table_for, write_row, history_witness, valid_lineage)
from . import HISTORY_TRIGGER, later, programs

MAX_OPERATIONS = 500
LEASE_SECONDS = (60, 4 * 60 * 60)
DUPLICATE_REASON = "the same memory was already saved from another computer"
# How far a computer's clock may run ahead of the server's before its rows' times stop counting as later.
CLOCK_SKEW_SECONDS = 5 * 60
EPOCH_KEY = "server.epoch"
RUN_KEY = "server.run"
# Beside the database, outside it: a database put back from a backup, or a new one, does not match it.
RUN_MARKER = "server-run"


def begin_run(store: Store, home: Path, *, now: str) -> str:
    """Note this start of the server, and return its epoch: the id of this run of its memory.

    Computers keep the epoch, and a change tells them the server's memory
    went back (a backup put back, a new volume), so they send theirs again.
    The database and a file beside it hold the same run id; when they
    differ, or the database has no epoch yet, this database is not the one
    that last ran here, and a new epoch begins. A backup's run id is never
    a running server's (``backups.copy_database``), so a backup put back
    always begins one. A whole-volume restore can preserve both markers and
    reuse change numbers; clients detect that with their durable high-water
    history witness, not with this epoch alone.

    A backup put back would also bring back what the owner has since taken from other programs, so those wait
    until the owner has looked (``programs.pause_all``).
    """

    marker = home / RUN_MARKER
    try:
        on_disk = marker.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        on_disk = None
    run = "r-" + uuid.uuid4().hex[:16]
    with store.transaction():
        epoch = store.get_meta(EPOCH_KEY)
        recorded = store.get_meta(RUN_KEY)
        # A database without an epoch (new, or from before epochs) begins one; a computer that never kept an
        # epoch just keeps this one, so only a computer that saw another epoch sends its memory again.
        put_back = recorded is not None and recorded != on_disk
        if put_back:
            programs.pause_all(store.connection, now=now)
        if epoch is None or put_back:
            epoch = "e-" + uuid.uuid4().hex[:16]
            store.set_meta(EPOCH_KEY, epoch)
        store.set_meta(RUN_KEY, run)
    try:
        temporary = marker.with_name(marker.name + ".tmp")
        temporary.write_text(run + "\n", encoding="ascii")
        temporary.replace(marker)
    except OSError:
        pass  # the next start then begins a new epoch, which only makes computers send their memory again
    return epoch


def apply_operations(
    store: Store, connection_id: str, operations: Sequence[object], *, now: str, parents: bool = False,
    transitions: bool = False, lineage: bool = False,
) -> list[dict[str, Any]]:
    """Apply one batch from one connection, in order; one answer per operation.

    A rejected operation changes nothing and does not stop the rest. ``parents``: a new row, or a row moved to
    another parent, whose parent (``SyncedTable.parents``) the server does not have is refused, to be sent again
    (``code`` "missing_parent"), as SQLite's own link refuses a memory without its project. Only computers that
    ask get it (review 2026-10-24, F-14): an older one would send such a row again at every sync, since it does
    not know to send the parent first or to set the row aside when the parent was refused.

    ``transitions``: a memory newly marked replaced by another waits until the replacement is on the server, and
    until the change of the replacement it names (its operation's ``after``) was accepted (``code``
    "missing_successor", sent again); one whose replacement change the server kept a newer version over is
    refused. Only computers that ask get it (review finding F8, 2026-12-02), as for ``parents``. A replacement
    that would make a loop is refused for every computer.

    ``lineage`` (a checked push, F-11): an operation's ``lineage``, the server's versions of the row its sender's
    copy is built on (newest first, each [number, token]), gives its base: the newest of them this server still
    has. After the server's history was put back, a change it had accepted on a version it still holds keeps
    that base; a number it gave out again for something else does not count. Each answer's number comes with
    its token.
    """

    if len(operations) > MAX_OPERATIONS:
        raise SyncError(f"send at most {MAX_OPERATIONS} changes at once")
    connection = store.connection
    answers = []
    kept_arrival: list[tuple[int, str]] = []
    with store.transaction():
        store.set_meta(BY_KEY, connection_id)
        before = connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
        tokens = _has_tokens(connection)
        for operation in operations:
            if lineage and tokens:
                operation = _base_from_lineage(connection, operation)
            answer = _apply_one(store, connection_id, operation, now, parents=parents, transitions=transitions,
                                kept_arrival=kept_arrival)
            if tokens and isinstance(answer.get("seq"), int) and not isinstance(answer["seq"], bool):
                token = connection.execute("SELECT token FROM changes WHERE seq = ?", (answer["seq"],)).fetchone()
                if token is not None and token[0]:
                    answer["token"] = token[0]
            answers.append(answer)
        # When the server got each version, by its own clock, for weighing that version's time later; a version
        # that only took in another's evidence keeps the time its own version arrived (F3).
        connection.execute("UPDATE changes SET at = ? WHERE seq > ? AND seq NOT IN (SELECT value FROM json_each(?))",
                           (now, before, json.dumps([seq for seq, _ in kept_arrival])))
        connection.execute("DELETE FROM meta WHERE key = ?", (BY_KEY,))
    return answers


def _has_tokens(connection: sqlite3.Connection) -> bool:
    return "token" in {row[1] for row in connection.execute("PRAGMA table_info(changes)")}


def _base_from_lineage(connection: sqlite3.Connection, operation: object) -> object:
    """The operation with the base its lineage gives (``apply_operations``): the newest version in it whose number
    this server holds for the same row with the same token (for a delete, only the version it ended). The newest
    one, sent as the base too and missing but no later than the row's newest change here, was tidied away in this
    same history and stays the base, as it would without a lineage. None found: no base."""

    if not isinstance(operation, dict) or not valid_lineage(operation.get("lineage")):
        return operation
    name, key = operation.get("table"), operation.get("key")
    if not isinstance(name, str) or not isinstance(key, str):
        return operation
    resolved = {field: value for field, value in operation.items() if field not in ("base", "lineage")}
    newest = _latest_seq(connection, name, key)
    # A delete counts only on the version it ended: an older one the server holds again is not what it deleted.
    # Its sender's own delete, noted first, is passed over to that version.
    pairs = operation["lineage"]
    if operation.get("op") == "delete":
        ended = next((pair for pair in pairs if len(pair) == 2), None)
        pairs = [ended] if ended is not None else []
    for index, (seq, token, *_) in enumerate(pairs):
        found = connection.execute("SELECT tbl, key, token FROM changes WHERE seq = ?", (seq,)).fetchone()
        if found is None:
            # Tidied away in this same history: only a change based on it here (its base sent with it) keeps it.
            # A version sent again after a restore has no base, and counts only by its exact token: a number the
            # restored server gave out again and tidied away proves nothing.
            if index == 0 and operation.get("base") == seq and seq <= newest:
                resolved["base"] = seq
                break
            continue
        if tuple(found) == (name, key, token):
            resolved["base"] = seq
            break
    return resolved


def _apply_one(store: Store, connection_id: str, operation: object, now: str, *, parents: bool = False,
               transitions: bool = False, kept_arrival: list[tuple[int, str]] | None = None) -> dict[str, Any]:
    connection = store.connection
    op_id = operation.get("op_id") if isinstance(operation, dict) else None
    if not isinstance(op_id, str) or not op_id or len(op_id) > 200:
        return {"op_id": op_id if isinstance(op_id, str) else None, "result": "rejected",
                "reason": "each change needs an op_id of at most 200 characters"}
    earlier = connection.execute("SELECT result FROM server_applied WHERE op_id = ?", (op_id,)).fetchone()
    if earlier is not None:
        return {"op_id": op_id, **json.loads(earlier[0])}
    connection.execute("SAVEPOINT operation")
    try:
        answer = _apply_change(store, connection_id, operation, now, parents=parents, transitions=transitions,
                               kept_arrival=kept_arrival)
    except (SyncError, sqlite3.IntegrityError) as exc:
        connection.execute("ROLLBACK TO operation")
        connection.execute("RELEASE operation")
        # Not remembered: the same operation may succeed later, such as once its project has arrived.
        refused: dict[str, Any] = {"op_id": op_id, "result": "rejected", "reason": _plain_reason(exc),
                                   "retry": isinstance(exc, sqlite3.IntegrityError) and "FOREIGN KEY" in str(exc)}
        if isinstance(exc, InvalidBase):
            refused.update(code="invalid_base", retry=True)
        elif isinstance(exc, MissingParent):
            refused.update(code="missing_parent", retry=True)
        elif isinstance(exc, SuccessorPending):
            refused.update(code="missing_successor", retry=True)
        current = _current(connection, operation)
        if current is not None:
            refused["row"], refused["seq"] = current
        return refused
    if answer["result"] == "applied":
        # Older computers ignore it; a newer one bases its next change of the row on it.
        seq = _latest_seq(connection, operation["table"], operation["key"])
        if seq:
            answer["seq"] = seq
        current = _current(connection, operation)
        requested = operation.get("row")
        if current is not None and isinstance(requested, dict) and any(
            column in current[0] and current[0][column] != value for column, value in requested.items()
        ):
            # Normalization may keep stronger authority or avoid a duplicate
            # cycle without creating a new change. Return the actual row even
            # when the sender's pull cursor already passed its change number.
            answer["row"] = current[0]
    connection.execute(
        "INSERT INTO server_applied (op_id, connection_id, result, at) VALUES (?, ?, ?, ?)",
        (op_id, connection_id, json.dumps(answer), now),
    )
    connection.execute("RELEASE operation")
    return {"op_id": op_id, **answer}


# What only the server writes once it polls the links (docs/source-identity-design.md, "Who decides").
SERVER_WRITTEN = SERVER_WRITTEN_TABLES


def _server_owned(connection: sqlite3.Connection, name: str, existing: dict[str, Any] | None,
                  incoming: object) -> bool:
    if name in SERVER_WRITTEN:
        return True
    if name != "observations":
        return False
    origins = {row.get("origin") for row in (existing, incoming if isinstance(incoming, dict) else None) if row}
    origins.discard(None)
    if not origins:
        return False
    # The server's own list of links lives beside its database, so a database put back from a backup taken before a
    # link moved here still knows the link is polled here.
    from .. import sources

    if origins & {item["id"] for item in sources.links() if item.get("enabled") is not False}:
        return True
    marks = ",".join("?" * len(origins))
    return connection.execute(f"SELECT 1 FROM source_links WHERE id IN ({marks}) AND poll > 0 LIMIT 1",
                              tuple(origins)).fetchone() is not None


def _latest_seq(connection: sqlite3.Connection, name: str, key: str) -> int:
    return int(connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes WHERE tbl = ? AND key = ?",
                                  (name, key)).fetchone()[0])


def _last_delete(connection: sqlite3.Connection, name: str, key: str) -> int:
    """The change number of the row's last delete (kept through ``tidy``), or 0. Deletes kept from before 0.12.16
    are those that were still a row's newest change; older ones were tidied away and are unknown."""

    return int(connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes WHERE tbl = ? AND key = ? "
                                  "AND op = 'delete'", (name, key)).fetchone()[0])


def _current(connection: sqlite3.Connection, operation: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    """The server's own version of the row an operation names, and its newest change number, if it has one."""

    table = SYNCED_TABLES.get(operation.get("table")) if isinstance(operation.get("table"), str) else None
    key = operation.get("key")
    if table is None or not isinstance(key, str):
        return None
    row = read_row(connection, table, key)
    if row is None:
        return None
    return row, _latest_seq(connection, table.name, key)


def _plain_reason(error: Exception) -> str:
    if isinstance(error, sqlite3.IntegrityError):
        text = str(error)
        if "FOREIGN KEY" in text:
            return "it refers to something the server does not have yet, such as its project"
        return f"the server's store refused it: {text}"
    return str(error)


class InvalidBase(SyncError):
    """A client can safely forget this row's claimed revision and resend for conflict resolution."""


class MissingParent(SyncError):
    """The row belongs to a row the server does not have yet: send that one, then this again."""


class SuccessorPending(SyncError):
    """The memory is newly marked replaced by one the server does not have yet, or by a change of it the server
    has not accepted: send that one, then this again (``transitions``)."""


def _apply_change(store: Store, connection_id: str, operation: dict[str, Any], now: str, *, parents: bool = False,
                  transitions: bool = False, kept_arrival: list[tuple[int, str]] | None = None) -> dict[str, Any]:
    connection = store.connection
    table = table_for(operation.get("table"))
    key = check_key(operation.get("key"))
    base = operation.get("base")
    if base is not None and (isinstance(base, bool) or not isinstance(base, int)):
        raise SyncError("base must be a change number")
    existing = read_row(connection, table, key)
    if base is not None and (base < 0 or base > _latest_seq(connection, table.name, key)):
        raise InvalidBase("base must be a nonnegative revision no later than this row's server revision")
    if _server_owned(connection, table.name, existing, operation.get("row")):
        # Linked sources are polled here, and only here writes what they report and what identifies it: a computer
        # that polled a link before it moved, or sends its whole memory again, never overwrites it.
        connection.execute(
            "INSERT INTO server_conflicts (at, tbl, key, connection_id, outcome, incoming, kept) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now, table.name, key, connection_id, "existing", json.dumps(operation.get("row"), ensure_ascii=False),
             json.dumps(existing, ensure_ascii=False)))
        if existing is not None:
            return {"result": "kept_newer", "row": existing, "seq": _latest_seq(connection, table.name, key)}
        raise SyncError(f"{table.name} are written only by the server that polls the linked sources")
    if operation.get("op") == "delete":
        if not table.deletable:
            raise SyncError(f"{table.name} are never deleted")
        if existing is None:
            return {"result": "applied"}  # already gone: a repeated or crossed delete settles
        # A delete has no version of its own to weigh, so it applies only to the exact revision its sender
        # last saw. Otherwise a computer that is behind would erase a newer receipt (2026-12-02 review). Any
        # connection's later write counts, including the sender's own from an earlier push or another of its
        # agents: only the revision number shows which version the delete was based on.
        revision = _latest_seq(connection, table.name, key)
        if (base if base is not None else 0) != revision:
            connection.execute(
                "INSERT INTO server_conflicts (at, tbl, key, connection_id, outcome, incoming, kept) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, table.name, key, connection_id, "existing",
                 json.dumps({"op": "delete", "base": base}), json.dumps(existing, ensure_ascii=False)),
            )
            return {"result": "kept_newer", "row": existing, "seq": revision}
        delete_row(connection, table, key)
        return {"result": "applied"}
    if operation.get("op") != "upsert":
        raise SyncError("op must be upsert or delete")
    if table.deletable:
        # A version made before the row's last delete belongs to the generation that delete ended: a computer
        # that had not seen the delete would bring it back, such as a failure count after the review that
        # cleared it completed. Its sender learns of the delete instead.
        deleted = _last_delete(connection, table.name, key)
        if deleted and (base if base is not None else 0) < deleted:
            connection.execute(
                "INSERT INTO server_conflicts (at, tbl, key, connection_id, outcome, incoming, kept) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, table.name, key, connection_id, "existing",
                 json.dumps({"op": "upsert", "base": base, "deleted": deleted}),
                 json.dumps(existing if existing is not None else {"deleted": deleted}, ensure_ascii=False)),
            )
            if existing is not None:
                return {"result": "kept_newer", "row": existing, "seq": _latest_seq(connection, table.name, key)}
            return {"result": "kept_newer", "deleted": True, "seq": deleted}
    row = check_row(table, key, operation.get("row"), existing=existing)
    # Only new or changed text is screened: retiring or replacing a memory kept
    # since before the screening knew its shape must never be refused.
    if table.name == "records":
        replacement = row.get("superseded_by")
        if existing is not None and row.get("status") == "superseded" and replacement:
            target = read_row(connection, table, replacement)
            # A same-text promotion may arrive as a new id followed by a
            # replacement of the old id. If the new id was folded into the
            # old one, that replacement must not turn the pair into a cycle.
            if (target is not None and target.get("retired_reason") == DUPLICATE_REASON
                    and target.get("superseded_by") == key and _same_memory(existing, target)):
                row.update(status=existing["status"], superseded_by=existing["superseded_by"],
                           retired_reason=existing["retired_reason"])
    # Every shared table's free text, as a computer's store screens it (review 2026-10-24, F-16): new or changed
    # memory content with a secret is refused, and a secret in a reason or finding is redacted. The sender gets
    # the redacted row back with the answer.
    row = screen_row(table, row, existing)
    if parents:
        for column, parent in parent_links(table):
            value = row.get(column)
            if (isinstance(value, str) and (existing is None or existing.get(column) != value)
                    and read_row(connection, parent, value) is None):
                raise MissingParent(f"it belongs to {parent.name} {value}, which the server does not have yet")
    if table.name == "records":
        _check_replacement(connection, table, key, existing, row, operation.get("after"), transitions=transitions,
                           successor_content=operation.get("successor_content"))
    if existing is None:
        if table.name == "records" and row.get("status") == "active" and row.get("content_hash"):
            candidates = connection.execute(
                "SELECT id FROM records WHERE content_hash = ? AND status = 'active' AND id != ? ORDER BY seq",
                (row["content_hash"], key),
            ).fetchall()
            first = next((found for candidate in candidates
                          if (found := read_row(connection, table, candidate[0])) and _same_memory(found, row)), None)
            if first is not None:
                _merge_duplicate(connection, table, first, row, now, kept_arrival=kept_arrival)
                row.update(status="superseded", superseded_by=first["id"], retired_reason=DUPLICATE_REASON)
                write_row(connection, table, row)
                current = _current(connection, operation)
                assert current is not None
                return {"result": "duplicate", "kept": first["id"], "row": current[0], "seq": current[1]}
        write_row(connection, table, row)
        return {"result": "applied"}
    evidence: dict[str, Any] | None = None
    if table.name == "records":
        # An offline peer can promote an id already folded into another id.
        # Follow only server-created duplicate links; ordinary replacements
        # can describe a different statement and must not inherit authority.
        if existing.get("retired_reason") == DUPLICATE_REASON and existing.get("superseded_by"):
            target = existing
            seen = {key}
            while target.get("retired_reason") == DUPLICATE_REASON and target.get("superseded_by") not in seen:
                seen.add(target["superseded_by"])
                following = read_row(connection, table, target["superseded_by"])
                if following is None:
                    break
                target = following
            if row.get("status", existing["status"]) == "active" and _same_memory(target, {**existing, **row}):
                if target["status"] == "active":
                    _merge_duplicate(connection, table, target, {**existing, **row}, now, kept_arrival=kept_arrival)
                current = _current(connection, operation)
                assert current is not None
                return {"result": "duplicate", "kept": target["id"], "row": current[0], "seq": current[1]}
        # Use counts are the server's own, from the usage computers send.
        row.pop("recall_count", None)
        row.pop("last_used_at", None)
        if existing["status"] == row.get("status", existing["status"]) == "active" and _same_memory(
            existing, {**existing, **row}
        ):
            explicit_rule = (row.get("kind") == "rule" and row.get("verification") == "user_stated"
                             and row.get("source_kind") == "user")
            if (explicit_rule
                    and (existing["kind"] != "rule" or existing["verification"] != "user_stated")):
                # Promotion expresses a user instruction, not a newer snapshot
                # of a note. Converge it before choosing by timestamp, just as
                # for independently created duplicate ids.
                _merge_duplicate(connection, table, existing, {**existing, **row}, now, kept_arrival=kept_arrival)
                current = _current(connection, operation)
                assert current is not None
                return {"result": "applied", "row": current[0], "seq": current[1]}
            # The label and its evidence date converge whichever version wins on the rest (F3).
            evidence = _merged_evidence(existing, row, now)
            row.update(evidence)
            if existing["kind"] == "rule" and existing["verification"] == "user_stated":
                row["kind"] = "rule"
                if not explicit_rule:
                    for column in ("source_kind", "source_agent", "source_session", "source_computer", "tags", "subjects"):
                        row[column] = existing[column]
    if all(existing.get(column) == value for column, value in row.items()):
        return {"result": "applied"}  # the server has this version already: nothing to settle or to change
    crossed = _changed_by_others(connection, table, key, base, connection_id)
    if table.name == "agent_tasks":
        # Whether or not they crossed: a computer put back from an earlier copy sends an old version as its own next.
        # The time is limited as for any table, and kept so: a computer whose clock is years ahead would otherwise
        # end the rest after a showing on every computer.
        sent = {**existing, **row}
        made = _no_later_than(sent["updated_at"], now)
        if made is not None:
            sent["updated_at"] = made.strftime("%Y-%m-%dT%H:%M:%SZ")
        kept = _no_later_than(existing["updated_at"], _arrived(connection, table, key) or now)
        newer = not crossed or (made is not None and (kept is None or made > kept))
        merged = _merged_task(existing, sent, newer=newer)
        if crossed or merged != sent:
            connection.execute(
                "INSERT INTO server_conflicts (at, tbl, key, connection_id, outcome, incoming, kept) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, table.name, key, connection_id, "existing" if merged == existing else "incoming",
                 json.dumps(sent, ensure_ascii=False), json.dumps(existing, ensure_ascii=False)),
            )
        if merged != existing:
            write_row(connection, table, merged)
        current = _current(connection, operation)
        assert current is not None
        return {"result": "kept_newer" if merged == existing else "applied", "row": current[0], "seq": current[1]}
    if crossed:
        merged = {**existing, **row}
        # Each version's time counts for no later than a few minutes after the server got it.
        incoming = _no_later_than(stamp(table, merged), now)
        current = _no_later_than(stamp(table, existing), _arrived(connection, table, key) or now)
        newer = incoming is not None and (current is None or incoming > current)
        if table.name == "records":
            newer = _confirmation_over_expiry(existing, merged, newer)
        connection.execute(
            "INSERT INTO server_conflicts (at, tbl, key, connection_id, outcome, incoming, kept) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now, table.name, key, connection_id, "incoming" if newer else "existing",
             json.dumps(merged, ensure_ascii=False), json.dumps(existing, ensure_ascii=False)),
        )
        if not newer:
            better = {column: value for column, value in (evidence or {}).items() if existing.get(column) != value}
            if better:
                # The server's version stays, with the stronger or later evidence the sender's version carried: a
                # confirmation is not lost to an older edit of something else (F3). Its change time and the time
                # it arrived stay, so the evidence does not make its other columns win over a later edit of them.
                arrived = _arrived(connection, table, key)
                write_row(connection, table, {**existing, **better})
                _keep_arrival(connection, table, key, arrived, kept_arrival)
            # The sender gets the server's version, which its copy should now hold.
            current = _current(connection, operation)
            assert current is not None
            return {"result": "kept_newer", "row": current[0], "seq": current[1]}
    write_row(connection, table, row)
    return {"result": "applied"}


def _check_replacement(connection: sqlite3.Connection, table: SyncedTable, key: str, existing: dict[str, Any] | None,
                       row: dict[str, Any], after: Any, *, transitions: bool, successor_content: Any = None) -> None:
    """A memory newly marked replaced (review finding F8): never into a loop of replacements; and, for a computer
    that asks (``transitions``), only once its replacement is here and the replacement's change it was replaced
    for (``after``, that change's operation) was accepted. A replacement retired or forgotten later keeps the
    link; only the step that makes it is checked."""

    successor = row.get("superseded_by")
    if row.get("status") != "superseded" or not isinstance(successor, str) or not successor:
        return
    if existing is not None and existing.get("status") == "superseded" and existing.get("superseded_by") == successor:
        return   # not a new step
    following, seen, last = successor, set(), None
    while isinstance(following, str) and following and following not in seen:
        if following == key:
            raise SyncError(f"it would be replaced by {successor}, which is itself replaced by it: a loop of "
                            "replacements would leave neither in use")
        seen.add(following)
        last = read_row(connection, table, following)
        following = last.get("superseded_by") if last else None
    if not transitions:
        return
    if read_row(connection, table, successor) is None:
        raise SuccessorPending(f"the memory that replaces it, {successor}, is not on the server yet")
    if isinstance(after, str) and after:
        # The replacement's change this step waits for comes first (it may move the replacement where the memory
        # is): the step is judged against the replacement once that change is in.
        answered = connection.execute("SELECT result FROM server_applied WHERE op_id = ?", (after,)).fetchone()
        if answered is None:
            raise SuccessorPending(f"the change of {successor} it was replaced for was not accepted yet")
        if json.loads(answered[0]).get("result") == "kept_newer":
            raise SyncError(f"the change of {successor} it was replaced for was not accepted: the server kept a newer "
                            f"version of {successor}, which may not say what this memory says")
    if last is None or last.get("status") != "active":
        # Retired or forgotten since (on another computer): the step would leave nothing of it in use.
        raise SyncError(f"the memory that replaces it, {successor}, leads to none still in use on the server")
    named = read_row(connection, table, successor)
    snapshot = isinstance(successor_content, list) and len(successor_content) == 4
    # Where the replacement was when the step was decided; a step sent without it (queued before this version)
    # is held to the memory's own place.
    place = (successor_content[2], successor_content[3]) if snapshot else (row.get("scope"), row.get("project_id"))
    if last.get("scope") != "global" and (last.get("scope"), last.get("project_id")) != place:
        # The memory in use at the chain's end is in another place (moved since): where the replacement was,
        # nothing of it would be in use.
        raise SyncError(f"the memory that replaces it, {successor}, now leads to one in another place")
    if (isinstance(successor_content, list) and named is not None
            and successor_content != [named.get(column) for column in ("text", "kind", "scope", "project_id")]):
        # Another computer changed the replacement (its words, kind or project) since this memory was replaced by
        # it: the step was decided against what it said then.
        raise SyncError(f"the memory that replaces it, {successor}, was changed on the server since it was "
                        "replaced by it")


_PROVENANCE = ("source_kind", "source_agent", "source_session", "source_computer")
_STRENGTH = {"unverified": 0, "observed": 1, "user_stated": 2}


def _merged_evidence(existing: dict[str, Any], incoming: dict[str, Any], now: str) -> dict[str, Any]:
    """The label, its provenance and the date of its evidence (``confirmed_at``) that two versions of one active
    memory converge on, whatever either version says otherwise (F3): the stronger label with its own
    provenance and date; at one label, the later confirmation. A version's date counts for no later than now.
    Evidence only moves forward, so a version sent without a confirmation another computer made keeps it. A
    version whose evidence time is unknown (no confirmed_at: an undated import) changes nothing, as on a
    computer (``memory.confirmation_after``); any known date at one label is later than an unknown one."""

    label = incoming.get("verification", existing["verification"])
    gained = _STRENGTH.get(label, -1) - _STRENGTH.get(existing["verification"], -1)
    theirs = min(str(incoming["confirmed_at"]), now) if incoming.get("confirmed_at") else None
    ours = existing.get("confirmed_at")
    if gained < 0 or theirs is None:
        return {column: existing[column] for column in ("verification", *_PROVENANCE, "confirmed_at")}
    if gained > 0:
        taken = {column: incoming[column] for column in ("verification", *_PROVENANCE) if column in incoming}
        return {**taken, "confirmed_at": theirs}
    return {"confirmed_at": theirs if ours is None or theirs > str(ours) else ours}


# What a status retired by expiry says (``learning.maintenance.STATUS_EXPIRY_REASON``), from every version.
STATUS_EXPIRY = "maintenance: temporary status"


# How a request ends without anything found: nobody answered, or it was no longer needed (``sources.checks``).
_NOTHING_FOUND = (None, "", "no longer needed", "no longer applies")


def _merged_task(existing: dict[str, Any], incoming: dict[str, Any], *, newer: bool) -> dict[str, Any]:
    """Two versions of an optional request to agents as one; ``newer`` says the incoming one was made later, or
    was made from the existing one.

    A showing changes the request's row, so by time alone a computer that had not heard of an answer opened the
    request again everywhere by showing it, and lost the answer (2026-12-23). One that ended stays ended (nothing
    opens one again on purpose), one that found something wins over one that did not, and the later version decides
    the rest. The count of showings never falls, and what an agent reported stays unless there is more to say."""

    def rank(task: dict[str, Any]) -> int:
        if task["status"] == "open":
            return 0
        return 2 if task["status"] == "done" and task["result"] not in _NOTHING_FOUND else 1

    incoming_wins = newer if rank(incoming) == rank(existing) else rank(incoming) > rank(existing)
    first, second = (incoming, existing) if incoming_wins else (existing, incoming)
    return {**first, "offered": max(first["offered"], second["offered"]),
            "result": first["result"] or second["result"]}


def _confirmation_over_expiry(existing: dict[str, Any], incoming: dict[str, Any], newer: bool) -> bool:
    """Whether ``incoming`` wins, when one version is a status retired by expiry and the other the same memory
    still active: the active one only when its evidence is as strong as the expiry's version's and later, in
    either order and whatever their change times.

    An expiry keeps the confirmation time it saw but gets a new change time, so by time alone it beat a
    confirmation another computer made meanwhile; and an edit of something
    else made without seeing the expiry (a tag), being later, brought the expired status back on the same old
    evidence. A computer that saw the expiry and restored the memory sends a
    version based on it, which is no conflict. Everything else is decided by time, as before.
    """

    def expired(row: dict[str, Any]) -> bool:
        return row.get("status") != "active" and str(row.get("retired_reason") or "").startswith(STATUS_EXPIRY)

    def confirmed(row: dict[str, Any]) -> str:
        return str(row.get("confirmed_at") or row.get("created_at") or "")

    def later_evidence(active: dict[str, Any], gone: dict[str, Any]) -> bool:
        # A weaker version's later date is of other evidence than the expiry weighed.
        return (_STRENGTH.get(active.get("verification"), -1) >= _STRENGTH.get(gone.get("verification"), -1)
                and confirmed(active) > confirmed(gone))

    if expired(incoming) and existing.get("status") == "active":
        return not later_evidence(existing, incoming)
    if expired(existing) and incoming.get("status") == "active":
        return later_evidence(incoming, existing)
    return newer


def _same_memory(first: dict[str, Any], second: dict[str, Any]) -> bool:
    return (first.get("scope") == second.get("scope") and first.get("project_id") == second.get("project_id")
            and isinstance(first.get("text"), str) and isinstance(second.get("text"), str)
            and same_statement_text(first["text"], second["text"]))


def _merge_duplicate(connection: sqlite3.Connection, table: SyncedTable, kept: dict[str, Any],
                     incoming: dict[str, Any], now: str, *, kept_arrival: list[tuple[int, str]] | None = None) -> None:
    """Converge authority and user promotion without dropping the canonical id."""
    merged = dict(kept)
    user = incoming.get("verification") == "user_stated" and incoming.get("source_kind") == "user"
    rule = user and incoming.get("kind") == "rule"
    if rule:
        merged.update(kind="rule", text=incoming["text"])
    if rule and kept.get("verification") != "user_stated":
        # The user's own rule takes the memory in the user's name whatever its date; its date is its own, or
        # unknown when it has none (an undated import), never the weaker memory's (F3).
        merged.update({column: incoming[column] for column in ("verification", *_PROVENANCE) if column in incoming})
        merged["confirmed_at"] = min(str(incoming["confirmed_at"]), now) if incoming.get("confirmed_at") else None
    else:
        # Folding a copy observes nothing by itself: the copy's own evidence counts by the same rule (F3).
        merged.update(_merged_evidence(kept, incoming, now))
        if rule:
            for column in _PROVENANCE:   # the user's own rule, in the user's name
                if column in incoming:
                    merged[column] = incoming[column]
    if kept["kind"] != "rule" or user:
        for column in ("tags", "subjects"):
            values = list(dict.fromkeys([*json.loads(kept[column]), *json.loads(incoming.get(column, "[]"))]))
            merged[column] = json.dumps(values, ensure_ascii=False)
    changed = {column for column in kept if merged[column] != kept[column]}
    if changed:
        # Only evidence changed: the kept version's change time and arrival stay, so the copy's evidence does not
        # make the kept version's other columns win over a later edit of them (F3).
        evidence_only = changed <= {"verification", *_PROVENANCE, "confirmed_at"}
        arrived = _arrived(connection, table, kept["id"]) if evidence_only else None
        if not evidence_only:
            merged.update(updated_at=now)
        # Two individually valid label arrays can exceed the wire limit when
        # combined. Never publish a row that clients would have to reject.
        check_row(table, kept["id"], {column: value for column, value in merged.items() if value != kept[column]})
        write_row(connection, table, merged)
        _keep_arrival(connection, table, kept["id"], arrived, kept_arrival)


def _keep_arrival(connection: sqlite3.Connection, table: SyncedTable, key: str, arrived: str | None,
                  kept_arrival: list[tuple[int, str]] | None) -> None:
    """The version just written took in only another's evidence: it keeps the time its own version arrived, at
    once, so a later change in the same batch weighs it by that time (F3)."""

    if arrived is None:
        return
    seq = _latest_seq(connection, table.name, key)
    connection.execute("UPDATE changes SET at = ? WHERE seq = ?", (arrived, seq))
    if kept_arrival is not None:
        kept_arrival.append((seq, arrived))


def _arrived(connection: sqlite3.Connection, table: SyncedTable, key: str) -> str | None:
    """When the server got the version of a row it holds (its newest change), if it noted one."""

    row = connection.execute("SELECT at FROM changes WHERE tbl = ? AND key = ? ORDER BY seq DESC LIMIT 1",
                             (table.name, key)).fetchone()
    return row[0] if row else None


def _no_later_than(value: str | None, arrived: str) -> datetime | None:
    """A version's time, or the moment it arrived plus the allowed clock difference, whichever is earlier.

    Parse both versions, including legacy rows whose dates were not padded.
    """

    if value is None:
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    try:
        ceiling = datetime.strptime(arrived, "%Y-%m-%dT%H:%M:%SZ") + timedelta(seconds=CLOCK_SKEW_SECONDS)
    except (ValueError, OverflowError):
        return moment
    return min(moment, ceiling)


def _changed_by_others(
    connection: sqlite3.Connection, table: SyncedTable, key: str, base: int | None, connection_id: str,
) -> bool:
    row = connection.execute(
        "SELECT 1 FROM changes WHERE tbl = ? AND key = ? AND seq > ? "
        "AND (by_connection IS NULL OR by_connection != ?) LIMIT 1",
        (table.name, key, base or 0, connection_id),
    ).fetchone()
    return row is not None


def add_usage(store: Store, connection_id: str, rows: Sequence[object], *, now: str) -> int:
    """Record briefings and recalls computers made; returns how many were new."""

    if len(rows) > MAX_OPERATIONS:
        raise SyncError(f"send at most {MAX_OPERATIONS} uses at once")
    connection = store.connection
    added = 0
    with store.transaction():
        for row in rows:
            if not isinstance(row, dict):
                raise SyncError("each use must be an object")
            op_id, at, operation = row.get("op_id"), row.get("at"), row.get("operation")
            ids = row.get("result_ids") or []
            if not isinstance(op_id, str) or not op_id or len(op_id) > 200:
                raise SyncError("each use needs an op_id")
            if operation not in {"recall", "briefing"} or not isinstance(at, str):
                raise SyncError("each use needs an operation (recall or briefing) and a time")
            if not isinstance(ids, list) or len(ids) > 100 or not all(isinstance(item, str) for item in ids):
                raise SyncError("result_ids must be a list of memory ids")
            if connection.execute("SELECT 1 FROM server_applied WHERE op_id = ?", (op_id,)).fetchone():
                continue
            query = row.get("query") if isinstance(row.get("query"), str) else None
            agent = row.get("agent") if isinstance(row.get("agent"), str) else None
            project_id = row.get("project_id") if isinstance(row.get("project_id"), str) else None
            store.log_usage(at=at[:40], operation=operation, agent=(agent or "")[:40] or None,
                            project_id=project_id, query=(query or "")[:500] or None, record_ids=ids)
            connection.execute(
                "INSERT INTO server_applied (op_id, connection_id, result, at) VALUES (?, ?, ?, ?)",
                (op_id, connection_id, json.dumps({"result": "applied"}), now),
            )
            added += 1
    return added


def take_lease(store: Store, name: object, connection_id: str, *, seconds: object, now: str,
               grant: object = None, want_grant: bool = False) -> dict[str, Any]:
    """Hold a named job (such as maintenance) for a while, unless another agent holds it.

    A computer that asks for a grant (``want_grant``) gets a token naming this turn (``grant``); renewing with it
    (``grant``) holds the same turn longer, and fails once the turn ended: let go, or taken by someone else after
    it ran out. Without one, a renewal could quietly start a new turn after another computer's whole turn, on
    a copy of the memory that never saw that turn's changes. Another process
    with the same key cannot take a turn that has a grant. Requests without a token are those of computers from
    before grants, and their turns have none.
    """

    if not isinstance(name, str) or not name or len(name) > 40:
        raise SyncError("a lease needs a short name")
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise SyncError("seconds must be a whole number")
    if grant is not None and (not isinstance(grant, str) or not grant or len(grant) > 80):
        raise SyncError("a grant is the token a lease was given")
    seconds = min(max(seconds, LEASE_SECONDS[0]), LEASE_SECONDS[1])
    connection = store.connection
    with store.transaction():
        row = connection.execute(
            "SELECT l.connection_id, l.until, l.grant_id, c.name FROM server_leases l "
            "LEFT JOIN server_connections c ON c.id = l.connection_id WHERE l.name = ?", (name,),
        ).fetchone()
        until = later(now, seconds=seconds)
        if grant is not None:
            # The same turn, if it is still this one: nobody can have held it since, even if it ran out.
            if row is None or row["grant_id"] != grant or row["connection_id"] != connection_id:
                return {"granted": False, "holder": row["name"] if row is not None else None,
                        "until": row["until"] if row is not None else None}
            connection.execute("UPDATE server_leases SET until = ? WHERE name = ?", (until, name))
            return {"granted": True, "until": until, "grant": grant}
        if row is not None and row["until"] > now and (row["connection_id"] != connection_id
                                                       or row["grant_id"] is not None):
            return {"granted": False, "holder": row["name"], "until": row["until"]}
        token = "g-" + uuid.uuid4().hex if want_grant else None
        connection.execute(
            "INSERT INTO server_leases (name, connection_id, until, grant_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (name) DO UPDATE SET connection_id = excluded.connection_id, until = excluded.until, "
            "grant_id = excluded.grant_id",
            (name, connection_id, until, token),
        )
    answer: dict[str, Any] = {"granted": True, "until": until}
    if token is not None:
        answer["grant"] = token
    return answer


def release_lease(store: Store, name: object, connection_id: str, grant: object = None) -> bool:
    """Let go of a turn: the one ``grant`` names, or, without one, a turn taken without a grant."""

    if grant is not None:
        cursor = store.connection.execute(
            "DELETE FROM server_leases WHERE name = ? AND connection_id = ? AND grant_id = ?",
            (name, connection_id, grant),
        )
    else:
        cursor = store.connection.execute(
            "DELETE FROM server_leases WHERE name = ? AND connection_id = ? AND grant_id IS NULL",
            (name, connection_id),
        )
    return cursor.rowcount == 1


def make_copy(source: Path, target: Path) -> int:
    """A full copy of the shared memory for a new computer; returns the change number it is current to.

    The server's own tables (connections, codes, the admin) and anything
    that belongs to one computer or to the server's bookkeeping are removed.
    """

    target.unlink(missing_ok=True)
    origin = sqlite3.connect(str(source), timeout=5.0)
    copy = sqlite3.connect(str(target), isolation_level=None)
    try:
        origin.backup(copy)
        origin.close()
        latest = int(copy.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0])
        tables = [row[0] for row in copy.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'server\\_%' ESCAPE '\\'",
        ).fetchall()]
        copy.execute("BEGIN")
        for name in tables:
            copy.execute(f"DROP TABLE {name}")
        # What each row's next change is based on, deletes included: a computer starting from this copy knows
        # which version it has, and that a deleted row's next version comes after its delete.
        copy.execute("DELETE FROM sync_seen")
        copy.execute("INSERT INTO sync_seen (tbl, key, seq) SELECT tbl, key, MAX(seq) FROM changes GROUP BY tbl, key")
        # The uses are the server's bookkeeping: older ones live on as totals (``Store.roll_up_usage``).
        for name in ("changes", "events", "usage", "usage_totals", "project_paths", "source_pending"):
            copy.execute(f"DELETE FROM {name}")
        copy.execute("DELETE FROM meta WHERE key LIKE 'changes.%' OR key LIKE 'sync.%' OR key LIKE 'server.%'")
        # History tokens are the server's own (``server.ensure_history_tokens``): a computer never makes them.
        copy.execute(f"DROP TRIGGER IF EXISTS {HISTORY_TRIGGER}")
        copy.execute("COMMIT")
        copy.execute("VACUUM")
    finally:
        copy.close()
        origin.close()
    return latest


def tidy(store: Store, *, now: str) -> None:
    """Daily housekeeping: keep each row's newest change and its last delete, and 30 days of the
    changes they superseded (a computer's history witness may name one), and drop old bookkeeping.

    Any computer still gets every row changed after the number it asks from
    (``sync.changes_since`` sends each row's newest change only), so dropping
    a row's older changes loses nothing. The last delete stays as the
    boundary a stale version cannot cross (``_apply_change``).
    """

    connection = store.connection
    with store.transaction():
        connection.execute(
            "DELETE FROM changes WHERE seq < (SELECT MAX(d.seq) FROM changes d "
            "WHERE d.tbl = changes.tbl AND d.key = changes.key) "
            "AND NOT (op = 'delete' AND seq = (SELECT MAX(d.seq) FROM changes d "
            "WHERE d.tbl = changes.tbl AND d.key = changes.key AND d.op = 'delete')) "
            "AND COALESCE(token_at, at) < ?",
            (later(now, seconds=-30 * 86400),),
        )
        connection.execute("DELETE FROM server_applied WHERE at < ?", (later(now, seconds=-30 * 86400),))
        connection.execute("DELETE FROM server_conflicts WHERE at < ?", (later(now, seconds=-90 * 86400),))
        # The user deleted these with the chat they came from: no earlier version of them stays here either.
        connection.execute("DELETE FROM server_conflicts WHERE tbl = 'records' AND key IN "
                           "(SELECT id FROM records WHERE retired_reason = ?)", (ERASED_REASON,))
        store.clear_erased()
        connection.execute("DELETE FROM server_join_codes WHERE used_at IS NULL AND expires_at < ?",
                           (later(now, seconds=-86400),))
        connection.execute("DELETE FROM server_program_codes WHERE used_at IS NULL AND expires_at < ?",
                           (later(now, seconds=-86400),))
        connection.execute("DELETE FROM server_leases WHERE until < ?", (now,))
        # A computer's report outlives its agent's removal by a while only.
        connection.execute("DELETE FROM server_reports WHERE connection_id IN (SELECT id FROM server_connections "
                           "WHERE removed_at IS NOT NULL AND removed_at < ?)", (later(now, seconds=-30 * 86400),))


def summary(store: Store) -> dict[str, Any]:
    """Counts for the server's health: memories, connections, and the newest change."""

    connection = store.connection
    return {
        "memories": int(connection.execute("SELECT COUNT(*) FROM records WHERE status = 'active'").fetchone()[0]),
        "connections": int(connection.execute(
            "SELECT COUNT(*) FROM server_connections WHERE removed_at IS NULL").fetchone()[0]),
        "latest": int(connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]),
        "columns": {name: list(table.columns) for name, table in SYNCED_TABLES.items()},
        "epoch": store.get_meta(EPOCH_KEY),
        "history": history_witness(store),
    }
