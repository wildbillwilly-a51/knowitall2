"""What a link's account may do (docs/live-reads-plan.md, 3a-1).

Live reads (phase 3) work only on a link whose account is known to be read-only: the account's rights are the
boundary, not an approval step (the owner, 2026-12-17: agents add lookups themselves). This module keeps one
record of those rights per link, bound to what they were found for: the link's kind, address and base path, how it
signs in and where its credential comes from. A record that no longer matches is unknown again.

Two ways to know:

- **The system says.** vCenter does, through the session its sign-in opens: the account's effective role on the
  root folder and on every VM, host, datastore and network the link reads, mapped to privileges through the role
  list (VI/JSON property reads, GET only). Read-only means every privilege is one of vCenter's read-only system
  privileges; anything more means it can change things. What was covered is recorded: a grant on an object not
  inspected (a folder or a cluster that does not propagate) is not seen.
- **An agent checked** (the owner, 2026-12-17, for systems that cannot say, such as LibreNMS, whose API never
  names a token's user or role): an agent looks the account up on the system itself and records what it saw. It
  counts and is shown as that agent's check. It is only for systems that cannot say: where the system can, its
  own answer is the only one kept.

Nothing here reads or keeps a credential: a check runs in the reading worker like a poll.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as _secrets
import time
from urllib.parse import urlsplit
from datetime import datetime, timezone
from typing import Any

from .http import SourceError

READ_ONLY, CAN_CHANGE, UNKNOWN = "read_only", "can_change", "unknown"
STATUSES = (READ_ONLY, CAN_CHANGE, UNKNOWN)
# A system check is repeated daily (grants change), and an hour after one that could not finish.
RECHECK_SECONDS, RETRY_SECONDS = 24 * 3600, 3600
CHECK_SECONDS = 180
MIN_EVIDENCE = 20
MAX_EVIDENCE = 600

VI = "/sdk/vim25/8.0.3.0"
# vCenter's read-only system privileges (the ReadOnly role holds exactly these).
VCENTER_READ_ONLY = frozenset({"System.Anonymous", "System.View", "System.Read"})
NO_ACCESS = -5   # vCenter's system role with no privileges, which VI/JSON lists without its (empty) list
# The objects the link reads, by the Automation API's list and the managed object type VI/JSON knows them by.
_VCENTER_LISTS = (("/api/vcenter/vm", "vm", "VirtualMachine", "VMs"),
                  ("/api/vcenter/host", "host", "HostSystem", "hosts"),
                  ("/api/vcenter/datastore", "datastore", "Datastore", "datastores"),
                  ("/api/vcenter/network", "network", None, "networks"))
_NETWORK_TYPES = {"STANDARD_PORTGROUP": "Network", "DISTRIBUTED_PORTGROUP": "DistributedVirtualPortgroup",
                  "OPAQUE_NETWORK": "OpaqueNetwork"}
MAX_OBJECTS = 2000


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(stamp: str | None) -> float | None:
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def bound(item: dict[str, Any]) -> str:
    """What a rights record is valid for: the link's kind, address and base path, sign-in, and credential source
    (a typed credential by its own marker, or when it was set for one typed before markers existed, so typing
    another one makes the record unknown again)."""

    from . import credentials

    spec = credentials.spec(item)
    parts = urlsplit(str(item.get("url") or ""))
    # The scheme and host are not case-sensitive; the path is (two paths that differ only in case may be two
    # different APIs).
    url = f"{parts.scheme.casefold()}://{parts.netloc.casefold()}{parts.path.rstrip('/')}"
    basis = {"type": item.get("type"), "url": url, "auth": item.get("auth"), "credential": spec,
             "typed_at": item.get("credential_set") if spec is None or spec.get("from") == "typed" else None,
             # Each change of sign-in or credential source is new (``sources.config_rev``), so changing a link
             # from A to B and back never revives what was found for A.
             "revision": item.get("config_rev")}
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _key() -> bytes:
    """This KnowItAll2's own key for marking credentials (never the credential itself): made once, kept beside
    the links, readable by this user only."""

    from . import folder

    path = folder() / "account.key"
    try:
        found = path.read_bytes()
        if len(found) >= 32:
            return found
    except OSError:
        pass
    folder().mkdir(parents=True, exist_ok=True)
    made = _secrets.token_bytes(32)
    try:
        # Made only if no other reader made it first: a key replaced while in use would void every record.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(50):
            found = path.read_bytes()
            if len(found) >= 32:
                return found
            time.sleep(0.02)   # the other reader is still writing it
        raise SourceError("The key that marks credentials could not be read.") from None
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(made)
    return made


def mark(secret: str) -> str:
    """A mark of the credential a read used: the same credential gives the same mark, another one (a replaced
    token, another account's password) a different one. It cannot be turned back into the credential."""

    return hmac.new(_key(), secret.encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def current(item: dict[str, Any]) -> dict[str, Any]:
    """The link's rights as they stand: its record if still valid for the link as it is, else unknown."""

    record = item.get("rights")
    if not isinstance(record, dict) or record.get("status") not in STATUSES:
        return {"status": UNKNOWN, "detail": "not checked yet"}
    if record.get("bound") != bound(item):
        return {"status": UNKNOWN, "detail": "not checked since the link's address, sign-in or credential changed",
                "was": record.get("status")}
    if record.get("account") and item.get("account_mark") and record["account"] != item["account_mark"]:
        return {"status": UNKNOWN, "detail": "the credential the link reads with is no longer the one checked (a "
                                             "token or password replaced, or another account)",
                "was": record.get("status")}
    return record


def checks_itself(item: dict[str, Any]) -> bool:
    """Whether the system can say what the link's account may do (so KnowItAll2 checks it on its own)."""

    return item.get("type") == "http" and (item.get("auth") or {}).get("type") == "vcenter"


def due(item: dict[str, Any], now: float | None = None) -> bool:
    """Whether a system check should run now: never checked, no longer valid, a day old, or an hour after one
    that could not finish."""

    from . import polls_here

    if not checks_itself(item) or item.get("enabled") is False or not item.get("plan") or not polls_here():
        return False
    record = item.get("rights")
    now = time.time() if now is None else now
    if not isinstance(record, dict) or current(item).get("status") == UNKNOWN and not record.get("failed"):
        return True
    checked = _seconds(record.get("checked_at"))
    wait = RETRY_SECONDS if record.get("failed") else RECHECK_SECONDS
    return checked is None or now - checked >= wait


def describe(record: dict[str, Any]) -> str:
    """The rights in plain words, as the server page and the command line show them."""

    status = record.get("status")
    words = {READ_ONLY: "read-only", CAN_CHANGE: "can change things", UNKNOWN: "not known"}.get(status, "not known")
    how = record.get("how")
    source = (f", checked by {record.get('by') or 'an agent'}" if how == "agent"
              else ", as the system reports it" if how == "system" else "")
    when = f" on {record['checked_at'][:10]}" if record.get("checked_at") else ""
    detail = f": {record['detail']}" if record.get("detail") else ""
    return f"{words}{source}{when}{detail}"


# --- the system's own answer (vCenter) ---


def _list(value: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise SourceError(f"vCenter's {what} was not a list of objects")
    return value


def _get(client: Any, path: str) -> Any:
    response = client.fetch(path)
    if response.status != 200:
        raise SourceError(f"{path} answered {response.status}")
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SourceError(f"{path} did not answer with JSON") from None


def session_user(client: Any) -> str:
    """The account vCenter says the link's session is (signing in first, if it has not)."""

    session = _get(client, f"{VI}/SessionManager/SessionManager/currentSession")
    user = session.get("userName") if isinstance(session, dict) else None
    if not isinstance(user, str) or not user.strip():
        raise SourceError("vCenter did not say which account the session is")
    return user


def vcenter(client: Any) -> dict[str, Any]:
    """vCenter's own answer, through the session the link's sign-in opens: the user, and the privileges its
    effective role gives on the root folder and on every object the link reads."""

    user = session_user(client)
    content = _get(client, f"{VI}/ServiceInstance/ServiceInstance/content")
    root = (content or {}).get("rootFolder") if isinstance(content, dict) else None
    if not isinstance(root, dict) or not root.get("value"):
        raise SourceError("vCenter did not name its root folder")
    # VI/JSON leaves out an empty list: vCenter's own NoAccess role (-5) comes without "privilege". A role
    # without its list is accepted only as that role, or when the account holds it nowhere (checked below).
    privileges: dict[int, set[str] | None] = {}
    names: dict[int, str] = {}
    for role in _list(_get(client, f"{VI}/AuthorizationManager/AuthorizationManager/roleList"), "role list"):
        held = role.get("privilege")
        if not isinstance(role.get("roleId"), int) or isinstance(role.get("roleId"), bool):
            raise SourceError("vCenter's role list holds a role without its id")
        if held is None:
            privileges[role["roleId"]] = set() if role["roleId"] == NO_ACCESS and role.get("system") is True                 else None
        elif isinstance(held, list) and all(isinstance(found, str) for found in held):
            privileges[role["roleId"]] = set(held)
        else:
            raise SourceError("vCenter's role list holds a role whose privileges are not a list of names")
        names[role["roleId"]] = str(role.get("name") or role["roleId"])
    objects: list[tuple[str, str]] = [(str(root.get("type") or "Folder"), str(root["value"]))]
    counts: dict[str, int] = {}
    for path, key, kind, label in _VCENTER_LISTS:
        for entry in _list(_get(client, path), label):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise SourceError(f"vCenter listed one of its {label} without its id")
            found = kind or _NETWORK_TYPES.get(str(entry.get("type") or ""))
            if found is None:
                raise SourceError(f"vCenter listed a network of a type KnowItAll2 does not know ({entry.get('type')})")
            objects.append((found, str(entry[key])))
            counts[label] = counts.get(label, 0) + 1
    if len(objects) > MAX_OBJECTS:
        raise SourceError(f"vCenter lists more than {MAX_OBJECTS} objects; their rights were not all checked")
    held: set[int] = set()
    for kind, key in objects:
        found = _get(client, f"{VI}/{kind}/{key}/effectiveRole")
        if (not isinstance(found, list) or not found
                or not all(isinstance(role, int) and not isinstance(role, bool) for role in found)):
            raise SourceError(f"vCenter's effective role on {kind} {key} could not be read")
        held.update(found)
    unknown_roles = sorted(role for role in held if role not in privileges)
    if unknown_roles:
        raise SourceError(f"vCenter's role list does not name role {unknown_roles[0]}")
    unlisted = sorted(role for role in held if privileges[role] is None)
    if unlisted:
        raise SourceError(f"vCenter's role list does not give the privileges of role {names[unlisted[0]]}, which "
                          "the account holds")
    granted = set().union(*(privileges[role] for role in held)) if held else set()
    extra = sorted(granted - VCENTER_READ_ONLY)
    covered = "the root folder and " + ", ".join(f"{count} {label}" for label, count in counts.items()) \
        if counts else "the root folder"
    roles_held = ", ".join(sorted(names[role] for role in held)) or "none"
    if extra:
        shown = ", ".join(extra[:8]) + (f" and {len(extra) - 8} more" if len(extra) > 8 else "")
        return {"status": CAN_CHANGE, "user": user, "coverage": covered,
                "detail": f"{user or 'the account'} holds {roles_held}, with privileges beyond reading ({shown}), "
                          f"on {covered}"}
    return {"status": READ_ONLY, "user": user, "coverage": covered,
            "detail": f"{user or 'the account'} holds {roles_held} (only System.Anonymous, System.View and "
                      f"System.Read) on {covered}; grants on objects not listed here (a folder or cluster that "
                      "does not pass them down) are not seen"}


# --- keeping the record ---


def check(link_id: str, *, by: str = "", locked: bool = False) -> dict[str, Any]:
    """Ask the system now what the link's account may do, and keep its answer. A check that cannot finish keeps
    the rights unknown (retried within the hour); it never leaves an earlier read-only answer standing. Checks
    run one at a time with polls (the poll lock; ``locked`` when the caller holds it), so an older answer never
    replaces a newer one, and only the answer kept is returned."""

    from . import _Lock, _must_poll_here

    _must_poll_here()   # a computer connected to a server never reads linked systems; the server does
    if locked:
        return _check(link_id, by=by)
    with _Lock() as lock:
        if not lock.held:
            raise SourceError("A poll is running; try again in a minute.")
        return _check(link_id, by=by)


def _check(link_id: str, *, by: str = "") -> dict[str, Any]:
    from . import _clean, _update, link, run_in_worker

    by = _clean(" ".join(str(by or "").split()))[:80]
    item = link(link_id)
    if not checks_itself(item):
        raise SourceError(f"{item['name']} cannot say what its account may do. An agent checks the account on the "
                          f"system itself and records it: `knowitall2 source rights {link_id} --read-only "
                          "--evidence \"...\"`.")
    basis = bound(item)
    started = _now()
    try:
        used: list[str] = []
        found = run_in_worker(item, "rights", CHECK_SECONDS, account=used)
        if not isinstance(found, dict) or found.get("status") not in (READ_ONLY, CAN_CHANGE):
            raise SourceError("the system gave no answer about the account's rights")
        record = {"status": found["status"], "how": "system", "detail": str(found.get("detail") or "")[:MAX_EVIDENCE],
                  "user": found.get("user"), "coverage": found.get("coverage"), "checked_at": started,
                  "by": by or "KnowItAll2", "bound": basis, "account": used[0] if used else None}
        what = f"account rights checked: {describe(record)}"
    except (SourceError, OSError) as exc:
        reason = exc if isinstance(exc, SourceError) else f"a local file could not be used ({exc.__class__.__name__})"
        record = {"status": UNKNOWN, "how": "system", "detail": f"the check could not finish: {reason}"[:MAX_EVIDENCE],
                  "checked_at": started, "by": by or "KnowItAll2", "bound": basis, "failed": True}
        what = "account rights check could not finish"
    previous = current(item)
    changed = (previous.get("status"), previous.get("how")) != (record["status"], record["how"])

    def same(current_item: dict[str, Any]) -> bool:
        return bound(current_item) == basis   # the link changed while it was checked: that answer is not its own

    kept = _update(link_id, when=same, rights=record,
                   note=(by or "KnowItAll2", what) if changed or record.get("failed") else None)
    if kept.get("rights") is not record and kept.get("rights") != record:
        raise SourceError("The link changed while its account was checked; that answer was not kept. Check again.")
    return record


def attest(link_id: str, status: str, evidence: str, *, by: str) -> dict[str, Any]:
    """An agent's check of an account the system cannot describe: what it saw on the system itself."""

    if status not in (READ_ONLY, CAN_CHANGE):
        raise SourceError("Say read-only or can change.")
    from . import _clean, _credential, _update, link, note_account

    evidence = _clean(" ".join(str(evidence or "").split()))
    by = _clean(" ".join(str(by or "").split()))
    if len(evidence) < MIN_EVIDENCE:
        raise SourceError("Say what was checked on the system itself (the account, its role or level, and where "
                          "it was seen), in a sentence or two.")
    if not by.strip():
        raise SourceError("An agent's check needs the agent's name.")
    item = link(link_id)
    if checks_itself(item):
        raise SourceError(f"{item['name']} reports what its account may do itself; KnowItAll2 checks it (`knowitall2 "
                          f"source rights {link_id} --check`), and an agent's check is not needed.")
    basis = bound(item)
    # The credential is read once, as a poll would, so the record names the account it was made for: a token or
    # password replaced later makes it unknown again (``current``).
    secret = _credential(item)
    account = mark(secret) if secret else None
    from .http import echoed, secret_parts

    if secret and echoed(evidence, secret_parts(secret, (item.get("auth") or {}).get("type", "header"))):
        raise SourceError("The evidence repeats the link's credential; say what was checked without it.")
    if account:
        note_account(link_id, account, bound=basis)

    def allowed(current_item: dict[str, Any]) -> None:
        if bound(current_item) != basis or (account and current_item.get("account_mark") != account):
            raise SourceError("The link changed while this was recorded; check it again.")

    record = {"status": status, "how": "agent", "detail": evidence[:MAX_EVIDENCE], "checked_at": _now(),
              "by": by.strip()[:80], "bound": basis, "account": account}
    _update(link_id, before=allowed, rights=record, note=(by.strip()[:80], f"account rights recorded: "
                                                                           f"{describe(record)}"))
    return record
