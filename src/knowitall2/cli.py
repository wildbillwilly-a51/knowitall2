"""The ``knowitall2`` command."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from . import __version__, journal, review, samples
from .agents import AGENT_NAMES, AgentError, adapter_for, describe_checks, server_launch
from .agents.base import cli_command
from .agents.setup_state import SetupState, set_skipped, setup_note, setup_state
from .journal import EVENT_KINDS
from .memory import KINDS, RECALL_SCOPES, SCOPES, SOURCES, Memory, MemoryInputError
from .paths import data_home, database_path
from .store import Store, StoreError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowitall2", description="KnowItAll2: an always-on memory for coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"knowitall2 {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    commands.add_parser("serve", help="run the MCP server on stdio (started by coding agents)")
    commands.add_parser("serve-once", help=argparse.SUPPRESS)

    from .learning import helpers
    helpers.add_parser(commands)
    headless = commands.add_parser('headless', help='manage both coding agents in a headless container')
    headless.add_argument('action', choices=('init', 'run', 'live', 'ready'))
    headless.add_argument('--interval', type=int, default=60, help='seconds between syncs (5 to 300)')
    prompt = commands.add_parser("note-prompt", help="for hosts without prompt hooks: note a user's turn for upkeep")
    prompt.add_argument("agent", choices=("claude-code", "codex"))

    serve_http = commands.add_parser(
        "serve-http", help="run a KnowItAll2 server that agents on several computers share (usually in Docker)",
    )
    serve_http.add_argument("--host", default=os.environ.get("KNOWITALL2_SERVER_HOST", "127.0.0.1"),
                            help="the address to listen on (default 127.0.0.1; 0.0.0.0 in the container)")
    serve_http.add_argument("--port", type=int, default=int(os.environ.get("KNOWITALL2_SERVER_PORT", "4191")))
    join_code = commands.add_parser("server-join-code", help=argparse.SUPPRESS)
    join_code.add_argument("name")
    syncing = commands.add_parser("sync", help="send and fetch shared memories now (when connected to a server)")
    syncing.add_argument("--agent", help="the agent whose key to use (default: any connected agent here)")
    syncing.add_argument("--quiet", action="store_true", help="say nothing unless something went wrong")
    resolving = syncing.add_mutually_exclusive_group()
    resolving.add_argument("--rejections", action="store_true", help="list unresolved rejected changes, without syncing")
    resolving.add_argument("--retry-rejected", metavar="ID", help="retry corrected local content for this rejection")
    resolving.add_argument("--dismiss-rejected", metavar="ID", help="dismiss this rejection and re-fetch the server version")

    remember = commands.add_parser("remember", help="save a memory")
    remember.add_argument("text")
    remember.add_argument("--kind", choices=KINDS, default="fact")
    remember.add_argument("--subject", action="append", default=[], dest="subjects", help="repeatable")
    remember.add_argument("--tag", action="append", default=[], dest="tags", help="repeatable")
    remember.add_argument("--scope", choices=SCOPES)
    remember.add_argument("--source", choices=SOURCES, default="inferred",
                          help="user only for the user's own words (default inferred; agents run this command too)")
    remember.add_argument("--replaces", metavar="ID")
    remember.add_argument("--wrong", metavar="WORDS",
                          help="with --replaces: the exact words of that memory that are wrong; they may change, "
                               "the rest must stay")
    remember.add_argument("--project-path")

    recall = commands.add_parser("recall", help="search memories by keywords")
    recall.add_argument("query")
    recall.add_argument("--limit", type=int)
    recall.add_argument("--scope", choices=RECALL_SCOPES, default="all")
    recall.add_argument("--project-path")

    forget = commands.add_parser("forget", help="retire a memory by id")
    forget.add_argument("id")
    forget.add_argument("--reason")

    move = commands.add_parser("move", help="file project memories under another project (one KnowItAll2 knows)")
    move.add_argument("ids", nargs="+", metavar="id")
    move.add_argument("--project", required=True, help="the project's name, as the app shows it")
    move.add_argument("--system", help="also file them under this system in the catalog (its name)")

    rejoin = commands.add_parser(
        "rejoin", help="file what was saved before a repository had a remote under its project (done on its own "
                       "when an agent works there)",
    )
    rejoin.add_argument("--dry-run", action="store_true", help="only show what would be filed")

    restore = commands.add_parser("restore", help="bring back a retired or replaced memory")
    restore.add_argument("id")
    restore.add_argument("--by-user", action="store_true",
                         help="the user asked for it themselves: the memory becomes their own statement "
                              "(agents leave this out; the memory then keeps the verification it had)")
    history = commands.add_parser("history", help="show recently retired or replaced memories")
    history.add_argument("--limit", type=int, default=20)

    from .conversation_command import add_parser as add_conversations

    add_conversations(commands)

    pickup = commands.add_parser("pickup", help="find another chat's unfinished work and its log")
    pickup.add_argument("words", nargs="*", help="what the work was about; without, the newest chats first")
    pickup.add_argument("--chat", default="", help="the id of the chat to open, from the list")
    pickup.add_argument("--agent", choices=("claude-code", "codex"), default="")
    pickup.add_argument("--days", type=int, default=14)
    pickup.add_argument("--project-path", type=Path, default=None)

    importing = commands.add_parser("import", help="import memories from a JSON Lines file (docs/import-format.md)")
    importing.add_argument("file", type=Path)
    importing.add_argument("--dry-run", action="store_true", help="report what would happen; save nothing")
    importing.add_argument("--verbose", action="store_true", help="list every line's outcome")
    importing.add_argument("--label", default="import", help="where the memories came from, shown in provenance")

    brief = commands.add_parser("brief", help="show the session-start briefing")
    brief.add_argument("--project-path")

    commands.add_parser("stats", help="show memory counts and where data is stored")

    helped = commands.add_parser("did-it-help", help="show what reading samples of real chats found")
    helped_actions = helped.add_subparsers(dest="did_it_help_command", metavar="action")
    adding = helped_actions.add_parser("add", help="keep a sample's results file, which the app then shows")
    adding.add_argument("file", type=Path)
    adding.add_argument("--replace", action="store_true", help="replace other results kept under the same id")

    activity = commands.add_parser("activity", help="show what KnowItAll2 did recently, newest first")
    activity.add_argument("--limit", type=int, default=30)
    activity.add_argument("--kind", action="append", default=[], dest="kinds", choices=EVENT_KINDS,
                          help="repeatable; for example learning, candidate, recall")
    activity.add_argument("--run", help="only the entries of one learning run, such as r-1a2b3c4d")
    activity.add_argument("--problems", action="store_true", help="show recorded problems instead")

    commands.add_parser("questions", help="show KnowItAll2's open questions for you")
    answer = commands.add_parser("answer", help="answer one of KnowItAll2's questions")
    answer.add_argument("id", help="the question id, for example q-1a2b3c4d")
    answer.add_argument("choice", help="the key of the option you choose")

    user_home_help = "use this folder instead of the user's home (for testing)"
    setup = commands.add_parser("setup", help="set up KnowItAll2 for one agent or all detected agents")
    setup.add_argument("agent", choices=(*AGENT_NAMES, "all"), nargs="?")
    setup.add_argument("--skip", choices=AGENT_NAMES, action="append", default=[],
                       help="skip this agent on this profile (repeatable, with or without all)")
    setup.add_argument("--user-home", type=Path, help=user_home_help)
    setup.add_argument("--no-app-shortcut", action="store_true", help="do not add the KnowItAll2 app shortcut")
    _add_server_options(setup, required_code=False)
    uninstall = commands.add_parser("uninstall", help="remove KnowItAll2 from a coding agent (memories are kept)")
    uninstall.add_argument("agent", choices=AGENT_NAMES)
    uninstall.add_argument("--user-home", type=Path, help=user_home_help)
    server = commands.add_parser(
        "server", help="this computer's connection to a KnowItAll2 server: status, connect, disconnect",
    )
    server_actions = server.add_subparsers(dest="server_action", required=True, metavar="action")
    server_actions.add_parser("status", help="show the connection and whether the server answers")
    connecting = server_actions.add_parser("connect", help="connect an agent already set up here to a server")
    connecting.add_argument("agent", choices=AGENT_NAMES)
    _add_server_options(connecting, required_code=True)
    server_actions.add_parser("disconnect", help="keep memory on this computer only again (its copy stays)")
    doctor = commands.add_parser("doctor", help="check the installation and each agent's registration")
    doctor.add_argument("--agent", choices=AGENT_NAMES, action="append", dest="agents")
    doctor.add_argument("--user-home", type=Path, help=user_home_help)

    learn = commands.add_parser("learn", help="learn memories from finished Claude Code and Codex sessions")
    mode = learn.add_mutually_exclusive_group()
    mode.add_argument(
        "--start-from-now", choices=AGENT_NAMES, metavar="AGENT",
        help="treat an agent's existing sessions as already read, so only new activity is learned",
    )
    mode.add_argument("--dry-run", action="store_true", help="show what would be learned; no model calls, nothing saved")
    mode.add_argument("--show", metavar="SESSION", help="print the redacted dossier(s) for a session id or prefix")
    mode.add_argument("--enable", action="store_true", help="turn learning on (the user's consent)")
    mode.add_argument("--disable", action="store_true", help="turn learning off")
    mode.add_argument("--status", action="store_true", help="show learning settings and progress")
    mode.add_argument("--waiting-chats", choices=("catch-up", "wait"),
                      help="while Claude Code or Codex is out of usage: let the other one learn its waiting chats until "
                           "it is back, or let them wait (the default)")
    mode.add_argument("--recovery-plan", type=Path, metavar="FILE", help="write a read-only historical recovery manifest")
    mode.add_argument("--recover", type=Path, metavar="FILE", help="queue ranges from a reviewed recovery manifest")
    mode.add_argument("--history-plan", type=Path, metavar="FILE", help="prepare a sealed alias-history repair plan")
    mode.add_argument("--repair-history", type=Path, metavar="FILE", help="execute a sealed bounded history repair")
    learn.add_argument("--session", help="exact logical session ID for --history-plan")
    learn.add_argument("--alias-conflicts", action="store_true",
                       help="with --history-plan: review conflicting quick checkpoints against the same transcript")
    learn.add_argument("--transcript", type=Path, metavar="FILE",
                       help="with --history-plan --alias-conflicts: select one absolute physical transcript")
    learn.add_argument("--replay-run", action="append", help="saved alias-replay run to audit; repeatable")
    learn.add_argument("--allow-whole-session", action="store_true",
                       help="with --recover: explicitly approve conservative whole-session rereviews")
    mode.add_argument("--requests", action="store_true",
                      help="learn only the sessions agents asked to learn now (the agent hooks use this)")
    mode.add_argument(
        "--catch-up", nargs="?", const="", metavar="FOLDER",
        help="learn from past sessions in FOLDER that were skipped as already covered; without FOLDER, list them",
    )
    mode.add_argument(
        "--documents", nargs="?", const="", metavar="PROJECT",
        help="learn from what projects keep in writing (state files, summaries, handoffs, agents' notes); "
             "PROJECT is a name or folder, or every project without one",
    )
    learn.add_argument("--since", metavar="YYYY-MM-DD", help="with --catch-up: only sessions active since this date")
    learn.add_argument("--ignore-daily-limit", action="store_true",
                       help="for this one run, learn waiting sessions without the daily limit (the user's choice)")
    learn.add_argument("--retry-backend", action="store_true",
                       help="explicitly probe a paused backend once; a new rejection reinstates its pause")
    learn.add_argument("--estimate", action="store_true",
                       help="with --catch-up FOLDER or --documents: only show how many model calls it would take")
    learn.add_argument("--max-calls", type=int, metavar="N",
                       help="with --catch-up FOLDER: the newest sessions only, up to about N model calls; "
                            "with --documents: at most N calls per project")
    learn.add_argument(
        "--backend", choices=("claude-cli", "codex-cli"),
        help="with --enable: the engine that runs learning calls (default: the current one if installed, "
             "else whichever is installed)",
    )
    learn.add_argument("--model", help="model used for extraction (default: sonnet for Claude Code; Codex's everyday model)")
    learn.add_argument("--route-by-source", choices=("on", "off"),
                       help="learn each chat on the engine that did the work (default: on); its chats wait while it "
                            "is paused")
    learn.add_argument("--codex-model", help="the Codex model that learns Codex chats (default: gpt-6.1-sol)")
    learn.add_argument("--codex-effort", choices=("low", "medium", "high"), help="its reasoning effort")

    maintain = commands.add_parser(
        "maintain", help="review existing memories for duplicates and outdated facts (also runs after learning)",
    )
    maintain.add_argument("--dry-run", action="store_true", help="show the groups and which would be reviewed")
    maintain.add_argument("--model", help="model used for the review (default: the learning model)")
    maintain.add_argument("--backend", choices=("claude-cli", "codex-cli"),
                          help="engine for this maintenance run when selecting it explicitly")
    maintenance_budget = maintain.add_mutually_exclusive_group()
    maintenance_budget.add_argument("--within-daily-limit", action="store_true",
                                    help="use the same rolling allowance as background maintenance")
    maintenance_budget.add_argument("--reserve", action="store_true",
                                    help="use the designated computer's configured catch-up reserve for ready reviews")
    maintain.add_argument("--max-calls", type=int, metavar="CALLS",
                          help="at most CALLS model calls, one for each group reviewed (default: 10, as a run)")

    cataloguing = commands.add_parser(
        "catalog", help="file memories under systems and review questions (also runs after learning)",
    )
    cataloguing.add_argument("--dry-run", action="store_true", help="show what would be done; no model calls")
    cataloguing.add_argument(
        "--commands", type=int, nargs="?", const=40, metavar="CALLS",
        help="note which command each lesson is about, so an agent sees it when that command fails; "
             "at most CALLS model calls (default 40), each for 50 memories",
    )
    cataloguing.add_argument(
        "--rules", type=int, nargs="?", const=20, metavar="CALLS",
        help="write a tool rule for each quirk lessons from several chats share, so an agent gets it after the "
             "commands it is about; at most CALLS model calls (default 20), each for six groups of lessons",
    )
    cataloguing.add_argument(
        "--inventory", type=int, nargs="?", const=10, metavar="CALLS",
        help="fill the Inventory's asset records for systems whose memories changed; at most CALLS model calls "
             "(default 10), one for each record",
    )
    cataloguing.add_argument(
        "--projects", type=int, nargs="?", const=5, metavar="CALLS",
        help="fill the project records (facts about each project's code, where it runs, decisions and rules) for "
             "projects whose memories changed; at most CALLS model calls (default 5), one for each project",
    )

    finding = commands.add_parser(
        "find-out", help="have an agent look up a system's missing parts in its project folder now (read-only)",
    )
    finding.add_argument("system", help="the system's id, such as sys-1a2b3c4d5e6f")

    from .sources.command import add_parser as add_source_parser

    add_source_parser(commands)

    app = commands.add_parser("app", help="open the KnowItAll2 app in a browser tab (it keeps running in the background)")
    app.add_argument("--no-window", action="store_true", help="only print the address to open in a browser")
    app.add_argument("--background", action="store_true", help="start the app's server without opening a tab")
    app.add_argument("--port", type=int, default=None, help="another local port (default: 4190)")
    shortcut = app.add_mutually_exclusive_group()
    shortcut.add_argument("--shortcut", action="store_true",
                          help="add a KnowItAll2 shortcut to the Start menu (Windows) or applications menu (Linux)")
    shortcut.add_argument("--remove-shortcut", action="store_true", help="remove the shortcut again")
    app.add_argument("--desktop", action="store_true", help="with --shortcut on Windows: also put one on the desktop")

    update = commands.add_parser(
        "update", help="download the latest KnowItAll2 and refresh every agent's setup",
        description="Download the latest KnowItAll2, refresh every agent's setup, and check that it works. "
                    "It starts at once, without asking.",
    )
    update.add_argument("--finish", action="store_true", help=argparse.SUPPRESS)
    update.add_argument("--previous", default=__version__, help=argparse.SUPPRESS)
    update.add_argument("--unchanged", action="store_true", help=argparse.SUPPRESS)
    update.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    update.add_argument("--why", default="automatic", help=argparse.SUPPRESS)

    known = commands.add_parser(
        "known", help="write what KnowItAll2 knows as files in each project (knowitall2-known/) now",
    )
    switch = known.add_mutually_exclusive_group()
    switch.add_argument("--off", action="store_true", help="take the files out of every project and keep them out")
    switch.add_argument("--on", action="store_true", help="write the files again after --off")
    known.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    known.add_argument("--project", type=Path, metavar="FOLDER", help="apply --off/--on only to this project")
    known.add_argument("--list", action="store_true", help="list exported folders and project export controls")

    commands.add_parser("version", help="print the version")
    return parser


def _add_server_options(parser: argparse.ArgumentParser, *, required_code: bool) -> None:
    parser.add_argument("--server", metavar="ADDRESS",
                        help="the KnowItAll2 server's address, such as https://kia.example.lan (needed for the "
                             "first agent on this computer)")
    parser.add_argument("--join-code", metavar="CODE", required=required_code,
                        help="this agent's one-time code from the server's page (Add an agent)")
    existing = parser.add_mutually_exclusive_group()
    existing.add_argument("--send-memories", action="store_true",
                          help="add this computer's memories to the server's shared memory")
    existing.add_argument("--replace-memories", action="store_true",
                          help="set this computer's memories aside (a backup is kept) and use only the server's")


def main(argv: Sequence[str] | None = None) -> int:
    # Printed text can hold any character; where the console code page lacks one, escape it instead of failing.
    # A pipe or file (an agent reading the output) gets UTF-8: on Windows it would get the ANSI code page, which
    # has no "山" and writes "é" as a byte UTF-8 readers cannot read. PYTHONIOENCODING, when set, still decides.
    utf8 = not os.environ.get("PYTHONIOENCODING")
    for stream in (sys.stdout, sys.stderr):
        try:
            if utf8 and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
            else:
                stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass
    arguments = build_parser().parse_args(argv)
    if arguments.command == "helpers":
        from .learning import helpers
        return helpers.main(arguments)
    if arguments.command == "note-prompt":
        from .learning.engines import note_prompt
        from .learning.state import load_settings

        if load_settings().enabled:
            try:
                note_prompt(arguments.agent)
            except OSError:
                print("Could not record the prompt time.", file=sys.stderr)
                return 1
        return 0
    if arguments.command == 'headless':
        from .headless import main as headless_main

        return headless_main(arguments.action, arguments.interval)
    if arguments.command == "version":
        print(f"knowitall2 {__version__}")
        return 0
    if arguments.command == "serve":
        from .front import main as serve

        return serve()
    if arguments.command == "serve-once":
        from .mcp_server import run_once

        return run_once()
    if arguments.command == "serve-http":
        from .server.web import run as serve_http

        return serve_http(arguments.host, arguments.port)
    if arguments.command == "server-join-code":
        return _server_join_code(arguments.name)
    if arguments.command in _MEMORY_WORK:
        try:
            return _run_memory_work(arguments)
        finally:
            # This work runs on its own, mostly in a detached process after the hook that started it has
            # checked the knowledge files: so it rewrites them itself when it changed memories.
            from .known import nudge as refresh_known_files

            refresh_known_files()
    if arguments.command == "known":
        from .known import run_command as run_known

        return run_known(arguments)
    if arguments.command in {"setup", "uninstall", "doctor"}:
        return _run_agent_command(arguments)
    if arguments.command == "server":
        return _run_server_command(arguments)
    if arguments.command == "app":
        return _run_app(arguments)
    if arguments.command == "did-it-help":
        return _did_it_help(arguments)
    if arguments.command == "conversations":
        from .conversation_command import run as run_conversations

        return run_conversations(arguments)
    if arguments.command == "pickup":
        from .pickup import run as run_pickup

        return run_pickup(arguments)
    if arguments.command == "source":
        from .sources.command import run as run_source

        return run_source(arguments)
    if arguments.command == "update":
        from . import update

        if arguments.finish:
            return update.finish(previous=arguments.previous, unchanged=arguments.unchanged)
        if arguments.background:
            from .update_check import run_background

            return run_background(arguments.why)
        return update.run()
    try:
        store = Store.open(database_path())
    except StoreError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    try:
        agent = f"import:{arguments.label}"[:40] if arguments.command == "import" else "cli"
        print(_run(Memory(store, agent=agent), store, arguments))
        from .connected import nudge
        from .known import nudge as refresh_known_files

        nudge("cli", store=store, pull=False)
        refresh_known_files()
        return 0
    except MemoryInputError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    except (StoreError, sqlite3.Error) as exc:
        print(f"knowitall2: the memory store failed: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


# Commands that change memories without a tool call or a hook around them: syncing, learning, upkeep.
_MEMORY_WORK = frozenset({"sync", "learn", "maintain", "catalog", "find-out"})


def _run_memory_work(arguments: argparse.Namespace) -> int:
    if arguments.command == "sync":
        from .connected import run_command as run_sync

        return run_sync(arguments)
    if arguments.command == "learn":
        from .learning.command import run_learn

        return run_learn(arguments)
    if arguments.command == "maintain":
        from .learning.command import run_maintain

        return run_maintain(arguments)
    if arguments.command == "catalog":
        from .learning.command import run_catalog_command

        return run_catalog_command(arguments)
    from .learning import finder

    result = finder.run(arguments.system)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("status") == "done" else 1


def _server_join_code(name: str) -> int:
    """Make a join code on this server's database (until the admin page can make them)."""

    from .server import accounts, open_store

    try:
        store = open_store(database_path())
    except StoreError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    try:
        found = accounts.new_join_code(store, name, now=journal.utc_now())
    except accounts.AccountError as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    print(f"Join code for {found['name']}: {found['code']} (works once, until {found['expires_at']})")
    return 0


def _run(memory: Memory, store: Store, arguments: argparse.Namespace) -> str:
    if arguments.command == "remember":
        return memory.remember(
            arguments.text,
            kind=arguments.kind,
            subjects=arguments.subjects,
            tags=arguments.tags,
            scope=arguments.scope,
            source=arguments.source,
            replaces=arguments.replaces,
            wrong=arguments.wrong,
            project_path=arguments.project_path,
        ).describe()
    if arguments.command == "recall":
        return memory.recall(
            arguments.query, limit=arguments.limit, scope=arguments.scope, project_path=arguments.project_path,
        )
    if arguments.command == "forget":
        return memory.forget(arguments.id, reason=arguments.reason)
    if arguments.command == "restore":
        return memory.restore(arguments.id, by_user=arguments.by_user)
    if arguments.command == "move":
        return _move(memory, store, arguments)
    if arguments.command == "rejoin":
        return memory.rejoin_everywhere(dry_run=arguments.dry_run)
    if arguments.command == "import":
        from .importer import import_file

        report = import_file(memory, arguments.file, dry_run=arguments.dry_run)
        return report.describe(dry_run=arguments.dry_run, verbose=arguments.verbose or arguments.dry_run)
    if arguments.command == "history":
        if not 1 <= arguments.limit <= 200:
            raise MemoryInputError("--limit must be between 1 and 200.")
        return memory.history(limit=arguments.limit)
    if arguments.command == "brief":
        return memory.briefing(project_path=arguments.project_path)
    if arguments.command == "questions":
        return review.list_questions(memory, how_to_answer="Answer with: knowitall2 answer <id> <choice>")
    if arguments.command == "answer":
        return review.answer(memory, arguments.id, arguments.choice)
    if arguments.command == "activity":
        return _format_activity(store, arguments)
    return _format_stats(store)


def _move(memory: Memory, store: Store, arguments: argparse.Namespace) -> str:
    from .catalog import find_system

    found = store.project_named(arguments.project)
    project = memory.stored_project(found["id"]) if found else None
    if project is None:
        raise MemoryInputError(f"There is no single project named {arguments.project!r}; the app lists them by name.")
    system_id = None
    if arguments.system:
        system = find_system(store.systems_list(), arguments.system)
        if system is None:
            raise MemoryInputError(f"There is no system named {arguments.system!r}.")
        system_id = system["id"]
    lines = []
    for record_id in arguments.ids:
        try:
            lines.append(memory.move(record_id, project, system_id=system_id))
        except MemoryInputError as exc:
            lines.append(f"Not moved: {exc}")
    return "\n".join(lines)


def _format_activity(store: Store, arguments: argparse.Namespace) -> str:
    if not 1 <= arguments.limit <= 500:
        raise MemoryInputError("--limit must be between 1 and 500.")
    if arguments.problems:
        problems = journal.read_problems(limit=arguments.limit)
        if not problems:
            return "No problems have been recorded."
        lines = ["Recorded problems, newest first:"]
        lines.extend(f"{_local_time(item['at'])}  {item.get('source', '?')}: {item.get('message', '')}" for item in problems)
        return "\n".join(lines)
    events = store.events(kinds=arguments.kinds, exclude_kinds=journal.DIAGNOSTIC_KINDS, run_id=arguments.run,
                          limit=arguments.limit)
    if not events:
        return "Nothing has been recorded yet." if not (arguments.kinds or arguments.run) else "No matching activity."
    lines = ["Activity, newest first:"]
    for event in events:
        who = f"  {event['agent']}" if event["agent"] else ""
        run = f"  [{event['run_id']}]" if event["run_id"] and event["kind"] == "learning" else ""
        outcome = f" ({event['outcome']})" if event["outcome"] else ""
        lines.append(f"{_local_time(event['at'])}  {event['kind']}{outcome}{who}{run}: {event['summary']}")
        reason = event["details"].get("reason") if event["kind"] == "candidate" else None
        if reason:
            lines.append(f"    why: {reason}")
    return "\n".join(lines)


def _local_time(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _run_app(arguments: argparse.Namespace) -> int:
    if arguments.shortcut or arguments.remove_shortcut:
        from .app import shortcut

        try:
            changes = shortcut.create(desktop=arguments.desktop) if arguments.shortcut else shortcut.remove()
        except (shortcut.ShortcutError, OSError, subprocess.SubprocessError) as exc:
            print(f"knowitall2: {exc}", file=sys.stderr)
            return 1
        print("\n".join(f"- {change}" for change in changes) or "- there was no shortcut to remove")
        return 0
    from .app import run

    return run(show_window=not arguments.no_window, port=arguments.port, background=arguments.background)


def _run_agent_command(arguments: argparse.Namespace) -> int:
    if arguments.command == "doctor":
        from .doctor import run_checks

        checks = run_checks(agents=arguments.agents, user_home=arguments.user_home)
        print(describe_checks(checks))
        healthy = all(check.ok for check in checks)
        if healthy:
            print("KnowItAll2 is healthy." + (" Review the NOTE lines above." if any(c.fix for c in checks) else ""))
        else:
            print("KnowItAll2 needs attention. See the fixes above.")
        return 0 if healthy else 1
    if arguments.command == "setup" and (arguments.agent in (None, "all") or arguments.skip):
        return _run_setup_selection(arguments)
    adapter = adapter_for(arguments.agent, user_home=arguments.user_home)
    shared: list[str] = []
    if arguments.command == "setup" and (arguments.join_code or arguments.server):
        if not arguments.join_code:
            print("knowitall2: --server needs this agent's --join-code from the server's page (Add an agent)",
                  file=sys.stderr)
            return 1
        # A join code works once: spend it only when setup can finish afterwards.
        try:
            adapter.preflight(server_launch())
        except (AgentError, OSError) as exc:
            print(f"knowitall2: {exc}", file=sys.stderr)
            return 1
        # Connect first: if the server or the code does not work, nothing is changed.
        ok, shared = _connect_agent(arguments)
        if not ok:
            print("knowitall2: " + "\n".join(shared), file=sys.stderr)
            return 1
    try:
        if arguments.command == "setup":
            changes = adapter.setup(server_launch())
        else:
            changes = adapter.uninstall()
    except (AgentError, OSError) as exc:
        print(f"knowitall2: {exc}", file=sys.stderr)
        return 1
    if arguments.command == "uninstall" and arguments.user_home is None:
        # Testing against another home leaves the data home alone: its server keys, connection, and knowledge files.
        shared = [*_forget_agent_key(arguments.agent), *_remove_knowledge_files_if_last()]
    verb = "setup" if arguments.command == "setup" else "uninstall"
    app_changes = _after_agent_changes(arguments, setting_up=verb == "setup")
    try:
        set_skipped(adapter.name, verb == "uninstall", user_home=arguments.user_home)
    except OSError as exc:
        retry = cli_command("setup", "--skip", adapter.name) if verb == "uninstall" else adapter.setup_command()
        app_changes.append(f"Could not save the setup choice for {adapter.display_name} ({exc}). "
                           f"To retry, run {retry}.")
    lines = [f"KnowItAll2 {verb} for {adapter.display_name}:"]
    if changes or app_changes:
        lines.extend(f"- {change}" for change in [*changes, *app_changes])
    else:
        lines.append("- nothing changed; it is already " + ("set up." if verb == "setup" else "removed."))
    lines.extend(f"- {line}" for line in shared)
    if changes and verb == "setup":
        lines.append(adapter.restart_hint())
    elif changes:
        lines.extend(_after_uninstall(adapter.display_name, arguments.user_home))
    if verb == "setup":
        from .connected import is_connected

        shared_profile = arguments.user_home is None and is_connected()
        for name in AGENT_NAMES:
            if name == adapter.name:
                continue
            other = adapter_for(name, user_home=arguments.user_home)
            state = setup_state(other, user_home=arguments.user_home)
            if note := setup_note(other, state, shared=shared_profile):
                lines.append(f"- {note.name}: {note.detail}." + (f" {note.fix}" if note.fix else ""))
    print("\n".join(lines))
    return 0


def _run_setup_selection(arguments: argparse.Namespace) -> int:
    """Set up the detected local agents, or save an explicit decision to skip some."""
    from .connected import is_connected

    bulk = arguments.agent == "all"
    skip = set(arguments.skip)
    if arguments.agent not in (None, "all") or (not bulk and not skip):
        print("knowitall2: use setup all, setup <agent>, or setup --skip <agent>", file=sys.stderr)
        return 1
    if any((arguments.server, arguments.join_code, arguments.send_memories, arguments.replace_memories)):
        print("knowitall2: use setup <agent> with a separate join code for each server agent", file=sys.stderr)
        return 1
    if bulk and arguments.user_home is None and is_connected():
        print("knowitall2: this profile shares memory with a server. Use setup <agent> --join-code <code> "
              "with a separate code for each agent you want to add.", file=sys.stderr)
        return 1

    adapters = {name: adapter_for(name, user_home=arguments.user_home) for name in AGENT_NAMES}
    states = {name: setup_state(adapter, user_home=arguments.user_home) for name, adapter in adapters.items()}
    for name, state in states.items():
        if name in skip and state == SetupState.CONFIGURED:
            print(f"knowitall2: {adapters[name].display_name} already uses KnowItAll2. "
                  f"Use uninstall {name} to remove and skip it.", file=sys.stderr)
            return 1
    selected = [adapter for name, adapter in adapters.items()
                if bulk and name not in skip and states[name] in (SetupState.PENDING, SetupState.CONFIGURED)]
    launch = server_launch()
    for adapter in selected:
        try:
            adapter.preflight(launch)
        except (AgentError, OSError) as exc:
            print(f"knowitall2: {adapter.display_name}: {exc}", file=sys.stderr)
            print(f"Run setup all --skip {adapter.name} to continue without it, or set up one agent by name.",
                  file=sys.stderr)
            return 1

    lines: list[str] = []
    for name, adapter in adapters.items():
        if name in skip:
            try:
                set_skipped(name, True, user_home=arguments.user_home)
            except OSError as exc:
                print(f"knowitall2: could not save the skip for {adapter.display_name}: {exc}", file=sys.stderr)
                return 1
        if name in skip or states[name] == SetupState.SKIPPED:
            lines.append(f"- {adapter.display_name}: setup skipped by choice.")
    completed = 0
    failure = None
    for adapter in selected:
        try:
            changes = adapter.setup(launch)
        except (AgentError, OSError) as exc:
            failure = f"knowitall2: {adapter.display_name}: {exc}. Run setup all again after correcting this."
            break
        completed += 1
        if changes:
            lines.append(f"KnowItAll2 setup for {adapter.display_name}:")
            lines.extend(f"- {change}" for change in changes)
            lines.append(adapter.restart_hint())
        else:
            lines.append(f"- {adapter.display_name}: already set up.")
    if completed:
        lines.extend(f"- {change}" for change in _after_agent_changes(arguments, setting_up=True))
    if lines:
        print("\n".join(lines))
    if failure:
        print(failure, file=sys.stderr)
        return 1
    if not lines:
        print("knowitall2: no supported agents found. Open Codex or Claude Code once and run setup again.",
              file=sys.stderr)
        return 1
    return 0


def _after_agent_changes(arguments: argparse.Namespace, *, setting_up: bool) -> list[str]:
    # The app and the wakeup belong to the real installation, outside any alternate test home.
    if arguments.user_home is not None:
        return []
    app_changes = []
    if setting_up:
        _write_update_script()
        if not arguments.no_app_shortcut:
            app_changes.extend(_install_app_shortcut())
    from .learning.wakeup import reconcile

    if wakeup := reconcile():
        app_changes.append(wakeup)
    return app_changes


def _after_uninstall(display_name: str, user_home: Path | None) -> list[str]:
    """What to do after an uninstall. The data home holds the memories, the hook launchers and the clone agents
    run, so deleting it is offered only when no agent here is still set up with KnowItAll2."""

    from .agents.base import cli_command, was_set_up

    # Testing against another home: that home's agents, and this computer's own, which use the same data home.
    homes = [None] if user_home is None else [user_home, None]
    users: list[str] = []
    for name in AGENT_NAMES:
        adapters = [adapter_for(name, user_home=home) for home in homes]
        if any(was_set_up(adapter) for adapter in adapters):
            users.append(adapters[0].display_name)
    lines = [f"Close and reopen {display_name}: chats open now keep using KnowItAll2 until then."]
    app = cli_command("app", "--remove-shortcut")
    if users:
        verb = "uses" if len(users) == 1 else "use"
        lines.append(f"Your memories were kept in {data_home()}; {' and '.join(users)} still {verb} it, so keep "
                     "that folder.")
        if user_home is None:
            lines.append(f"The KnowItAll2 app stays for your other agents; remove it with: {app}")
        return lines
    if user_home is None:
        lines.append(f"The KnowItAll2 app is still installed; remove it with: {app}")
    lines.append(f"Your memories were kept in {data_home()}; delete that folder to remove them.")
    return lines


def _connect_agent(arguments: argparse.Namespace) -> tuple[bool, list[str]]:
    """Connect one agent to a server with its join code: (worked, what to tell the user)."""

    from . import connected

    try:
        store = Store.open(database_path())
    except StoreError as exc:
        return False, [str(exc)]
    try:
        existing = connected.load()
        if existing is None and not arguments.server:
            return False, ["give the server's address with --server, such as --server https://kia.example.lan"]
        address = arguments.server or existing.address
        first = existing is None
        if first:
            count = connected.local_memories(store)
            if count and not (arguments.send_memories or arguments.replace_memories):
                return False, [
                    f"this computer already has {count} memories. Ask the user which they want, then run the same "
                    "command again with one of:",
                    "  --send-memories     add them to the server's shared memory (the server keeps one copy of "
                    "anything it already has)",
                    "  --replace-memories  set them aside, with a backup, and use only the server's memory",
                ]
        try:
            report = connected.connect(store, address, arguments.agent, arguments.join_code,
                                       upload=arguments.send_memories, replace=arguments.replace_memories)
        except connected.ConnectError as exc:
            return False, [str(exc)]
    finally:
        store.close()
    address = connected.load().address
    name = (report.get("connection") or {}).get("name") or arguments.agent
    lines = [f"connected {arguments.agent} to the KnowItAll2 server at {address} as \"{name}\""]
    if first:
        if report.get("uploaded"):
            lines.append(f"sent this computer's memory to the server ({report['uploaded']} items)")
        if report.get("refused"):
            lines.append(f"the server refused {report['refused']} items of this computer's memory; the reasons are in: "
                         "knowitall2 activity --problems")
        if report.get("backup"):
            lines.append(f"set this computer's memories aside; the backup is {report['backup']}")
        lines.append(f"received {report.get('received', 0)} items of the shared memory; this computer now keeps "
                     "a copy and syncs it in the background")
        if report.get("problem"):
            lines.append(f"the first sync did not finish ({report['problem']}); it carries on in the background")
    warning = connected.plain_http_warning(address)
    if warning:
        lines.append(f"note: {warning}")
    return True, lines


def _forget_agent_key(agent: str) -> list[str]:
    from . import connected

    if not connected.is_connected():
        return []
    store = Store.open(database_path())
    try:
        if connected.remove_agent(store, agent):
            return ["it was the last agent here with a key for the KnowItAll2 server, so this computer keeps its "
                    "memory here only again (its copy stays); remove its entries on the server's page"]
    finally:
        store.close()
    return [f"removed {agent}'s key for the KnowItAll2 server; remove its entry on the server's page"]


def _remove_knowledge_files_if_last() -> list[str]:
    """After uninstalling an agent: when no agent here still has KnowItAll2's instructions, take out the
    knowledge files KnowItAll2 wrote into projects (memories are kept)."""

    from . import known
    from .agents import instructions

    for name in AGENT_NAMES:
        path = getattr(adapter_for(name), "instructions_path", None)
        if path is not None and instructions.state(path) != "missing":
            return []
    try:
        store = Store.open(database_path()) if database_path().is_file() else None
    except StoreError:
        store = None
    try:
        changes = known.remove_all(store._connection if store is not None else None)
    finally:
        if store is not None:
            store.close()
    return [f"no agent here uses KnowItAll2 any more, so its knowledge files were taken out of projects "
            f"({len(changes)} changes)"] if changes else []


def _run_server_command(arguments: argparse.Namespace) -> int:
    from . import connected

    if arguments.server_action == "status":
        healthy, lines = connected.describe_status()
        print("\n".join(lines))
        return 0 if healthy else 1
    if arguments.server_action == "connect":
        ok, lines = _connect_agent(arguments)
        if not ok:
            print("knowitall2: " + "\n".join(lines), file=sys.stderr)
            return 1
        print("\n".join(lines))
        return 0
    if not connected.is_connected():
        print("This computer already keeps its memory here only.")
        return 0
    store = Store.open(database_path())
    try:
        connected.disconnect(store)
    finally:
        store.close()
    print("This computer keeps its memory here only again; its copy of the shared memory stays. "
          "Remove its agents on the server's page.")
    return 0


def _write_update_script() -> None:
    """The script agents run when the user says "update KnowItAll2"."""

    from . import update

    try:
        update.write_launcher()
        update.remember_version()
    except OSError as exc:
        journal.problem("setup", f"could not write the update script: {exc}")


def _install_app_shortcut() -> list[str]:
    from .app import shortcut

    try:
        changes = shortcut.install()
    except Exception as exc:
        # The agent is set up either way; the shortcut can be added later.
        return [f"could not add the KnowItAll2 app shortcut ({exc}); add it with: knowitall2 app --shortcut"]
    try:
        from .app import ensure_running

        if started := ensure_running():
            changes.append(started)
    except Exception as exc:  # it starts at the next sign-in anyway
        changes.append(f"could not start the KnowItAll2 app in the background yet ({exc}); it starts when you "
                       "next sign in")
    return changes


def _ledger_lines(since: datetime) -> list[str]:
    """Model calls in the call ledger since ``since``, by what they were for (the kinds overlap: a call can be
    launched and failed)."""

    from .learning import ledger

    rows = ledger.summary(since)
    if not rows:
        return []
    kinds = ("launched", "ok", "failed", "blocked", "uncertain", "deferred", "legacy",
             "charged", "exempt", "charge missing", "charge unknown", "incomplete")
    total = {kind: sum(row.get(kind, 0) for row in rows.values()) for kind in kinds}
    lines = ["Model calls, last 7 days (call ledger): "
             + ", ".join(f"{kind} {total[kind]}" for kind in kinds if total[kind] or kind in kinds[:6])]
    for purpose, row in sorted(rows.items(), key=lambda item: -sum(item[1].values())):
        lines.append(f"  {purpose}: " + ", ".join(f"{kind} {row[kind]}" for kind in kinds if row.get(kind)))
    return lines


def _did_it_help(arguments: argparse.Namespace) -> int:
    if arguments.did_it_help_command == "add":
        try:
            sample = samples.add(arguments.file, replace=arguments.replace)
        except (samples.SampleError, OSError) as exc:
            print(f"Not kept: {arguments.file.name}: {exc}", file=sys.stderr)
            return 1
        print(f"Kept {sample['id']}: {sample['from']} to {sample['to']}. The app's \"Did it help?\" page shows it.")
        return 0
    print("\n".join(samples.lines(*samples.load())))
    return 0


def _format_stats(store: Store) -> str:
    from .learning.maintenance import REASON_PREFIX
    from .learning.state import CALL_HISTORY_DAYS, LearnerState

    stats = store.stats()
    now = datetime.now(timezone.utc)
    month_ago = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    usage = store.usage_summary(since=month_ago)
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(stats["by_kind"].items())) or "none"
    sources = ", ".join(f"{name} {count}" for name, count in sorted(usage["sources"].items())) or "none"
    recalls = usage["operations"].get("recall", {"count": 0, "with_results": 0})
    briefings = usage["operations"].get("briefing", {"count": 0, "with_results": 0})
    rate = f" ({recalls['with_results'] * 100 // recalls['count']}%)" if recalls["count"] else ""
    learner = LearnerState()
    lines = [
        f"knowitall2 {__version__}",
        f"Data: {database_path()}",
        f"Memories: {stats['active']} active ({stats['superseded']} superseded, {stats['retired']} retired)",
        f"By kind: {kinds}",
        f"By source: {sources}",
        f"Projects seen: {stats['projects']}",
        f"Open questions for you: {len(review.for_user(store))}",
        "Usefulness, last 30 days:",
        f"  recalls: {recalls['count']}, found something: {recalls['with_results']}{rate}",
        f"  briefings: {briefings['count']}",
        f"  never returned yet: {usage['never_used']} of {stats['active']} memories",
    ]
    for item in usage["top"]:
        lines.append(f"  used {item['count']}x: [{item['id']}] {' '.join(item['text'].split())[:90]}")
    times = store.answer_times(since=(now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    for kind, name in (("recall", "searches"), ("briefing", "briefings")):
        if speed := samples.speed(times.get(kind) or []):
            lines.append(f"Speed of {name}, last 7 days: half within {speed['half'] / 1000:.1f} s, "
                         f"nine in ten within {speed['nine_in_ten'] / 1000:.1f} s, "
                         f"slowest {speed['slowest'] / 1000:.1f} s ({speed['timed']} timed)")
    # The learner keeps its budget entries for CALL_HISTORY_DAYS (7): "30 days" here counted only 7.
    lines.append(
        f"Learner: {learner.calls_since(now - timedelta(days=1))} calls charged in the last 24 hours, "
        f"{learner.calls_since(now - timedelta(days=CALL_HISTORY_DAYS))} in the last {CALL_HISTORY_DAYS} days"
    )
    lines.extend(_ledger_lines(now - timedelta(days=7)))
    last_review = store.last_maintenance()
    lines.append(
        f"Maintenance: {store.count_changed_by(REASON_PREFIX, since=month_ago)} memories merged or retired "
        f"in the last 30 days; last review {last_review[:16].replace('T', ' ') + ' UTC' if last_review else 'never'}"
    )
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    problems = len(journal.read_problems(since=week_ago))
    lines.append(
        f"Problems in the last 7 days: {problems}" + (" (see: knowitall2 activity --problems)" if problems else "")
    )
    return "\n".join(lines)
