"""The Inventory page: an asset record for each device, server, service and product (docs/inventory-design.md).

What it knows (``library``) shows the memories themselves. The Inventory shows the record the learner filled
for each system (``learning/assets``): fixed fields in panels and tables, as an RMM or monitoring tool shows a
device, each value with the date it was true and the memories it came from. A system whose record is not filled
yet shows what its names and the deterministic server inventory already tell.
"""

from __future__ import annotations

import re
from typing import Any

from ..learning.assets import FIELDS, KINDS, PANELS, supported
from ..store import Store
from . import library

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


def _value(asset: dict[str, Any] | None, key: str, fallback: dict[str, str]) -> str:
    field = ((asset or {}).get("fields") or {}).get(key) or {}
    return field.get("value") or fallback.get(key, "")


def _polled(observed: list[dict[str, Any]], key: str) -> str:
    """A field as a linked source reports it now (the first source that has it)."""

    return next((str(row["data"].get("fields", {}).get(key)) for row in observed
                 if row["data"].get("fields", {}).get(key)), "")


def _row(system: dict[str, Any], usage: dict[str, tuple[int, int]],
         observed: list[dict[str, Any]] = ()) -> dict[str, Any]:
    asset = system.get("asset")
    names = _from_names(system)
    count, used = usage.get(system["id"], (0, 0))
    # What a linked source polls is newer than what agents last said: it comes first for the list's columns.
    return {
        "id": system["id"], "name": system["name"], "kind": system["kind"], "shelf": _shelf(system["kind"]),
        "summary": (asset or {}).get("summary") or system.get("summary") or "",
        "type": _value(asset, "type", {}) or _polled(observed, "type"),
        "ip": _polled(observed, "ip") or _value(asset, "ip", names),
        "hostname": _value(asset, "hostname", names) or _polled(observed, "hostname"),
        "os": _polled(observed, "os") or _value(asset, "os", {}) or _value(asset, "version", {}),
        "runs_on": _value(asset, "runs_on", {}) or _value(asset, "location", {}) or _polled(observed, "location"),
        "status": _polled(observed, "status"), "monitored": [row["data"].get("source_label") for row in observed],
        "site": next((row["data"]["site"] for row in observed if row["data"].get("site")), ""),
        "filled": bool(asset), "filled_at": (asset or {}).get("filled_at"), "memories": count, "used": used,
    }


def _device_shelf(row: dict[str, Any]) -> str:
    kind = row["data"].get("kind")
    if kind:
        return _shelf(kind)
    # A connector that does not say what each record is (LibreNMS): its device type decides.
    kind = str(row["data"].get("fields", {}).get("type", "")).casefold()
    return "servers" if any(word in kind for word in ("server", "workstation", "laptop", "desktop", "vm")) else "devices"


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


def _observed_by_system(store: Store) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    by_system: dict[str, list[dict[str, Any]]] = {}
    alone = []
    for row in store.observations():
        if row["gone_at"]:
            continue
        if row["system_id"]:
            by_system.setdefault(row["system_id"], []).append(row)
        else:
            alone.append(row)
    return by_system, alone


def _usage(store: Store) -> dict[str, tuple[int, int]]:
    rows = store.connection.execute(
        "SELECT n.system_id, COUNT(*), COALESCE(SUM(r.recall_count), 0) FROM record_notes n "
        "JOIN records r ON r.id = n.record_id WHERE r.status = 'active' AND n.system_id IS NOT NULL "
        "GROUP BY n.system_id").fetchall()
    return {row[0]: (int(row[1]), int(row[2])) for row in rows}


def _active(store: Store) -> set[str]:
    return {row[0] for row in store.connection.execute("SELECT id FROM records WHERE status = 'active'")}


def _systems(store: Store) -> list[dict[str, Any]]:
    """Every system, its asset record showing only what an active memory still supports (``supported``)."""

    active = _active(store)
    return [{**system, "asset": supported(system.get("asset"), active)} for system in store.systems_list()]


def _assets(store: Store) -> list[dict[str, Any]]:
    return [system for system in _systems(store) if system["kind"] in KINDS]


def home(store: Store) -> dict[str, Any]:
    """Every asset with something known about it, as rows for the list, with each tab's count."""

    usage = _usage(store)
    observed, alone = _observed_by_system(store)
    rows = [_row(system, usage, observed.get(system["id"], [])) for system in _assets(store)
            if usage.get(system["id"], (0, 0))[0] or system["id"] in observed]
    rows += [_device_row(row) for row in alone]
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
    observed, alone = _observed_by_system(store)
    scored = []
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
        asset = system.get("asset") or {}
        names = " ".join([system["name"], *system["aliases"]])
        candidates: list[tuple[str, str]] = [("Name", names)]
        for row in polled:
            candidates += [(FIELDS.get(key, ("", key))[1], str(value)) for key, value in (row["data"].get("fields") or {}).items()]
            candidates += [("Site", str(row["data"].get("site") or ""))]
            candidates += [(str(label), str(value)) for label, value in (row["data"].get("details") or {}).items()]
            candidates += _table_text(row)
        candidates += [(FIELDS[key][1], field["value"]) for key, field in (asset.get("fields") or {}).items()
                       if key in FIELDS]
        candidates += [("Software", " ".join([row["name"], row["version"], row["port"]])) for row in asset.get("software", [])]
        candidates += [("Access", row["method"] + " " + row["detail"]) for row in asset.get("access", [])]
        candidates += [("Summary", asset.get("summary") or system.get("summary") or "")]
        everything = " ".join(text for _, text in candidates)
        if not _matches(words, everything):
            continue
        matched = next(((label, text) for label, text in candidates if _matches(words, text)), None)
        rank = 0 if _matches(words, names) else 1 if matched and matched[0] != "Summary" else 2
        row = _row(system, usage, polled)
        row["matched"] = {"label": matched[0], "value": matched[1][:160]} if matched and rank else None
        scored.append((rank, row["name"].casefold(), row))
    scored.sort(key=lambda item: item[:2])
    return {"query": query, "rows": [row for _, _, row in scored[:RESULTS]]}


def _table_text(row: dict[str, Any]) -> list[tuple[str, str]]:
    """A device's polled tables, as searchable text: a port description or a neighbor's name finds it."""

    return [(table.get("title", name), " ".join(str(cell) for cell in line))
            for name, table in (row["data"].get("tables") or {}).items() for line in table.get("rows", [])]


def monitored(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What each linked source reports about one asset, for its page: fields, details, tables and history."""

    shown = []
    for row in rows:
        data = row["data"]
        shown.append({
            "id": row["id"], "source": data.get("source_label") or row["source"], "origin": data.get("origin_name", ""),
            "name": row["name"], "kind": data.get("kind") or "device", "site": data.get("site", ""), "changed_at": row["changed_at"], "seen_at": row["seen_at"], "gone_at": row["gone_at"],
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
        "links": [], "sources": [], "monitored": monitored([row]),
    }


def record(store: Store, system_id: str, elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """One asset's page: panels of fields, tables, related assets and numbered sources."""

    if system_id.startswith("obs-"):
        return device(store, system_id)
    system = store.system(system_id)
    if system is None:
        return None
    stored = system.get("asset") or {}
    cited = {memory_id for item in [*(stored.get("fields") or {}).values(),
                                    *(row for table in ("software", "access", "changes", "notes")
                                      for row in stored.get(table) or [])]
             if isinstance(item, dict) for memory_id in item.get("cite") or []}
    texts = {row.id: row.text for row in (store.get(memory_id) for memory_id in cited)
             if row is not None and row.status == "active"}
    asset = supported(system.get("asset"), set(texts), texts) or _fallback(store, system, elsewhere)
    observed = [row for row in store.observations() if row["system_id"] == system_id and not row["gone_at"]]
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
    # What runs on this one, and where this one is installed: other records that name it.
    hosts, installed = [], []
    for other in systems:
        other_asset = other.get("asset")
        if other["id"] == system_id or not other_asset:
            continue
        runs_on = ((other_asset.get("fields") or {}).get("runs_on") or {}).get("value", "")
        if runs_on and _names_in(runs_on, [system], ""):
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
        "filled": bool(system.get("asset")), "filled_at": asset.get("filled_at"),
        "memories": asset.get("memories") or len(store.system_records(system_id)),
        "panels": panels, **tables, "hosts": hosts, "installed_on": installed,
        "links": _names_in(text, systems, system_id), "sources": notes.sources(store),
        "monitored": monitored(observed),
    }
