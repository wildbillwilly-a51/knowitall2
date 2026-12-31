"""The admin page's routes, under ``/admin/api/``.

Signing in sets a cookie the page's scripts cannot read (``HttpOnly``),
sent only to this site (``SameSite=Strict``), and over HTTPS only when the
page came over HTTPS. Every change also needs the session's form token in a
header, comes as JSON, and, when the browser says where it came from, from
this page's own address. Agents' keys are never accepted here, and the
admin's session is never accepted on the agents' routes.

- ``GET state``: whether setup is needed, and who is signed in.
- ``POST setup`` (with the setup code the server printed in its log),
  ``sign-in``, ``sign-out``, ``recover``.
- ``GET overview``: agents, codes waiting to be used, and the server's health.
- ``POST agents/add``, ``agents/remove``, ``codes/cancel``.
- ``POST programs/add``, ``programs/rights``, ``programs/remove``,
  ``programs/cancel``: other programs and what each may do (``programs``).
- ``POST shared/find``, ``shared/add``, ``shared/set``, ``shared/end``:
  the memories shared with them.
- ``POST password``, ``recovery-code``.
- ``GET backup``: a consistent copy of the server's database to download.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from .. import __version__
from ..store import Store
from . import accounts, admin, backups, exchange, parse_iso, programs

COOKIE = "knowitall2_session"
FORM_HEADER = "X-KnowItAll2-Form"


def _error(status: HTTPStatus, message: str) -> Exception:
    from .web import RequestError

    return RequestError(status, message)


def _token(handler: Any) -> str | None:
    raw = handler.headers.get("Cookie")
    if not raw:
        return None
    try:
        cookie = SimpleCookie(raw)
    except CookieError:
        return None
    found = cookie.get(COOKIE)
    return found.value if found else None


def _secure(handler: Any) -> bool:
    return (handler.server.trusts(handler.client_address[0])
            and (handler.headers.get("X-Forwarded-Proto") or "").lower() == "https")


def _cookie(handler: Any, token: str | None) -> dict[str, str]:
    attributes = "; Path=/; HttpOnly; SameSite=Strict" + ("; Secure" if _secure(handler) else "")
    if token is None:
        return {"Set-Cookie": f"{COOKIE}=; Max-Age=0{attributes}"}
    return {"Set-Cookie": f"{COOKIE}={token}; Max-Age={admin.SESSION_LONGEST_SECONDS}{attributes}"}


def _check_origin(handler: Any) -> None:
    origin = handler.headers.get("Origin")
    if origin is None:
        return
    hosts = {handler.headers.get("Host")}
    if handler.server.trusts(handler.client_address[0]):
        hosts.add(handler.headers.get("X-Forwarded-Host"))
    if urlsplit(origin).netloc not in hosts - {None}:
        raise _error(HTTPStatus.FORBIDDEN, "this request did not come from the server's own page")


def _signed_in(handler: Any, store: Store, *, change: bool) -> dict[str, Any]:
    found = admin.session(store, _token(handler), now=handler.server.clock())
    if found is None:
        raise _error(HTTPStatus.UNAUTHORIZED, "sign in first")
    if change:
        _check_origin(handler)
        if handler.headers.get(FORM_HEADER) != found["form"]:
            raise _error(HTTPStatus.FORBIDDEN, "this page is out of date; reload it and try again")
    return found


def _run(handler: Any, work: Callable[[Store], tuple[Any, dict[str, str] | None]]) -> None:
    store = handler.server.open()
    try:
        payload, extra = work(store)
    finally:
        store.close()
    handler._send_json(HTTPStatus.OK, payload, extra)


@contextmanager
def _guarded(handler: Any) -> Iterator[None]:
    """One sign-in or recovery try, holding a place for the caller's address while it runs (``web.Throttle``);
    a username and password or code that do not match stays counted."""

    address, guard = handler.address(), handler.server.signin_guard
    if not guard.begin(address):
        raise _error(HTTPStatus.TOO_MANY_REQUESTS, "too many tries that did not work; wait ten minutes")
    failed = False
    try:
        yield
    except admin.AdminError as exc:
        failed = "do not match" in str(exc)
        raise
    except Exception as exc:
        failed = getattr(exc, "status", None) == HTTPStatus.FORBIDDEN  # a setup code that does not match
        raise
    finally:
        guard.end(address, failed=failed)


# --- Signing in ---


def _state(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        found = admin.session(store, _token(handler), now=handler.server.clock())
        state: dict[str, Any] = {"version": __version__, "setup_needed": admin.admin(store) is None,
                                 "signed_in": found is not None, "reset_reminder": handler.server.reset_reminder}
        if found is not None:
            state.update(username=found["username"], form=found["form"])
        return state, None

    _run(handler, work)


def _setup(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    _check_origin(handler)

    def work(store: Store) -> tuple[Any, dict[str, str]]:
        now = handler.server.clock()
        if admin.admin(store) is None and not admin.setup_code_matches(handler.server.setup_code,
                                                                       body.get("setup_code")):
            raise _error(HTTPStatus.FORBIDDEN, "that is not the setup code; the server prints it in its log when "
                                               "it starts without an admin (docker compose logs)")
        code = admin.create(store, body.get("username"), body.get("new_password"), now=now)
        handler.server.setup_code = None  # used: it works once
        started = admin.start_session(store, now=now)
        return {"recovery_code": code, "form": started["form"]}, _cookie(handler, started["token"])

    with _guarded(handler):  # like signing in: a few wrong codes, then a wait
        _run(handler, work)


def _sign_in(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    _check_origin(handler)

    def work(store: Store) -> tuple[Any, dict[str, str]]:
        started = admin.sign_in(store, body.get("username"), body.get("password"), now=handler.server.clock())
        return {"form": started["form"]}, _cookie(handler, started["token"])

    with _guarded(handler):
        _run(handler, work)


def _sign_out(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    _check_origin(handler)

    def work(store: Store) -> tuple[Any, dict[str, str]]:
        admin.sign_out(store, _token(handler))
        return {"ok": True}, _cookie(handler, None)

    _run(handler, work)


def _recover(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    _check_origin(handler)

    def work(store: Store) -> tuple[Any, dict[str, str]]:
        code, started = admin.recover(store, body.get("username"), body.get("recovery_code"),
                                      body.get("new_password"), now=handler.server.clock())
        return {"recovery_code": code, "form": started["form"]}, _cookie(handler, started["token"])

    with _guarded(handler):
        _run(handler, work)


# --- Running the server ---


def _database_bytes(handler: Any) -> int:
    total = 0
    for suffix in ("", "-wal"):
        path = Path(f"{handler.server.database}{suffix}")
        if path.exists():
            total += path.stat().st_size
    return total


def _linked_sources() -> list[dict[str, Any]]:
    """The systems this server polls, what each one's account may do and who changed it lately
    (docs/live-reads-plan.md, 3a-1). A broken links file never stops the page."""

    from .. import sources

    try:
        return sources.overview()
    except (OSError, ValueError, sources.SourceError):
        return []


def _source_reads(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    """Older live reads of one link, for the page's "show older" (newest first, before a time)."""

    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=False)
        from ..sources import reads

        link = (query.get("link") or [""])[0]
        try:
            skip = max(0, int((query.get("skip") or ["0"])[0]))
        except ValueError:
            skip = 0
        try:
            limit = max(1, min(200, int((query.get("limit") or ["50"])[0])))
        except ValueError:
            limit = 50
        return {"reads": reads.recent(link or None, limit=limit, skip=skip)}, None

    _run(handler, work)


def _source_lookup(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    """The owner's control of a link's lookup: off or on, allowed on an account not known to be read-only, or (a
    question an agent added) removed; ``rev`` is the revision the page showed."""

    def work(store: Store) -> tuple[Any, None]:
        found = _signed_in(handler, store, change=True)
        from ..sources import lookups
        from ..sources.http import SourceError

        try:
            rev = body.get("rev")
            item = lookups.set_state(str(body.get("link") or ""), str(body.get("lookup") or ""),
                                     str(body.get("action") or ""), by=f"{found['username']} (server page)",
                                     rev=rev if isinstance(rev, int) and not isinstance(rev, bool) else None)
        except SourceError as exc:
            raise _error(HTTPStatus.BAD_REQUEST, str(exc)) from None
        return {"lookups": lookups.offered(item)}, None

    _run(handler, work)


def _source_expected(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    """The owner notes that a machine is normally off, or withdraws any note (``sources.expected``)."""

    def work(store: Store) -> tuple[Any, None]:
        found = _signed_in(handler, store, change=True)
        from ..sources import expected
        from ..sources.http import SourceError

        try:
            result = expected.apply(store, body, by=f"{found['username']} (server page)", owner=True)
        except SourceError as exc:
            raise _error(HTTPStatus.BAD_REQUEST, str(exc)) from None
        return result, None

    _run(handler, work)


def _overview(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        found = _signed_in(handler, store, change=False)
        summary = exchange.summary(store)
        newest = backups.latest(handler.server.home / "backups")
        made = backups.made_at(newest) if newest else None
        return {
            "username": found["username"],
            "server": {"version": __version__, "memories": summary["memories"], "database_bytes": _database_bytes(handler),
                       "last_backup": made.strftime("%Y-%m-%dT%H:%M:%SZ") if made else None,
                       "backups": len(backups.backups(handler.server.home / "backups"))},
            "agents": accounts.connections(store),
            "codes": accounts.waiting_codes(store, now=handler.server.clock()),
            "programs": programs.programs(store),
            "program_codes": programs.waiting_codes(store, now=handler.server.clock()),
            "shared": programs.shared(store),
            "reset_reminder": handler.server.reset_reminder,
            "sources": _linked_sources(),
        }, None

    _run(handler, work)


def _add_agent(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=True)
        return accounts.new_join_code(store, body.get("name") or "", now=handler.server.clock()), None

    _run(handler, work)


def _remove_agent(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=True)
        return {"removed": accounts.remove(store, str(body.get("id") or ""), now=handler.server.clock())}, None

    _run(handler, work)


def _cancel_code(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=True)
        return {"cancelled": accounts.cancel_code(store, str(body.get("id") or ""), now=handler.server.clock())}, None

    _run(handler, work)


def _change(work: Callable[[Store, dict[str, Any], str, str], Any]) -> Callable[..., None]:
    """A route for a signed-in change: ``work`` gets the store, the request, the time and the admin's name."""

    def route(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
        def run(store: Store) -> tuple[Any, None]:
            found = _signed_in(handler, store, change=True)
            return work(store, body, handler.server.clock(), found["username"]), None

        _run(handler, run)

    return route


def _password(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=True)
        admin.change_password(store, _token(handler) or "", body.get("current"), body.get("new_password"),
                              now=handler.server.clock())
        return {"ok": True}, None

    _run(handler, work)


def _recovery_code(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    def work(store: Store) -> tuple[Any, None]:
        _signed_in(handler, store, change=True)
        return {"recovery_code": admin.replace_recovery_code(store, body.get("password"),
                                                            now=handler.server.clock())}, None

    _run(handler, work)


def _backup(handler: Any, query: dict[str, list[str]], body: dict[str, Any]) -> None:
    store = handler.server.open()
    try:
        _signed_in(handler, store, change=False)
    finally:
        store.close()
    stamp = parse_iso(handler.server.clock()).strftime("%Y%m%d-%H%M%S")
    handler.export(backups.copy_database, prefix="backup-",
                   extra={"Content-Disposition": f'attachment; filename="knowitall2-server-{stamp}.db"'})


ROUTES: dict[tuple[str, str], Callable[[Any, dict[str, list[str]], dict[str, Any]], None]] = {
    ("GET", "/admin/api/state"): _state,
    ("POST", "/admin/api/setup"): _setup,
    ("POST", "/admin/api/sign-in"): _sign_in,
    ("POST", "/admin/api/sign-out"): _sign_out,
    ("POST", "/admin/api/recover"): _recover,
    ("GET", "/admin/api/overview"): _overview,
    ("POST", "/admin/api/agents/add"): _add_agent,
    ("POST", "/admin/api/agents/remove"): _remove_agent,
    ("POST", "/admin/api/codes/cancel"): _cancel_code,
    ("POST", "/admin/api/programs/add"): _change(
        lambda store, body, now, by: programs.new_code(store, body.get("name"), body.get("rights"), now=now)),
    ("POST", "/admin/api/programs/rights"): _change(
        lambda store, body, now, by: {"changed": programs.set_rights(store, str(body.get("id") or ""), body.get("rights"))}),
    ("POST", "/admin/api/programs/remove"): _change(
        lambda store, body, now, by: {"removed": programs.remove(store, str(body.get("id") or ""), now=now)}),
    ("POST", "/admin/api/programs/cancel"): _change(
        lambda store, body, now, by: {"cancelled": programs.cancel_code(store, str(body.get("id") or ""), now=now)}),
    ("POST", "/admin/api/shared/find"): _change(
        lambda store, body, now, by: {"found": programs.search(store, body.get("query"), everything=True, limit=8)}),
    ("POST", "/admin/api/shared/add"): _change(
        lambda store, body, now, by: {
            "id": programs.share(store, str(body.get("id") or ""), text=body.get("text"), by=by, now=now,
                                 audience=body.get("audience", "all"), legacy=True).id}),
    # A new page must never send a selection to an older server that ignores it and shares with everyone.
    ("POST", "/admin/api/shared/set"): _change(
        lambda store, body, now, by: {
            "id": programs.share(store, str(body.get("id") or ""), text=body.get("text"), by=by, now=now,
                                 audience=body.get("audience")).id}),
    ("POST", "/admin/api/shared/end"): _change(
        lambda store, body, now, by: {"ended": programs.end_sharing(store, str(body.get("id") or ""))}),
    ("POST", "/admin/api/password"): _password,
    ("POST", "/admin/api/recovery-code"): _recovery_code,
    ("GET", "/admin/api/backup"): _backup,
    ("GET", "/admin/api/sources/reads"): _source_reads,
    ("POST", "/admin/api/sources/lookup"): _source_lookup,
    ("POST", "/admin/api/sources/expected"): _source_expected,
}
