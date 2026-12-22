"""``knowitall2 source``: link outside systems and poll them, by hand or for an agent's instructions."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from ..paths import database_path
from ..store import Store, StoreError
from . import (COMMAND_LINE, add, check_credential, connector, describe_links, describe_report, discover, link, links, poll_one,
               probe, remove, review_identifiers, set_credential, set_credential_source, set_plan, set_scope, test,
               export_link, handover, import_link, set_enabled)
from .http import SourceError


def add_parser(commands: argparse._SubParsersAction) -> None:
    source = commands.add_parser(
        "source", help="link an outside system (any HTTP API, or LibreNMS), so KnowItAll2 polls it and knows what "
                       "it reports")
    actions = source.add_subparsers(dest="source_action", required=True)
    actions.add_parser("list", help="the linked sources and their last poll")
    adding = actions.add_parser("add", help="register a source and pin its certificate")
    adding.add_argument("type", help="http (any HTTP API, read with a recipe) or librenms")
    adding.add_argument("url", help="its address, such as https://nms.example.net")
    adding.add_argument("--name", default="", help="a short name for it")
    adding.add_argument("--auth", default=None,
                        help='for http, how it signs in, as JSON: {"type": "header", "name": "PRIVATE-TOKEN"}, '
                             '"bearer", "basic", {"type": "query", "name": "key"}, "vcenter" or "none"')
    credential_options = actions.add_parser(
        "credential", help="set the source's read-only credential: typed (not shown), or read at each use from your "
                           "password manager or an environment variable",
        description="Without options, type the credential; it is kept in a file only you can read. With --command, "
                    "KnowItAll2 runs that program at each use and reads the credential from what it prints (one "
                    "line), so it stays in your password manager: for example --command bw get password <item id>, "
                    "or --command op read op://Vault/Item/credential. With --env, it reads an environment variable. "
                    "For basic or vcenter sign-in, add --username before --command or --env.")
    credential_options.add_argument("id", help="the link's id, such as src-1a2b3c4d")
    credential_options.add_argument("--username", default=None,
                                    help="for basic or vcenter sign-in: the account; the command or variable then "
                                         "gives its password")
    where = credential_options.add_mutually_exclusive_group()
    where.add_argument("--command", dest="credential_command", nargs=argparse.REMAINDER, default=None,
                       metavar="PROGRAM ARGS",
                       help="a program and its arguments that print the credential (put this option last)")
    where.add_argument("--env", default=None, metavar="NAME", help="an environment variable holding it")
    where.add_argument("--check", action="store_true", help="get the credential now, as a poll would, and say "
                                                           "whether it worked (never the value)")
    scan = actions.add_parser("discover", help="show what the source offers, or how to write its recipe")
    scan.add_argument("id")
    looking = actions.add_parser("probe", help="show what one path of a web API answers (structure and types)")
    looking.add_argument("id")
    looking.add_argument("path")
    looking.add_argument("--format", default="json", choices=("json", "xml", "text"))
    looking.add_argument("--param", action="append", default=[], help="name=value, repeatable")
    looking.add_argument("--items", default="$", help="the path of the listed items, for --show")
    looking.add_argument("--show", action="append", default=[], help="a path to show sample values of, repeatable")
    trying = actions.add_parser("test", help="run a recipe on a few items without storing anything")
    trying.add_argument("id")
    trying.add_argument("--plan", required=True, help="a JSON file with the recipe, or the recipe itself as JSON")
    linking = actions.add_parser("link", help="save a plan or recipe after polling once with it")
    linking.add_argument("id")
    plan = linking.add_mutually_exclusive_group(required=True)
    plan.add_argument("--plan", help="a JSON file with the plan, or the plan itself as JSON")
    plan.add_argument("--suggested", action="store_true", help="use the connector's suggested plan")
    polling = actions.add_parser("poll", help="poll a linked source now (all of them without an id)")
    polling.add_argument("id", nargs="?")
    removing = actions.add_parser("remove", help="unlink a source and delete its credential")
    removing.add_argument("id")
    shadow = actions.add_parser("shadow", aliases=["machines"],
                                help="show which records are one machine, which known system each is, and what is "
                                     "left for agents to check, changing nothing")
    shadow.add_argument("--json", action="store_true", help="print it as JSON")
    for name, words in (("same", "say two records (or a record and a known system) are one machine"),
                        ("apart", "say two records (or a record and a known system) are not one machine")):
        saying = actions.add_parser(name, help=words + " (replaces what was said about them before)")
        saying.add_argument("first", help="a record (obs-...), its binding (sb-...), or a system (sys-...)")
        saying.add_argument("second")
        saying.add_argument("--reason", required=True, help="what you saw that shows it, such as the MAC on the "
                                                            "machine")
    for name, words in (("runs-on", "say software or a service runs on a machine"),
                        ("not-runs-on", "say software or a service does not run on a machine")):
        placing = actions.add_parser(name, help=words + " (replaces what was said about the two before)")
        placing.add_argument("software", help="the software or service (sys-...)")
        placing.add_argument("machine", help="a record (obs-...), its binding (sb-...), or a machine (sys-...)")
        placing.add_argument("--reason", required=True, help="what you saw that shows it, such as its container "
                                                            "on the machine")
    scoping = actions.add_parser("scope", help="say which network a source's addresses belong to (sources mapped "
                                               "to one scope may corroborate each other's MAC addresses)")
    scoping.add_argument("id")
    scoping.add_argument("scope", help="a short name for the network, such as home; an empty text removes it")
    reviewing = actions.add_parser("review", help="show what a recipe reads as identifiers and, with --accept, "
                                                  "record that you reviewed it")
    reviewing.add_argument("id")
    reviewing.add_argument("--accept", action="store_true", help="record the review for the link's current plan")
    exporting = actions.add_parser("export", help="print a link without its credential, to move it to the server")
    exporting.add_argument("id")
    importing = actions.add_parser("import", help="stage an exported link here, disabled and not polled")
    importing.add_argument("file", help="a JSON file from `source export`, or the JSON itself")
    for name, words in (("enable", "start polling a staged link"), ("disable", "stop polling a link, keeping it")):
        toggle = actions.add_parser(name, help=words)
        toggle.add_argument("id")
    handing = actions.add_parser("handover", help="stop polling a link on this computer because its server polls "
                                                  "it now (nothing it reported is marked gone)")
    handing.add_argument("id")
    checking = actions.add_parser(
        "rights", help="show what a link's account may do; check it now, or record an agent's check of it",
        description="Live reads work only on a link whose account is read-only. A system that can say (vCenter) is "
                    "checked by KnowItAll2 itself, daily and whenever the link changes; --check asks it now. For a "
                    "system that cannot (LibreNMS), an agent looks the account up on the system itself and records "
                    "what it saw with --read-only or --can-change and --evidence.")
    checking.add_argument("id")
    said = checking.add_mutually_exclusive_group()
    said.add_argument("--check", action="store_true", help="ask the system now (systems that can say only)")
    said.add_argument("--read-only", action="store_true", help="record an agent's check: the account only reads")
    said.add_argument("--can-change", action="store_true", help="record an agent's check: it can change things")
    checking.add_argument("--evidence", default="", help="what was checked on the system itself, and where")
    reading = actions.add_parser(
        "read", help="ask a linked system something now, through the KnowItAll2 server (nothing is kept)",
        description="A live read: one of the lookups a linked system offers (`knowitall2 source lookups`), for one "
                    "record as that system names it, or a known system confirmed as one. Its answer is the "
                    "system's data, shown here and never kept.")
    reading.add_argument("link", help="the linked system, such as LibreNMS")
    reading.add_argument("lookup", help="what to ask, such as outages")
    whom = reading.add_mutually_exclusive_group(required=True)
    whom.add_argument("--name", help="any name for it; if uncertain, nothing is read and the records it may be are "
                                     "listed")
    whom.add_argument("--record", help="the record as the linked system names it")
    whom.add_argument("--system", help="a known system (only if its record there was confirmed as it)")
    reading.add_argument("--days", type=float, help="the last N days")
    reading.add_argument("--from", dest="start", help="the window's start, ISO 8601 with its offset")
    reading.add_argument("--to", dest="end", help="the window's end, ISO 8601 with its offset (now if left out)")
    reading.add_argument("--agent", help="which connected agent asks (its own key), when this computer has several")
    listing = actions.add_parser("lookups", help="what linked systems can be asked live")
    listing.add_argument("--agent", help="which connected agent asks, when this computer has several")
    noting = actions.add_parser(
        "expect", help="note that a machine is normally off, or withdraw such a note",
        description="A note that a machine is normally off (a spare, a lab box) is shown beside live answers about "
                    "it, with who gave it and why. It hides no outage and holds only from when it is recorded.")
    noting.add_argument("link", nargs="?", help="the linked system, such as vCenter")
    named = noting.add_mutually_exclusive_group()
    named.add_argument("--name", help="any name for the machine; if uncertain, the records it may be are listed")
    named.add_argument("--record", help="the record as the linked system names it")
    named.add_argument("--system", help="a known system (only if its record there was confirmed as it)")
    named.add_argument("--withdraw", metavar="NOTE", help="withdraw this note (its id, ex-...)")
    noting.add_argument("--reason", default="", help="what the machine is for (or why the note no longer holds)")
    noting.add_argument("--evidence", default="", help="where the owner said or wrote down what it is for")
    noting.add_argument("--agent", help="which connected agent asks, when this computer has several")
    question = actions.add_parser(
        "lookup", help="add, change or remove a question agents can ask a linked system live",
        description="A question is one GET of a path holding the record's own key, with typed fields to show "
                    "(the sources tool's description shows the form). No approval: it is listed on the server's "
                    "page with who added it, and the owner can turn it off or remove it.")
    question.add_argument("verb", choices=("define", "remove"))
    question.add_argument("link", help="the linked system, such as vCenter")
    question.add_argument("lookup", help="the question's name, such as vm_power")
    question.add_argument("--file", help="for define: a JSON file holding the question")
    question.add_argument("--rev", type=int, help="the revision it replaces or removes (lookups lists it)")
    question.add_argument("--agent", help="which connected agent asks, when this computer has several")
    # Who made a change, shown with the link on the server's page: an agent running these commands names itself.
    for parser in (adding, credential_options, linking, scoping, reviewing, importing, checking, question, noting,
                   *(actions.choices[name] for name in ("enable", "disable"))):
        parser.add_argument("--by", default=COMMAND_LINE, help="who makes this change (an agent's name), shown with "
                                                               "the link's recent changes; with credential "
                                                               "--command, put it before --command")


def _json(value: str, what: str = "plan") -> object:
    path = Path(value)
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else value
        return json.loads(text)
    except (OSError, ValueError) as exc:
        raise SourceError(f"The {what} is not readable JSON: {exc.__class__.__name__}.") from None


def _auth(value: str | None) -> object:
    if value is None:
        return None
    return _json(value, "auth") if value.lstrip().startswith(("{", '"')) else value


def _credential(arguments: argparse.Namespace) -> int:
    from . import credentials

    item = link(arguments.id)
    if arguments.check:
        print(f"Got a credential for {item['name']}; it was not shown. It is {check_credential(arguments.id)}.")
        return 0
    if arguments.credential_command is not None or arguments.env is not None:
        if arguments.credential_command is not None and not arguments.credential_command:
            raise SourceError("Give the program and its arguments after --command.")
        command = arguments.credential_command
        source = ({"from": "command", "argv": command} if command is not None
                  else {"from": "env", "name": arguments.env})
        if arguments.username:
            source["username"] = arguments.username
        item = set_credential_source(arguments.id, source, check=True, by=arguments.by)
        if source["from"] == "env":
            print(f"The credential for {item['name']} is now {credentials.describe(item)}. The KnowItAll2 app "
                  "must see this variable: set it where the app starts, then restart the app.")
        else:
            print(f"Got a credential for {item['name']} (not shown); it is now {credentials.describe(item)}.")
        return 0
    if arguments.username:
        raise SourceError("--username goes with --command or --env; typed, the credential is user:password.")
    print(f"Type the read-only credential for {item['name']} (an API token, or user:password for basic "
          "or vcenter sign-in). It is not shown, and it is kept only in a file on this computer.")
    secret = getpass.getpass("Credential: ")
    set_credential(arguments.id, secret, by=arguments.by)
    print("Saved.")
    return 0


def _only_agent() -> str | None:
    """The agent a command line read asks as, when this computer has exactly one server key."""

    from .. import connected

    connection = connected.load()
    if connection is None:
        return None
    if len(connection.keys) == 1:
        return next(iter(connection.keys))
    raise SourceError("This computer has keys for several agents; say which one asks with --agent "
                      f"({', '.join(sorted(connection.keys))}).")


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(arguments: argparse.Namespace) -> int:
    action = arguments.source_action
    action = "shadow" if action == "machines" else action
    try:
        if action in ("same", "apart"):
            from . import assertions

            store = Store.open(database_path())
            try:
                row = assertions.say(store, "same_as" if action == "same" else "not_same_as", arguments.first,
                                     arguments.second, by="command line", reason=arguments.reason,
                                     evidence=[arguments.reason], now=_now())
            except assertions.AssertionError_ as exc:
                raise SourceError(str(exc)) from None
            finally:
                store.close()
            print(f"Recorded {row['id']}: {assertions.describe(row)}. Every computer reads it after its next sync.")
            return 0
        if action in ("runs-on", "not-runs-on"):
            from . import placement

            store = Store.open(database_path())
            try:
                row = placement.say(store, "runs_on" if action == "runs-on" else "not_runs_on", arguments.software,
                                    arguments.machine, by="command line", reason=arguments.reason,
                                    evidence=[arguments.reason], now=_now())
            except placement.PlacementError as exc:
                raise SourceError(str(exc)) from None
            finally:
                store.close()
            print(f"Recorded {row['id']}: {row['subject']} {'runs on' if row['kind'] == 'runs_on' else 'does not run on'} "
                  f"{row['object']}. Every computer reads it after its next sync.")
            return 0
        if action == "list":
            print(describe_links())
            return 0
        if action == "expect":
            from . import expected

            if not arguments.withdraw and not (arguments.link and (arguments.name or arguments.record
                                                                  or arguments.system)):
                raise SourceError("Name the linked system and the machine (--name, --record or --system), or "
                                  "--withdraw a note.")
            store = Store.open(database_path())
            try:
                found = expected.change(
                    store, {"action": "unexpect" if arguments.withdraw else "expect", "link": arguments.link,
                            "name": arguments.name, "record": arguments.record, "system": arguments.system,
                            "reason": arguments.reason, "evidence": arguments.evidence, "note": arguments.withdraw},
                    agent=arguments.agent or _only_agent(),
                    by=None if arguments.by == COMMAND_LINE else arguments.by)
            finally:
                store.close()
            print(json.dumps(found, indent=1, ensure_ascii=False))
            return 0
        if action == "lookup":
            from . import lookups

            declaration = None
            if arguments.verb == "define":
                if not arguments.file:
                    raise SourceError("define needs --file with the question as JSON.")
                try:
                    declaration = json.loads(Path(arguments.file).read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise SourceError(f"The question file could not be read as JSON: {exc}") from None
            store = Store.open(database_path())
            try:
                found = lookups.change(store, {"action": "define" if arguments.verb == "define" else "undefine",
                                               "link": arguments.link, "lookup": arguments.lookup,
                                               "question": declaration, "rev": arguments.rev},
                                       agent=arguments.agent or _only_agent(),
                                       by=None if arguments.by == COMMAND_LINE else arguments.by)
            finally:
                store.close()
            print(json.dumps(found, indent=1, ensure_ascii=False))
            return 0
        if action in ("read", "lookups"):
            from . import lookups

            store = Store.open(database_path())
            try:
                agent = arguments.agent or _only_agent()
                if action == "lookups":
                    print(json.dumps(lookups.available(store, agent=agent), indent=1, ensure_ascii=False))
                    return 0
                found = lookups.ask(store, {"link": arguments.link, "lookup": arguments.lookup,
                                            "name": arguments.name, "record": arguments.record,
                                            "system": arguments.system,
                                            "days": arguments.days, "from": arguments.start, "to": arguments.end},
                                    agent=agent, session="command line")
            finally:
                store.close()
            print(lookups.MARKER)
            print(json.dumps(found, indent=1, ensure_ascii=False))
            return 0
        if action == "rights":
            from . import rights

            if arguments.check:
                record = rights.check(arguments.id, by=arguments.by)
            elif arguments.read_only or arguments.can_change:
                if arguments.by == COMMAND_LINE:
                    raise SourceError("An agent's check needs its name: add --by <agent>.")
                record = rights.attest(arguments.id, rights.READ_ONLY if arguments.read_only else rights.CAN_CHANGE,
                                       arguments.evidence, by=arguments.by)
            else:
                record = rights.current(link(arguments.id))
            print(f"{link(arguments.id)['name']}: {rights.describe(record)}")
            return 0
        if action == "add":
            item = add(arguments.type, arguments.url, arguments.name, _auth(arguments.auth), by=arguments.by)
            print(f"Added {item['name']} as {item['id']}.")
            if item["fingerprint"]:
                print(f"Its certificate is self-signed; it is pinned as SHA-256 {item['fingerprint']}.")
            if connector(item["type"]).needs_credential(item):
                print(f"Next: knowitall2 source credential {item['id']}")
            return 0
        if action == "credential":
            return _credential(arguments)
        if action == "probe":
            params = dict(part.split("=", 1) for part in arguments.param if "=" in part)
            print(json.dumps(probe(arguments.id, arguments.path, params=params, form=arguments.format,
                                   show=arguments.show, items=arguments.items), indent=1, ensure_ascii=False))
            return 0
        if action == "test":
            print(json.dumps(test(arguments.id, _json(arguments.plan)), indent=1, ensure_ascii=False))
            return 0
        if action == "export":
            print(json.dumps(export_link(arguments.id), indent=1, ensure_ascii=False))
            return 0
        if action == "import":
            item = import_link(_json(arguments.file, "exported link"), by=arguments.by)
            print(f"Staged {item['name']} as {item['id']}, disabled. Next: set its credential "
                  f"(knowitall2 source credential {item['id']} ...), stop it on the computer that polls it now "
                  f"(knowitall2 source handover {item['id']}), then knowitall2 source enable {item['id']}.")
            return 0
        if action in ("enable", "disable"):
            item = set_enabled(arguments.id, action == "enable", by=arguments.by)
            state = "enabled: it is polled from the next check" if action == "enable" else "disabled"
            print(f"{item['name']} is {state}.")
            return 0
        store = Store.open(database_path())
        try:
            if action == "discover":
                print(json.dumps(discover(store, arguments.id), indent=1, ensure_ascii=False))
            elif action == "link":
                item = link(arguments.id)
                plan = connector(item["type"]).suggested_plan() if arguments.suggested else _json(arguments.plan)
                print(describe_report(set_plan(store, arguments.id, plan, by=arguments.by), linked=True))
            elif action == "poll":
                targets = [link(arguments.id)] if arguments.id else [item for item in links() if item.get("plan")]
                if not targets:
                    print("No linked source has a plan yet.")
                for item in targets:
                    print(describe_report(poll_one(store, item)))
            elif action == "remove":
                gone = remove(store, arguments.id)
                print(f"Unlinked {arguments.id}; {gone} records it reported are marked gone.")
            elif action == "shadow":
                from . import resolve

                # Every computer works this out from the synced evidence (phase 2), the server included.
                found = resolve.resolve(store)
                print(resolve.as_json(found) if arguments.json else resolve.describe(found))
            elif action == "scope":
                item = set_scope(arguments.id, arguments.scope, by=arguments.by)
                print(f"{item['name']} is now in network scope {item.get('scope') or '(none)'}; it shows from its "
                      "next poll.")
            elif action == "review":
                print(review_identifiers(arguments.id, accept=arguments.accept, by=arguments.by))
            elif action == "handover":
                print(handover(store, arguments.id))
        finally:
            store.close()
        return 0
    except (SourceError, StoreError) as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
