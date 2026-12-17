"""The universal connector: any HTTP read API, described by a recipe the agent writes (docs/sources-design.md).

A recipe is data, never code. It names the requests to make (GET only, on the linked server, under its address),
how to pick the items out of each answer (JSON paths, XML element paths, or regular expressions over text), and
how each item becomes a record: its kind (a device, a network, a project…), its site, Inventory fields, details
and tables. KnowItAll2 checks a recipe before it is saved, runs it with limits on requests, sizes and time, and
keeps only what the recipe extracts: raw answers and configuration text are never stored.

What keeps a system safe is the account: link it with a read-only account. KnowItAll2 sends only GET requests,
and refuses requests whose words ask for a change (delete, restart, commit…), but some APIs act on a GET, so this
check catches mistakes, not intent.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from . import evidence
from .http import HttpClient, SourceError, auth_spec

RECIPE_VERSION = 1
FORMATS = ("json", "xml", "text")
KINDS = ("device", "server", "service", "network", "project", "software", "other")
MAX_REQUESTS = 3000           # requests in one poll
MAX_ITEMS = 50_000            # items across one poll
MAX_RECORDS = 5000            # records one link keeps
MAX_PAGES = 500
MAX_TOTAL_BYTES = 300 * 1024 * 1024
MAX_VALUE = 300               # characters in one field, detail or cell
MAX_DETAILS = 40
MAX_COLUMNS = 12
MAX_ROWS = 500
MAX_PATTERN = 300
MAX_LINE = 400                # characters of a text line a pattern sees
TEST_PARENTS = 3              # a test reads the follow-up requests of this many items
TEST_PAGES = 2
PROBE_LINES = 200
DEFAULT_DEADLINE, MAX_DEADLINE = 10, 30   # minutes one poll may take

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_TEMPLATE = re.compile(r"\{([^{}]*)\}")
_PATH = re.compile(r"^[\w\-.*@:/#]+$")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,60}$")
# Fields whose names say they hold a secret are never read from JSON or XML answers.
_SECRET_NAME = re.compile(r"(?i)passw|passphrase|secret|token|private|communit|psk|credential|api_?key|auth_?key"
                          r"|^auth$|authorization|cookie|session_?id|^key$")
# Text lines that may hold a secret are dropped before anything reads them, probe included.
_SECRET_LINE = re.compile(r"(?i)passw|passphrase|secret|\bkey\b|key-string|communit|tacacs|radius|pre-?shared|\bpsk\b"
                          r"|credential|token|private|\bhash\b|\bmd5\b|\bsha\d*\b|snmp-server user|\bauth\b"
                          r"|authentication|encrypted|\bcipher")
_BLOB_LINE = re.compile(r"^\s*(?:[0-9A-Fa-f]{8}(?:\s+[0-9A-Fa-f]{2,8})+|[0-9A-Fa-f]{32,}|[A-Za-z0-9+/=]{40,})\s*$")
# Words that ask a system to change something. A request whose own words contain one is refused.
_ACTIONS = {
    "delete", "remove", "restart", "reboot", "shutdown", "reset", "commit", "clear", "edit", "rename", "clone",
    "import", "install", "upgrade", "request", "revert", "execute", "exec", "kill", "purge", "wipe", "destroy",
    "rollback", "trigger", "retry", "cancel", "poweroff", "apply", "approve", "deploy", "override", "unlock",
    "suspend", "erase", "reload", "flush", "drop", "truncate", "write", "push", "rotate", "revoke",
    # Asking a system to look again is a change too: LibreNMS's GET .../discover schedules a rediscovery.
    "discover", "rediscover", "rescan",
}
# For a parameter that names the operation (action=, type=, cmd=…), these are changes too.
_ACTION_PARAMS = {"action", "type", "cmd", "command", "op", "operation", "method", "do", "verb", "mode"}
_ACTION_VALUES = _ACTIONS | {"set", "move", "create", "update", "add", "run", "start", "stop", "enable", "disable",
                             "load", "save", "post", "put", "patch", "lock", "user-id", "userid"}
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)(?:[+*]|\{\d*,\})")
FILTERS = ("day", "lower", "upper", "first", "count", "speed", "mac", "bytes", "since", "trim", "map")
# How a field changes: a spec field (an OS version) keeps a dated history line for each change; a state field
# (up or down, power) keeps only its latest value and since when; a list (other addresses) counts a change only
# once two polls in a row agree. Identity is never a field's class: it is evidence (``identifiers``).
CLASSES = ("spec", "state", "list")
MAX_IDENTIFIER_TEMPLATES = 4
MAX_PAIRS = 2
MAX_SIGHTINGS = 4000   # sightings one record may report (a core router's ARP table)
# How records relate, read only from a typed source relation (a host's list of its VMs, by their own ids), never
# from a name or an address coinciding.
RELATIONS = ("runs_on", "part_of", "managed_by", "connected_to")


# --- checking a recipe ---


def _error(where: str, message: str) -> SourceError:
    return SourceError(f"Recipe {where}: {message}")


def _string(value: Any, where: str, *, required: bool = True, limit: int = 500) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise _error(where, f"must be text of at most {limit} characters.")
    return value


def _templates(value: Any, where: str) -> list[str]:
    """A template, or a list of them tried in order: the first that renders to something is used."""

    found = value if isinstance(value, list) else [value]
    if not found or len(found) > 5:
        raise _error(where, "must be a template such as \"{name}\", or a list of up to 5 tried in order.")
    for template in found:
        _string(template, where)
        for expression in _TEMPLATE.findall(template):
            _check_expression(expression, where)
        if template.count("{") != template.count("}"):
            raise _error(where, f"has unbalanced braces: {template!r}.")
    return found


def _check_expression(expression: str, where: str) -> None:
    path, *filters = [part.strip() for part in expression.split("|")]
    if not path or not _PATH.match(path):
        raise _error(where, f"{{{expression}}} must name a path such as {{name}}, {{os.version}} or {{@id}}.")
    for item in filters:
        name = item.split(":", 1)[0]
        if name not in FILTERS:
            raise _error(where, f"unknown filter |{name}. Known: {', '.join(FILTERS)}.")


def _pattern(value: Any, where: str) -> re.Pattern[str]:
    text = _string(value, where, limit=MAX_PATTERN)
    if _NESTED_QUANTIFIER.search(text):
        raise _error(where, "nests a repeated group inside a repeat, such as (a+)+; write it without the nesting.")
    try:
        return re.compile(text)
    except re.error as exc:
        raise _error(where, f"is not a valid regular expression: {exc}.") from None


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+(?:-[a-z]+)?", text.casefold()))


def _static(template: str) -> str:
    return _TEMPLATE.sub(" ", template)


def check_operation(path: str, params: dict[str, str]) -> None:
    """Refuse a request whose own words ask for a change. Values filled in from items are checked only when
    they are XML commands, so a device named "reset-lab" is still read."""

    words = _words(_static(path)) | set().union(*(_words(key) for key in params), set())
    for key, value in params.items():
        static = _static(value)
        if key.casefold() in _ACTION_PARAMS and _words(static) & _ACTION_VALUES:
            raise SourceError(f"The request's {key}={static.strip()!r} asks the system to change something; "
                              "KnowItAll2 only reads.")
        words |= _words(static)
        if value.lstrip().startswith("<"):
            words |= {tag.casefold() for tag in re.findall(r"<\s*([A-Za-z][\w-]*)", value)}
    asked = words & _ACTIONS
    if asked:
        raise SourceError(f"The request {path!r} contains {', '.join(sorted(asked))}, which asks the system to "
                          "change something; KnowItAll2 only reads. Use read operations (show, get, list).")


def check(plan: Any) -> dict[str, Any]:
    """The recipe as it will run, or an error that says exactly what to fix."""

    if not isinstance(plan, dict):
        raise _error("", "must be an object with recipe, label, requests and records.")
    if plan.get("recipe") != RECIPE_VERSION:
        raise _error("recipe", f"must be {RECIPE_VERSION} (the recipe format's version).")
    known = {"recipe", "label", "interval_minutes", "deadline_minutes", "requests", "records"}
    if set(plan) - known:
        raise _error("", f"has unknown keys {sorted(set(plan) - known)}; allowed: {sorted(known)}.")
    label = _string(plan.get("label"), "label", limit=60)
    deadline = plan.get("deadline_minutes", DEFAULT_DEADLINE)
    if isinstance(deadline, bool) or not isinstance(deadline, int) or not 1 <= deadline <= MAX_DEADLINE:
        raise _error("deadline_minutes", f"must be a whole number from 1 to {MAX_DEADLINE}.")
    requests = plan.get("requests")
    if not isinstance(requests, list) or not 1 <= len(requests) <= 12:
        raise _error("requests", "must be a list of 1 to 12 requests.")
    checked_requests: list[dict[str, Any]] = []
    names: dict[str, dict[str, Any]] = {}
    for index, request in enumerate(requests):
        checked = _check_request(request, f"requests[{index}]", names)
        names[checked["name"]] = checked
        checked_requests.append(checked)
    records = plan.get("records")
    if not isinstance(records, list) or not 1 <= len(records) <= 8:
        raise _error("records", "must be a list of 1 to 8 record sets.")
    sets: set[str] = set()
    checked_records = []
    for index, record in enumerate(records):
        checked = _check_record(record, f"records[{index}]", names)
        if checked["set"] in sets:
            raise _error(f"records[{index}].set", f"{checked['set']!r} is used twice.")
        sets.add(checked["set"])
        checked_records.append(checked)
    for index, record in enumerate(checked_records):
        for relation in record["relations"]:
            if relation["set"] not in sets:
                raise _error(f"records[{index}].relations", f"names the set {relation['set']!r}, which no record "
                                                            "of this recipe makes.")
    return {"recipe": RECIPE_VERSION, "label": label, "deadline_minutes": deadline,
            "requests": checked_requests, "records": checked_records}


def _check_request(request: Any, where: str, earlier: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise _error(where, "must be an object.")
    known = {"name", "path", "params", "format", "items", "values", "for_each", "single", "pages", "where",
             "where_not", "expect", "max_items", "missing_ok", "null_ok", "unknown_on"}
    if set(request) - known:
        raise _error(where, f"has unknown keys {sorted(set(request) - known)}; allowed: {sorted(known)}.")
    name = _string(request.get("name"), f"{where}.name", limit=40)
    if not _NAME.match(name) or name in earlier or name in ("parent",):
        raise _error(f"{where}.name", "must be a new lowercase name such as devices or interfaces.")
    path = _string(request.get("path"), f"{where}.path")
    if not path.startswith("/") or "://" in path or ".." in path or "#" in _static(path) or "?" in path:
        raise _error(f"{where}.path", "must be a path on the linked server, such as /api/v4/projects, with "
                     "parameters in params.")
    _templates(path, f"{where}.path")
    params = request.get("params") or {}
    if not isinstance(params, dict) or len(params) > 20:
        raise _error(f"{where}.params", "must be an object of up to 20 names and values.")
    for key, value in params.items():
        _string(key, f"{where}.params", limit=60)
        _string(value, f"{where}.params.{key}", limit=500)
        _templates(value, f"{where}.params.{key}")
    check_operation(path, params)
    form = request.get("format")
    if form not in FORMATS:
        raise _error(f"{where}.format", f"must be one of {', '.join(FORMATS)}.")
    parent = request.get("for_each")
    if parent is not None:
        if parent not in earlier:
            raise _error(f"{where}.for_each", "must name an earlier request.")
        if earlier[parent].get("for_each"):
            raise _error(f"{where}.for_each", "may follow only a first-level request (one level of follow-ups).")
    for flag in ("single", "null_ok"):
        if request.get(flag) is not None and not isinstance(request.get(flag), bool):
            raise _error(f"{where}.{flag}", "must be true or false.")
    missing = request.get("missing_ok")
    if isinstance(missing, list):
        # Statuses that mean "nothing for this item" (vCenter answers 503 for a powered-off VM's guest). Only for
        # a follow-up: for a first request, an outage would look like an empty source and retire every record. A
        # refused sign-in or a rate limit is never "nothing".
        if not parent:
            raise _error(f"{where}.missing_ok", "may list statuses only for a follow-up request (for_each); a first "
                                                "request may only use true (a 404 means none).")
        if (not 1 <= len(missing) <= 5 or not all(isinstance(code, int) and not isinstance(code, bool)
                                                   and 400 <= code <= 599 for code in missing)):
            raise _error(f"{where}.missing_ok", "must be true, false, or a list of up to 5 statuses from 400 to 599.")
        if {401, 403, 407, 429} & set(missing):
            raise _error(f"{where}.missing_ok", "cannot include 401, 403, 407 or 429: a refused sign-in or a rate "
                                                "limit is never an empty answer.")
        missing = sorted(set(missing))
    elif missing is not None and not isinstance(missing, bool):
        raise _error(f"{where}.missing_ok", "must be true, false, or a list of statuses.")
    else:
        missing = missing is True
    unknown = request.get("unknown_on") or None   # a checked recipe carries [] for none
    if unknown is not None:
        # Statuses that mean "cannot be read now" (a guest without its tools running): the record keeps what this
        # follow-up said before, marked as not seen now, instead of losing it. Only for a follow-up.
        if not parent:
            raise _error(f"{where}.unknown_on", "applies only to a follow-up request (for_each).")
        if (not isinstance(unknown, list) or not 1 <= len(unknown) <= 5
                or not all(isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599
                           for code in unknown)):
            raise _error(f"{where}.unknown_on", "must be a list of up to 5 statuses from 400 to 599.")
        if {401, 403, 407, 429} & set(unknown):
            raise _error(f"{where}.unknown_on", "cannot include 401, 403, 407 or 429.")
        if isinstance(missing, list) and set(missing) & set(unknown):
            raise _error(f"{where}.unknown_on", "a status cannot mean both nothing (missing_ok) and unknown.")
        unknown = sorted(set(unknown))
    checked: dict[str, Any] = {"name": name, "path": path, "params": dict(params), "format": form,
                               "for_each": parent, "single": request.get("single") is True,
                               "missing_ok": missing, "null_ok": request.get("null_ok") is True,
                               "unknown_on": unknown or []}
    if checked["single"] and not parent:
        raise _error(f"{where}.single", "applies only to a follow-up request (for_each).")
    items = request.get("items")
    if form == "text":
        if items is not None and (not isinstance(items, dict) or len(items) != 1
                                  or next(iter(items)) not in ("blocks", "lines")):
            raise _error(f"{where}.items", "for text must be {\"blocks\": pattern} (a line and the indented "
                         "lines under it), {\"lines\": pattern}, or left out (the whole answer is one item).")
        if items is not None:
            kind, pattern = next(iter(items.items()))
            _pattern(pattern, f"{where}.items.{kind}")
            checked["items"] = {kind: pattern}
        values = request.get("values") or {}
        if not isinstance(values, dict) or len(values) > 40:
            raise _error(f"{where}.values", "must be an object of up to 40 names and patterns.")
        checked_values = {}
        for key, spec in values.items():
            if not _NAME.match(str(key)):
                raise _error(f"{where}.values", f"{key!r} must be a lowercase name.")
            pattern, every = (spec.get("pattern"), bool(spec.get("all"))) if isinstance(spec, dict) else (spec, False)
            _pattern(pattern, f"{where}.values.{key}")
            checked_values[key] = {"pattern": pattern, "all": every}
        checked["values"] = checked_values
    else:
        if request.get("values"):
            raise _error(f"{where}.values", "applies to text; for JSON and XML, templates read paths directly.")
        checked["items"] = _string(items if items is not None else "$", f"{where}.items", limit=200)
        if not _PATH.match(checked["items"]) and checked["items"] != "$":
            raise _error(f"{where}.items", "must be a path such as devices, data.*, or result/devices/entry.")
    pages = request.get("pages")
    if pages is not None:
        if not isinstance(pages, dict) or not ({"param"} <= set(pages) or {"next"} <= set(pages)):
            raise _error(f"{where}.pages", "must be {\"param\": \"page\", \"start\": 1} or {\"next\": path or "
                         "\"link-header\"}, with an optional \"max\".")
        limit = pages.get("max", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGES:
            raise _error(f"{where}.pages.max", f"must be a whole number from 1 to {MAX_PAGES}.")
        checked["pages"] = {"max": limit}
        if "param" in pages:
            checked["pages"].update(param=_string(pages["param"], f"{where}.pages.param", limit=40),
                                    start=int(pages.get("start", 1)) if str(pages.get("start", 1)).isdigit() else 1)
        else:
            checked["pages"]["next"] = _string(pages["next"], f"{where}.pages.next", limit=200)
    for key in ("where", "where_not", "expect"):
        checked[key] = _check_conditions(request.get(key), f"{where}.{key}")
    maximum = request.get("max_items", 10_000)
    if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= MAX_ITEMS:
        raise _error(f"{where}.max_items", f"must be a whole number from 1 to {MAX_ITEMS}.")
    checked["max_items"] = 1 if checked["single"] else maximum
    return checked


def _check_conditions(value: Any, where: str) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 8:
        raise _error(where, "must be an object such as {\"{status}\": [\"active\"]}.")
    found = {}
    for template, allowed in value.items():
        _templates(template, where)
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed):
            raise _error(where, "each condition's values must be a list of text.")
        found[template] = allowed
    return found


def _check_record(record: Any, where: str, requests: dict[str, dict[str, Any]]) -> dict[str, Any]:
    from ..learning.assets import FIELDS

    if not isinstance(record, dict):
        raise _error(where, "must be an object.")
    known = {"set", "from", "kind", "key", "name", "site", "match", "fields", "details", "tables", "where",
             "where_not", "identifiers", "classes", "relations", "form"}
    if set(record) - known:
        raise _error(where, f"has unknown keys {sorted(set(record) - known)}; allowed: {sorted(known)}.")
    name = _string(record.get("set"), f"{where}.set", limit=40)
    if not _NAME.match(name):
        raise _error(f"{where}.set", "must be a lowercase name such as firewalls.")
    source = record.get("from")
    if source not in requests or requests[source]["single"]:
        raise _error(f"{where}.from", "must name a request whose items are the records (not a single follow-up).")
    kind = record.get("kind", "device")
    if kind not in KINDS:
        raise _error(f"{where}.kind", f"must be one of {', '.join(KINDS)}.")
    checked: dict[str, Any] = {"set": name, "from": source, "kind": kind,
                               "key": _templates(record.get("key"), f"{where}.key"),
                               "name": _templates(record.get("name"), f"{where}.name"),
                               "site": _templates(record["site"], f"{where}.site") if record.get("site") else [],
                               # What form of machine each record is (vm, host, appliance, network, management):
                               # the resolver's word lists are only a fallback for recipes that do not say.
                               "form": _templates(record["form"], f"{where}.form") if record.get("form") else []}
    match = record.get("match") or {}
    if not isinstance(match, dict) or set(match) - {"names", "addresses"}:
        raise _error(f"{where}.match", "must be {\"names\": [templates], \"addresses\": [templates]}.")
    checked["match"] = {key: [_templates(item, f"{where}.match.{key}")[0] for item in match.get(key, [])][:8]
                        for key in ("names", "addresses")}
    fields = record.get("fields") or {}
    if not isinstance(fields, dict):
        raise _error(f"{where}.fields", "must be an object of Inventory fields and templates.")
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise _error(f"{where}.fields", f"{unknown} are not Inventory fields. Fields: {', '.join(FIELDS)}. Put "
                     "anything else in details.")
    checked["fields"] = {key: _templates(value, f"{where}.fields.{key}") for key, value in fields.items()}
    details = record.get("details") or {}
    if not isinstance(details, dict) or len(details) > MAX_DETAILS:
        raise _error(f"{where}.details", f"must be an object of up to {MAX_DETAILS} labels and templates.")
    checked["details"] = {_string(label, f"{where}.details", limit=60): _templates(value, f"{where}.details.{label}")
                          for label, value in details.items()}
    tables = record.get("tables") or []
    if not isinstance(tables, list) or len(tables) > 8:
        raise _error(f"{where}.tables", "must be a list of up to 8 tables.")
    checked["tables"] = []
    for index, table in enumerate(tables):
        place = f"{where}.tables[{index}]"
        if not isinstance(table, dict) or set(table) - {"title", "from", "columns", "max_rows"}:
            raise _error(place, "must be {\"title\", \"from\", \"columns\"} with an optional max_rows.")
        child = requests.get(table.get("from"))
        if requests[source].get("for_each"):
            raise _error(f"{place}", "a record set read from a follow-up has no tables (one level of follow-ups).")
        if child is None or child.get("for_each") != source or child["single"]:
            raise _error(f"{place}.from", f"must name a follow-up request of {source!r} (for_each) that is not single.")
        columns = table.get("columns")
        if not isinstance(columns, dict) or not 1 <= len(columns) <= MAX_COLUMNS:
            raise _error(f"{place}.columns", f"must be an object of 1 to {MAX_COLUMNS} labels and templates.")
        rows = table.get("max_rows", 200)
        if isinstance(rows, bool) or not isinstance(rows, int) or not 1 <= rows <= MAX_ROWS:
            raise _error(f"{place}.max_rows", f"must be a whole number from 1 to {MAX_ROWS}.")
        checked["tables"].append({
            "title": _string(table.get("title"), f"{place}.title", limit=60), "from": table["from"],
            "columns": {_string(label, f"{place}.columns", limit=40): _templates(value, f"{place}.columns.{label}")
                        for label, value in columns.items()},
            "max_rows": rows})
    checked["where"] = _check_conditions(record.get("where"), f"{where}.where")
    checked["where_not"] = _check_conditions(record.get("where_not"), f"{where}.where_not")
    checked["identifiers"] = _check_identifiers(record.get("identifiers"), f"{where}.identifiers", requests, source)
    classes = record.get("classes") or {}
    if not isinstance(classes, dict) or not all(key in checked["fields"] and value in CLASSES
                                                for key, value in classes.items()):
        raise _error(f"{where}.classes", f"must map this record's fields to one of {', '.join(CLASSES)}.")
    checked["classes"] = dict(classes)
    relations = record.get("relations") or []
    if not isinstance(relations, list) or len(relations) > 4:
        raise _error(f"{where}.relations", "must be a list of up to 4 relations.")
    checked["relations"] = []
    for index, relation in enumerate(relations):
        place = f"{where}.relations[{index}]"
        if not isinstance(relation, dict) or set(relation) != {"type", "from", "set", "key", "direction"}:
            raise _error(place, "must be {\"type\", \"from\": a follow-up listing the related records, \"set\": "
                                "their record set, \"key\": their key template, \"direction\": in or out}.")
        if relation["type"] not in RELATIONS:
            raise _error(f"{place}.type", f"must be one of {', '.join(RELATIONS)}.")
        if relation["direction"] not in ("in", "out"):
            raise _error(f"{place}.direction", "must be in (each listed record is the subject: a VM runs on this "
                                               "host) or out (this record is the subject).")
        child = requests.get(relation["from"])
        if child is None or child.get("for_each") != source or child["single"]:
            raise _error(f"{place}.from", f"must name a follow-up request of {source!r} (for_each) that is not single.")
        if not _NAME.match(str(relation["set"])):
            raise _error(f"{place}.set", "must name a record set of this recipe.")
        checked["relations"].append({"type": relation["type"], "from": relation["from"], "set": relation["set"],
                                     "key": _templates(relation["key"], f"{place}.key"),
                                     "direction": relation["direction"]})
    return checked


def _single_expression(template: Any, where: str) -> str:
    """An identifier template is one value path, with filters, and nothing around it: "{serial}", not
    "SN {serial}", so each value it reads is one identifier."""

    _templates(template, where)
    found = _TEMPLATE.findall(template) if isinstance(template, str) else []
    if len(found) != 1 or template != "{" + found[0] + "}":
        raise _error(where, "must be one value such as \"{serial}\" or \"{detail.nics.*.mac_address|mac}\".")
    if found[0].split("|")[0].strip().startswith(("#", "parent")):
        raise _error(where, "must read a value of the item or of one of its follow-ups.")
    return found[0]


def _check_identifiers(value: Any, where: str, requests: dict[str, dict[str, Any]], source: str) -> dict[str, Any]:
    """What a recipe says its values are (docs/source-identity-design.md). The engine sets how strong each type
    is; a recipe can only say which value is which."""

    if value is None:
        return {"types": {}, "pairs": [], "sightings": []}
    if isinstance(value, dict) and "types" in value and set(value) <= {"types", "pairs", "sightings"}:
        # A recipe as it was checked before (a link exported from another computer): its templates again.
        types = value.get("types") if isinstance(value.get("types"), dict) else {}
        value = {**{kind: ["{" + str(expression) + "}" for expression in (expressions or [])]
                    for kind, expressions in types.items() if isinstance(expressions, list)},
                 **{group: [{key: ("{" + str(item) + "}" if key in ("mac", "ip") else item)
                             for key, item in pair.items() if not (key == "from" and not item)}
                            if isinstance(pair, dict) else pair
                            for pair in (value.get(group) or [])]
                    for group in ("pairs", "sightings")}}
    if not isinstance(value, dict) or set(value) - {*evidence.RECIPE_TYPES, "pairs", "sightings"}:
        raise _error(where, f"may name only {', '.join(evidence.RECIPE_TYPES)}, pairs and sightings.")
    types: dict[str, list[str]] = {}
    for kind in evidence.RECIPE_TYPES:
        if kind not in value:
            continue
        found = value[kind] if isinstance(value[kind], list) else [value[kind]]
        if not 1 <= len(found) <= MAX_IDENTIFIER_TEMPLATES:
            raise _error(f"{where}.{kind}", f"must be 1 to {MAX_IDENTIFIER_TEMPLATES} values.")
        types[kind] = [_single_expression(template, f"{where}.{kind}") for template in found]
        for expression in types[kind]:
            head = expression.split("|")[0].strip().split(".")[0]
            follow_up = requests.get(head)
            if follow_up is not None and (follow_up.get("for_each") != source or not follow_up["single"]):
                raise _error(f"{where}.{kind}", f"reads {head!r}, which is not a single follow-up of {source!r}; "
                                                "read interfaces of a list with pairs.")
    pairs = value.get("pairs") or []
    if not isinstance(pairs, list) or len(pairs) > MAX_PAIRS:
        raise _error(f"{where}.pairs", f"must be a list of up to {MAX_PAIRS} pairs.")
    checked_pairs = []
    for index, pair in enumerate(pairs):
        place = f"{where}.pairs[{index}]"
        if not isinstance(pair, dict) or set(pair) != {"from", "mac", "ip"}:
            raise _error(place, "must be {\"from\": a follow-up of the record's items, \"mac\", \"ip\"}: the "
                                "MAC of one interface and the addresses that same interface carries.")
        child = requests.get(pair["from"])
        if child is None or child.get("for_each") != source or child["single"]:
            raise _error(f"{place}.from", f"must name a follow-up request of {source!r} (for_each) that is not "
                                          "single: each of its items is one interface.")
        checked_pairs.append({"from": pair["from"], "mac": _single_expression(pair["mac"], f"{place}.mac"),
                              "ip": _single_expression(pair["ip"], f"{place}.ip")})
    # Sightings: MACs this system saw at addresses (an ARP table, DHCP leases, a wireless controller's clients),
    # read from a follow-up of the record (one sighting per item) or from the record's own item. They never say
    # what the record itself is; they corroborate a MAC two other records hold.
    sightings = value.get("sightings") or []
    if not isinstance(sightings, list) or len(sightings) > MAX_PAIRS:
        raise _error(f"{where}.sightings", f"must be a list of up to {MAX_PAIRS} sightings.")
    checked_sightings = []
    for index, sighting in enumerate(sightings):
        place = f"{where}.sightings[{index}]"
        if not isinstance(sighting, dict) or not {"mac", "ip"} <= set(sighting) <= {"from", "mac", "ip"}:
            raise _error(place, "must be {\"mac\", \"ip\"}, with \"from\": a follow-up of the record's items "
                                "whose every item is one sighting (or left out to read the record's own item).")
        source_of = sighting.get("from")
        if source_of is not None:
            child = requests.get(source_of)
            if child is None or child.get("for_each") != source or child["single"]:
                raise _error(f"{place}.from", f"must name a follow-up request of {source!r} (for_each) that is "
                                              "not single: each of its items is one sighting.")
        checked_sightings.append({"from": source_of or "",
                                  "mac": _single_expression(sighting["mac"], f"{place}.mac"),
                                  "ip": _single_expression(sighting["ip"], f"{place}.ip")})
    return {"types": types, "pairs": checked_pairs, "sightings": checked_sightings}


# --- items: one thing an answer lists, whatever its format ---


class Item:
    """One element of an answer. ``resolve`` reads a path in it as a list of text values."""

    __slots__ = ("form", "value", "values", "parent", "children", "unknown")

    def __init__(self, form: str, value: Any, *, values: dict[str, str] | None = None,
                 parent: "Item | None" = None) -> None:
        self.form, self.value, self.values, self.parent = form, value, values or {}, parent
        self.children: dict[str, list[Item]] = {}
        self.unknown: set[str] = set()   # follow-ups that answered "cannot be read now" (unknown_on)

    def resolve(self, path: str) -> list[str]:
        if self.form == "text":
            value = self.values.get(path)
            return [value] if value else []
        if self.form == "xml":
            return _xml_values(self.value, path)
        return _json_values(self.value, path)


def _scalar(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return " ".join(str(value).split())


def _json_walk(value: Any, parts: list[str], *, strict: bool = False, null_ok: bool = False) -> list[Any]:
    """The values at a dotted path. A template's walk skips what is missing; a ``strict`` walk (selecting items)
    fails instead, because a missing part would silently shrink the list and retire records."""

    def missing(where: str) -> SourceError:
        return SourceError(f"The answer has no {where!r} where the items path expects it; it may be an error, so "
                           "nothing was changed.")

    found = [value]
    for index, part in enumerate(parts):
        where = ".".join(parts[:index + 1])
        following: list[Any] = []
        for current in found:
            if current is None and strict and null_ok:
                continue
            if part == "*":
                if isinstance(current, (dict, list)):
                    following.extend(current.values() if isinstance(current, dict) else current)
                elif strict:
                    raise missing(where)
            elif isinstance(current, dict):
                if part in current and not _SECRET_NAME.search(part):
                    following.append(current[part])
                elif strict:
                    raise missing(where)
            elif isinstance(current, list) and part.isdigit():
                if int(part) < len(current):
                    following.append(current[int(part)])
                elif strict:
                    raise missing(where)
            elif isinstance(current, list):
                # A field of a list's items: every item's value, such as tags.name.
                for entry in current:
                    if isinstance(entry, dict) and part in entry and not _SECRET_NAME.search(part):
                        following.append(entry[part])
                    elif strict:
                        raise missing(where)
            elif strict:
                raise missing(where)
        found = following
    return found


def _json_values(value: Any, path: str) -> list[str]:
    if path in ("$", "."):
        found = [value]
    else:
        found = _json_walk(value, path.split("."))
    out = []
    for item in found:
        if isinstance(item, list):
            out.extend(text for text in (_scalar(entry) for entry in item) if text)
        else:
            text = _scalar(item)
            if text:
                out.append(text)
    return out


def _strip_json(value: Any, path: str = "", hidden: list[str] | None = None) -> Any:
    """The answer without any field named like a secret, at any depth: nothing can select one."""

    if isinstance(value, dict):
        kept = {}
        for key, entry in value.items():
            here = f"{path}.{key}" if path else str(key)
            if _SECRET_NAME.search(str(key)):
                if hidden is not None and here not in hidden:
                    hidden.append(here)
                continue
            kept[key] = _strip_json(entry, here, hidden)
        return kept
    if isinstance(value, list):
        return [_strip_json(entry, f"{path}.*" if path else "*", hidden) for entry in value]
    return value


def _strip_xml(element: Any, path: str = "", hidden: list[str] | None = None) -> None:
    for name in [name for name in element.attrib if _SECRET_NAME.search(name)]:
        del element.attrib[name]
        if hidden is not None:
            hidden.append(f"{path or element.tag}/@{name}")
    for child in list(element):
        here = f"{path or element.tag}/{child.tag}"
        if _SECRET_NAME.search(str(child.tag)):
            element.remove(child)
            if hidden is not None and here not in hidden:
                hidden.append(here)
        else:
            _strip_xml(child, here, hidden)


def _json_items(document: Any, path: str, null_ok: bool = False) -> list[Item]:
    """The items a path lists. A list that is not there, null (unless the request says null_ok), or a single
    value where a list was expected fails the poll: it is an error answer, not an empty list."""

    if path in ("$", "."):
        found = document
    else:
        parts = path.split(".")
        if parts[-1] == "*":
            containers = _json_walk(document, parts[:-1], strict=True, null_ok=null_ok) if parts[:-1] else [document]
            if not containers:
                raise SourceError(f"The answer has no {'.'.join(parts[:-1])!r}; it may be an error, so nothing was "
                                  "changed.")
            items = []
            for container in containers:
                if container is None and null_ok:
                    continue
                if not isinstance(container, (dict, list)):
                    raise SourceError(f"The answer's {'.'.join(parts[:-1]) or 'whole answer'} is not a list or an "
                                      "object; it may be an error, so nothing was changed.")
                if isinstance(container, dict):
                    for key, entry in container.items():
                        if isinstance(entry, dict):
                            items.append(Item("json", {**entry, "_key": key}))
                        elif not _SECRET_NAME.search(str(key)):
                            items.append(Item("json", {"_key": key, "value": entry}))
                elif isinstance(container, list):
                    items.extend(Item("json", entry) for entry in container)
            return items
        walked = _json_walk(document, parts, strict=True, null_ok=null_ok)
        if not walked:
            raise SourceError(f"The answer has no {path!r}; it may be an error, so nothing was changed.")
        found = walked[0] if len(walked) == 1 else walked
    if isinstance(found, list):
        return [Item("json", entry) for entry in found]
    if found is None:
        if null_ok:
            return []
        raise SourceError(f"The answer's {path!r} is null; if that means none, set null_ok on the request. "
                          "Nothing was changed.")
    if not isinstance(found, dict):
        raise SourceError(f"The answer's {path!r} is a single value, not a list or an object; it may be an error, "
                          "so nothing was changed.")
    return [Item("json", found)]


def _xml_values(element: Any, path: str) -> list[str]:
    if path in ("$", "."):
        text = _scalar((element.text or "").strip())
        return [text] if text else []
    path, _, attribute = path.partition("@")
    path = path.rstrip("/").replace(".", "/") or "."
    if any(_SECRET_NAME.search(part) for part in path.split("/") if part not in (".", "*")) or (
            attribute and _SECRET_NAME.search(attribute)):
        return []
    try:
        found = element.findall(path)
    except SyntaxError:
        return []
    out = []
    for item in found:
        text = item.get(attribute) if attribute else " ".join("".join(item.itertext()).split())
        text = _scalar(text)
        if text:
            out.append(text)
    return out


def _xml_items(root: Any, path: str) -> list[Item]:
    if path in ("$", "."):
        return [Item("xml", root)]
    path = path.replace(".", "/")
    try:
        found = root.findall(path)
        parent = path.rsplit("/", 1)[0] if "/" in path else None
        if not found and parent and root.find(parent) is None:
            raise SourceError(f"The answer has no {parent!r}; it may be an error, so nothing was changed.")
        return [Item("xml", element) for element in found]
    except SyntaxError:
        raise SourceError(f"The items path {path!r} is not a valid XML element path.") from None


def clean_text(text: str) -> list[str]:
    """A text answer's lines with anything that may be a secret removed: key and certificate blocks, long
    encoded runs, and every line that mentions a password, key, community, secret or the like."""

    lines, skipping = [], False
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if "-----BEGIN" in line:
            skipping = True
        if skipping:
            if "-----END" in line:
                skipping = False
            continue
        if (re.match(r"^\s*certificate\b", line, re.IGNORECASE) or stripped.casefold() == "quit"
                or _BLOB_LINE.match(stripped) or _SECRET_LINE.search(line)):
            continue
        lines.append(line[:MAX_LINE])
    return lines


def _search(pattern: re.Pattern[str], lines: list[str], every: bool) -> str:
    found = []
    for line in lines:
        match = pattern.search(line)
        if match:
            value = match.group(1) if match.groups() else match.group(0)
            value = " ".join((value or "").split())
            if value and value not in found:
                found.append(value)
            if not every:
                break
    return ", ".join(found)


def _text_items(text: str, request: dict[str, Any]) -> list[Item]:
    lines = clean_text(text)
    spec = request.get("items")
    groups: list[tuple[dict[str, str], list[str]]] = []
    if not spec:
        groups = [({}, lines)]
    else:
        kind, raw = next(iter(spec.items()))
        pattern = re.compile(raw)
        current: tuple[dict[str, str], list[str]] | None = None
        for line in lines:
            match = pattern.search(line)
            if match and (kind == "lines" or not line[:1].isspace()):
                current = ({key: " ".join(value.split()) for key, value in match.groupdict().items() if value}, [line])
                groups.append(current)
                if kind == "lines":
                    current = None
            elif kind == "blocks" and current is not None and line[:1].isspace():
                current[1].append(line)
            elif kind == "blocks":
                current = None
    compiled = {key: (re.compile(spec["pattern"]), spec["all"]) for key, spec in (request.get("values") or {}).items()}
    items = []
    for named, block in groups:
        values = dict(named)
        for key, (pattern, every) in compiled.items():
            found = _search(pattern, block, every)
            if found:
                values[key] = found
        items.append(Item("text", None, values=values))
    return items


def parse(form: str, body: bytes, request: dict[str, Any],
          hidden: list[str] | None = None) -> tuple[Any, list[Item]]:
    """The answer as a document (for expect) and its items, with anything named like a secret removed first."""

    text = body.decode("utf-8", errors="replace")
    if form != "text" and not text.strip():
        raise SourceError("The answer was empty; it may be an error, so nothing was changed.")
    if form == "json":
        import json

        try:
            document = _strip_json(json.loads(text), hidden=hidden)
        except ValueError:
            raise SourceError("The answer is not JSON; check the request's format.") from None
        return Item("json", document), _json_items(document, request["items"], bool(request.get("null_ok")))
    if form == "xml":
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise SourceError("The XML answer declares a DOCTYPE or entities, which are not read.")
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            raise SourceError("The answer is not XML; check the request's format.") from None
        if _SECRET_NAME.search(str(root.tag)):
            raise SourceError("The XML answer's root is named like a secret; it is not read.")
        _strip_xml(root, hidden=hidden)
        return Item("xml", root), _xml_items(root, request["items"])
    return Item("text", None), _text_items(text, request)


# --- templates ---


def _since(value: str, now: datetime) -> str:
    try:
        seconds = float(value)
    except ValueError:
        return ""
    return (now - timedelta(seconds=seconds)).strftime("%Y-%m-%d") if seconds > 0 else ""


def _day(value: str) -> str:
    text = value.strip()
    if re.fullmatch(r"\d{9,13}(?:\.\d+)?", text):
        seconds = float(text) / (1000 if len(text.split(".")[0]) == 13 else 1)
        return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d")
    found = re.match(r"(\d{4})[-/](\d{2})[-/](\d{2})", text)
    return "-".join(found.groups()) if found else text


def _speed(value: str) -> str:
    try:
        bits = float(value)
    except ValueError:
        return value
    for unit, size in (("Tbps", 1e12), ("Gbps", 1e9), ("Mbps", 1e6), ("Kbps", 1e3)):
        if bits >= size:
            return f"{bits / size:g} {unit}"
    return f"{bits:g} bps" if bits else ""


def _bytes(value: str) -> str:
    try:
        size = float(value)
    except ValueError:
        return value
    for unit, step in (("TiB", 2 ** 40), ("GiB", 2 ** 30), ("MiB", 2 ** 20), ("KiB", 2 ** 10)):
        if size >= step:
            return f"{size / step:.1f} {unit}".replace(".0 ", " ")
    return f"{size:g} B"


def _mac(value: str) -> str:
    text = "".join(ch for ch in value if ch.isalnum()).lower()
    return ":".join(text[index:index + 2] for index in range(0, 12, 2)) if len(text) == 12 else value


def _map(value: str, argument: str) -> str:
    pairs = dict(pair.split("=", 1) for pair in argument.split(",") if "=" in pair)
    return pairs.get(value, pairs.get("*", value))


class Renderer:
    """Fills templates from an item, its parent (``{parent.x}``) and its single follow-ups (``{config.x}``)."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(timezone.utc)

    def values(self, item: Item, path: str) -> list[str]:
        head, _, rest = path.partition(".")
        if head == "parent" and rest:
            return self.values(item.parent, rest) if item.parent else []
        if head.startswith("#"):
            return [str(len(item.children.get(head[1:], [])))]
        if head in item.children and rest:
            found = item.children[head]
            return found[0].resolve(rest) if found else []
        return item.resolve(path)

    def expression(self, item: Item, expression: str) -> str:
        path, *filters = [part.strip() for part in expression.split("|")]
        found = self.values(item, path)
        for spec in filters:
            name, _, argument = spec.partition(":")
            if name == "count":
                found = [str(len(found))]
            elif name == "first":
                found = found[:1]
            else:
                found = [self._filter(name, argument, value) for value in found]
        unique = list(dict.fromkeys(value for value in found if value))
        return ", ".join(unique)

    def _filter(self, name: str, argument: str, value: str) -> str:
        if name == "day":
            return _day(value)
        if name == "lower":
            return value.lower()
        if name == "upper":
            return value.upper()
        if name == "speed":
            return _speed(value)
        if name == "mac":
            return _mac(value)
        if name == "bytes":
            return _bytes(value)
        if name == "since":
            return _since(value, self.now)
        if name == "trim":
            return value.strip()
        if name == "map":
            return _map(value, argument)
        return value

    def each(self, item: Item, expression: str) -> list[str]:
        """Every value of one expression, filtered, kept apart (identifiers are never joined into one text)."""

        path, *filters = [part.strip() for part in expression.split("|")]
        found = self.values(item, path)
        for spec in filters:
            name, _, argument = spec.partition(":")
            if name == "first":
                found = found[:1]
            elif name != "count":
                found = [self._filter(name, argument, value) for value in found]
        return list(dict.fromkeys(value for value in found if value))

    def render(self, item: Item, templates: list[str] | str) -> str:
        for template in templates if isinstance(templates, list) else [templates]:
            expressions = _TEMPLATE.findall(template)
            filled = [self.expression(item, expression) for expression in expressions]
            # A template whose values are all missing renders nothing, so the next one is tried.
            if expressions and not any(filled):
                continue
            values = iter(filled)
            text = " ".join(_TEMPLATE.sub(lambda _: next(values), template).split())[:MAX_VALUE]
            if text:
                return text
        return ""

    def complete(self, item: Item, templates: list[str] | str) -> str:
        """The first template whose every value is there; a key with a missing part would be another record."""

        for template in templates if isinstance(templates, list) else [templates]:
            filled = [self.expression(item, expression) for expression in _TEMPLATE.findall(template)]
            if all(filled):
                values = iter(filled)
                text = " ".join(_TEMPLATE.sub(lambda _: next(values), template).split())
                if text:
                    return text
        return ""

    def allowed(self, item: Item, conditions: dict[str, list[str]], *, negate: bool = False) -> bool:
        for template, allowed in conditions.items():
            matched = self.render(item, template) in allowed
            if matched == negate:
                return False
        return True


# --- running a recipe ---


class Run:
    """One run of a recipe against a client: the requests in order, then the records. ``test`` reads only a
    few follow-ups and pages and keeps statistics for the agent."""

    def __init__(self, client: HttpClient, recipe: dict[str, Any], *, test: bool = False) -> None:
        self.client, self.recipe, self.test = client, recipe, test
        self.render = Renderer()
        self.requests = 0
        self.items = 0
        self.bytes = 0
        self.stats: dict[str, dict[str, Any]] = {}

    def _fetch(self, request: dict[str, Any], context: Item | None) -> list[Item]:
        path = request["path"]
        if context is not None:
            missing = [expression for expression in _TEMPLATE.findall(path)
                       if not self.render.expression(context, expression)]
            if missing:
                raise SourceError(f"{request['name']}: an item has no value for {{{missing[0]}}} to fill the path; "
                                  "the answer may be an error, or filter such items out with where. Nothing was "
                                  "changed.")
            path = _TEMPLATE.sub(lambda match: quote(self.render.expression(context, match.group(1)), safe=""), path)
        if any(part in (".", "..") for part in path.split("/")):
            raise SourceError(f"{request['name']}: a value filled into the path would leave it ({path!r}).")
        params = {key: self.render.render(context, value) if context is not None else _static_only(value)
                  for key, value in request["params"].items()}
        check_commands(params)
        stats = self.stats.setdefault(request["name"], {"requests": 0, "items": 0, "statuses": {}})
        found: list[Item] = []
        pages = request.get("pages") or {}
        page = pages.get("start", 1)
        target: str | None = None
        previous_first = None
        limit = min(pages.get("max", 1), TEST_PAGES if self.test else MAX_PAGES) if pages else 1
        for _ in range(limit):
            self.requests += 1
            if self.requests > MAX_REQUESTS:
                raise SourceError(f"The recipe makes more than {MAX_REQUESTS} requests in one poll.")
            if "param" in pages:
                params[pages["param"]] = str(page)
            if target:
                # A next page the source names is a request too: it must not ask for a change either.
                split = urlsplit(target)
                check_operation(unquote(split.path), {})
                for key, value in parse_qsl(split.query, keep_blank_values=True):
                    check_operation("", {key: value})
            response = self.client.fetch(target or path, None if target else params)
            shown = (target or path).split("?")[0]
            stats["requests"] += 1
            stats["statuses"][str(response.status)] = stats["statuses"].get(str(response.status), 0) + 1
            self.bytes += len(response.body)
            if self.bytes > MAX_TOTAL_BYTES:
                raise SourceError("The recipe reads more than 300 MB in one poll.")
            if response.status in _none_statuses(request["missing_ok"]):
                break
            if response.status in request.get("unknown_on", []) and context is not None:
                context.unknown.add(request["name"])
                break
            if not 200 <= response.status < 300:
                raise SourceError(f"{request['name']}: the server answered {response.status} for {shown}.")
            document, items = parse(request["format"], response.body, request)
            for item in items:
                item.parent = context
            if request["expect"] and not self.render.allowed(document, request["expect"]):
                raise SourceError(f"{request['name']}: the answer did not meet expect "
                                  f"({', '.join(request['expect'])}); the server may have reported an error.")
            if not items:
                break
            first = _fingerprint(items[0])
            if "param" in pages and first is not None and first == previous_first:
                raise SourceError(f"{request['name']}: the server answered the same page twice, so it may ignore "
                                  f"{pages['param']!r}; use next links. Nothing was changed.")
            previous_first = first
            found.extend(items)
            if "next" in pages:
                requested = target or path
                target = (response.link_next if pages["next"] == "link-header"
                          else (document.resolve(pages["next"]) or [None])[0])
                if not target:
                    break
                target = self.client.check_target(target, current=requested)
            else:
                page += 1
        else:
            if pages and not self.test:
                raise SourceError(f"{request['name']}: more than {limit} pages; raise pages.max. Nothing was "
                                  "changed, because a partial list would mark the rest gone.")
        found = [item for item in found if self.render.allowed(item, request["where"])
                 and self.render.allowed(item, request["where_not"], negate=True)]
        if len(found) > request["max_items"]:
            if not self.test and not request["single"]:
                raise SourceError(f"{request['name']}: {len(found)} items, more than max_items "
                                  f"({request['max_items']}).")
            found = found[:request["max_items"]]
        stats["items"] += len(found)
        self.items += len(found)
        if self.items > MAX_ITEMS:
            raise SourceError(f"The recipe reads more than {MAX_ITEMS} items in one poll.")
        return found

    def run(self) -> dict[str, list[Item]]:
        top: dict[str, list[Item]] = {}
        for request in self.recipe["requests"]:
            parent = request.get("for_each")
            if not parent:
                top[request["name"]] = self._fetch(request, None)
                continue
            parents = top.get(parent, [])
            for item in parents[:TEST_PARENTS] if self.test else parents:
                item.children[request["name"]] = self._fetch(request, item)
        return top

    def records(self, top: dict[str, list[Item]]) -> list[dict[str, Any]]:
        found = []
        parents = {request["name"]: request.get("for_each") for request in self.recipe["requests"]}
        for spec in self.recipe["records"]:
            keys: set[str] = set()
            parent = parents.get(spec["from"])
            items = ([child for item in top.get(parent, []) for child in item.children.get(spec["from"], [])]
                     if parent else top.get(spec["from"], []))
            for item in items:
                if not (self.render.allowed(item, spec["where"]) and
                        self.render.allowed(item, spec["where_not"], negate=True)):
                    continue
                key = self.render.complete(item, spec["key"])
                if not key:
                    raise SourceError(f"A {spec['set']} item has no key ({', '.join(spec['key'])}); filter such "
                                      "items out with where, or the poll cannot tell what is gone. Nothing was "
                                      "changed.")
                if key in keys:
                    raise SourceError(f"Two {spec['set']} records have the key {key!r}; the key must be unique "
                                      "(add a site or a parent value to it).")
                keys.add(key)
                found.append(self._record(spec, item, key))
                if len(found) > MAX_RECORDS:
                    raise SourceError(f"The recipe makes more than {MAX_RECORDS} records.")
        return found

    def _record(self, spec: dict[str, Any], item: Item, key: str) -> dict[str, Any]:
        render = self.render.render
        name = render(item, spec["name"]) or key
        fields = {field: value for field, templates in spec["fields"].items()
                  if (value := render(item, templates))}
        details = {label: value for label, templates in spec["details"].items()
                   if (value := render(item, templates))}
        tables = {}
        for index, table in enumerate(spec["tables"]):
            rows = [[render(child, templates) for templates in table["columns"].values()]
                    for child in item.children.get(table["from"], [])[:table["max_rows"]]]
            tables[f"t{index}"] = {"title": table["title"], "columns": list(table["columns"]), "rows": rows}
        names = [render(item, template) for template in spec["match"]["names"]] or [name]
        addresses = [render(item, template) for template in spec["match"]["addresses"]] or [fields.get("ip", "")]
        record = {"set": spec["set"], "key": key, "name": name, "kind": spec["kind"],
                  "identifiers": {"names": [value for value in names if value],
                                  "addresses": [part.strip() for value in addresses for part in value.split(",")
                                                if part.strip()]},
                  "fields": fields, "details": details, "tables": tables}
        site = render(item, spec["site"]) if spec["site"] else ""
        if site:
            record["site"] = site
        declared = evidence.form(render(item, spec["form"])) if spec.get("form") else ""
        if declared:
            record["form"] = declared
        record["evidence"] = self._evidence(spec, item, record)
        if spec.get("classes"):
            record["classes"] = dict(spec["classes"])
        unavailable = {}
        for request in sorted(item.unknown):
            uses = re.compile(r"\{\s*#?" + re.escape(request) + r"\b")
            unavailable[request] = {
                "fields": sorted(field for field, templates in spec["fields"].items()
                                 if any(uses.search(template) for template in templates)),
                "tables": [f"t{index}" for index, table in enumerate(spec["tables"]) if table["from"] == request]}
        if unavailable:
            record["unavailable"] = unavailable
        relations = []
        for relation in spec.get("relations") or []:
            if relation["from"] in item.unknown:
                continue
            for child in item.children.get(relation["from"], []):
                other = self.render.complete(child, relation["key"])
                if other:
                    relations.append({"type": relation["type"], "set": relation["set"], "key": other,
                                      "direction": relation["direction"]})
        if relations:
            record["relations"] = sorted(relations, key=lambda entry: (entry["type"], entry["set"], entry["key"]))
        return record

    def _evidence(self, spec: dict[str, Any], item: Item, record: dict[str, Any]) -> list[dict[str, str]]:
        """The record's typed evidence: its match names and addresses (weak), what its recipe says each value is,
        and MAC-address pairs read from one interface item each."""

        found: list[dict[str, str] | None] = []
        for name in record["identifiers"]["names"]:
            found.append(evidence.item("name", name))
        for address in record["identifiers"]["addresses"]:
            found.append(evidence.item("ip", address))
        identifiers = spec.get("identifiers") or {"types": {}, "pairs": [], "sightings": []}
        for kind, expressions in identifiers["types"].items():
            for expression in expressions:
                head = expression.split("|")[0].strip().split(".")[0]
                part = head if head in item.children or head in item.unknown else ""
                for value in self.render.each(item, expression):
                    found.append(evidence.item(kind, value, part=part))
        for pair in identifiers["pairs"]:
            for child in item.children.get(pair["from"], []):
                macs = self.render.each(child, pair["mac"])
                if len(macs) != 1:
                    continue   # one interface has one MAC; anything else is not a pair
                for address in self.render.each(child, pair["ip"]):
                    found.append(evidence.item("mac", macs[0], carried=address, part=pair["from"]))
        for sighting in identifiers.get("sightings") or []:
            children = item.children.get(sighting["from"], []) if sighting["from"] else [item]
            for child in children[:MAX_SIGHTINGS]:
                macs = self.render.each(child, sighting["mac"])
                if len(macs) != 1:
                    continue
                for address in self.render.each(child, sighting["ip"])[:4]:
                    found.append(evidence.item("sighting", macs[0], carried=address, part=sighting["from"]))
        return evidence.clean([entry for entry in found if entry])


def _static_only(template: str) -> str:
    return _TEMPLATE.sub("", template)


def _fingerprint(item: Item) -> str | None:
    if item.form != "json":
        return None
    import json

    return json.dumps(item.value, sort_keys=True, default=str)[:2000]


def _none_statuses(missing: Any) -> list[int]:
    """The statuses a request's missing_ok accepts as "nothing": true is a 404, a list names them."""

    return [404] if missing is True else list(missing) if isinstance(missing, list) else []


def check_commands(params: dict[str, str]) -> None:
    """XML commands filled in from items are checked again as they will be sent."""

    for key, value in params.items():
        if value.lstrip().startswith("<"):
            asked = {tag.casefold() for tag in re.findall(r"<\s*([A-Za-z][\w-]*)", value)} & (_ACTIONS | {"set"})
            if asked:
                raise SourceError(f"The request's {key} command contains {', '.join(sorted(asked))}, which asks "
                                  "the system to change something; KnowItAll2 only reads.")


# --- the connector ---


GUIDE = """A recipe tells KnowItAll2 how to read any HTTP API without code. Steps: probe paths to see what they
answer (types and structure; ask for sample values of chosen paths with show), write a recipe, run test (nothing
is stored), then link. Link with a read-only account: KnowItAll2 sends only GET requests and refuses requests that
name a change, but the account is what keeps the system safe.

{
  "recipe": 1, "label": "short name shown as Monitored by <label>", "interval_minutes": 60, "deadline_minutes": 10,
  "requests": [
    {"name": "devices", "path": "/api/devices", "params": {"limit": "500"}, "format": "json" | "xml" | "text",
     "items": "devices"            (JSON: dotted path to a list, "$" for the answer itself, "nodes.*" for an
                                    object's values (their keys as {_key}); XML: element path such as
                                    result/devices/entry; text: {"blocks": "^interface (?P<port>\\S+)"} for a line
                                    and the indented lines under it, {"lines": "pattern"}, or left out),
     "values": {"version": "^version (\\S+)"}  (text only: a pattern per value, first group; {"pattern", "all": true}
                                    joins every match),
     "pages": {"param": "page", "start": 1, "max": 50} or {"next": "links.next" | "link-header", "max": 50},
     "expect": {"{status}": ["ok"]} (the whole answer must render to one of the values, or the poll fails),
     "where": {"{disabled}": ["0", "false"]}, "where_not": {...}, "max_items": 10000,
     "missing_ok": false (true: a 404 means none; a follow-up may list statuses, such as [404, 503]),
     "null_ok": false (null means none)},
    {"name": "ports", "for_each": "devices", "path": "/api/devices/{id}/ports", "format": "json", "items": "ports"},
    {"name": "detail", "for_each": "devices", "single": true, "path": "/api/devices/{id}", "format": "json"}
  ],
  "records": [
    {"set": "devices", "from": "devices", "kind": "device|server|service|network|project|software|other",
     "key": "{id}", "name": ["{sysName}", "{hostname}"], "site": "{location}",
     "match": {"names": ["{hostname}"], "addresses": ["{ip}"]},
     "fields": {"ip": "{ip}", "os": "{os} {version}", "model": "{detail.hardware}", "status": "{status|map:1=Up,0=Down}"},
     "details": {"Booted": "{uptime|since}"},
     "tables": [{"title": "Ports", "from": "ports", "columns": {"Port": "{ifName}", "Speed": "{ifSpeed|speed}"}}]}
  ]
}

Templates: {path} reads the item: JSON dotted paths (a list's field gives every value), XML element paths and
@attributes ({ha/state}, {@name}), text values by name. {parent.x} reads the item a follow-up belongs to; in a
record, {detail.x} reads its single follow-up; {#ports} counts a follow-up's items. A list of templates uses the
first that renders. Filters: |day |lower |upper |first |count |trim |speed (bits) |bytes |mac |since (seconds ago
-> day) |map:1=Up,0=Down,*=Other. Fields must be Inventory fields (FIELDS below); anything else goes in details.
Keep values that change every poll (uptime, counters, last-polled times) out, or every poll is a change: use
|since or |day. Fields named like passwords, tokens, keys or communities are never read, text lines that mention
one are dropped, and nothing but the extracted values is kept. Only devices and servers are matched to the
systems agents already know, by name and address; a record with a site is matched by full names and addresses.

Identity, so each machine is shown once whichever sources report it. In a record: "form": "{type|map:...}" (vm,
host, appliance, network or management), and "identifiers": {"serial": ["{serial}"], "smbios_uuid": ["{uuid}"],
"mac": ["{mac|mac}"], "fqdn": ["{hostname}"], "sysname": ["{sysName}"], "ip": ["{ip}"], "pairs": [{"from":
"<follow-up listing its interfaces>", "mac": "{mac}", "ip": "{address}"}], "sightings": [{"from": "<follow-up>",
"mac": "{mac}", "ip": "{ip}"}]}. Pairs are the record's own interfaces and the addresses each carries. Sightings
are MACs this system saw at addresses (an ARP table, DHCP leases, a wireless controller's clients; leave "from" out
when each record item is one sighting); they say nothing about the record itself and help prove that records of
two other sources are one machine. KnowItAll2 decides how much each value proves; the owner reviews what a recipe
reads as identifiers (`knowitall2 source review`) before they can join records automatically. To take one entry of
a list (a host's identifying values, told apart by a label), use a single follow-up whose items are that list and
whose where keeps the entry: {"name": "tag", "for_each": "hosts", "single": true, "items": "info", "where":
{"{label}": ["Service tag"]}}, then "serial": ["{tag.value}"]. A serial a management interface (an iDRAC, an iLO)
shares with the one machine it belongs to stays that machine's identity.

vCenter: its REST API (/api/vcenter/...) gives hosts only a name and state. From vCenter 8.0 Update 3 the same
session reads any property of a managed object by GET: /sdk/vim25/8.0.3.0/HostSystem/{host}/summary gives a host's
vendor, model, UUID, ESXi version and identifying values (docs/recipes/vcenter.json reads its service tag).
"""


class HttpConnector:
    type = "http"
    label = "web API"
    reads_to_discover = False   # discover explains recipes; probe reads

    def client(self, item: dict[str, Any], secret: str) -> HttpClient:
        return HttpClient(item["url"], auth=item.get("auth") or {"type": "none"}, secret=secret,
                          fingerprint=item.get("fingerprint", ""))

    def needs_credential(self, item: dict[str, Any]) -> bool:
        return (item.get("auth") or {}).get("type", "none") != "none"

    def discover(self, client: HttpClient) -> dict[str, Any]:
        from ..learning.assets import FIELDS

        return {"guide": GUIDE, "inventory_fields": {key: label for key, (_, label) in FIELDS.items()},
                "kinds": list(KINDS), "next": "Use action 'probe' with a path to see what it answers."}

    def suggested_plan(self) -> dict[str, Any]:
        raise SourceError("A web API has no suggested recipe: probe it and write one (action 'discover' explains).")

    def check_plan(self, plan: Any) -> dict[str, Any]:
        return check(plan)

    def deadline_minutes(self, plan: dict[str, Any]) -> int:
        return int(plan.get("deadline_minutes") or DEFAULT_DEADLINE)

    def rights(self, client: HttpClient) -> dict[str, Any] | None:
        """What the account may do, where the kind of sign-in lets the system say (``sources.rights``)."""

        if client.auth.get("type") == "vcenter":
            from .rights import vcenter

            return vcenter(client)
        return None

    def collect(self, client: HttpClient, plan: dict[str, Any]) -> dict[str, Any]:
        """The records, and the record sets this poll could not read whole (a follow-up that lists them answered
        "cannot be read now" for some item): nothing of such a set is marked gone."""

        run = Run(client, plan)
        top = run.run()
        records = run.records(top)
        parents = {request["name"]: request.get("for_each") for request in plan["requests"]}
        incomplete = sorted({spec["set"] for spec in plan["records"] if parents.get(spec["from"]) and any(
            spec["from"] in item.unknown for item in top.get(parents[spec["from"]], []))})
        return {"records": records, "incomplete": incomplete}

    def test(self, client: HttpClient, plan: dict[str, Any]) -> dict[str, Any]:
        run = Run(client, plan, test=True)
        records = run.records(run.run())
        empty = []
        for spec in plan["records"]:
            mine = [record for record in records if record["set"] == spec["set"]]
            for group in ("fields", "details"):
                for label in spec[group]:
                    if mine and not any(record[group].get(label) for record in mine):
                        empty.append(f"{spec['set']}.{group}.{label}")
        return {"requests": run.requests, "by_request": run.stats, "records": len(records),
                "by_set": {spec["set"]: sum(record["set"] == spec["set"] for record in records)
                           for spec in plan["records"]},
                "sample": records[:3], "always_empty": empty,
                "note": (f"A test reads the follow-ups of only {TEST_PARENTS} items and {TEST_PAGES} pages; nothing "
                         "is stored. Link to poll everything.")}


def probe(client: HttpClient, path: str, params: dict[str, str], form: str, show: list[str],
          items: str = "$") -> dict[str, Any]:
    """What one GET answers, for writing a recipe: its structure and types, and samples only of chosen paths."""

    if form not in FORMATS:
        raise SourceError(f"format must be one of {', '.join(FORMATS)}.")
    if not path.startswith("/") or "://" in path or ".." in path:
        raise SourceError("path must be a path on the linked server, such as /api/v1/devices.")
    check_operation(path, {key: str(value) for key, value in params.items()})
    response = client.fetch(path, {key: str(value) for key, value in params.items()})
    found: dict[str, Any] = {"status": response.status, "content_type": response.content_type,
                             "bytes": len(response.body), "next_link_header": bool(response.link_next)}
    if form == "text":
        lines = clean_text(response.body.decode("utf-8", errors="replace"))
        found["lines"] = len(lines)
        found["text"] = lines[:PROBE_LINES]
        found["note"] = ("Lines that mention passwords, keys, communities, secrets or certificates are removed "
                         "here and in polls.")
        return found
    hidden: list[str] = []
    document, listed = parse(form, response.body, {"items": items or "$"}, hidden)
    found["outline"] = _outline_json(document.value) if form == "json" else _outline_xml(document.value)
    if hidden:
        found["never_read"] = hidden[:40]
    found["items"] = len(listed)
    samples = {}
    for wanted in show[:20]:
        values = [value for item in listed[:50] for value in item.resolve(str(wanted))]
        samples[wanted] = [value[:80] for value in dict.fromkeys(values)][:5]
    if samples:
        found["samples"] = samples
        found["note"] = "Samples come from the first 50 items (the items path given), redacted when stored."
    return found


def _outline_json(value: Any, path: str = "", out: list[str] | None = None, depth: int = 0) -> list[str]:
    out = [] if out is None else out
    if len(out) >= 150 or depth > 8:
        return out
    if isinstance(value, dict):
        if not path:
            out.append(f"$: object with {len(value)} keys")
        for key, entry in list(value.items())[:60]:
            here = f"{path}.{key}" if path else str(key)
            if _SECRET_NAME.search(str(key)):
                out.append(f"{here}: [hidden, never read]")
                continue
            out.append(f"{here}: {_type(entry)}")
            if isinstance(entry, (dict, list)):
                _outline_json(entry, here, out, depth + 1)
    elif isinstance(value, list):
        if not path:
            out.append(f"$: {_type(value)}")
        merged: dict[str, Any] = {}
        for entry in value[:20]:
            if isinstance(entry, dict):
                for key, item in entry.items():
                    merged.setdefault(key, item)
        if merged:
            _outline_json(merged, f"{path}.*" if path else "*", out, depth + 1)
    return out


def _type(value: Any) -> str:
    if isinstance(value, dict):
        return f"object ({len(value)} keys)"
    if isinstance(value, list):
        kinds = sorted({_type(entry).split(" ")[0] for entry in value[:20]})
        return f"list of {len(value)} ({', '.join(kinds) or 'empty'})"
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "null"
    return f"text ({len(str(value))} characters)"


def _outline_xml(root: Any) -> list[str]:
    seen: dict[str, int] = {}
    attributes: dict[str, set[str]] = {}

    def walk(element: Any, path: str) -> None:
        if len(seen) > 150:
            return
        seen[path] = seen.get(path, 0) + 1
        attributes.setdefault(path, set()).update(element.attrib)
        for child in list(element)[:200]:
            if _SECRET_NAME.search(child.tag):
                seen[f"{path}/{child.tag} [hidden, never read]"] = 1
                continue
            walk(child, f"{path}/{child.tag}")

    walk(root, root.tag)
    lines = []
    for path, count in seen.items():
        names = sorted(attributes.get(path) or ())
        lines.append(f"{path}: {count} element{'s' if count != 1 else ''}"
                     + (f"; attributes {', '.join('@' + name for name in names)}" if names else ""))
    return lines[:150] + (["(paths in templates are relative to the item, without the root's name)"] if lines else [])


CONNECTOR = HttpConnector()


def check_auth(value: Any) -> dict[str, Any]:
    return auth_spec(value)
