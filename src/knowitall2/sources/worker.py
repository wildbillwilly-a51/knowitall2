"""One source operation in its own process, so a deadline can stop it however it is stuck (``sources.run_in_worker``).

It reads one JSON request on standard input (the link, its credential, the operation and its arguments) and
writes one JSON answer on standard output. It touches no database and no file: the parent process stores what
it returns.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def handle(request: dict[str, Any], opened: list[Any]) -> Any:
    from . import connector
    from .recipe import probe

    item, secret, operation = request["item"], request.get("secret", ""), request["operation"]
    found = connector(item["type"])
    client = found.client(item, secret)
    opened.append(client)
    if operation == "collect":
        return found.collect(client, request["plan"])
    if operation == "test":
        return found.test(client, request["plan"])
    if operation == "discover":
        return found.discover(client)
    if operation == "lookup":
        # A live read (sources.lookups): the connector's declared lookup for one record, nothing else.
        lookup = request["lookup"]
        return found.lookup(client, lookup["name"], lookup["key"])
    if operation == "rights":
        # What the system says its account may do (sources.rights); None when it cannot say.
        return found.rights(client) if hasattr(found, "rights") else None
    if operation == "probe":
        arguments = request["arguments"]
        return probe(client, arguments["path"], arguments.get("params") or {}, arguments["format"],
                     arguments.get("show") or [], arguments.get("items") or "$")
    raise ValueError(f"unknown operation {operation!r}")


def main() -> int:
    from .http import SourceError, echoed, secret_parts

    opened: list[Any] = []
    secrets: list[str] = []
    try:
        request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        secrets = secret_parts(request.get("secret", ""), (request["item"].get("auth") or {}).get("type", "header"))
        answer = {"ok": True, "result": handle(request, opened)}
    except SourceError as exc:
        answer = {"ok": False, "error": str(exc)}
    except Exception as exc:  # a bug is reported by its kind only: its message could quote what was read
        answer = {"ok": False, "error": f"unexpected {exc.__class__.__name__} while reading the source"}
    # The last check, here where a session the sign-in opened is still known: nothing that carries the credential
    # or the session, in any form, leaves this process (results, headers they quote, errors).
    secrets += [text for client in opened for text in getattr(client, "session_secrets", [])]
    if secrets and echoed(json.dumps(answer, ensure_ascii=False), secrets):
        answer = {"ok": False, "error": "The source's answer repeated the credential or its session, so it was not "
                                        "used. Check what the request reads."}
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
