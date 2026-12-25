"""The server's dashboard: the app's page, showing the shared memory and every connected computer.

It is the same page as each computer's app (``app/static``), told it runs on
the server, under ``/dashboard/``. It needs the admin's sign-in. It reads memories: changes to memories are made in a computer's app, which sends them
here like any other change. Its routes, under ``/dashboard/api/``, are the
app's own reading routes run against the server's database, plus the
computers (``devices``).

Each computer also has its own page, ``/dashboard/computers/<id>/``: that
computer's app exactly as it looks there, with every read answered live by
the computer itself through the relay (``relay``). It only reads too. A
computer whose app is not answering shows its last report instead, and
Follow one memory built here from the shared memory: what it learned, and the
lookups any computer later made that returned it (``_computer_trace``).

The update route asks computers to check for a new version at their next
report. The server's own update route (``self_update``) looks for a new version of
the server, and asks its updater to install it or to go back. Both use the
signed-in admin session and form token.
"""

from __future__ import annotations

import re
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .. import __version__
from ..app import api
from ..memory import MemoryInputError
from ..store import Store
from . import backups, devices, exchange, relay

APP_STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
PREFIX = "/dashboard/"
STATIC = {"/dashboard/app.js": "app.js", "/dashboard/app.css": "app.css", "/dashboard/icon.svg": "icon.svg"}


COMPUTER_PATH = re.compile(r"/dashboard/computers/(?P<id>dev-[0-9a-f]{12})(?P<rest>/.*)?")
COMPUTER_STATIC = {"/app.js": "app.js", "/app.css": "app.css", "/icon.svg": "icon.svg"}


def page(computer: str | None = None) -> bytes:
    """The app's page, marked as the server's (or one computer's, seen from the server) for its script."""

    text = (APP_STATIC / "index.html").read_text(encoding="utf-8")
    mark = f'<body data-place="computer" data-computer="{computer}">' if computer else '<body data-place="server">'
    return text.replace("<body>", mark, 1).encode("utf-8")


def _live(handler: Any, computers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for item in computers:
        item["live"] = handler.server.relay.online(item["id"])
    return computers


def computer_view(handler: Any, method: str, parts: Any) -> None:
    """One computer's own app, seen from the server: its page, its files, and its reads relayed to it."""

    from .admin_routes import _signed_in
    from .web import STATIC_TYPES, RequestError

    match = COMPUTER_PATH.fullmatch(parts.path)
    if match is None:
        raise RequestError(HTTPStatus.NOT_FOUND, "not found")
    identifier, rest = match.group("id"), match.group("rest")
    if method != "GET":
        raise RequestError(HTTPStatus.METHOD_NOT_ALLOWED, "this view of a computer only reads; make changes in "
                                                          "KnowItAll2 on that computer")
    if rest is None:
        handler._send(HTTPStatus.FOUND, b"", "text/plain; charset=utf-8", {"Location": parts.path + "/"})
        return
    if rest == "/":
        handler._send(HTTPStatus.OK, page(identifier), STATIC_TYPES[".html"])
        return
    if rest in COMPUTER_STATIC:
        name = COMPUTER_STATIC[rest]
        handler._send(HTTPStatus.OK, (APP_STATIC / name).read_bytes(), STATIC_TYPES[Path(name).suffix])
        return
    if not rest.startswith("/api/"):
        raise RequestError(HTTPStatus.NOT_FOUND, "not found")
    store = handler.server.open()
    try:
        _signed_in(handler, store, change=False)
        found = devices.computer(store, identifier, now=handler.server.clock())
    finally:
        store.close()
    if found is None:
        raise RequestError(HTTPStatus.NOT_FOUND, "That computer is not connected to this server.")
    try:
        answer = handler.server.relay.ask(identifier, rest + (f"?{parts.query}" if parts.query else ""))
    except relay.NotAnswering:
        raise RequestError(HTTPStatus.SERVICE_UNAVAILABLE,
                           f"{found['name']} is not answering right now: it may be asleep or off, or its KnowItAll2 "
                           "app is not running there.") from None
    try:
        status = HTTPStatus(answer["status"])
    except ValueError:
        status = HTTPStatus.BAD_GATEWAY
    handler._send_json(status, answer["body"])


def _overview(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    now = handler.server.clock()
    stats = store.stats()
    newest = backups.latest(handler.server.home / "backups")
    made = backups.made_at(newest) if newest else None
    systems = len([count for key, count in store.system_memory_counts().items() if key and count])
    found = _live(handler, devices.computers(store, now=now))
    return {
        "version": __version__, "now": now, "place": "server",
        "server": {"version": __version__, "memories": exchange.summary(store)["memories"],
                   "last_backup": made.strftime("%Y-%m-%dT%H:%M:%SZ") if made else None},
        "memories": {"active": stats["active"], "superseded": stats["superseded"], "retired": stats["retired"],
                     "by_kind": stats["by_kind"], "by_verification": stats["by_verification"],
                     "projects": stats["projects"], "systems": systems},
        "computers": found,
        "updates": devices.updates(found),
        "server_update": handler.server.self_update.view(),
    }


def _computers(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    now = handler.server.clock()
    found = _live(handler, devices.computers(store, now=now))
    return {"now": now, "computers": found, "updates": devices.updates(found)}


def _request_update(handler: Any, store: Store, body: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    """Ask one computer, or every computer when the request explicitly says so."""

    identifier = body.get("computer")
    if body == {"all": True} and body["all"] is True:
        identifier = None
    elif set(body) != {"computer"} or not isinstance(identifier, str) or not re.fullmatch(r"dev-[0-9a-f]{12}", identifier):
        raise MemoryInputError("Use a computer's id, or set all to true.")
    try:
        request = devices.request_update(store, identifier, by=session.get("username") or "admin",
                                         now=handler.server.clock())
    except devices.ReportError as exc:
        raise api.NotFound(str(exc)) from None
    return {"ok": True, "request": request}


def _server_update(handler: Any, store: Store, body: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    """Look for a new version of this server, install the one on offer, go back, or choose where updates come from."""

    updates = handler.server.self_update
    if body == {"action": "check"}:
        if not updates.enabled:
            raise MemoryInputError("This server has no updater, so it is updated by hand.")
        updates.check()
    elif body.get("action") == "source" and {"address"} <= set(body) - {"action"} <= {"address", "key"}:
        updates.choose_source(body["address"], body.get("key"))
        updates.check()
    elif set(body) == {"action", "version"} and isinstance(body["action"], str) and isinstance(body["version"], str):
        updates.request(body["action"], body["version"], by=session.get("username") or "admin")
    else:
        raise MemoryInputError("Say what to do: check, install a version, roll back to one, or choose a source.")
    return {"ok": True, "server_update": updates.view()}


def _computer(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    found = devices.computer(store, match.group("id"), now=handler.server.clock())
    if found is None:
        raise api.NotFound("That computer is not connected to this server.")
    found["live"] = handler.server.relay.online(found["id"])
    return {"now": handler.server.clock(), "computer": found}


# How many of a computer's newest learned memories Follow one memory chooses among.
TRACE_CANDIDATES = 200


def _computer_trace(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    """Follow one memory for one computer, from the shared memory: one it learned from a chat, and its later uses.

    The app's own example comes from that computer's journal, which the server does not have; the server has each
    memory with the computer that learned it and every computer's lookups. The newest learned memory an agent was
    later given, or the newest learned when none was; ``skip`` picks an earlier one (Show another)."""

    found = devices.computer(store, match.group("id"), now=handler.server.clock())
    if found is None:
        raise api.NotFound("That computer is not connected to this server.")
    skip = max(api._integer(query, "skip") or 0, 0)
    rows = store.connection.execute(
        "SELECT r.id, r.kind, r.text, r.created_at, r.confirmed_at, p.name AS project_name FROM records r "
        "LEFT JOIN projects p ON p.id = r.project_id "
        "WHERE r.source_agent = 'learner' AND r.source_computer = ? COLLATE NOCASE "
        "ORDER BY r.created_at DESC, r.seq DESC LIMIT ?",
        (found["name"], TRACE_CANDIDATES),
    ).fetchall()
    if not rows:
        return {"example": None, "count": 0, "used_examples": False,
                "empty": f"Nothing {found['name']} learned from a chat is in the shared memory yet. When it is, this "
                         "shows its path from the chat to an agent that was given it."}
    used = store.used_since(rows[-1]["created_at"])
    ordered = [row for row in rows if used.get(row["id"], "") >= row["created_at"]]
    examples = ordered or rows
    row = examples[skip % len(examples)]
    said = row["confirmed_at"] if row["confirmed_at"] and row["confirmed_at"] < row["created_at"] else row["created_at"]
    example = api.trace_example(
        store, row["id"], text=row["text"],
        chat={"agent": None, "project_name": row["project_name"], "at": said, "computer": found["name"]},
        learned={"at": row["created_at"], "outcome": "kept", "kind": row["kind"]})
    return {"count": len(examples), "used_examples": bool(ordered), "example": example}


def _system(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    """A system's profile, without the parts that look in a computer's own folders."""

    shown = api.knowledge_profile(store, match.group("id"), compact=api._one(query, "view") == "guide")
    shown["finding"] = None
    shown["search"] = None
    return shown


def _app_route(route: Callable[..., Any]) -> Callable[..., Any]:
    """One of the app's own reading routes, run against the server's database."""

    def run(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> Any:
        return route(query, {}, match)

    return run


def _ping(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    return {"ok": True, "version": __version__, "place": "server"}


ROUTES: list[tuple[str, Callable[..., Any]]] = [
    (r"/dashboard/api/ping", _ping),
    (r"/dashboard/api/overview", _overview),
    (r"/dashboard/api/computers", _computers),
    (r"/dashboard/api/computers/(?P<id>dev-[0-9a-f]{12})", _computer),
    (r"/dashboard/api/computers/(?P<id>dev-[0-9a-f]{12})/trace", _computer_trace),
    (r"/dashboard/api/memories", _app_route(api.memories)),
    (r"/dashboard/api/memories/(?P<id>[A-Za-z0-9_.:-]{1,64})", _app_route(api.memory_detail)),
    (r"/dashboard/api/projects", _app_route(api.projects)),
    (r"/dashboard/api/inventory", _app_route(api.inventory_home)),
    (r"/dashboard/api/inventory/(?P<id>(?:sys|obs)-[0-9a-f]{12})", _app_route(api.inventory_record)),
    (r"/dashboard/api/knowledge", _app_route(api.knowledge)),
    (r"/dashboard/api/knowledge/(?P<id>sys-[0-9a-f]{12})", _system),
]


CHANGES: dict[str, Callable[..., Any]] = {
    "/dashboard/api/computers/update": _request_update,
    "/dashboard/api/server/update": _server_update,
}


def answer(handler: Any, method: str, path: str, query: dict[str, list[str]]) -> None:
    """Answer one ``/dashboard/api/`` request (``web.ServerHandler``): signed in; the ``CHANGES`` routes change something."""

    from .admin_routes import _signed_in
    from .web import RequestError

    if path in CHANGES:
        if method != "POST":
            raise RequestError(HTTPStatus.METHOD_NOT_ALLOWED, "use POST")
        store = handler.server.open()
        try:
            session = _signed_in(handler, store, change=True)
            body = handler._read_json(path)
            try:
                result = CHANGES[path](handler, store, body, session)
            except api.NotFound as exc:
                raise RequestError(HTTPStatus.NOT_FOUND, str(exc)) from None
            except MemoryInputError as exc:
                raise RequestError(HTTPStatus.BAD_REQUEST, str(exc)) from None
        finally:
            store.close()
        handler._send_json(HTTPStatus.OK, result)
        return
    for pattern, route in ROUTES:
        match = re.fullmatch(pattern, path)
        if match is None:
            continue
        if method != "GET":
            raise RequestError(HTTPStatus.METHOD_NOT_ALLOWED, "the server's dashboard only reads; make changes "
                                                              "in a computer's KnowItAll2 app")
        store = handler.server.open()
        token = api.STORE_OPENER.set(handler.server.open)
        try:
            _signed_in(handler, store, change=False)
            try:
                result = route(handler, store, query, match)
            except api.NotFound as exc:
                raise RequestError(HTTPStatus.NOT_FOUND, str(exc)) from None
            except MemoryInputError as exc:
                raise RequestError(HTTPStatus.BAD_REQUEST, str(exc)) from None
        finally:
            api.STORE_OPENER.reset(token)
            store.close()
        handler._send_json(HTTPStatus.OK, result)
        return
    raise RequestError(HTTPStatus.NOT_FOUND, "not found")

