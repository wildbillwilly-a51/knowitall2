"""This computer's side of the server's live view (``server.relay``): answering reads from its page there.

While the app runs on a connected computer, it keeps one request open to the
server. When the signed-in admin opens this computer on the server's
dashboard, the page's reads arrive on that request; each is answered here by
the app's own reading routes, exactly as the local page would get it, and
sent back. Only reads are answered: a change asked this way is refused, so
nothing on this computer can be changed from the server. A server older than
0.14.4 has no relay; the app then asks again five minutes later.
"""

from __future__ import annotations

import re
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .. import journal
from ..memory import MemoryInputError

# How long the server holds the open request, and how long to wait before asking again after a failure.
WAIT_SECONDS = 25
RETRY_SECONDS = 30
# A server without the relay is asked again soon: a computer is often updated minutes before its server.
OLD_SERVER_SECONDS = 5 * 60
NOT_CONNECTED_SECONDS = 60


def answer(path: str) -> tuple[int, Any]:
    """The local page's answer to one read (an app route with its query): its status and JSON body."""

    from . import api

    parts = urlsplit(path)
    if not parts.path.startswith("/api/"):
        return 404, {"error": "not found"}
    for method, pattern, route in api.ROUTES:
        if method != "GET":
            continue
        match = re.fullmatch(pattern, parts.path)
        if match is None:
            continue
        try:
            result = route(parse_qs(parts.query), {}, match)
            if route is api.learning:
                result.pop("api_learning", None)
                result["settings"] = {k: v for k, v in result["settings"].items() if not k.startswith("api_")}
            return 200, result
        except api.NotFound as exc:
            return 404, {"error": str(exc)}
        except MemoryInputError as exc:
            return 400, {"error": str(exc)}
        except Exception as exc:
            journal.problem("app", f"a read from the server's view of this computer failed: GET {parts.path}: "
                                   f"{type(exc).__name__}: {exc}")
            return 500, {"error": f"KnowItAll2 could not do that: {exc}"}
    return 404, {"error": "not found (this view only reads)"}


def serve(stopping: threading.Event) -> None:
    """Keep a request open to the server and answer what arrives on it, until ``stopping`` is set."""

    from .. import connected
    from ..remote import RemoteError

    while not stopping.is_set():
        connection = connected.load()
        remote = connected.client_for(connection, None, timeout=WAIT_SECONDS + 15) if connection else None
        if remote is None:
            stopping.wait(NOT_CONNECTED_SECONDS)
            continue
        try:
            requests = remote.relay_wait(WAIT_SECONDS)
        except RemoteError as exc:
            stopping.wait(OLD_SERVER_SECONDS if exc.status in (404, 405) else RETRY_SECONDS)
            continue
        for request in requests:
            if isinstance(request, dict) and isinstance(request.get("id"), str) and isinstance(request.get("path"), str):
                threading.Thread(target=_answer_one, args=(connection, request), daemon=True,
                                 name="knowitall2-relay-answer").start()


def _answer_one(connection: Any, request: dict[str, Any]) -> None:
    from .. import connected
    from ..remote import RemoteError

    status, body = answer(request["path"])
    remote = connected.client_for(connection, None)
    if remote is None:
        return
    try:
        remote.relay_answer(request["id"], status, body)
    except RemoteError:
        pass   # the page waiting for it says the computer is not answering
