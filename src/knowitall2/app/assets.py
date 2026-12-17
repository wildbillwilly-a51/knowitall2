"""The Inventory page: an asset record for each device, server, service and product (docs/inventory-design.md).

What it knows (``library``) shows the memories themselves. The Inventory shows the record the learner filled
for each system (``learning/assets``): fixed fields in panels and tables, as an RMM or monitoring tool shows a
device, each value with the date it was true and the memories it came from. A system whose record is not filled
yet shows what its names and the deterministic server inventory already tell.

What linked sources report is shown one row per machine (docs/source-identity-design.md, phase 2): the resolver
(``sources.resolve``) says which records are one machine and which known system it is, and the list, search, each
record and recall all read that one answer, so they never disagree. Up or down is shown with its age, and as
unknown once its source has not completed a poll for twice its interval.
"""

from __future__ import annotations

import re
from typing import Any

from ..learning.assets import (FIELDS, KINDS, PANELS, PROJECT_COLUMNS, PROJECT_FIELDS, PROJECT_KINDS,
                               PROJECT_PANELS, PROJECT_TABLES, command_in, matches, supported)
from ..store import Store
from . import library

_DOWN_WORDS = ("down", "off", "poweredoff", "powered off", "disconnected", "notresponding", "not responding")

# The Inventory's tabs, by what a thing is, in the order shown.
SHELVES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("servers", "Servers and computers", ("server",)),
    ("devices", "Network and devices", ("device", "other")),
    ("services", "Services", ("service",)),
    ("software", "Software", ("software",)),
    ("networks", "Networks", ("network",)),
    ("projects", "Projects", ("project",)),
)
# Tabs shown even when empty; the others appear once a linked source reports something for them.
ALWAYS_SHOWN = ("servers", "devices", "services", "software")
_IPV4 = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)+$")
_WORD = re.compile(r"[^\W_]+(?:[.:/-][^\W_]+)*", re.UNICODE)
RESULTS = 60


def _shelf(kind: str) -> str:
    return next((key for key, _, kinds in SHELVES if kind in kinds), "software")


def _from_names(system: dict[str, Any]) -> dict[str, str]:
    """What the names alone tell: an IP address and a host name among its aliases."""

    found = {}
    for alias in system["aliases"]:
        if "ip" not in found and _IPV4.match(alias):
            found["ip"] = alias
        elif "hostname" not in found and _HOSTNAME.match(alias) and not _IPV4.match(alias) and "/" not in alias:
            found["hostname"] = alias
    return found


def _record_of(system: dict[str, Any]) -> dict[str, Any] | None:
    """The system's filled record, when it is the kind the system is now (a re-filed one waits to be refilled)."""

    return system.get("asset") if matches(system) else None


def _value(asset: dict[str, Any] | None, key: str, fallback: dict[str, str]) -> str:
    field = ((asset or {}).get("fields") or {}).get(key) or {}
    return field.get("value") or fallback.get(key, "")


def _polled(observed: list[dict[str, Any]], key: str) -> str:
    """A field as a linked source reports it now (the first source that has it)."""

    return next((str(row["data"].get("fields", {}).get(key)) for row in observed
                 if row["data"].get("fields", {}).get(key)), "")


def _state(observed: list[dict[str, Any]], beats: dict[str, dict[str, Any]] | None) -> dict[str, str]:
    """Up or down as the freshest source reports it, since when, and, when no source that reports it has completed
    a poll for twice its interval, unknown with the time its last poll finished."""

    from ..sources import resolve

    beats = beats or {}
    moment = _now()
    stale_since = ""
    for row in observed:
        status = str((row["data"].get("fields") or {}).get("status") or "")
        if not status:
            continue
        beat = beats.get(row["origin"])
        if beat is not None and not resolve.fresh(beat, moment):
            stale_since = max(stale_since, str(beat.get("complete_at") or ""))
            continue
        return {"status": status, "status_since": str((row["data"].get("since") or {}).get("status") or ""),
                "status_source": row["data"].get("source_label") or row["source"], "status_stale_since": ""}
    if stale_since or any((row["data"].get("fields") or {}).get("status") for row in observed):
        return {"status": "Unknown", "status_since": "", "status_source": "", "status_stale_since": stale_since}
    return {"status": "", "status_since": "", "status_source": "", "status_stale_since": ""}


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _row(system: dict[str, Any], usage: dict[str, tuple[int, int]],
         observed: list[dict[str, Any]] = (), beats: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    asset = _record_of(system)
    names = _from_names(system)
    count, used = usage.get(system["id"], (0, 0))
    if system["kind"] in PROJECT_KINDS:
        # The list's columns, for a project: its version, and where it runs.
        return {
            "id": system["id"], "name": system["name"], "kind": system["kind"], "shelf": _shelf(system["kind"]),
            "summary": (asset or {}).get("summary") or system.get("summary") or "", "type": "Project",
            "ip": "", "hostname": _value(asset, "web_address", {}), "os": _value(asset, "version", {}),
            "runs_on": _value(asset, "runs_on", {}), "status": "", "monitored": [], "site": "",
            "filled": bool(asset), "filled_at": (asset or {}).get("filled_at"), "memories": count, "used": used,
        }
    # What a linked source polls is newer than what agents last said: it comes first for the list's columns.
    return {
        "id": system["id"], "name": system["name"], "kind": system["kind"], "shelf": _shelf(system["kind"]),
        "summary": (asset or {}).get("summary") or system.get("summary") or "",
        "type": _value(asset, "type", {}) or _polled(observed, "type"),
        "ip": _polled(observed, "ip") or _value(asset, "ip", names),
        "hostname": _value(asset, "hostname", names) or _polled(observed, "hostname"),
        "os": _polled(observed, "os") or _value(asset, "os", {}) or _value(asset, "version", {}),
        "runs_on": _value(asset, "runs_on", {}) or _value(asset, "location", {}) or _polled(observed, "location"),
        **_state(observed, beats), "monitored": _labels(observed),
        "site": next((row["data"]["site"] for row in observed if row["data"].get("site")), ""),
        "filled": bool(asset), "filled_at": (asset or {}).get("filled_at"), "memories": count, "used": used,
    }


def _labels(observed: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(row["data"].get("source_label") or row["source"] for row in observed))


def _device_shelf(row: dict[str, Any]) -> str:
    kind = row["data"].get("kind")
    if kind:
        return _shelf(kind)
    # A connector that does not say what each record is (LibreNMS): its device type decides.
    kind = str(row["data"].get("fields", {}).get("type", "")).casefold()
    return "servers" if any(word in kind for word in ("server", "workstation", "laptop", "desktop", "vm")) else "devices"


def _machine_row(machine: Any, observed: list[dict[str, Any]], beats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A machine only linked sources know, as one row however many of them report it."""

    first = observed[0]
    labels = _labels(observed)
    shelves = [_device_shelf(row) for row in observed]
    names = sorted({row["name"] for row in observed}, key=lambda name: (name.count("."), len(name), name.casefold()))
    return {
        "id": machine.provisional, "name": names[0], "kind": first["data"].get("kind") or "device",
        "shelf": "servers" if "servers" in shelves else shelves[0],
        "summary": f"Reported by {' and '.join(labels)}; not yet known from agents' work",
        "type": _polled(observed, "type"), "ip": _polled(observed, "ip"), "hostname": _polled(observed, "hostname"),
        "os": _polled(observed, "os") or _polled(observed, "version"),
        "runs_on": _polled(observed, "runs_on") or _polled(observed, "location"), **_state(observed, beats),
        "site": next((row["data"]["site"] for row in observed if row["data"].get("site")), ""),
        "monitored": labels, "filled": False, "filled_at": max(row["changed_at"] for row in observed),
        "memories": 0, "used": 0, "matched_by": machine.how if len(observed) > 1 else "",
    }


def _device_row(row: dict[str, Any]) -> dict[str, Any]:
    """A record only a linked source knows: a row of its own, under the source's name for it."""

    fields = row["data"].get("fields") or {}
    kind = row["data"].get("kind") or "device"
    return {
        "id": row["id"], "name": row["name"], "kind": kind, "shelf": _device_shelf(row),
        "summary": f"Reported by {row['data'].get('source_label') or row['source']}; not yet known from agents' work",
        "type": fields.get("type", ""), "ip": fields.get("ip", ""), "hostname": fields.get("hostname", ""),
        "os": fields.get("os", "") or fields.get("version", ""),
        "runs_on": fields.get("runs_on", "") or fields.get("location", ""), "status": fields.get("status", ""),
        "site": row["data"].get("site", ""),
        "monitored": [row["data"].get("source_label")], "filled": False, "filled_at": row["changed_at"],
        "memories": 0, "used": 0,
    }


class _Observed:
    """What linked sources report, arranged as the resolver says: per known system, per machine only sources know,
    and the records that are not machines (services, networks, projects), which keep their own matching."""

    def __init__(self, store: Store) -> None:
        from ..sources import resolve

        self.resolution = resolve.view(store)
        self.beats = self.resolution.beats
        self.by_system: dict[str, list[dict[str, Any]]] = {}
        self.machines: list[tuple[Any, list[dict[str, Any]]]] = []
        self.alone: list[dict[str, Any]] = []
        current = {row["id"]: row for row in store.observations() if not row["gone_at"]}
        placed: set[str] = set()
        for machine in self.resolution.machines:
            rows = [current[member.observation["id"]] for member in self._ordered(machine)
                    if member.observation["id"] in current]
            placed |= {member.observation["id"] for member in machine.members}
            if not rows:
                continue
            if machine.system is not None:
                self.by_system.setdefault(machine.system["id"], []).extend(rows)
            else:
                self.machines.append((machine, rows))
        for row in current.values():
            if row["id"] in placed:
                continue
            # Not a machine the resolver read (a service, a network, or a record polled before identity evidence
            # was kept): matched by name as the poll left it.
            if row["system_id"]:
                self.by_system.setdefault(row["system_id"], []).append(row)
            else:
                self.alone.append(row)

    def _ordered(self, machine: Any) -> list[Any]:
        """A machine's records, those of sources that completed a poll recently first, then by source name."""

        from ..sources import resolve

        moment = _now()
        return sorted(machine.members, key=lambda member: (
            not resolve.fresh(self.beats.get(member.link), moment), not member.current, member.label.casefold(),
            member.id))


def _usage(store: Store) -> dict[str, tuple[int, int]]:
    rows = store.connection.execute(
        "SELECT n.system_id, COUNT(*), COALESCE(SUM(r.recall_count), 0) FROM record_notes n "
        "JOIN records r ON r.id = n.record_id WHERE r.status = 'active' AND n.system_id IS NOT NULL "
        "GROUP BY n.system_id").fetchall()
    return {row[0]: (int(row[1]), int(row[2])) for row in rows}


def _active(store: Store) -> set[str]:
    return {row[0] for row in store.connection.execute("SELECT id FROM records WHERE status = 'active'")}


def _systems(store: Store) -> list[dict[str, Any]]:
    """Every system, its record showing only what an active memory still supports (``supported``), checked as
    its page checks it: the list and search never show a URL or command the page hides."""

    systems = store.systems_list()
    cited = sorted({memory_id for system in systems for memory_id in _cites_of(system.get("asset"))})
    texts: dict[str, str] = {}
    for start in range(0, len(cited), 500):   # only the memories records cite, a batch at a time
        chunk = cited[start:start + 500]
        texts.update(store.connection.execute(
            f"SELECT id, text FROM records WHERE status = 'active' AND id IN ({','.join('?' * len(chunk))})", chunk))
    active = set(texts)
    return [{**system, "asset": supported(system.get("asset"), active, texts)} for system in systems]


def _cites_of(record: dict[str, Any] | None) -> set[str]:
    """Every memory a record cites, in its fields and tables."""

    record = record if isinstance(record, dict) else {}
    tables = PROJECT_TABLES if record.get("profile") == "project" else ("software", "access", "changes", "notes")
    return {memory_id for item in [*(record.get("fields") or {}).values(),
                                   *(row for table in tables for row in record.get(table) or [])]
            if isinstance(item, dict) for memory_id in item.get("cite") or []}


def _cited_texts(store: Store, record: dict[str, Any] | None) -> dict[str, str]:
    """The text of each active memory a record cites, so a command or URL is shown only while one gives it."""

    return {row.id: row.text for row in (store.get(memory_id) for memory_id in _cites_of(record))
            if row is not None and row.status == "active"}


def _assets(store: Store) -> list[dict[str, Any]]:
    """What the Inventory lists: devices, servers, services, software, and projects (practices stay out)."""

    return [system for system in _systems(store) if system["kind"] in KINDS or system["kind"] in PROJECT_KINDS]


def home(store: Store) -> dict[str, Any]:
    """Every asset with something known about it, as rows for the list, with each tab's count."""

    usage = _usage(store)
    with store.snapshot():
        seen = _Observed(store)
        rows = [_row(system, usage, seen.by_system.get(system["id"], []), seen.beats) for system in _assets(store)
                if usage.get(system["id"], (0, 0))[0] or system["id"] in seen.by_system]
        rows += [_machine_row(machine, observed, seen.beats) for machine, observed in seen.machines]
        rows += [_device_row(row) for row in seen.alone]
        _checked_runs_on(store, seen, rows)
    rows.sort(key=lambda row: row["name"].casefold())
    shelves = [{"id": key, "title": title, "count": sum(row["shelf"] == key for row in rows)}
               for key, title, _ in SHELVES]
    sites: dict[str, int] = {}
    for row in rows:
        if row.get("site"):
            sites[row["site"]] = sites.get(row["site"], 0) + 1
    return {"rows": rows, "shelves": [shelf for shelf in shelves if shelf["count"] or shelf["id"] in ALWAYS_SHOWN],
            "sites": [{"name": name, "count": count} for name, count in sorted(sites.items(), key=lambda i: i[0].casefold())],
            "filled": sum(row["filled"] for row in rows)}


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


def _matches(words: list[str], text: str) -> bool:
    found = _words(text)
    return all(any(part.startswith(word) or word in part for part in found) for word in words)


def search(store: Store, query: str) -> dict[str, Any]:
    """Assets whose name, alias or any field, software, access or note matches every word, with what matched."""

    words = _words(query)
    if not words:
        return {"query": query, "rows": []}
    usage = _usage(store)
    seen = _Observed(store)
    observed, alone = seen.by_system, seen.alone
    scored = []
    for machine, rows in seen.machines:
        candidates = [("Name", " ".join(row["name"] for row in rows))]
        for row in rows:
            candidates += [(FIELDS.get(key, ("", key))[1], str(value)) for key, value in (row["data"].get("fields") or {}).items()]
            candidates += [("Site", str(row["data"].get("site") or ""))]
            candidates += [(str(label), str(value)) for label, value in (row["data"].get("details") or {}).items()]
            candidates += _table_text(row)
        if _matches(words, " ".join(text for _, text in candidates)):
            matched = next(((label, value) for label, value in candidates if _matches(words, value)), None)
            shown = _machine_row(machine, rows, seen.beats)
            rank = 0 if _matches(words, candidates[0][1]) else 1
            shown["matched"] = {"label": matched[0], "value": matched[1][:160]} if matched and rank else None
            scored.append((rank, shown["name"].casefold(), shown))
    for row in alone:
        fields = row["data"].get("fields") or {}
        candidates = [("Name", row["name"])] + [(FIELDS.get(key, ("", key))[1], str(value)) for key, value in fields.items()]
        candidates += [("Site", str(row["data"].get("site") or ""))]
        candidates += [(str(label), str(value)) for label, value in (row["data"].get("details") or {}).items()]
        candidates += _table_text(row)
        if _matches(words, " ".join(text for _, text in candidates)):
            matched = next(((label, value) for label, value in candidates if _matches(words, value)), None)
            shown = _device_row(row)
            rank = 0 if _matches(words, row["name"]) else 1
            shown["matched"] = {"label": matched[0], "value": matched[1][:160]} if matched and rank else None
            scored.append((rank, row["name"].casefold(), shown))
    for system in _assets(store):
        polled = observed.get(system["id"], [])
        if not usage.get(system["id"], (0, 0))[0] and not polled:
            continue
        asset = _record_of(system) or {}
        names = " ".join([system["name"], *system["aliases"]])
        candidates: list[tuple[str, str]] = [("Name", names)]
        for row in polled:
            candidates += [(FIELDS.get(key, ("", key))[1], str(value)) for key, value in (row["data"].get("fields") or {}).items()]
            candidates += [("Site", str(row["data"].get("site") or ""))]
            candidates += [(str(label), str(value)) for label, value in (row["data"].get("details") or {}).items()]
            candidates += _table_text(row)
        labels = PROJECT_FIELDS if system["kind"] in PROJECT_KINDS else FIELDS
        candidates += [(labels[key][1], field["value"]) for key, field in (asset.get("fields") or {}).items()
                       if key in labels]
        if system["kind"] in PROJECT_KINDS:
            candidates += [(title, " ".join(str(row.get(column) or "") for column in columns))
                           for table, (title, columns, _, _) in PROJECT_TABLES.items() for row in asset.get(table) or []]
        candidates += [("Software", " ".join([row["name"], row["version"], row["port"]])) for row in asset.get("software", [])]
        candidates += [("Access", row["method"] + " " + row["detail"]) for row in asset.get("access", [])]
        candidates += [("Summary", asset.get("summary") or system.get("summary") or "")]
        everything = " ".join(text for _, text in candidates)
        if not _matches(words, everything):
            continue
        matched = next(((label, text) for label, text in candidates if _matches(words, text)), None)
        rank = 0 if _matches(words, names) else 1 if matched and matched[0] != "Summary" else 2
        row = _row(system, usage, polled, seen.beats)
        row["matched"] = {"label": matched[0], "value": matched[1][:160]} if matched and rank else None
        scored.append((rank, row["name"].casefold(), row))
    scored.sort(key=lambda item: item[:2])
    return {"query": query, "rows": [row for _, _, row in scored[:RESULTS]]}


def _table_text(row: dict[str, Any]) -> list[tuple[str, str]]:
    """A device's polled tables, as searchable text: a port description or a neighbor's name finds it."""

    return [(table.get("title", name), " ".join(str(cell) for cell in line))
            for name, table in (row["data"].get("tables") or {}).items() for line in table.get("rows", [])]


def monitored(rows: list[dict[str, Any]], store: Store | None = None) -> list[dict[str, Any]]:
    """What each linked source reports about one asset, for its page: fields, details, tables and history."""

    shown = []
    from ..sources import identity

    # When each link last completed a poll: an unchanged record is not written again. That time applies only to the
    # records the poll covered, and only when this computer holds exactly what it covered (its coverage digest).
    polled: dict[str, str] = {}
    unseen: set[str] = set()
    # A heartbeat that lists only part of what it did not see (more than its list holds) vouches for no record.
    # Callers read the rows in the same snapshot (``store.snapshot``), so a poll committing meanwhile cannot lend
    # its time to the record as it was before.
    for beat in identity.heartbeats(store) if store is not None else []:
        covered = identity.coverage(beat)
        listed = set(covered.get("unseen") or [])
        if int(covered.get("unseen_count") or 0) > len(listed):
            continue
        if beat.get("complete_at") and beat.get("coverage_digest") == identity.coverage_digest(store, beat["id"]):
            polled[beat["id"]] = beat["complete_at"]
            unseen |= listed
    for row in rows:
        data = row["data"]
        shown.append({
            "id": row["id"], "source": data.get("source_label") or row["source"], "origin": data.get("origin_name", ""),
            "name": row["name"], "kind": data.get("kind") or "device", "site": data.get("site", ""), "changed_at": row["changed_at"], "seen_at": max(filter(None, (row["seen_at"], None if row["id"] in unseen or row["gone_at"] else polled.get(row["origin"]))), default=None), "gone_at": row["gone_at"],
            "fields": [{"key": key, "label": FIELDS.get(key, ("", key.replace("_", " ").capitalize()))[1],
                        "value": str(value)} for key, value in (data.get("fields") or {}).items() if value],
            "details": [{"label": label, "value": str(value)} for label, value in (data.get("details") or {}).items()],
            "tables": [{"id": name, **table} for name, table in (data.get("tables") or {}).items() if table.get("rows")],
            "history": data.get("history") or [],
        })
    return shown


def _names_in(text: str, systems: list[dict[str, Any]], own: str) -> list[dict[str, Any]]:
    """Other assets the text names, by name or alias, longest first, never inside a path or a longer name."""

    folded = text.casefold()
    found: dict[str, dict[str, Any]] = {}
    for name, system in sorted(((name, system) for system in systems if system["id"] != own
                                for name in (system["name"], *system["aliases"]) if len(name) >= 4),
                               key=lambda pair: -len(pair[0])):
        if system["id"] in found:
            continue
        if re.search(r"(?<![\w./\\-])" + re.escape(name.casefold()) + r"(?![\w-]|[./\\]\w)", folded):
            found[system["id"]] = {"id": system["id"], "name": system["name"], "text": name}
    return list(found.values())


class _Notes:
    """Numbers each memory once, in the order the page shows it."""

    def __init__(self) -> None:
        self.order: dict[str, int] = {}

    def __call__(self, cite: list[str]) -> list[int]:
        for memory_id in cite:
            self.order.setdefault(memory_id, len(self.order) + 1)
        return [self.order[memory_id] for memory_id in cite]

    def sources(self, store: Store) -> list[dict[str, Any]]:
        rows = {row.id: row for row in (store.get(memory_id) for memory_id in self.order) if row is not None}
        headlines = store.notes_for(list(rows))
        questioned = store.open_question_record_ids()
        shown = []
        for memory_id, number in self.order.items():
            row = rows.get(memory_id)
            shown.append({
                "n": number, "id": memory_id, "gone": row is None or row.status != "active",
                "text": (headlines.get(memory_id) or {}).get("headline") or (row.text[:160] if row else ""),
                "date": (row.confirmed_at or row.created_at)[:10] if row else "",
                "verification": row.verification if row else "", "questioned": memory_id in questioned,
            })
        return shown


def _fallback(store: Store, system: dict[str, Any], elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """An unfilled record's fields: its names, and for a server what the deterministic inventory reads."""

    fields = {key: {"value": value, "as_of": "", "older": "", "cite": []} for key, value in _from_names(system).items()}
    known = library.system_inventory(store, system, store.system_records(system["id"]), elsewhere)
    if known:
        if known.get("address") and not known["address"].get("uncertain"):
            fields["ip"] = {"value": known["address"]["value"], "as_of": known["address"].get("date") or "",
                            "older": "", "cite": [known["address"]["source"]] if known["address"].get("source") else []}
        for key, target in (("platform", "os"), ("cpu", "cpu"), ("memory", "memory"), ("disk", "storage")):
            fact = known["facts"].get(key)
            if fact and not fact.get("uncertain"):
                fields[target] = {"value": fact["value"], "as_of": fact.get("date") or "", "older": "",
                                  "cite": [fact["source"]] if fact.get("source") else []}
    return {"summary": system.get("summary") or "", "fields": fields, "software": [], "access": [], "changes": [],
            "notes": []}


def device(store: Store, observation_id: str) -> dict[str, Any] | None:
    """The page of a record only a linked source knows."""

    with store.snapshot():
        return _device(store, observation_id)


def _device(store: Store, observation_id: str) -> dict[str, Any] | None:
    row = store.observation(observation_id)
    if row is None:
        return None
    shown = _device_row(row)
    return {
        "id": row["id"], "name": row["name"], "kind": shown["kind"], "shelf": shown["shelf"], "site": shown["site"],
        "source": row["data"].get("source_label") or row["source"],
        "shelf_title": next(title for key, title, _ in SHELVES if key == shown["shelf"]), "aliases": [],
        "summary": shown["summary"], "filled": False, "filled_at": None, "memories": 0, "only_monitored": True,
        "panels": [], "software": [], "access": [], "changes": [], "facts": [], "hosts": [], "installed_on": [],
        "links": [], "sources": [], "monitored": monitored([row], store),
    }


def record(store: Store, system_id: str, elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """One asset's page: panels of fields, tables, related assets and numbered sources, read as one snapshot."""

    with store.snapshot():
        return _record(store, system_id, elsewhere)


def _record(store: Store, system_id: str, elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    seen = _Observed(store)
    system = store.system(system_id) if system_id.startswith("sys-") else None
    if system is None:
        machine = seen.resolution.machine(system_id)
        if machine is not None and machine.system is not None:
            system = store.system(machine.system["id"])
        elif machine is not None:
            return _machine_page(store, seen, machine)
        elif system_id.startswith("obs-"):
            return device(store, system_id)
        if system is None:
            return None
    if system["kind"] in PROJECT_KINDS:
        return project_record(store, system)
    stored = _record_of(system)
    texts = _cited_texts(store, stored)
    kept = supported(stored, set(texts), texts)
    asset = kept or _fallback(store, system, elsewhere)
    observed = seen.by_system.get(system["id"], [])
    machine = seen.resolution.for_system(system["id"])
    notes = _Notes()
    panels = []
    for panel, title in PANELS.items():
        rows = []
        for key, (group, label) in FIELDS.items():
            field = (asset.get("fields") or {}).get(key)
            if group == panel and field and field.get("value"):
                rows.append({"key": key, "label": label, "value": field["value"], "as_of": field.get("as_of") or "",
                             "older": field.get("older") or "", "sources": notes(field.get("cite") or [])})
        # A field agents never mentioned is filled from what a linked source polls, marked as such.
        for key, (group, label) in FIELDS.items():
            polled = _polled(observed, key)
            if group == panel and polled and not any(row["key"] == key for row in rows):
                rows.append({"key": key, "label": label, "value": polled, "as_of": "", "older": "",
                             "sources": [], "polled": observed[0]["data"].get("source_label") or "a linked source"})
        rows.sort(key=lambda row: list(FIELDS).index(row["key"]))
        if rows:
            panels.append({"id": panel, "title": title, "rows": rows})
    tables = {}
    for table, shown in (("software", "software"), ("access", "access"), ("changes", "changes"), ("notes", "facts")):
        tables[shown] = [{**{key: value for key, value in row.items() if key != "cite"},
                          "sources": notes(row.get("cite") or [])} for row in asset.get(table) or []]
    systems = _systems(store)
    names = [system["name"], *system["aliases"]]
    # Where software runs, and what runs on a machine, as agents checked it (sources.placement), first; then what
    # agents' notes say runs on this one, unchecked: a record whose "Runs on" names this machine first ("nvr VM on
    # host hv1" runs on the VM, not on hv1), never one checked and said not to run here, nor one checked already.
    placements = _placements(store, seen)
    placed_on = placements.get(f"on:{system['id']}", [])
    placed_here = placements.get(f"here:{system['id']}", [])
    left_out = {entry["id"] for entry in placed_here + placements.get(f"not:{system['id']}", [])}
    from ..sources import placement

    machines = placement.targets(store, seen.resolution)
    off = {entry["id"] for entry in placements.get(f"off:{system['id']}", [])}
    for panel in panels:
        for row in panel["rows"]:
            first = placement.first_target(row["value"], machines) if row["key"] == "runs_on" else None
            if first is not None and first["id"] in off:
                # An agent checked it does not run there: the note is shown as outdated, never as fact.
                row["value"] = f"{row['value']} (an agent checked: it does not run on {first['name']})"
                row["refuted"] = True
    hosts, installed = [], []
    for other in systems:
        other_asset = _record_of(other)
        if other["id"] == system_id or not other_asset:
            continue
        runs_on = ((other_asset.get("fields") or {}).get("runs_on") or {}).get("value", "")
        if runs_on and _names_in(runs_on, [system], ""):
            first = placement.first_target(runs_on, machines)
            if other["id"] not in left_out and first is not None and first["id"] == system["id"]:
                hosts.append({"id": other["id"], "name": other["name"], "summary": other_asset.get("summary", "")})
        elif any(_names_in(row["name"], [system], "") for row in other_asset.get("software") or []):
            installed.append({"id": other["id"], "name": other["name"], "summary": other_asset.get("summary", "")})
    text = " ".join([*(row["value"] for panel in panels for row in panel["rows"]),
                     *(row["name"] for row in tables["software"]), *(row["detail"] for row in tables["access"])])
    return {
        "id": system["id"], "name": system["name"], "kind": system["kind"], "shelf": _shelf(system["kind"]),
        "shelf_title": next(title for key, title, _ in SHELVES if key == _shelf(system["kind"])),
        "aliases": [name for name in system["aliases"] if name not in names[:1]],
        "summary": asset.get("summary") or system.get("summary") or "",
        "filled": bool(kept), "unsupported": bool(stored) and not kept, "filled_at": asset.get("filled_at"),
        "memories": asset.get("memories") or len(store.system_records(system_id)),
        "panels": panels, **tables, "hosts": hosts, "installed_on": installed, "placed_on": placed_on,
        "placed_here": placed_here,
        "links": _names_in(text, systems, system["id"]), "sources": notes.sources(store),
        "monitored": monitored(observed, store), **_identity(seen, machine, system["id"]),
    }


def _identity(seen: _Observed, machine: Any, system_id: str = "") -> dict[str, Any]:
    """How the page's records came to be one machine, and the open checks about it, for the page's identity notes:
    what proved or matched them, and the records that may be the same machine but are kept apart."""

    if machine is None and not system_id:
        return {"identity": None, "checks": []}
    members = {member.id: member for member in (machine.members if machine is not None else [])}
    by_observation = {member.id: member.observation["id"] for member in members.values()}
    checks = []
    verifying = False
    for check in seen.resolution.checks:
        if not (set(check["pair"]) & (set(members) | {system_id} if system_id else set(members))):
            continue
        if check.get("verify"):
            # Already shown as this one machine: the page says an agent will confirm it, not that it may be the same.
            verifying = verifying or set(check["pair"]) <= set(members)
            continue
        mine = next((side for side in check["sides"] if side["id"] in members or side["id"] == system_id), None)
        other = next((side for side in check["sides"] if side is not mine), None)
        if mine is None or other is None:
            continue
        other_machine = seen.resolution.machine(other["id"])
        checks.append({"first": mine["id"], "second": other["id"], "name": other["name"], "about": other["about"],
                       "why": check["why"], "link": other_machine.id if other_machine is not None else other["id"]})
    identity = None
    if machine is not None:
        identity = {"how": machine.how, "because": machine.because[:8], "attached": machine.attached,
                    "verifying": verifying,
                    "attach_because": machine.attach_because[:8],
                    "records": [{"id": member.id, "observation": by_observation[member.id], "name": member.describe(),
                                 "others": [other for other in members if other != member.id]}
                                for member in members.values()]}
    return {"identity": identity, "checks": checks}


def _machine_page(store: Store, seen: _Observed, machine: Any) -> dict[str, Any]:
    """The page of a machine only linked sources know, with every source that reports it."""

    observed = next((rows for found, rows in seen.machines if found is machine), [])
    if not observed:
        return None
    shown = _machine_row(machine, observed, seen.beats)
    return {
        "id": machine.provisional, "name": shown["name"], "kind": shown["kind"], "shelf": shown["shelf"],
        "site": shown["site"], "source": " and ".join(shown["monitored"]),
        "shelf_title": next(title for key, title, _ in SHELVES if key == shown["shelf"]), "aliases": [],
        "summary": shown["summary"], "filled": False, "filled_at": None, "memories": 0, "only_monitored": True,
        "panels": [], "software": [], "access": [], "changes": [], "facts": [], "hosts": [], "installed_on": [],
        "links": [], "sources": [], "monitored": monitored(observed, store), "status": shown["status"],
        "status_since": shown["status_since"], "status_stale_since": shown["status_stale_since"],
        "placed_on": [], "placed_here": _placements(store, seen).get(f"here:{machine.id}", []),
        **_identity(seen, machine),
    }


def _checked_runs_on(store: Store, seen: _Observed, rows: list[dict[str, Any]]) -> None:
    """The list's Runs on column agrees with each page: what an agent checked comes first, and a note an agent
    checked is wrong is not shown."""

    from ..sources import placement

    placements = _placements(store, seen)
    if not placements:
        return
    machines = placement.targets(store, seen.resolution)
    for row in rows:
        on = placements.get(f"on:{row['id']}", [])
        if on:
            row["runs_on"] = ", ".join(entry["name"] for entry in on)
            continue
        off = {entry["id"] for entry in placements.get(f"off:{row['id']}", [])}
        first = placement.first_target(row.get("runs_on") or "", machines) if off else None
        if first is not None and first["id"] in off:
            row["runs_on"] = ""


def _placements(store: Store, seen: _Observed) -> dict[str, list[dict[str, Any]]]:
    from ..sources import placement

    try:
        return placement.placed(store, seen.resolution)
    except Exception:   # never stops a page
        return {}


def project_record(store: Store, system: dict[str, Any]) -> dict[str, Any]:
    """A project's page: panels of fields and tables of decisions, rules, systems, how-tos and gotchas, with
    numbered sources, like an asset's. An unfilled project shows its summary until the learner fills it."""

    stored = _record_of(system)
    texts = _cited_texts(store, stored)
    kept = supported(stored, set(texts), texts)
    record = kept or {"summary": system.get("summary") or "", "fields": {}}
    notes = _Notes()
    panels = []
    for panel, title in PROJECT_PANELS.items():
        rows = [{"key": key, "label": label, "value": field["value"], "as_of": field.get("as_of") or "",
                 "older": field.get("older") or "", "sources": notes(field.get("cite") or [])}
                for key, (group, label) in PROJECT_FIELDS.items()
                if group == panel and (field := (record.get("fields") or {}).get(key)) and field.get("value")]
        for row in rows:
            if row["key"] == "admin_access":
                # A Copy button only for a command a cited memory gives word for word, without the notes around it.
                field = record["fields"]["admin_access"]
                row["command"] = command_in(field["value"], field.get("cite") or [], texts)
        if rows:
            panels.append({"id": panel, "title": title, "rows": rows})
    tables = []
    for table, (title, columns, _, _) in PROJECT_TABLES.items():
        rows = [{"cells": [str(row.get(column) or "") for column in columns], "sources": notes(row.get("cite") or [])}
                for row in record.get(table) or []]
        if rows:
            tables.append({"id": table, "title": title, "columns": [PROJECT_COLUMNS[column] for column in columns],
                           "keys": list(columns), "rows": rows})
    systems = store.systems_list()
    text = " ".join([*(row["value"] for panel in panels for row in panel["rows"]),
                     *(cell for table in tables for row in table["rows"] for cell in row["cells"])])
    return {
        "id": system["id"], "name": system["name"], "kind": system["kind"], "shelf": _shelf(system["kind"]),
        "shelf_title": next(title for key, title, _ in SHELVES if key == _shelf(system["kind"])), "project": True,
        "aliases": [name for name in system["aliases"] if name != system["name"]],
        "summary": record.get("summary") or system.get("summary") or "",
        "filled": bool(kept), "unsupported": bool(stored) and not kept, "filled_at": record.get("filled_at"),
        "memories": record.get("memories") or len(store.system_records(system["id"])),
        "panels": panels, "tables": tables, "software": [], "access": [], "changes": [], "facts": [], "hosts": [],
        "installed_on": [], "links": _names_in(text, systems, system["id"]), "sources": notes.sources(store),
        "monitored": [],
    }
