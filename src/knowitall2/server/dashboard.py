"""The server's dashboard: the app's page, showing the shared memory and every connected computer.

It is the same page as each computer's app (``app/static``), told it runs on
the server, under ``/dashboard/``. It needs the admin's sign-in and only
reads: changes to memories are made in a computer's app, which sends them
here like any other change. Its routes, under ``/dashboard/api/``, are the
app's own reading routes run against the server's database, plus the
computers (``devices``).
"""

from __future__ import annotations

import re
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .. import __version__, catalog
from ..app import api
from ..memory import MemoryInputError
from ..store import Store
from . import backups, devices, exchange

APP_STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
PREFIX = "/dashboard/"
STATIC = {"/dashboard/app.js": "app.js", "/dashboard/app.css": "app.css", "/dashboard/icon.svg": "icon.svg"}


def page() -> bytes:
    """The app's page, marked as the server's so its script shows the server's views."""

    text = (APP_STATIC / "index.html").read_text(encoding="utf-8")
    return text.replace("<body>", '<body data-place="server">', 1).encode("utf-8")


def _overview(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    now = handler.server.clock()
    stats = store.stats()
    newest = backups.latest(handler.server.home / "backups")
    made = backups.made_at(newest) if newest else None
    systems = len([count for key, count in store.system_memory_counts().items() if key and count])
    return {
        "version": __version__, "now": now, "place": "server",
        "server": {"version": __version__, "memories": exchange.summary(store)["memories"],
                   "last_backup": made.strftime("%Y-%m-%dT%H:%M:%SZ") if made else None},
        "memories": {"active": stats["active"], "superseded": stats["superseded"], "retired": stats["retired"],
                     "by_kind": stats["by_kind"], "by_verification": stats["by_verification"],
                     "projects": stats["projects"], "systems": systems},
        "computers": devices.computers(store, now=now),
    }


def _computers(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    return {"now": handler.server.clock(), "computers": devices.computers(store, now=handler.server.clock())}


def _computer(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    found = devices.computer(store, match.group("id"), now=handler.server.clock())
    if found is None:
        raise api.NotFound("That computer is not connected to this server.")
    return {"now": handler.server.clock(), "computer": found}


def _system(handler: Any, store: Store, query: dict[str, list[str]], match: re.Match) -> dict[str, Any]:
    """A system's profile, without the parts that look in a computer's own folders."""

    system = store.system(match.group("id"))
    if system is None:
        raise api.NotFound("That system is not known.")
    shown = catalog.profile(store, system, elsewhere=api._elsewhere(store))
    shown["requests"] = store.tasks(status=None, kind="find_out", system_id=system["id"])[-10:]
    shown["facet_labels"] = catalog.FACETS
    names = {item["id"]: item["name"] for item in store.project_list()}
    shown["main_project_name"] = names.get(shown["main_project"])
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
    (r"/dashboard/api/memories", _app_route(api.memories)),
    (r"/dashboard/api/memories/(?P<id>[A-Za-z0-9_.:-]{1,64})", _app_route(api.memory_detail)),
    (r"/dashboard/api/projects", _app_route(api.projects)),
    (r"/dashboard/api/knowledge", _app_route(api.knowledge)),
    (r"/dashboard/api/knowledge/(?P<id>sys-[0-9a-f]{12})", _system),
]


def answer(handler: Any, method: str, path: str, query: dict[str, list[str]]) -> None:
    """Answer one ``/dashboard/api/`` request (``web.ServerHandler``): signed in, reading only."""

    from .admin_routes import _signed_in
    from .web import RequestError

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

