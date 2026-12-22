"""Talking to a KnowItAll2 server from a computer: the agent's side of ``server.web``.

Only the standard library; every call has a short timeout, so a slow or
missing server never holds an agent up for long. Errors come back as
:class:`RemoteError` with the server's own plain message when it sent one;
a proxy answering 502, 503, or 504 for a stopped server reads as unreachable.
A server on this computer or its own network is reached directly, never
through the system proxy, which is for the internet. A redirect is refused,
never followed, so the key is sent only to the address the computer joined.
"""

from __future__ import annotations

import ipaddress
import json
import platform
import urllib.error
import urllib.request
from typing import Any, Sequence
from urllib.parse import urlencode, urljoin, urlsplit
from .sync import valid_history

from . import __version__

DEFAULT_TIMEOUT = 5.0
# Bad Gateway, Service Unavailable, Gateway Timeout: without KnowItAll2's own error, a proxy saying the server is down.
PROXY_UNREACHABLE = frozenset({502, 503, 504})
# Carrier-grade NAT, which Tailscale also uses: never global, yet not "private" to ipaddress.
_SHARED_ADDRESSES = ipaddress.ip_network("100.64.0.0/10")


class RemoteError(Exception):
    """The server could not be reached, or refused the request."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HistoryChanged(RemoteError):
    """The server no longer recognizes history this client has already observed."""


class HistoryLost(RemoteError):
    """The server no longer keeps history at all (an older version put back): the computer goes on in the older
    protocol, keeping what it has, rather than sending everything again without its bases."""


class RemoteClient:
    def __init__(
        self, address: str, *, key: str | None = None, agent: str | None = None, computer: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.address = address.rstrip("/")
        self.key = key
        self.agent = agent
        self.computer = computer if computer is not None else platform.node()
        self.timeout = timeout
        self.history_enabled = False  # enabled by the negotiated hello response
        self._history: dict[str, Any] | None = None
        host = urlsplit(self.address).hostname or ""
        self._open = (direct_opener() if bypasses_proxy(host) else urllib.request.build_opener(NoRedirects())).open

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[bytes, dict[str, str]]:
        headers = {"X-KnowItAll2-Version": __version__, "Accept": "application/json"}
        if self.computer:
            headers["X-KnowItAll2-Computer"] = self.computer
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.address + path, data=data, headers=headers, method=method)
        try:
            with self._open(request, timeout=self.timeout) as response:
                return response.read(), {name.lower(): value for name, value in response.headers.items()}
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                location = urlsplit(urljoin(request.full_url, (exc.headers or {}).get("Location") or ""))
                where = f" to {location.scheme}://{location.netloc}" if location.netloc else ""
                raise RemoteError(f"the KnowItAll2 server at {self.address} answered with a redirect{where} "
                                  f"({exc.code}). KnowItAll2 never follows one, so this computer's key is not sent "
                                  "anywhere else; if that is the server's own address, connect with it instead",
                                  status=exc.code) from None
            try:
                found = json.loads(exc.read())
                message = found.get("error") if isinstance(found, dict) else None
            except (ValueError, OSError):
                message = None
            finally:
                exc.close()   # its response, left open, was reported as a ResourceWarning and once failed a test
            if not message and exc.code in PROXY_UNREACHABLE:
                # A proxy in front of the server (such as Traefik) answers for it when it is stopped.
                raise RemoteError(f"cannot reach the KnowItAll2 server at {self.address}: a proxy between here "
                                  f"and the server says it is not answering ({exc.code})", status=exc.code) from None
            raise RemoteError(f"the KnowItAll2 server said: {message or exc.reason}", status=exc.code) from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise RemoteError(f"cannot reach the KnowItAll2 server at {self.address}: {reason}") from None

    def _json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        raw, _ = self._request(method, path, body)
        try:
            found = json.loads(raw)
        except ValueError:
            raise RemoteError(f"{self.address} did not answer like a KnowItAll2 server") from None
        if not isinstance(found, dict):
            raise RemoteError(f"{self.address} did not answer like a KnowItAll2 server")
        return found

    def health(self) -> dict[str, Any]:
        found = self._json("GET", "/api/v1/health")
        if found.get("product") != "knowitall2":
            raise RemoteError(f"{self.address} is not a KnowItAll2 server")
        return found

    def join(self, code: str) -> dict[str, Any]:
        """Spend a join code; the client keeps the key it returns for its next calls."""

        found = self._json("POST", "/api/v1/join", {
            "code": code, "agent": self.agent, "computer": self.computer, "version": __version__,
        })
        self.key = found["key"]
        return found

    def hello(self) -> dict[str, Any]:
        return self._json("GET", "/api/v1/hello?" + urlencode(self._history_query()))

    def use_history(self, witness: dict[str, Any] | None) -> None:
        self._history = None if witness is None else {"seq": witness["seq"], "token": witness["token"]}

    def _history_query(self) -> dict[str, Any]:
        if not self.history_enabled:
            return {}
        query: dict[str, Any] = {"history": "1"}
        if self._history is not None:
            query.update(witness_seq=self._history["seq"], witness_token=self._history["token"])
        return query

    def _checked_history(self, found: dict[str, Any]) -> dict[str, Any]:
        if not self.history_enabled:
            # A witness this computer did not ask for (a server updated since its hello) is never kept: keeping it
            # at a cursor it does not cover would skip the check made when history begins.
            for name in ("history", "history_tokens", "history_valid"):
                found.pop(name, None)
            return found
        if found.get("history_valid") is False:
            raise HistoryChanged("the server's history changed; shared memory must be sent again")
        if found.get("history_tokens") != 1:
            raise HistoryLost("the server stopped keeping history during sync")
        if not valid_history(found.get("history")):
            raise RemoteError("the server returned an invalid history witness")
        return found

    def changes(self, since: int, *, limit: int = 500) -> dict[str, Any]:
        query = {"since": int(since), "limit": int(limit), **self._history_query()}
        return self._checked_history(self._json("GET", "/api/v1/changes?" + urlencode(query)))

    def push(self, operations: Sequence[dict[str, Any]]) -> dict[str, Any]:
        sent = [{name: value for name, value in operation.items() if name != "through"} for operation in operations]
        # "parents": check that each row's parents are on the server; "transitions": a memory newly marked
        # replaced waits for its replacement (``exchange.apply_operations``). An older server ignores both.
        body: dict[str, Any] = {"operations": sent, "parents": True, "transitions": True}
        if not self.history_enabled:
            body["operations"] = [{name: value for name, value in operation.items() if name != "lineage"}
                                  for operation in sent]
            return self._checked_history(self._json("POST", "/api/v1/push", body))
        body.update(history_tokens=1, history=self._history)
        try:
            # Its own address: a server from before history has none, and applies nothing.
            return self._checked_history(self._json("POST", "/api/v1/history/push", body))
        except (HistoryChanged, HistoryLost):
            raise
        except RemoteError as exc:
            if exc.status not in (404, 405):
                raise
            # No such address: either the server went back to a version before history (then send everything
            # again), or something in front of it (a proxy) does not pass this address on, which sending everything
            # again at every sync would not fix. The server's own hello tells them apart; nothing was applied.
            try:
                still = self._json("GET", "/api/v1/hello?" + urlencode(self._history_query())).get("history_tokens")
            except RemoteError:
                raise exc from None
            if still == 1:
                raise RemoteError(f"the KnowItAll2 server keeps history, but its address for checked changes "
                                  f"(/api/v1/history/push) is not reachable ({exc.status}); check that a proxy in "
                                  "front of it passes on every address under /api/", status=exc.status) from None
            raise HistoryLost("the server no longer keeps history") from None

    def usage(self, uses: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return self._json("POST", "/api/v1/usage", {"uses": list(uses)})

    def report(self, report: dict[str, Any]) -> dict[str, Any]:
        """This computer's report for the server's dashboard (``device``); a server before 0.14.0 answers 404."""

        return self._json("POST", "/api/v1/report", {"report": report})

    def relay_wait(self, seconds: int) -> list[dict[str, Any]]:
        """Reads waiting for this computer from its page on the server's dashboard (``server.relay``)."""

        found = self._json("GET", f"/api/v1/relay?wait={int(seconds)}").get("requests")
        return found if isinstance(found, list) else []

    def relay_answer(self, identifier: str, status: int, body: Any) -> dict[str, Any]:
        return self._json("POST", "/api/v1/relay", {"id": identifier, "status": status, "body": body})

    def lease(self, name: str, *, seconds: int = 1800, release: bool = False, grant: str | None = None,
              want_grant: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "seconds": seconds, "release": release}
        if grant is not None:
            body["grant"] = grant
        if want_grant:
            body["want_grant"] = True   # a server from before grants ignores it, and gives a turn without one
        return self._json("POST", "/api/v1/lease", body)

    def lookups(self) -> list[dict[str, Any]]:
        """What the server's linked systems can be asked live; a server before 0.23.0 answers 404."""

        found = self._json("GET", "/api/v1/lookups").get("lookups")
        return found if isinstance(found, list) else []

    def offered(self) -> dict[str, list[Any]]:
        """What can be asked live, and the notes in effect about linked systems' records (``sources.expected``; a
        server before 0.26.0 gives none)."""

        answer = self._json("GET", "/api/v1/lookups")
        return {key: answer.get(key) if isinstance(answer.get(key), list) else [] for key in ("lookups", "expected")}

    def expect(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add or withdraw a note that a machine is normally off (``sources.expected``); before 0.26.0: 404."""

        return self._json("POST", "/api/v1/expected", body)

    def read(self, body: dict[str, Any]) -> dict[str, Any]:
        """One live read on the server (``sources.lookups``)."""

        return self._json("POST", "/api/v1/read", body)

    def change_lookup(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add, change or remove a question on the server (``sources.questions``); before 0.24.0 it answers 404."""

        return self._json("POST", "/api/v1/lookups", body)

    def copy(self) -> tuple[bytes, int]:
        """A full copy of the shared memory, as SQLite file bytes, and the change number it is current to."""

        data, headers = self._request("GET", "/api/v1/copy")
        return data, int(headers.get("x-knowitall2-changes", "0"))


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: urllib sends a request's headers, its key among them, wherever one points.

    A redirect then arrives as an ``HTTPError`` with its 3xx status.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def direct_opener() -> urllib.request.OpenerDirector:
    """An opener that never uses a proxy, for this computer and its own network, and never follows a redirect."""

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())


def bypasses_proxy(host: str) -> bool:
    """Whether a server at ``host`` is reached directly: on this computer, or on its own network.

    That is a loopback, private, shared (CGNAT, Tailscale) or link-local
    address, a name with no dots, ``localhost``, or a ``.local`` name. A
    system proxy (often set by an employer) is for the internet: one that
    takes these anyway answers for a server it cannot reach, and sees the
    key sent with each request.
    """

    name = host.strip("[]").rstrip(".").lower()
    try:
        address = ipaddress.ip_address(name.split("%")[0])
    except ValueError:
        return "." not in name or name.endswith((".local", ".localhost"))
    return address.is_loopback or address.is_private or address.is_link_local or address in _SHARED_ADDRESSES
