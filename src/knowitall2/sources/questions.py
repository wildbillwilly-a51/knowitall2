"""Questions agents add to a linked system (docs/live-reads-plan.md, 3a-3).

A question is data, never code: one GET of a path on the linked address that holds the record's own key as one
whole segment, a JSON answer, the fields to show (each with a type, and whether it is required) and conditions the
whole answer must meet. Nothing else can be expressed, so nothing else can be sent. It runs like a built-in lookup
(``lookups.read``): on the server only, on a read-only account, for one certain record, logged and never kept.

Questions live on the link beside its plan and the owner's controls, never in the plan: a plan's hash is the
revision its identifiers were reviewed under, so adding a question to it would undo that review. Agents add,
change and remove them with no approval (the owner, 2026-12-17: "No, agents decide"; 2026-12-21: any connected
agent); the server's page lists each with who added it, and the owner can turn one off or remove it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from .http import SourceError

# Link types a question can be added to: they read JSON over HTTP with the link's own sign-in.
ADDS_TO = ("http", "librenms")
_NAME = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_LABEL = re.compile(r"^[A-Za-z][A-Za-z0-9 _()/.%-]{0,39}$")
_DOTTED = re.compile(r"^[A-Za-z0-9_@$-]+(?:\.[A-Za-z0-9_@$-]+)*$")
_PATH_CHARACTERS = re.compile(r"^[A-Za-z0-9_\-./{}:@]+$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")
FIELD_TYPES = ("text", "integer", "number", "boolean", "time")
MAX_FIELDS, MAX_EXPECT, MAX_KEY = 30, 5, 200
MAX_SHOWN = 50          # items shown; all are counted and checked
MAX_ITEMS = 20000       # items an answer may hold at all
MAX_TEXT = 300          # characters of one text value shown; a longer one is cut and the answer says so


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> str:
    return _iso(datetime.now(timezone.utc))


def record_sets(item: dict[str, Any]) -> dict[str, str]:
    """The record sets a question may be about, by the name an agent uses, with the set KnowItAll2 keeps their
    records under: a recipe's own sets, or LibreNMS's devices."""

    if item.get("type") == "http":
        return {str(spec["set"]): str(spec["set"]) for spec in (item.get("plan") or {}).get("records") or []
                if spec.get("set")}
    if item.get("type") == "librenms":
        return {"devices": ""}
    return {}


def added(item: dict[str, Any], taken: set[str] | dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The questions added to a link, by name (never one of the connector's own names, ``taken``)."""

    if item.get("type") not in ADDS_TO:
        return {}
    return {name: entry["declaration"] for name, entry in (item.get("lookup_defs") or {}).items()
            if name not in taken and isinstance(entry, dict) and isinstance(entry.get("declaration"), dict)}


def _bad(where: str, message: str) -> SourceError:
    return SourceError(f"The question's {where} {message}")


def _secret_path(text: str) -> bool:
    from .recipe import _SECRET_NAME

    return any(_SECRET_NAME.search(part) for part in text.split("."))


def check(item: dict[str, Any], name: Any, raw: Any, *, built_in: set[str] | dict[str, Any]) -> dict[str, Any]:
    """A question as it will run, or an error that says exactly what to fix."""

    from .recipe import _SECRET_NAME, check_operation

    if item.get("type") not in ADDS_TO:
        raise SourceError(f"{item['name']} is a {item.get('type')} link; questions can be added to web API and "
                          "LibreNMS links.")
    if not isinstance(name, str) or not _NAME.match(name):
        raise SourceError("A question's name is 2 to 40 lowercase letters, digits or _, starting with a letter "
                          "(such as vm_power).")
    if name in built_in:
        raise SourceError(f"{name!r} is {item['name']}'s own built-in question; choose another name.")
    if not isinstance(raw, dict):
        raise SourceError("A question is an object with summary, set, path and fields, and optionally items, single "
                          "and expect.")
    known = {"summary", "set", "path", "items", "single", "fields", "expect", "count"}
    if set(raw) - known:
        raise SourceError(f"The question has unknown keys {sorted(set(raw) - known)}; allowed: {sorted(known)}.")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 300:
        raise _bad("summary", "must say in up to 300 characters what it answers.")
    sets = record_sets(item)
    record_set = raw.get("set")
    if not isinstance(record_set, str) or record_set not in sets:
        raise _bad("set", f"must be one of the record sets {item['name']} reports: "
                          f"{', '.join(sorted(sets)) or 'none yet'}.")
    path = raw.get("path")
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 300:
        raise _bad("path", "must be a path on the linked address (up to 300 characters), such as "
                           "/api/vcenter/vm/{key}.")
    rest = path.replace("{key}", "", 1)
    if path.count("{key}") != 1 or "{" in rest or "}" in rest or not re.search(r"(?:^|/)\{key\}(?:/|$)", path):
        raise _bad("path", "must hold {key} (the record's own key) once, as a whole segment, and nothing else in "
                           "braces.")
    if not _PATH_CHARACTERS.match(path) or "//" in path or any(segment in (".", "..") for segment in path.split("/")):
        raise _bad("path", "must be a plain path of letters, digits and - _ . / : @, with no query, no encoded "
                           "characters and no . or .. segments.")
    check_operation(path.replace("{key}", "x"), {})
    items = raw.get("items", "$")
    if not isinstance(items, str) or len(items) > 200 or not (items == "$" or _DOTTED.match(items)):
        raise _bad("items", "must be \"$\" (the whole answer) or a dotted path to it, such as data.devices.")
    if items != "$" and _secret_path(items):
        raise _bad("items", "names something like a secret; it is never read.")
    single = raw.get("single", items == "$")
    if not isinstance(single, bool):
        raise _bad("single", "must be true (the answer is one object) or false (a list of them).")
    fields = raw.get("fields")
    if not isinstance(fields, dict) or not 1 <= len(fields) <= MAX_FIELDS:
        raise _bad("fields", f"must name 1 to {MAX_FIELDS} fields, such as {{\"Power\": {{\"path\": \"power_state\", "
                             "\"type\": \"text\", \"required\": true}}.")
    checked_fields = {}
    for label, spec in fields.items():
        if not isinstance(label, str) or not _LABEL.match(label):
            raise _bad("fields", f"has a label {label!r}: up to 40 letters, digits, spaces and _ ( ) / . % -, "
                                 "starting with a letter.")
        if not isinstance(spec, dict) or set(spec) - {"path", "type", "required"}:
            raise _bad(f"field {label!r}", "must be {\"path\": ..., \"type\": ..., \"required\": true or false}.")
        where = spec.get("path")
        if not isinstance(where, str) or len(where) > 200 or not _DOTTED.match(where):
            raise _bad(f"field {label!r}", "needs a dotted path in each item, such as cpu.count.")
        if _secret_path(where) or _SECRET_NAME.search(label):
            raise _bad(f"field {label!r}", "names something like a secret; it is never read.")
        if spec.get("type") not in FIELD_TYPES:
            raise _bad(f"field {label!r}", f"needs a type: {', '.join(FIELD_TYPES)}.")
        if not isinstance(spec.get("required", False), bool):
            raise _bad(f"field {label!r}", "has required that is not true or false.")
        checked_fields[label] = {"path": where, "type": spec["type"], "required": spec.get("required") is True}
    expect = raw.get("expect") or {}
    if not isinstance(expect, dict) or len(expect) > MAX_EXPECT:
        raise _bad("expect", f"must be up to {MAX_EXPECT} paths in the whole answer, each with the values it may "
                             "have, such as {\"status\": [\"ok\"]}.")
    if not any(spec["required"] for spec in checked_fields.values()):
        raise _bad("fields", "need at least one required field, so an error the source answers with is never shown "
                             "as an item with nothing reported.")
    count = raw.get("count")
    if count is not None and (single or not isinstance(count, str) or len(count) > 200 or not _DOTTED.match(count)
                              or _secret_path(count)):
        raise _bad("count", "is, for a list, the dotted path of the number of items the answer says it holds (such "
                            "as count); where the answer gives it, the answer must hold exactly that many.")
    checked_expect = {}
    for where, values in expect.items():
        if not isinstance(where, str) or len(where) > 200 or not _DOTTED.match(where) or _secret_path(where):
            raise _bad("expect", f"has a path {where!r} that is not a dotted path, or names something like a secret.")
        if (not isinstance(values, list) or not 1 <= len(values) <= 10
                or not all(isinstance(value, (str, int, float, bool)) for value in values)
                or any(isinstance(value, str) and len(value) > 100 for value in values)):
            raise _bad("expect", f"needs 1 to 10 plain values for {where!r}.")
        checked_expect[where] = list(values)
    return {"kind": "fields", "summary": " ".join(summary.split()), "set": record_set, "path": path,
            "items": items, "single": single, "fields": checked_fields, "expect": checked_expect, "count": count,
            "target": f"one record of {record_set}", "params": {}}


def _by(by: str) -> str:
    from . import _clean

    return _clean(" ".join(str(by or "").split()))[:80] or "an agent"


def _revision(rev: Any) -> int | None:
    if rev is None:
        return None
    if isinstance(rev, bool) or not isinstance(rev, int):
        raise SourceError("rev is the revision number the change replaces (the lookups action lists it).")
    return rev


def define(link_id: str, name: str, raw: Any, *, by: str, rev: Any = None) -> dict[str, Any]:
    """Add a question to a link, or change one (``rev``: the revision it replaces; a stale one is refused). A
    change ends an owner's "allow anyway" for it (never revived by an old declaration coming back); the owner's
    "off" stays."""

    from . import _update, link
    from .lookups import built_in

    check(link(link_id), name, raw, built_in=built_in(link(link_id)))
    who, wanted = _by(by), _revision(rev)
    done: dict[str, str] = {}

    def change(current: dict[str, Any]) -> None:
        checked = check(current, name, raw, built_in=built_in(current))   # against the link as it is now
        definitions = dict(current.get("lookup_defs") or {})
        existing = definitions.get(name)
        if existing and wanted is None:
            raise SourceError(f"{current['name']} already has a question {name!r} (revision {existing['rev']}); to "
                              f"change it, give rev {existing['rev']}.")
        if wanted is not None and (not existing or int(existing["rev"]) != wanted):
            now = f"at revision {existing['rev']}" if existing else "not there"
            raise SourceError(f"{current['name']}'s question {name!r} is {now}, not {wanted}: it changed meanwhile. "
                              "List the lookups again before changing it.")
        states = dict(current.get("lookups") or {})
        state = dict(states.get(name) or {})
        number = int(state.get("last_rev") or 0) + 1   # revisions never repeat, even after a removal
        stamp = _now()
        definitions[name] = {"declaration": checked, "rev": number,
                             "added_by": existing["added_by"] if existing else who,
                             "added_at": existing["added_at"] if existing else stamp,
                             "changed_by": who, "changed_at": stamp}
        state["last_rev"] = number
        state.pop("allowed", None)
        states[name] = state
        current["lookup_defs"], current["lookups"] = definitions, states
        done["what"] = f"question {name} {'changed' if existing else 'added'} (revision {number})"

    _update(link_id, before=change)
    return _update(link_id, note=(who, done["what"]))


def undefine(link_id: str, name: str, *, by: str, rev: Any = None) -> dict[str, Any]:
    """Remove a question agents added: ``rev``, its revision now, says which one (any connected agent may remove
    one, the owner, 2026-12-21). The owner's "off" for the name stays, so a question added again under it is still
    off."""

    from . import _update, link
    from .lookups import built_in

    item = link(link_id)
    if name in built_in(item):
        raise SourceError(f"{name!r} is {item['name']}'s own built-in question; it can be turned off, not removed.")
    who, wanted = _by(by), _revision(rev)
    if wanted is None:
        raise SourceError("Removing a question names its revision (rev, as lookups lists it), so a newer one is not "
                          "removed by mistake.")

    def change(current: dict[str, Any]) -> None:
        definitions = dict(current.get("lookup_defs") or {})
        existing = definitions.get(name)
        if existing is None:
            raise SourceError(f"{current['name']} has no added question {name!r}.")
        if int(existing["rev"]) != wanted:
            raise SourceError(f"{current['name']}'s question {name!r} is at revision {existing['rev']}, not "
                              f"{wanted}: it changed meanwhile.")
        del definitions[name]
        states = dict(current.get("lookups") or {})
        state = dict(states.get(name) or {})
        state.pop("allowed", None)
        states[name] = state
        current["lookup_defs"], current["lookups"] = definitions, states

    _update(link_id, before=change)
    return _update(link_id, note=(who, f"question {name} removed"))


# --- running one, in the worker ---


def _at(value: Any, path: str) -> tuple[Any, bool]:
    """The value at a dotted path, and whether it is there at all."""

    if path == "$":
        return value, True
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None, False
    return value, True


def _same(value: Any, wanted: Any) -> bool:
    if isinstance(value, bool) or isinstance(wanted, bool):
        return isinstance(value, bool) and isinstance(wanted, bool) and value == wanted
    if isinstance(value, (int, float)) and isinstance(wanted, (int, float)):
        return value == wanted
    return isinstance(value, str) and isinstance(wanted, str) and value == wanted


def _typed(value: Any, kind: str, label: str) -> Any:
    if kind == "text" and isinstance(value, str):
        return value
    if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
        return value
    if kind == "number" and isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
            and abs(value) != float("inf"):
        return value
    if kind == "boolean" and isinstance(value, bool):
        return value
    if kind == "time":
        # A date and time as the source gives it (ISO 8601), or seconds since 1970 (shown in UTC).
        if isinstance(value, str) and len(value) <= 64 and _TIME.match(value):
            try:   # a real date and time, not only its shape
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                return value
            except ValueError:
                pass
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e11:
            return _iso(datetime.fromtimestamp(value, timezone.utc))
    raise SourceError(f"The answer's {label} is not of the type the question says ({kind}), so the answer was not "
                      "used; the question may need correcting.")


def shape(declaration: dict[str, Any], data: Any) -> dict[str, Any]:
    """What an answer says, field by field, or an error: a condition unmet, the items not where the question says,
    an item that is not an object, a required field missing or of another type. A malformed answer is never shown
    as "none"; a missing optional field is shown as not reported."""

    for where, allowed in declaration["expect"].items():
        value, there = _at(data, where)
        if not there or not any(_same(value, wanted) for wanted in allowed):
            raise SourceError(f"The answer did not meet the question's condition on {where}, so it was not used.")
    found, there = _at(data, declaration["items"])
    if not there:
        raise SourceError("The answer did not hold what the question reads, so it was not used.")
    if declaration["single"]:
        if not isinstance(found, dict):
            raise SourceError("The answer was not the one object the question reads, so it was not used.")
        entries = [found]
    else:
        if not isinstance(found, list):
            raise SourceError("The answer was not the list the question reads, so it was not used.")
        if len(found) > MAX_ITEMS:
            raise SourceError(f"The answer held more than {MAX_ITEMS} items, so it was not used.")
        if declaration.get("count"):
            # Where the answer says how many it holds, it must hold that many (some versions leave the count out).
            said, there = _at(data, declaration["count"])
            if there and (isinstance(said, bool) or not isinstance(said, int) or said != len(found)):
                raise SourceError("The answer's count did not match the items it held, so it was not used.")
        entries = found
    shown, missing, cut = [], set(), set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise SourceError("An item of the answer was not an object, so the answer was not used.")
        row: dict[str, Any] = {}
        for label, spec in declaration["fields"].items():
            value, there = _at(entry, spec["path"])
            if not there or value is None:
                if spec["required"]:
                    raise SourceError(f"The answer has no {label}, which the question requires, so it was not used.")
                row[label] = None
                missing.add(label)
                continue
            value = _typed(value, spec["type"], label)
            if isinstance(value, str) and len(value) > MAX_TEXT:
                value = value[:MAX_TEXT]
                cut.add(label)
            row[label] = value
        if len(shown) < MAX_SHOWN:
            shown.append(row)
    return {"items": shown, "count": len(entries), "shown": len(shown), "not_reported": sorted(missing),
            "cut": sorted(cut)}


def run(client: Any, declaration: dict[str, Any], key: str) -> dict[str, Any]:
    """One question for one record's key: its one GET, and the answer shaped (``shape``)."""

    from urllib.parse import quote

    key = str(key)
    if not key or len(key) > MAX_KEY or key in (".", ".."):
        raise SourceError("The record's key cannot be asked with.")
    path = declaration["path"].replace("{key}", quote(key, safe=""))
    if hasattr(client, "get"):   # LibreNMS's client: the status and the decoded JSON
        status, data = client.get(path)
        if status == 200 and data is None:
            raise SourceError("The answer was not JSON, so it was not used.")
    else:
        response = client.fetch(path)
        status, data = response.status, None
        if status == 200:
            try:
                data = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise SourceError("The answer was not JSON, so it was not used.") from None
    if status != 200:
        # A 404 is an error too: the record was asked for by its own key, so "not found" is not "none".
        raise SourceError(f"The source answered {status} to the question, so nothing is shown.")
    return shape(declaration, data)
