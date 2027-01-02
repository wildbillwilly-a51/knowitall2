"""The ``knowitall2 learn`` and ``knowitall2 maintain`` commands."""

from __future__ import annotations

import argparse
from collections import Counter
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import commands as shell_commands
from .. import journal
from ..sync import capture_turn_writes, forget_turn_writes, stop_capture, turn_outcome
from ..connected import is_connected, maintenance_turn, renew_maintenance_turn, share_quietly
from ..memory import Memory
from ..paths import database_path
from ..store import Store, StoreError, maintenance_pressure
from . import cover, health, ledger, moments
from .dossier import build_dossiers
from .extractor import (
    ClaudeCliExtractor,
    CodexCliExtractor,
    ExtractionError,
    codex_default_model,
    codex_listed_models,
    find_claude_cli,
    find_codex_cli,
)
from .cataloguer import CATALOG_AGENT, CatalogReport, due_attached_filing, run_catalog
from .command_tags import BATCH as COMMAND_BATCH, TagReport, tag_commands
from .command_tags import waiting as command_waiting
from .assets import AssetReport, fill_records
from .assets import due as assets_due
from .tool_rules import GROUPS_PER_CALL as RULE_GROUPS, RuleReport, write_rules
from .tool_rules import RULES_AGENT, retire_orphans
from .tool_rules import waiting as rules_waiting
from .cataloguer import plan as catalog_plan
from .learner import LEARNER_AGENT, SET_ASIDE_DAYS, SETTLED, SETTLED_EVENT_INDEX, LearnReport, learn
from .maintenance import (
    MAINTENANCE_AGENT, EngineReviewer, MaintenanceReport, credit_final_pass_comparisons, maintain, pressure_issues,
    retire_old_status,
)
from .settle import confirm_stale
from .state import (
    CLAUDE_MODEL, FORMER_CLAUDE_MODELS, FORMER_DAILY_LIMITS, MAINTENANCE_RESERVE, OBSERVATION_ONLY, LearnerSettings, LearnerState,
    LockBusy, RunLock, UpdateInProgress,
    day_ago, learner_lock, load_settings, maintenance_reserve_left, save_settings, source_held, step_aside_for_update,
    upkeep_allowance,
)
from .transcripts import claude_code_logs, codex_logs, is_codex_log, read_session, session_folder, session_logs
from .transcripts import line_boundary as _line_boundary

BACKENDS = ("claude-cli", "codex-cli")
_ENGINE_NAMES = {"claude-cli": "Claude Code", "codex-cli": "Codex"}


def run_learn(arguments: argparse.Namespace) -> int:
    if getattr(arguments, "transcript", None) is not None and not (
            getattr(arguments, "history_plan", None) and getattr(arguments, "alias_conflicts", False)):
        print("--transcript requires --history-plan and --alias-conflicts.", file=sys.stderr)
        return 1
    if getattr(arguments, "history_plan", None) or getattr(arguments, "repair_history", None):
        from .history import run
        return run(arguments)
    if getattr(arguments, "recovery_plan", None) or getattr(arguments, "recover", None):
        from .recovery import run
        return run(arguments)
    if arguments.enable or arguments.disable or any(getattr(arguments, name, None) is not None
                                                     for name in _ROUTING_OPTIONS):
        change = _set_learning if arguments.enable or arguments.disable else _set_routing
        try:
            return change(load_settings(to_change=True), arguments)
        except OSError as exc:
            print(f"The learning settings could not be changed: {exc}", file=sys.stderr)
            return 1
    if getattr(arguments, "waiting_chats", None):
        return _answer_waiting(arguments.waiting_chats.replace("-", "_"))
    settings = load_settings()
    if arguments.status:
        print(_status(settings))
        return 0
    if arguments.show:
        return _show(arguments.show)
    if arguments.start_from_now:
        return _start_from_now(arguments.start_from_now)
    if arguments.catch_up is not None:
        return _catch_up(arguments)
    if getattr(arguments, "documents", None) is not None:
        return _documents(arguments, settings)
    state = LearnerState()
    if arguments.dry_run:
        report = learn(
            logs=list(dict.fromkeys([*session_logs(), *(Path(entry.get("log_path", path)) for path, entry in state.logs.items()
                                                       if entry.get("recovery_ranges"))])), state=state, settings=settings,
            memory_factory=None, extractor=None, dry_run=True,
        )
        print(report.describe(dry_run=True))
        return 0
    if not getattr(arguments, "requests", False):
        # Conversation history: its own lock and progress, whether or not learning is on or an engine can be used.
        from .. import conversation_settings, conversation_work

        if conversation_settings.active():
            conversation_work.run()
    if not settings.enabled:
        let_provisional_stand()
        print(
            "Learning is off. Review what it would send with `knowitall2 learn --dry-run` and "
            "`knowitall2 learn --show <session>`, then turn it on with `knowitall2 learn --enable`."
        )
        return 0
    extractor = primary_engine(settings, arguments.model)
    if extractor is None:
        message = "neither Claude Code nor Codex was found, so nothing can be learned yet."
        reconcile_questions()
        journal.problem("learning", message)
        _tell_waiting_requests(settings, "neither Claude Code nor Codex was found on this computer")
        print(f"knowitall2: {message}", file=sys.stderr)
        return 1
    extractor.retry_backend_once = bool(getattr(arguments, "retry_backend", False))
    override = bool(getattr(arguments, "ignore_daily_limit", False))
    if override:
        # The user chose to learn what is waiting now: one run without the daily limit. Its calls are charged as
        # "override", not to the background allowance, which they used to fill for the next 24 hours (2026-11-13:
        # background learning stopped for a day after a catch-up).
        settings = work_limits(settings)
    try:
        sweep = not getattr(arguments, "requests", False)
        for _ in range(_REQUEST_ROUNDS):
            with RunLock():
                # Each side takes its own lock, then looks at the other's, so a learner and an update that start
                # together never both go on: the update replaces the code this run would use.
                try:
                    step_aside_for_update()
                except UpdateInProgress:
                    print("KnowItAll2 is putting in a new version; learning starts again after it.")
                    return 0
                try:
                    _learn_once(settings, extractor, sweep=sweep, override=override)
                finally:
                    moments.set_now(None)
            # A request that arrived while the lock was held is learned before stopping.
            if not moments.runnable_requests():
                break
            sweep = False
    except LockBusy:
        print("Another learning run is in progress; it learns waiting requests before it stops.")
        return 0
    except (StoreError, sqlite3.Error, ExtractionError) as exc:
        journal.problem("learning", f"learning stopped: {exc}")
        print(f"knowitall2: learning stopped: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        journal.problem("learning", f"learning failed unexpectedly: {type(exc).__name__}: {exc}")
        raise
    return 0


_REQUEST_ROUNDS = 20
# When several requests name one session, the most telling reason is shown.
_REASON_ORDER = ("asked", "commit", "finished", "session end")


def _learn_once(settings: LearnerSettings, extractor, *, sweep: bool, override: bool = False) -> None:
    """Learn the requested sessions; then, for ``sweep``, finished sessions, maintenance, and the catalog.

    ``override``: the user forced this run past the daily limit; its sweep is charged as "override". Each chat
    learns on its own route. Only shared background work follows recent interactive prompts.
    """

    from .engines import Engines

    with ledger.context(mode="override" if override else "background"):
        _learn_once_now(settings, extractor, sweep=sweep, override=override, engines=Engines(settings, extractor))


def _learn_once_now(settings: LearnerSettings, extractor, *, sweep: bool, override: bool, engines=None) -> None:
    state = LearnerState()
    store = Store.open(database_path())
    try:
        if state.review_resets:
            from .recovery import reset_reviews
            reset_reviews(store, state)
        # When connected to a server: learn knowing what other computers already learned.
        share_quietly(store)
        reconcile_questions(store)   # before learning, which can stop early
        requested = learn_requests(store, state, settings, extractor, engines=engines)
        if not sweep or requested.blocked:
            if sweep:
                _note_learning_backlog(state, settings, blocked=True)
            if requested.saved and not requested.blocked:
                # File what was just learned, so "What it knows" shows it: part of the work, not of upkeep, and on
                # the engine that learned it (the plan's attached upkeep; the primary when several engines did).
                moments.set_now({"since": moments.now_iso(), "doing": "filing what it learned"})
                run = new_run_id()
                filer = _attached_engine(engines, requested.engines) if engines is not None else extractor
                if filer is None:
                    share_quietly(store)
                    return
                with ledger.context(mode="work-request", trigger="filing after work"):
                    filing = run_catalog(memory=Memory(store, agent=CATALOG_AGENT), engine=filer, state=state,
                                         run=run, budget=min(2, _remaining_budget(work_limits(settings), state, used=0)),
                                         origin="work", coalesce_filing=True, settings=settings)
                if filing.calls:
                    journal.record(store, "catalog", filing.describe(), outcome="stopped" if filing.blocked else "ok",
                                   agent=CATALOG_AGENT, run=run, details=filing.details())
            journal.prune(store)
            shell_commands.prune(shell_commands.home())   # what chats were given after commands: 30 days
            share_quietly(store)
            return
        run = new_run_id()
        started = time.monotonic()
        moments.set_now({"since": moments.now_iso(), "doing": "learning from sessions that ended without being learned",
                         "reason": "catch-up"})
        with ledger.context(trigger="sweep"):
            report = learn(
                logs=list(dict.fromkeys([*session_logs(), *(Path(entry.get("log_path", path)) for path, entry in state.logs.items()
                                                           if entry.get("recovery_ranges"))])), state=state, settings=settings,
                memory_factory=lambda: Memory(store, agent=LEARNER_AGENT, record_events=False),
                extractor=extractor, dry_run=False, run=run, origin="override" if override else None,
                engines=engines,
            )
        print(report.describe(dry_run=False))
        _note_learning_backlog(state, settings, blocked=bool(report.blocked or report.engine_blocks))
        # Whole: this run looked at every chat, so the ones it did not leave waiting no longer wait.
        for name in cover.paused_engines():
            cover.note_waiting(name, report.waiting.get(name, ()), whole=not report.blocked,
                               active=report.still_active)
        if report.calls or report.blocked or report.held:
            moments.add_news(news_entry(report, settings, reason="catch-up", run=run, requests=[]))
        # What the quick pass saved from a chat that will not be settled (learning was off, the log is gone).
        pending_sessions = {entry.get("session_id") for entry in state.logs.values()
                            if entry.get("pending_reviews") or int(entry.get("offset", 0)) > int(entry.get("settled", 0))}
        confirm_stale(Memory(store, agent=LEARNER_AGENT, record_events=False), now=datetime.now(timezone.utc),
                      exclude_sessions=pending_sessions)
        reconcile_questions(store)
        upkeep = filing = None
        expired = credited = 0
        if not report.blocked or settings.maintenance_calls_per_day:
            # The turn first, then a whole sync, then anything decided from the shared memory: what another
            # computer changed in its turn is here before this one plans, expires a status or reports health
            # A store that did not sync waits for the next good sync.
            with maintenance_turn() as ours:
                synced = bool(ours) and sync_usable(share_quietly(store))
                if ours and not synced:
                    print("The sync before tidying up failed; tidying up is left for later.")
                if synced:
                    # Select once after the sync. A prompt during this turn affects the next one.
                    worker = engines.upkeep() if engines is not None else extractor
                    upkeep_possible = not report.blocked and worker is not None
                    still_ours = _turn_check(ours)
                    _turn_call(ours, "working")
                    capture = capture_turn_writes(store)
                    if settings.maintenance_calls_per_day:
                        # Only the turn's holder expires statuses, each checked again as it goes.
                        expired = retire_old_status(Memory(store, agent=MAINTENANCE_AGENT), still_ours=still_ours)
                        # Once: the final pass's earlier near-repeats get the receipt it now gives them.
                        credited = credit_final_pass_comparisons(Memory(store, agent=MAINTENANCE_AGENT),
                                                                 still_ours=still_ours)
                    # Maintenance, the catalog, and noting commands follow learning, each with its own calls a day:
                    # learning from the user's work used up the daily limit, and maintenance made none in 13 days
                    # (2026-10-11).
                    if settings.maintenance_calls_per_day and upkeep_possible:
                        moments.set_now({"since": moments.now_iso(), "doing": "tidying up memories"})
                        upkeep = maintain(
                            memory=Memory(store, agent=MAINTENANCE_AGENT), reviewer=EngineReviewer(worker),
                            state=state, budget=_upkeep_budget(settings, state, "maintenance"), dry_run=False, run=run,
                            still_ours=still_ours,
                        )
                        upkeep.budget_left = _upkeep_budget(settings, state, "maintenance")
                        upkeep.credited_comparisons = credited
                        print(upkeep.describe(dry_run=False))
                        # Published while the lease is still held: only the lease holder speaks for health.
                        if not upkeep.turn_lost:
                            _note_maintenance_pressure(store, upkeep, ordinary_left=upkeep.budget_left)
                    # Maintenance can take long: hold the turn again for the catalogue, or leave it for later.
                    if (upkeep_possible and (upkeep is None or not (upkeep.blocked or upkeep.turn_lost))
                            and renew_maintenance_turn()):
                        moments.set_now({"since": moments.now_iso(), "doing": "filing memories under systems"})
                        filing = run_catalog(
                            memory=Memory(store, agent=CATALOG_AGENT), engine=worker, state=state, run=run,
                            budget=_upkeep_budget(settings, state, "catalog"), settings=settings,
                        )
                        print(filing.describe())
                        if not filing.blocked:
                            tagging = tag_waiting_commands(store, worker, state=state, run=run, budget=min(
                                COMMAND_CALLS_PER_RUN, _upkeep_budget(settings, state, "commands")))
                            # Then the rules, from the lessons just tagged, under the same calls a day.
                            if not tagging.blocked:
                                rules = write_waiting_rules(store, worker, state=state, run=run, budget=min(
                                    RULE_CALLS_PER_RUN, _upkeep_budget(settings, state, "commands")))
                                # Then the Inventory's records, with their own calls a day, holding the turn again:
                                # each is a long call.
                                filled = None
                                if (not rules.blocked and _upkeep_budget(settings, state, "inventory")
                                        and assets_due(store) and renew_maintenance_turn()):
                                    filled = fill_waiting_records(store, worker, state=state, run=run,
                                                                  budget=_upkeep_budget(settings, state, "inventory"),
                                                                  still_ours=renew_maintenance_turn)
                                # Then the project records, under their own calls a day.
                                if (not rules.blocked and not (filled and filled.blocked)
                                        and _upkeep_budget(settings, state, "projects")
                                        and assets_due(store, profiles=("project",)) and renew_maintenance_turn()):
                                    fill_waiting_records(store, worker, state=state, run=run,
                                                         budget=_upkeep_budget(settings, state, "projects"),
                                                         origin="projects", profiles=("project",),
                                                         still_ours=renew_maintenance_turn)
                    # What this turn changed goes to the server while the turn is still this computer's, so the next
                    # holder plans from it. Unconfirmed, the turn is not let go: it runs out on its own while the
                    # ordinary syncs send it.
                    _publish_under(ours, still_ours, store, capture)
                elif not ours:
                    print("Another computer sharing this memory is tidying it up, or the server cannot be "
                          "reached; tidying up is left for later.")
        if not report.blocked:
            # Attached filing was already local work. Renewing or losing the maintenance lease must not
            # strand it. Let the ordinary catalog satisfy any pending filing first when it can.
            _flush_attached_filing(store, extractor, state, run, engines=engines, settings=settings)
        if settings.maintenance_calls_per_day:
            if upkeep is None:
                # Without the lease (or an engine) this computer only counts the queue for doctor. That count
                # is not the lease holder's: it neither enters the daily trend nor changes incident health.
                memory = Memory(store, agent=MAINTENANCE_AGENT)
                upkeep = maintain(memory=memory, reviewer=None, state=None, budget=0, dry_run=True)
                upkeep.origin = OBSERVATION_ONLY
                upkeep.budget_left = _upkeep_budget(settings, state, "maintenance")
                upkeep.observe(state, memory.now())
                state.save()
            upkeep.statuses_expired = expired
            upkeep.credited_comparisons = credited
        record_learning_run(store, run, report, upkeep, engine=extractor, seconds=time.monotonic() - started,
                            filing=filing)
        journal.prune(store)
        shell_commands.prune(shell_commands.home())   # what chats were given after commands: 30 days
        moments.prune_shown()
        share_quietly(store)
    finally:
        store.close()


def _publish_under(turn: Any, still_ours: Callable[[], bool], store: Store, capture: str | None) -> None:
    """Send what the turn changed while it is still this computer's, and end the turn by how the server settled
    the turn's own changes (``capture``; review finding F5): all accepted, published; any still unsettled (the
    server unreachable, a sync skipped, a change waiting for another), kept until it runs out while the
    ordinary syncs send them (``connected.Turn``); the rest settled but some refused or overridden by a newer
    version, let go as a turn that did not publish, reported in maintenance health. Changes made outside the
    turn, and refusals set aside before it, do not count."""

    stop_capture(store)
    if not is_connected():
        _turn_call(turn, "published")
        if capture:
            forget_turn_writes(store, capture)
        return
    if still_ours():
        share_quietly(store)
    outcome = turn_outcome(store, capture) if capture else {"pending": 0, "overridden": 0, "refused": 0}
    if not still_ours():   # asked again after a long sync: another computer may have planned meanwhile
        _turn_call(turn, "hold_until_it_runs_out")
        journal.problem("maintenance", "the turn ended before the server confirmed what tidying up changed; the "
                                       "next sync sends it")
        return
    if outcome["pending"]:
        _turn_call(turn, "hold_until_it_runs_out")
        journal.problem("maintenance", f"{outcome['pending']} change(s) tidying up made were not confirmed on the "
                                       "server before its turn ended; the turn is kept until it runs out, and the "
                                       "next sync sends them")
        return
    _turn_call(turn, "published")   # nothing of it is left to send
    if capture:
        forget_turn_writes(store, capture)
    try:
        health.observe_publication(now=datetime.now(timezone.utc), refused=outcome["refused"],
                                   overridden=outcome["overridden"])
    except OSError:
        pass
    if outcome["refused"] or outcome["overridden"]:
        journal.problem("maintenance", f"of the changes tidying up made, the server refused {outcome['refused']} "
                                       f"and kept newer versions over {outcome['overridden']}; the refused ones are "
                                       "set aside here (knowitall2 sync --rejections)")


def _turn_call(turn: Any, name: str) -> None:
    step = getattr(turn, name, None)
    if callable(step):
        step()


def _turn_check(turn: Any) -> Callable[[], bool]:
    """What a step asks before it calls a model or changes the memory: whether the turn is still this computer's
    (``connected.Turn.still_ours``)."""

    check = getattr(turn, "still_ours", None)
    return check if callable(check) else (lambda: bool(turn))


def sync_usable(result: Any) -> bool:
    """Whether shared upkeep may work from this store now: always when not connected; when connected, only
    after a sync that ran here and reported no problem (``share_quietly`` returns None when it failed outright;
    a sync skipped because another was running may not have brought what came last)."""
    if not is_connected():
        return True
    return result is not None and not getattr(result, "problem", None) and not getattr(result, "skipped", False)


def _note_learning_backlog(state: LearnerState, settings: LearnerSettings, *, blocked: bool) -> None:
    now = datetime.now(timezone.utc)
    try:
        backlog = state.backlog(quiet_before=(now - timedelta(minutes=settings.settle_minutes)).timestamp(),
                                remember_waiting=True, engine_waits=lambda agent: cover.waits_for(agent, settings))
        left = max(0, settings.max_calls_per_day - state.limited_calls_since(day_ago(now)))
        health.observe_learning(now=now, waiting=backlog["waiting"], oldest=backlog["oldest"],
                                resumed_oldest=backlog["resumed_oldest"], budget_left=left, blocked=blocked,
                                incomplete=bool(backlog["unreadable"] or backlog["engine_wait"]))
    except Exception:
        journal.problem("learning", "Could not record the final-review backlog observation.")


def _flush_attached_filing(store: Store, worker: Any, state: LearnerState, run: str, *, engines: Any,
                           settings: LearnerSettings | None = None) -> None:
    memory = Memory(store, agent=CATALOG_AGENT)
    backend = due_attached_filing(memory)
    if backend is None:
        return
    if backend == "default":
        backend = getattr(worker, "name", None)
    if engines is not None:
        engine = engines.filing_on(backend)
    else:
        engine = worker if backend == getattr(worker, "name", None) else None
    if engine is None:
        return
    with ledger.context(mode="work-request", trigger="deferred filing"):
        report = run_catalog(memory=memory, engine=engine, state=state, run=run, budget=1,
                             origin="work", file_only=True, settings=settings)
    if report.calls or report.blocked:
        journal.record(store, "catalog", report.describe(), outcome="stopped" if report.blocked else "ok",
                       agent=CATALOG_AGENT, run=run, details=report.details())


def let_provisional_stand() -> None:
    """With learning off no final pass will come: what the quick pass saved stands as it is (candidate review,
    C-M6). Never in the way of what called it."""

    from .settle import PROVISIONAL_DAYS

    try:
        store = Store.open(database_path())
    except (StoreError, sqlite3.Error, OSError):
        return
    try:
        far_ahead = datetime.now(timezone.utc) + timedelta(days=PROVISIONAL_DAYS + 1)
        # Only this computer's: another computer settles its own chats (second candidate review, D-L4).
        confirm_stale(Memory(store, agent=LEARNER_AGENT, record_events=False), now=far_ahead, mine_only=True)
    except (StoreError, sqlite3.Error, OSError) as exc:
        journal.problem("learning", f"provisional memories were not let stand: {exc}")
    finally:
        store.close()
    reconcile_questions()


def reconcile_questions(store: Store | None = None) -> None:
    """Close the questions whose memories changed, and take back from the user questions only about facts
    (``review.reconcile``): needs no model, so it runs even when learning cannot. Never
    in the way of what called it."""

    from .. import review

    try:
        opened = store or Store.open(database_path())
    except (StoreError, sqlite3.Error, OSError):
        return
    try:
        review.reconcile(Memory(opened, agent=MAINTENANCE_AGENT))
    except (StoreError, sqlite3.Error, OSError) as exc:
        journal.problem("learning", f"questions about changed memories were not closed: {exc}")
    finally:
        if store is None:
            opened.close()


# One call looks at 50 memories: enough for what a day's learning adds. Catching up on older memories is
# ``knowitall2 catalog --commands``.
COMMAND_CALLS_PER_RUN = 1


def tag_waiting_commands(store: Store, engine: Any, *, state: LearnerState, run: str, budget: int,
                         origin: str = "commands") -> TagReport:
    """Note which command each new lesson is about, so it can be shown just before that command runs."""

    if budget <= 0:
        return TagReport()
    moments.set_now({"since": moments.now_iso(), "doing": "noting which commands lessons are about"})
    with ledger.context(run=run):
        report = tag_commands(store, engine, budget=budget, now=journal.utc_now(), state=state, origin=origin)
    print(report.describe())
    if report.calls or report.blocked:
        journal.record(store, "catalog", report.describe(), outcome="stopped" if report.blocked else "ok",
                       agent=CATALOG_AGENT, run=run, details={"commands": report.keys, "calls": report.calls,
                                                              "tagged": report.tagged, "looked_at": report.looked_at})
    return report


# One call writes the rules of six groups: enough for what a day's learning adds. Writing them for the lessons
# learned before 0.11.1 is ``knowitall2 catalog --rules``.
RULE_CALLS_PER_RUN = 1


def write_waiting_rules(store: Store, engine: Any, *, state: LearnerState, run: str, budget: int,
                        origin: str = "commands") -> RuleReport:
    """Write a tool rule for each quirk two chats learned, so agents get it after the commands it is about."""

    # Rules whose lessons are gone go first, whatever the budget: it takes no model call (review 2026-10-14, E-M1).
    retired = retire_orphans(Memory(store, agent=RULES_AGENT))
    if budget <= 0:
        return RuleReport(retired=len(retired))
    moments.set_now({"since": moments.now_iso(), "doing": "writing tool rules from lessons learned in several chats"})
    with ledger.context(run=run):
        report = write_rules(store, engine, budget=budget, now=journal.utc_now(), state=state, origin=origin)
    print(report.describe())
    if report.calls or report.blocked:
        journal.record(store, "catalog", report.describe(), outcome="stopped" if report.blocked else "ok",
                       agent=CATALOG_AGENT, run=run, details={"rules": report.rules, "calls": report.calls,
                                                              "written": report.written, "groups": report.groups},
                       record_ids=report.rules)
    return report


def fill_waiting_records(store: Store, engine: Any, *, state: LearnerState, run: str, budget: int,
                         origin: str = "inventory", profiles: tuple[str, ...] = ("asset",),
                         still_ours: Callable[[], bool] | None = None) -> AssetReport:
    """Fill the Inventory's asset records, or the project records, for systems whose memories changed
    (docs/inventory-design.md)."""

    if budget <= 0:
        return AssetReport()
    moments.set_now({"since": moments.now_iso(),
                     "doing": "filling in project records" if profiles == ("project",) else "filling in the Inventory"})
    with ledger.context(run=run):
        report = fill_records(store, engine, budget=budget, state=state, origin=origin, profiles=profiles,
                              still_ours=still_ours)
    print(report.describe())
    if report.calls or report.blocked:
        journal.record(store, "catalog", report.describe(), outcome="stopped" if report.blocked else "ok",
                       agent=CATALOG_AGENT, run=run, details={"assets": report.systems, "calls": report.calls,
                                                              "filled": report.filled, "kept": report.kept,
                                                              "deferred": report.deferred})
    return report


def _tell_waiting_requests(settings: LearnerSettings, problem: str) -> None:
    """Waiting requests that cannot be learned now become news, so the user is not left guessing."""

    try:
        for group in moments.by_session(moments.pending_requests()):
            first = group[0]
            moments.add_news(news_entry(LearnReport(blocked=problem), settings, reason=first["reason"],
                                        detail=first.get("detail") or "", run="", requests=group))
            moments.done_with(group)
    except OSError:
        pass


# Learning from the user's work in one go: a commit, a session's end, the user asking, or a finished task.
WORK_CALLS_PER_RUN = 30


def work_limits(settings: LearnerSettings) -> LearnerSettings:
    """The limits for learning from the user's own work.

    The daily limit holds back only background learning (the regular pass over
    quiet sessions, catching up, tidying up): what the user's work asks for is
    learned right away. Its calls still count toward the day's total, so
    background learning gets what is left of it.
    """

    return replace(settings, max_calls_per_day=_UNLIMITED,
                   max_calls_per_run=max(settings.max_calls_per_run, WORK_CALLS_PER_RUN))


_UNLIMITED = 1_000_000


class RequestsReport:
    def __init__(self) -> None:
        self.calls = 0
        self.saved = 0
        self.blocked: str | None = None
        self.engines: Counter = Counter()   # model calls by engine, for filing on the engine that learned


def _attached_engine(engines, used: Counter):
    """Keep filing with the learning engine. Mixed batches use the configured primary."""

    if engines is None:
        return None
    name = next(iter(used)) if len(used) == 1 else getattr(engines.primary, "name", None)
    return engines.filing_on(name)


def learn_requests(store, state: LearnerState, settings: LearnerSettings, extractor, *, engines=None) -> RequestsReport:
    """Learn each requested session right away, and write news of each for the user.

    When the engine itself is unusable, every waiting request gets news of
    that and is dropped; its session is learned by a later run instead. A
    chat that waits for its own agent's engine is told of once a pause.
    """

    summary = RequestsReport()
    for group in moments.by_session(moments.pending_requests()):
        chosen = min(group, key=lambda item: _REASON_ORDER.index(item["reason"])
                     if item.get("reason") in _REASON_ORDER else len(_REASON_ORDER))
        detail = chosen.get("detail") or ""
        entry = state.entry(Path(chosen["transcript"]))
        if source_held(entry):
            # Keep the request reachable. A repair hold is not budget failure,
            # and it must not discard requests made while the user works.
            moments.preserve_requests(group)
            if entry.get("identity_conflicts"):
                state.save()
            continue
        if summary.blocked:
            report = LearnReport(blocked=summary.blocked)
            moments.add_news(news_entry(report, settings, reason=chosen["reason"], detail=detail, run="",
                                        requests=group))
            moments.done_with(group)
            continue
        limits = work_limits(settings)
        run = new_run_id()
        started = time.monotonic()
        # At a session's end its last stretch has settled: the final pass, right away. Otherwise (a commit, an agent
        # or the user asking) the chat goes on: the quick pass.
        quick = not any(item.get("reason") == "session end" for item in group)
        moments.set_now({"since": moments.now_iso(), "doing": "learning from a session", "reason": chosen["reason"],
                         "detail": detail, "folder": chosen.get("cwd") or "", "agent": chosen.get("agent") or ""})
        with ledger.context(mode="work-request", trigger=chosen.get("reason")):
            report = learn(
                logs=[Path(chosen["transcript"])], state=state, settings=limits,
                memory_factory=lambda: Memory(store, agent=LEARNER_AGENT, record_events=False),
                extractor=extractor, dry_run=False, run=run, right_away=True, quick=quick, engines=engines,
            )
        print(report.describe(dry_run=False))
        for name, sessions in report.waiting.items():
            cover.note_waiting(name, sessions, whole=False)
        entry = news_entry(report, settings, reason=chosen["reason"], detail=detail, run=run, requests=group)
        if entry["status"] == "waiting" and all([cover.already_told(name) for name in report.waiting]):
            entry["id"] = ""
        else:
            entry = moments.add_news(entry)
        record_learning_run(store, run, report, None, engine=extractor, seconds=time.monotonic() - started,
                            trigger={"reason": chosen["reason"], "detail": detail, "news": entry["id"]})
        moments.done_with(group)
        summary.calls += report.calls
        summary.engines.update({name: count for name, count in (report.filing_engines or report.engines).items()
                                if count})
        summary.saved += len(entry["saved"]) + len(entry["updated"])
        if "openai-quick" not in report.engine_blocks:
            summary.blocked = report.blocked
    return summary


def news_entry(report: LearnReport, settings: LearnerSettings, *, reason: str, run: str,
               requests: list[dict], detail: str = "") -> dict:
    """What the user is told about one learning run, in the session and in the app."""

    saved, updated, turned_down = [], [], []
    known = questions = 0
    for result in report.results:
        outcome = result["outcome"]
        item = {"id": (result.get("ids") or [None])[0], "text": result.get("text") or ""}
        if outcome in ("saved", "saved with a question"):
            saved.append(item)
            questions += outcome == "saved with a question"
        elif outcome == "updated":
            updated.append(item)
        elif outcome in ("already known", "said again"):
            known += 1
        elif outcome.startswith("rejected"):
            turned_down.append({"text": item["text"], "reason": outcome[len("rejected ("):-1]})
    if report.waiting and not report.calls and not report.blocked:
        status = "waiting"
    elif report.blocked or (report.engine_blocks and not report.calls):
        status = "stopped"
    elif not report.calls and report.deferred:
        status = "limit"
    elif report.failed or report.skipped:
        status = "stopped"
    else:
        status = "done"
    sessions, folders, learned = [], [], []
    for item in requests:
        sessions += moments.session_keys(item.get("transcript"), item.get("session_id"))
        if item.get("cwd"):
            folders.append(item["cwd"])
    for ready in report.ready:
        learned.append(ready.session_id)
        if not requests:
            sessions += moments.session_keys(str(ready.log), None)
            folder = session_folder(ready.log)
            if folder:
                folders.append(folder)
    entry = {
        "reason": reason, "detail": detail, "status": status, "run": run, "calls": report.calls,
        "sessions": list(dict.fromkeys(sessions)), "folders": list(dict.fromkeys(folders)),
        "sessions_learned": learned, "saved": saved, "updated": updated, "already_known": known,
        "questions": questions, "turned_down": turned_down,
        "partial": bool(report.calls and report.deferred), "limit": settings.max_calls_per_day,
        "requests": [{name: item.get(name) for name in ("transcript", "session_id", "agent", "cwd", "reason", "detail")}
                     for item in requests],
    }
    if report.blocked:
        entry["problem"] = report.blocked
    elif report.waiting:
        entry["problem"] = "; ".join(cover.problem(name) for name in report.waiting)
    elif report.engine_blocks:
        # One engine was unusable: its chats wait for a later run while the other engine's went on.
        entry["problem"] = "; ".join(f"{name}: {reason}" for name, reason in report.engine_blocks.items())[:300]
    elif report.failed or report.skipped:
        entry["problem"] = "a learning call failed; it will be tried again"
    return entry


def new_run_id() -> str:
    return "r-" + uuid.uuid4().hex[:8]


_KEPT = ("saved", "updated", "saved with a question")


def record_learning_run(store, run: str, report: LearnReport, upkeep: MaintenanceReport | None, *, engine,
                        seconds: float, filing: CatalogReport | None = None, trigger: dict | None = None) -> None:
    """One journal entry per learning run, with its numbers and the maintenance that followed."""

    kept = sum(count for name, count in report.outcomes.items() if name in _KEPT)
    rejected = sum(count for name, count in report.outcomes.items() if name.startswith("rejected"))
    sessions = len(report.ready)
    waiting = sum(map(len, report.waiting.values()))
    held_back = max(0, report.deferred - waiting)
    if report.blocked:
        outcome, summary = "stopped", f"Learning stopped: {report.blocked}"
        journal.problem("learning", f"learning stopped: {report.blocked}")
    elif not sessions and not report.deferred:
        outcome = "nothing new"
        summary = f"Nothing new to learn from ({report.logs} session logs, {report.active} still active)"
    elif not report.calls and waiting:
        outcome = "waiting for agent"
        summary = "; ".join(f"{len(chats)} chat(s) wait until {cover.NAMES.get(name, name)} is back"
                            for name, chats in sorted(report.waiting.items()))
    elif not report.calls and report.deferred:
        outcome = "waiting for budget"
        summary = f"{report.deferred} session(s) ready, waiting for the call budget to allow more calls"
    else:
        outcome = "partly failed" if report.failed or report.skipped else "ok"
        noun = "session" if sessions == 1 else "sessions"
        summary = (f"Learned from {sessions} {noun}: {report.calls} model calls, {kept} memories kept, "
                   f"{rejected} candidates rejected")
        if waiting:
            summary += f"; {waiting} waiting for the agent that did the work"
        if held_back:
            summary += f"; {held_back} waiting for the call budget"
    if report.set_aside:
        summary += (f"; {report.set_aside} waiting over {SET_ASIDE_DAYS} days set aside "
                    "(`knowitall2 learn --catch-up` lists them)")
    if report.held:
        summary += f"; {len(report.held)} held for transcript checkpoint conflicts"
    details = {
        "logs": report.logs, "active": report.active, "calls": report.calls, "deferred": report.deferred,
        "sessions": [{"session": item.session_id, "path": str(item.log), "dossiers": item.dossiers,
                      "characters": item.characters, "start": item.start, "end": item.end,
                      "event_index": item.event_index, "end_event_index": item.end_event_index}
                     for item in report.ready],
        "outcomes": dict(report.outcomes), "failed": report.failed, "skipped": report.skipped,
        "blocked": report.blocked, "held": report.held, "engine": engine.name, "model": getattr(engine, "model", None) or "",
        "seconds": round(seconds, 1), "usage": dict(report.usage), "set_aside": report.set_aside,
    }
    if report.waiting:
        details["waiting"] = {name: len(chats) for name, chats in report.waiting.items()}
    if report.engines:
        details["engines"] = dict(report.engines)   # model calls by the engine that made them (routing, step 2)
    if report.engine_blocks:
        details["engine_blocks"] = dict(report.engine_blocks)
    if trigger is not None:
        details["trigger"] = trigger
    if upkeep is not None:
        details["maintenance"] = maintenance_details(upkeep)
        if upkeep.blocked:
            journal.problem("maintenance", f"maintenance stopped: {upkeep.blocked}")
    if filing is not None:
        details["catalog"] = filing.details()
        if filing.blocked:
            journal.problem("catalog", f"the catalog stopped: {filing.blocked}")
    journal.record(store, "learning", summary, outcome=outcome, agent=LEARNER_AGENT, run=run, details=details)


def run_catalog_command(arguments: argparse.Namespace) -> int:
    """File memories under systems and review questions now, instead of waiting for the next background run."""

    settings = load_settings()
    commands_budget = getattr(arguments, "commands", None)
    rules_budget = getattr(arguments, "rules", None)
    inventory_budget = getattr(arguments, "inventory", None)
    projects_budget = getattr(arguments, "projects", None)
    if arguments.dry_run and projects_budget is not None:
        store = Store.open(database_path())
        try:
            count = len(assets_due(store, profiles=("project",)))
        finally:
            store.close()
        print(f"Project records: {count} to fill or refresh, one model call each. Dry run: no model calls were made.")
        return 0
    if arguments.dry_run and inventory_budget is not None:
        store = Store.open(database_path())
        try:
            count = len(assets_due(store))
        finally:
            store.close()
        print(f"Inventory: {count} records to fill or refresh, one model call each. Dry run: no model calls were made.")
        return 0
    if arguments.dry_run and rules_budget is not None:
        store = Store.open(database_path())
        try:
            count = len(rules_waiting(store))
        finally:
            store.close()
        print(f"Tool rules: {count} groups of lessons learned in several chats wait for their rules, about "
              f"{-(-count // RULE_GROUPS)} model calls. Dry run: no model calls were made.")
        return 0
    if arguments.dry_run and commands_budget is not None:
        store = Store.open(database_path())
        try:
            count = len(command_waiting(store))
        finally:
            store.close()
        print(f"Commands: {count} memories wait to be looked at for the command they are about, about "
              f"{-(-count // COMMAND_BATCH)} model calls. Dry run: no model calls were made.")
        return 0
    if arguments.dry_run:
        store = Store.open(database_path())
        try:
            pending = catalog_plan(Memory(store, agent=CATALOG_AGENT))
        finally:
            store.close()
        print(f"Catalog: {pending['unfiled']} memories to file, {pending['systems_to_describe']} systems to describe, "
              f"{pending['questions_to_review']} questions to review. Dry run: no model calls were made.")
        return 0
    if not settings.enabled:
        print("Learning is off, and the catalog uses the same model calls. Preview it with "
              "`knowitall2 catalog --dry-run`, or turn learning on with `knowitall2 learn --enable`.")
        return 0
    engine = primary_engine(settings)
    if engine is None:
        print("knowitall2: neither Claude Code nor Codex was found.", file=sys.stderr)
        return 1
    run = new_run_id()
    try:
        with maintenance_turn() as ours, ledger.context(mode="user", trigger="catalog command"):
            if not ours:
                print("Another computer sharing this memory is tidying it up, or the server cannot be reached; "
                      "try again later.")
                return 0
            with learner_lock():
                state = LearnerState()
                store = Store.open(database_path())
                try:
                    if not sync_usable(share_quietly(store)):
                        print("The sync before the catalog failed; try again later.")
                        return 0
                    # The catalog changes the shared memory under the turn, as maintenance does (F5).
                    _turn_call(ours, "working")
                    capture = capture_turn_writes(store)
                    # The user asked for it now: held back neither by the daily limit nor by upkeep's own calls.
                    if projects_budget is not None:
                        # It prints its own report.
                        fill_waiting_records(store, engine, state=state, run=run, budget=max(0, projects_budget),
                                             origin="user", profiles=("project",), still_ours=_turn_check(ours))
                        report = None
                    elif inventory_budget is not None:
                        # It prints its own report.
                        fill_waiting_records(store, engine, state=state, run=run, budget=max(0, inventory_budget),
                                             origin="user", still_ours=_turn_check(ours))
                        report = None
                    elif rules_budget is not None:
                        # It prints its own report.
                        write_waiting_rules(store, engine, state=state, run=run, budget=max(0, rules_budget),
                                            origin="user")
                        report = None
                    elif commands_budget is not None:
                        # It prints its own report.
                        tag_waiting_commands(store, engine, state=state, run=run, budget=max(0, commands_budget),
                                             origin="user")
                        report = None
                    else:
                        report = run_catalog(memory=Memory(store, agent=CATALOG_AGENT), engine=engine, state=state,
                                             run=run, budget=settings.max_calls_per_run, origin="user", settings=settings)
                        journal.record(store, "catalog", report.describe(),
                                       outcome="stopped" if report.blocked else "ok", agent=CATALOG_AGENT, run=run,
                                       details=report.details())
                    _publish_under(ours, _turn_check(ours), store, capture)
                finally:
                    store.close()
    except LockBusy:
        print("A learning run is in progress; it updates the catalog when it finishes.")
        return 0
    except (StoreError, sqlite3.Error, ExtractionError) as exc:
        journal.problem("catalog", f"the catalog stopped: {exc}")
        print(f"knowitall2: the catalog stopped: {exc}", file=sys.stderr)
        return 1
    if report is not None:
        print(report.describe())
    return 0


def maintenance_details(report: MaintenanceReport) -> dict:
    return {
        "groups": dict(report.statuses()), "calls": report.calls, "deferred": report.deferred,
        "failed": report.failed, "changes": dict(report.changes), "blocked": report.blocked,
        "usage": dict(report.usage), "left_alone": report.left_alone, "near_repeats": report.near_repeats,
        "queue": report.queue_details(),
        "origin": report.origin, "budget_left": report.budget_left,
        "observed_intake": report.observed_intake, "observed_since": report.observed_since,
        "statuses_expired": report.statuses_expired,
        "credited_comparisons": report.credited_comparisons,
    }


def _note_maintenance_pressure(store: Store, report: MaintenanceReport, *, ordinary_left: int | None) -> None:
    """Publish the health of a maintenance run made while holding the lease (only such a run may).

    Falling behind is a status of the daily allowance, not a failure: it is kept in the health observation,
    which the chat notices, Home, the Learning page and ``doctor`` read, and is not written to the problem log.
    """

    now = datetime.now(timezone.utc)
    try:
        queue = report.queue_details()
        latest = ((queue["ready_versions"], ordinary_left, queue["actionable_priority_versions"])
                  if report.origin == "maintenance" and type(ordinary_left) is int else None)
        # This run's own sample counts for today even before its journal entry is written.
        trend = (maintenance_pressure(store.connection, now, latest=latest) if queue["ready_versions"]
                 else {"growing_at_cap": False})
        issues = pressure_issues(queue, trend, now) if queue["ready_versions"] else []
        blocked = bool(report.blocked or (report.calls > 0 and report.failed == report.calls))
        # Without three comparable days the trend says nothing: open pressure stays as it was.
        pressure = bool(issues) if issues or trend.get("trend_known", True) else None
        health.observe_maintenance(now=now, ready=queue["ready_versions"], budget_left=ordinary_left,
                                   pressure=pressure, blocked=blocked, worked=bool(report.completed_versions),
                                   growing_at_cap=trend["growing_at_cap"])
    except (StoreError, sqlite3.Error, OSError):
        journal.problem("maintenance", "Could not read the queue trend for the maintenance warning.")


def run_maintain(arguments: argparse.Namespace) -> int:
    """Review existing memories now, instead of waiting for the next background run."""

    settings = load_settings()
    if getattr(arguments, "max_calls", None):
        settings = replace(settings, max_calls_per_run=max(1, arguments.max_calls))
    if not arguments.dry_run and not settings.enabled:
        print(
            "Learning is off, and maintenance uses the same model calls. Preview it with "
            "`knowitall2 maintain --dry-run`, or turn learning on with `knowitall2 learn --enable`."
        )
        return 0
    backend = getattr(arguments, "backend", None)
    engine = None
    if not arguments.dry_run:
        if backend is None:
            engine = primary_engine(settings, arguments.model)
        else:
            is_codex = backend == "codex-cli"
            model = arguments.model or (settings.codex_model if is_codex else settings.claude_model)
            engine = build_engine(backend, model or None)
            if engine is None or (arguments.model and engine.model != arguments.model):
                print("The requested maintenance engine or model is unavailable.", file=sys.stderr)
                return 1
            if is_codex:
                engine.effort = settings.codex_effort
    if not arguments.dry_run and engine is None:
        print("knowitall2: neither Claude Code nor Codex was found, so no review can run yet.", file=sys.stderr)
        return 1
    try:
        if arguments.dry_run:
            return _maintain_once(None, None, settings, dry_run=True)
        with learner_lock():
            return _maintain_once(EngineReviewer(engine), LearnerState(), settings, dry_run=False,
                                  within_daily_limit=getattr(arguments, "within_daily_limit", False),
                                  reserve=getattr(arguments, "reserve", False))
    except LockBusy:
        print("A learning run is in progress; it reviews memories when it finishes.")
        return 0
    except (StoreError, sqlite3.Error, ExtractionError) as exc:
        journal.problem("maintenance", f"maintenance stopped: {exc}")
        print(f"knowitall2: maintenance stopped: {exc}", file=sys.stderr)
        return 1


def primary_engine(settings: LearnerSettings, model: str | None = None):
    """The primary engine: the configured one, or, when it is not installed, the other engine at its learning
    model, so a computer with only Claude Code or only Codex learns all the same (the user, 2026-11-15)."""

    engine = build_engine(settings.backend, model or settings.model)
    if engine is not None:
        return engine
    other = "codex-cli" if settings.backend == "claude-cli" else "claude-cli"
    engine = build_engine(other, (settings.codex_model if other == "codex-cli" else settings.claude_model) or None)
    if engine is not None and other == "codex-cli":
        engine.effort = settings.codex_effort or engine.effort
    return engine


def build_engine(backend: str, model: str | None) -> ClaudeCliExtractor | CodexCliExtractor | None:
    """The model engine for ``backend`` on this computer, or None when it is not installed."""

    if backend == "codex-cli":
        executable = find_codex_cli()
        return CodexCliExtractor(executable, model=_listed_codex_model(executable, model) or None) if executable else None
    executable = find_claude_cli()
    return ClaudeCliExtractor(executable, model=model or CLAUDE_MODEL) if executable else None


def adopt_current_model() -> str | None:
    """Move learning off a former default model, once, after an update; returns the new model, if moved.

    A model the user chose stays (review 2026-10-24, F-33): only a default that went out of date moves.
    """

    settings = load_settings(to_change=True)
    if settings.model_chosen is True:
        return None
    if settings.backend == "claude-cli" and settings.model in FORMER_CLAUDE_MODELS:
        before, settings.model = settings.model, CLAUDE_MODEL
    elif settings.backend == "codex-cli" and settings.model:
        executable = find_codex_cli()
        current = codex_default_model(executable) if executable else None
        if not current or current == settings.model or not _is_codex_light(executable, settings.model):
            return None
        before, settings.model = settings.model, current
    else:
        return None
    save_settings(settings)
    journal.record_standalone("settings", f"Learning model changed from {before} to {settings.model} by the update",
                              outcome="limits", agent="update")
    return settings.model


def adopt_current_daily_limit() -> int | None:
    """Move learning's daily limit off a former default, after an update; returns the new limit, if moved.

    A limit the user set stays (``daily_limit_chosen``); only one still at an earlier default moves.
    """

    settings = load_settings(to_change=True)
    current = LearnerSettings().max_calls_per_day
    if settings.daily_limit_chosen or settings.max_calls_per_day not in FORMER_DAILY_LIMITS \
            or settings.max_calls_per_day == current:
        return None
    before, settings.max_calls_per_day = settings.max_calls_per_day, current
    save_settings(settings)
    journal.record_standalone("settings", f"Learning limits changed: max calls per day {before} to {current} by "
                                          "the update", outcome="limits", agent="update")
    return current


def _is_codex_light(executable, model: str) -> bool:
    """Whether Codex describes ``model`` as its fast model: the former automatic choice."""

    return any(item["slug"] == model and any(word in str(item.get("description", "")).casefold()
                                              for word in ("affordable", "fast"))
               for item in codex_listed_models(executable) or [])


def _listed_codex_model(executable, model: str | None) -> str | None:
    """``model``, or Codex's current everyday model when Codex no longer lists it (a renamed or retired model).

    A replacement is saved as the learning model, so the choice stays visible in settings.
    """

    if not model:
        return model
    listed = codex_listed_models(executable)
    if listed is None or any(item["slug"] == model for item in listed):
        return model
    replacement = codex_default_model(executable, listed=listed)   # the catalog is read once
    settings = load_settings()
    if settings.backend == "codex-cli" and settings.model == model:
        settings.model = replacement or ""
        save_settings(settings)
        journal.record_standalone(
            "settings", f"Codex no longer offers {model}; learning now uses {replacement or 'Codex default model'}",
            outcome="limits", agent="learner",
        )
    return replacement


def _set_learning(settings: LearnerSettings, arguments: argparse.Namespace) -> int:
    """Record the user's consent (or its withdrawal), the engine, and the model."""

    if arguments.disable:
        configure_learning(settings, enable=False, agent="cli", report_wakeup=print)
        print("Learning is off.")
        return 0
    executable = configure_learning(settings, enable=True, backend=arguments.backend, model=arguments.model,
                                    agent="cli", report_wakeup=print)
    print(f"Learning is on: backend {settings.backend}, model {settings.model or 'the engine default'}.")
    if executable:
        print(f"{_engine_name(settings.backend)} engine: {executable}")
    else:
        print(f"Warning: no {_engine_name(settings.backend)} engine was found on this machine.")
    return 0


_ROUTING_OPTIONS = ("route_by_source", "codex_model", "codex_effort")


def _set_routing(settings: LearnerSettings, arguments: argparse.Namespace) -> int:
    """Which engine learns which chats (plan step 2): saved as the user set it, and journaled."""

    if arguments.route_by_source is not None:
        settings.route_by_source = arguments.route_by_source == "on"
    for name in ("codex_model", "codex_effort"):
        value = getattr(arguments, name, None)
        if value is not None:
            setattr(settings, name, value.strip())
    save_settings(settings)
    line = _routing_line(settings)
    journal.record_standalone("settings", line, outcome="limits", agent="cli")
    print(line)
    return 0


def _answer_waiting(said: str) -> int:
    """The user's answer from the command line about the chats that wait for a paused engine."""

    from ..hooks import answer_waiting

    paused = cover.answerable()
    if len(paused) == 2:
        print("Claude Code and Codex are both paused, so neither can learn the other's chats. They wait.")
        return 1
    if not paused:
        print("No chats are waiting for an agent: neither Claude Code nor Codex is paused.")
        return 0
    print(answer_waiting(paused[0], said, by="cli"))
    return 0


def _routing_line(settings: LearnerSettings) -> str:
    if settings.api_active:
        return (f"Quick learning uses {settings.api_quick_model or 'the agent'}. "
                f"Catalog filing uses {settings.api_filing_model or 'the agent'}. "
                f"The API allowance is ${settings.api_limit_usd} per UTC month on this computer, "
                "excluding complimentary calls. "
                "Final review waits for each chat's original agent.")
    codex = f"{settings.codex_model or 'its everyday model'} at {settings.codex_effort} effort"
    if not settings.route_by_source:
        return (f"Routing: off; every chat learns on {_engine_name(settings.backend)}, and waits while it cannot "
                "run.")
    return (f"Routing: on; Claude Code chats learn on Claude ({settings.claude_model}), Codex chats on Codex "
            f"({codex}); while one cannot run its chats wait, unless you let the other one learn them.")


def configure_learning(
    settings: LearnerSettings, *, enable: bool, backend: str | None = None, model: str | None = None,
    agent: str = "cli", report_wakeup: Callable[[str], None] | None = None,
):
    """Turn learning on (the user's consent) or off, and save; returns the engine found, if any.

    Without a chosen backend, the current one is kept when it is installed,
    and otherwise one that is installed is used. Without a chosen model, a
    new backend gets its default model.
    """

    from .wakeup import reconcile

    if not enable:
        settings.enabled = False
        save_settings(settings)
        if (wakeup := reconcile()) and report_wakeup is not None:
            report_wakeup(wakeup)
        journal.record_standalone("settings", "Learning turned off", outcome="learning off", agent=agent)
        let_provisional_stand()
        return None
    chosen = backend or settings.backend
    if not backend and _engine_path(chosen) is None:
        chosen = next((name for name in BACKENDS if _engine_path(name) is not None), chosen)
    executable = _engine_path(chosen)
    if model:
        settings.model, settings.model_chosen = model, True
    elif chosen != settings.backend or not settings.model:
        settings.model, settings.model_chosen = _default_model(chosen, executable), False
    settings.backend = chosen
    settings.enabled = True
    save_settings(settings)
    if (wakeup := reconcile()) and report_wakeup is not None:
        report_wakeup(wakeup)
    journal.record_standalone(
        "settings", f"Learning turned on: engine {chosen}, model {settings.model or 'the engine default'}",
        outcome="learning on", agent=agent,
    )
    return executable


def _engine_path(backend: str):
    return find_codex_cli() if backend == "codex-cli" else find_claude_cli()


def _default_model(backend: str, executable) -> str:
    if backend == "codex-cli":
        return (codex_default_model(executable) if executable else None) or ""
    return CLAUDE_MODEL


def _engine_name(backend: str) -> str:
    return _ENGINE_NAMES.get(backend, backend)


def _maintain_once(reviewer, state, settings: LearnerSettings, *, dry_run: bool,
                   within_daily_limit: bool = False, reserve: bool = False) -> int:
    if not dry_run:
        with maintenance_turn() as ours:
            if not ours:
                print("Another computer sharing this memory is tidying it up, or the server cannot be reached; "
                      "try again later.")
                return 0
            return _maintain_now(reviewer, state, settings, dry_run=False,
                                 within_daily_limit=within_daily_limit, reserve=reserve,
                                 still_ours=_turn_check(ours), turn=ours)
    return _maintain_now(reviewer, state, settings, dry_run=True)


def _maintain_now(reviewer, state, settings: LearnerSettings, *, dry_run: bool,
                  within_daily_limit: bool = False, reserve: bool = False,
                  still_ours: Callable[[], bool] | None = None, turn: Any = None) -> int:
    origin = MAINTENANCE_RESERVE if reserve else ("maintenance" if within_daily_limit else "user")
    budget = 0 if state is None else settings.max_calls_per_run
    if reserve and state is not None:
        budget = min(budget, maintenance_reserve_left(settings, state, datetime.now(timezone.utc)))
        if not budget:
            print("No maintenance reserve is available on this computer. No review calls were started.")
            return 0
    if within_daily_limit and state is not None:
        budget = min(budget, _upkeep_budget(settings, state, origin))
        if not budget:
            print("Today's maintenance allowance is used. No review calls were started.")
            return 0
    store = Store.open(database_path())
    try:
        if not dry_run and not sync_usable(share_quietly(store)):
            print("The sync before maintenance failed. No review calls were started; try again later.")
            return 0
        run = None if dry_run else new_run_id()
        capture = None
        if not dry_run:
            _turn_call(turn, "working")
            capture = capture_turn_writes(store)
        with ledger.context(mode="user", trigger="maintain command"):
            report = maintain(
                memory=Memory(store, agent=MAINTENANCE_AGENT), reviewer=reviewer, state=state, budget=budget,
                dry_run=dry_run, run=run, origin=origin, still_ours=still_ours,
            )
        if run is not None:
            if within_daily_limit:
                report.budget_left = _upkeep_budget(settings, state, origin)
            elif reserve:
                report.budget_left = maintenance_reserve_left(settings, state, datetime.now(timezone.utc))
            changed = sum(report.changes.get(name, 0) for name in ("merged duplicate", "replaced outdated",
                                                                    "retired snapshot"))
            outcome = "stopped" if report.blocked else ("ok" if report.calls else "nothing to review")
            summary = (f"Maintenance stopped: {report.blocked}" if report.blocked
                       else f"Reviewed {report.calls} group(s) of memories: {changed} changed")
            journal.record(store, "maintenance", summary, outcome=outcome, agent=MAINTENANCE_AGENT, run=run,
                           details=maintenance_details(report))
            if report.blocked:
                journal.problem("maintenance", f"maintenance stopped: {report.blocked}")
            if settings.maintenance_calls_per_day and not report.turn_lost:
                _note_maintenance_pressure(store, report, ordinary_left=_upkeep_budget(settings, state, "maintenance"))
            _publish_under(turn, still_ours or (lambda: True), store, capture)
    finally:
        store.close()
    print(report.describe(dry_run=dry_run))
    return 1 if reserve and report.blocked else 0


def _remaining_budget(settings: LearnerSettings, state: LearnerState, *, used: int) -> int:
    """Calls left in this run, counting ``used`` so far, and today (``state`` already counts them)."""

    today = state.limited_calls_since(day_ago(datetime.now(timezone.utc)))
    return max(0, min(settings.max_calls_per_run - used, settings.max_calls_per_day - today))


def _upkeep_budget(settings: LearnerSettings, state: LearnerState, origin: str) -> int:
    """What is left today of background upkeep's own calls for ``origin``: maintenance, the catalog, or commands."""

    used = state.calls_since(day_ago(datetime.now(timezone.utc)), origins=(origin,))
    return max(0, upkeep_allowance(settings, origin) - used)


def _start_from_now(agent: str) -> int:
    """Mark an agent's existing session logs as read, so only new activity is learned.

    For history already captured elsewhere, such as knowledge imported from
    another system. A log that grows later is learned from this point on.
    """

    logs = codex_logs(stored=True) if agent == "codex" else claude_code_logs()
    moment = datetime.now(timezone.utc).isoformat()
    marked = 0
    try:
        with learner_lock():
            state = LearnerState()  # read under the lock, so a run that just saved is not undone
            for log in logs:
                try:
                    boundary = _line_boundary(log)
                except OSError:
                    continue
                entry = state.entry(log)
                if not source_held(entry) and int(entry.get("offset", 0)) < boundary:
                    # The final pass reads from the settled cursor, so it moves too; otherwise the final pass would
                    # read what the user chose to skip (review 2026-11-12). A quick-read stretch still waiting for
                    # its final review keeps its cursor, so what the quick pass saved is still decided.
                    # Whole positions, as learn() compares them: one record can hold several events.
                    quick = (int(entry.get("offset", 0) or 0), int(entry.get("event_index", 0) or 0))
                    settled = (int(entry.get(SETTLED, quick[0]) or 0), int(entry.get(SETTLED_EVENT_INDEX, 0) or 0))
                    unsettled = quick > settled
                    entry.update({"offset": boundary, "event_index": 0, "status": "baseline", "baseline_to": boundary,
                                  "updated_at": moment,
                                  **({} if unsettled else {SETTLED: boundary, SETTLED_EVENT_INDEX: 0})})
                    marked += 1
            state.save()
    except LockBusy:
        print("A learning run is in progress; try again when it finishes.")
        return 1
    print(f"Marked {marked} of {len(logs)} {agent} session log(s) as already read; only new activity will be learned.")
    return 0


def _catch_up(arguments: argparse.Namespace) -> int:
    from . import catchup

    since = arguments.since
    if since is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        print("knowitall2: --since takes a date like 2026-08-13.", file=sys.stderr)
        return 1
    if not arguments.catch_up:
        found = catchup.groups(since=since)
        if not found:
            print("No past sessions were skipped as already covered.")
            return 0
        print("Past sessions skipped as already covered, by folder (learn one with --catch-up FOLDER):")
        for group in found:
            print(f"  {group['sessions']:4} sessions, last active {group['last_active'][:10]}  {group['folder']}")
        return 0
    if arguments.estimate:
        sized = catchup.estimate(arguments.catch_up, since=since)
        print(f"{sized['sessions']} sessions under {arguments.catch_up}, about {sized['calls']} model calls.")
        return 0
    try:
        marked = catchup.catch_up(arguments.catch_up, since=since, max_calls=getattr(arguments, "max_calls", None))
    except LockBusy:
        print("A learning run is in progress; try again when it finishes.")
        return 1
    journal.record_standalone(
        "settings", f"Catching up on {marked} past sessions in {arguments.catch_up}", outcome="catch up", agent="cli",
        details={"folder": arguments.catch_up, "since": since, "sessions": marked},
    )
    print(f"Marked {marked} past session(s) under {arguments.catch_up} to be learned; learning reads them within "
          "its daily budget.")
    return 0


def _documents(arguments: argparse.Namespace, settings: LearnerSettings) -> int:
    """Learn from projects' own writing; the user starts it, so it waits for no daily limit."""

    import os

    from . import documents

    store = Store.open(database_path())
    try:
        chosen = documents.projects(store)
        if arguments.documents:
            wanted = os.path.normcase(os.path.normpath(arguments.documents))
            chosen = [(project, folder) for project, folder in chosen
                      if os.path.normcase(os.path.normpath(str(folder))) == wanted
                      or project.name.casefold() == arguments.documents.casefold()]
            if not chosen:
                print(f"knowitall2: no known project is called or kept in {arguments.documents}.", file=sys.stderr)
                return 1
        state = LearnerState()
        plans = []
        for project, folder in chosen:
            dossiers = documents.build(project, folder, documents.project_documents(folder),
                                       notes=documents.memory_notes(folder))
            plans.append((project, folder, dossiers, sum(1 for item in dossiers if not state.seen(item.fingerprint))))
        if arguments.estimate:
            for project, folder, dossiers, new in plans:
                print(f"  {new:3} calls  {project.name} ({folder})")
            print(f"About {sum(plan[3] for plan in plans)} model calls in all.")
            return 0
        if not settings.enabled:
            print("Learning is off; turn it on with `knowitall2 learn --enable`.")
            return 0
        extractor = primary_engine(settings, arguments.model)
        if extractor is None:
            print("knowitall2: neither Claude Code nor Codex was found.", file=sys.stderr)
            return 1
        limit = arguments.max_calls or WORK_CALLS_PER_RUN
        total = 0
        with learner_lock():
            state = LearnerState()
            for project, folder, dossiers, new in plans:
                if not new:
                    continue
                run = new_run_id()
                started = time.monotonic()
                moments.set_now({"since": moments.now_iso(), "doing": f"reading the documents of project {project.name}",
                                 "reason": "documents"})
                try:
                    report = documents.learn(Memory(store, agent=LEARNER_AGENT, record_events=False), state,
                                             extractor, dossiers, max_calls=limit, run=run)
                finally:
                    moments.set_now(None)
                record_learning_run(store, run, report, None, engine=extractor, seconds=time.monotonic() - started,
                                    trigger={"reason": "documents", "detail": project.name})
                summary = documents.describe(report)
                total += report.calls
                print(f"{project.name}: {summary['calls']} calls, {summary['kept']} memories kept"
                      + (f", {summary['deferred']} parts left for another run" if summary["deferred"] else ""))
                if report.blocked:
                    print(f"Stopped: {report.blocked}")
                    break
            if total:
                # File what was learned, so "What it knows" and briefings show it by system.
                run = new_run_id()
                # The user's own run: its filing is charged as the user's calls, not the background catalog's
                # daily allowance.
                filing = run_catalog(memory=Memory(store, agent=CATALOG_AGENT), engine=extractor, state=state,
                                     run=run, budget=min(10, max(1, total // 2)), origin="user", settings=settings)
                if filing.calls:
                    journal.record(store, "catalog", filing.describe(), outcome="stopped" if filing.blocked else "ok",
                                   agent=CATALOG_AGENT, run=run, details=filing.details())
        return 0
    except LockBusy:
        print("A learning run is in progress; try again when it finishes.")
        return 1
    finally:
        store.close()


def _session_key(log) -> str:
    """What names a session: the id at the end of a Codex rollout name, else the file stem."""

    return "-".join(log.stem.split("-")[-5:]) if is_codex_log(log) else log.stem


def _show(prefix: str) -> int:
    matches = [log for log in session_logs() if _session_key(log).startswith(prefix)]
    if len(matches) != 1:
        print(
            f"knowitall2: {len(matches)} session logs match {prefix!r}; give a longer session id.", file=sys.stderr,
        )
        return 1
    session, _ = read_session(matches[0])
    dossiers = build_dossiers(session)
    if not dossiers:
        print(f"Session {session.session_id} has nothing worth learning from.")
        return 0
    for dossier in dossiers:
        print(f"===== dossier {dossier.chunk + 1} of {len(dossiers)}: {len(dossier.text):,} characters =====")
        print(dossier.text)
    return 0


def _status(settings) -> str:
    from .availability import active
    from .engines import upkeep_target
    state = LearnerState()
    counts: dict[str, int] = {}
    for entry in state.logs.values():
        counts[str(entry.get("status"))] = counts.get(str(entry.get("status")), 0) + 1
    progress = ", ".join(f"{name} {count}" for name, count in sorted(counts.items())) or "none yet"
    phases = state.progress()
    try:
        from .provenance import waiting
        source_store = Store.open(database_path())
        try:
            source_pending = len(waiting(source_store))
        finally:
            source_store.close()
    except (OSError, sqlite3.Error, StoreError):
        source_pending = "unavailable"
    since = day_ago(datetime.now(timezone.utc))
    recent, limited = state.calls_since(since), state.limited_calls_since(since)
    override = state.calls_since(since, origins=("override",))
    paused = active(settings.backend)
    target = upkeep_target(settings, {name for name in BACKENDS if _engine_path(name)},
                           {name for name in BACKENDS if active(name)})
    choice = _engine_name(target) if target else ("waiting for an available agent" if settings.enabled else "off")
    return "\n".join([
        f"Learning: {'on' if settings.enabled else 'off'} "
        f"(backend {settings.backend}, model {settings.model or 'the engine default'})",
        f"Background budget: {settings.max_calls_per_run} calls per run, {settings.max_calls_per_day} per day "
        f"(learning from your work has no daily limit); "
        f"{recent} calls in the last 24 hours, {limited} of them toward the daily limit"
        + (f", {override} from runs past the daily limit (learn --ignore-daily-limit)" if override else ""),
        _routing_line(settings),
        f"Background upkeep on this computer: {choice}",
        f"Upkeep's own calls a day: maintenance {settings.maintenance_calls_per_day}, catalog "
        f"{settings.catalog_calls_per_day}, noting commands {settings.command_calls_per_day}",
        f"Sessions: {progress}",
        f"Quick passes complete: {phases['quick_done']}; final reviews needing retry: {phases['final_pending']}; "
        f"waiting for normal final review: {phases['awaiting_final']}",
        f"Memories awaiting source review: {source_pending}; transcript identity conflicts: "
        f"{phases['identity_conflicts']}; history repairs held: {phases['history_holds']}",
        *([f"Backend paused until {paused['retry_at']}: {paused['reason']}"] if paused else []),
        *(f"Chats waiting for {cover.NAMES[name]}: {cover.waiting(name)}"
          + (f"; {cover.NAMES[cover.other(name)]} learns them meanwhile, as you chose" if cover.covered(name) else
             " (`knowitall2 learn --waiting-chats catch-up` lets the other agent's engine learn them until it is back)")
          for name in cover.paused_engines() if not settings.api_active),
    ])
