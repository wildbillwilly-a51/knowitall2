"""Read-only health checks for a KnowItAll2 installation."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .agents import AGENT_NAMES, Check, adapter_for, probe_server, server_launch
from .agents.base import cli_command
from .agents.setup_state import setup_note, setup_state
from .paths import data_home, database_path, in_package_storage
from .secrets import find_secrets
from .store import SCHEMA_VERSION, Store, StoreError, inspect_database, inspect_maintenance, maintenance_pressure
from .update import update_command

# How many memories that look like secrets are named; the rest are counted.
_SECRETS_SHOWN = 20
# Maintenance without a model call for this long, while groups of memories wait for it, is worth a note.
MAINTENANCE_STALLED_DAYS = 3


def run_checks(*, agents: Iterable[str] | None = None, user_home: Path | None = None) -> list[Check]:
    """Every check; the agents named in ``agents`` in full, or else each agent that was set up here."""

    launch = server_launch()
    checks = [_python_check(), _fts5_check(), _location_check(), *_store_checks(), _sharing_check(),
              _engine_check(), _learning_progress_check(), _learning_backlog_check(), _maintenance_check(), _known_files_check(), *_conversation_checks(), *_refused_folder_checks(),
              *_cloud_folder_checks(),
              probe_server(launch)]
    from .connected import is_connected

    shared = user_home is None and is_connected()
    for name in agents or AGENT_NAMES:
        adapter = adapter_for(name, user_home=user_home)
        if agents is None:
            state = setup_state(adapter, user_home=user_home)
            if note := setup_note(adapter, state, shared=shared):
                checks.append(note)
                continue
        checks.extend(adapter.checks(launch))
    if user_home is None:
        checks.append(_app_check())
        from .learning.wakeup import check as learning_wakeup_check

        if wakeup := learning_wakeup_check():
            checks.append(wakeup)
    return checks


def _conversation_checks() -> list[Check]:
    """Conversation history, where the user turned it on or its file remains."""

    from .conversation_settings import active

    if not active():
        return []
    from .conversation_control import location, size_words, status

    found = status()
    kept = found["kept"] or {}
    detail = (f"{'on' if found['on'] else 'off, and what it kept remains'}; {kept.get('chats', 0)} chats, "
              f"{size_words(kept.get('bytes', 0))}" + (f"; {kept['waiting']} logs still to read" if kept.get("waiting") else "")
              + (f"; {kept['pending_deletions']} deletions wait for a sync" if kept.get("pending_deletions") else ""))
    if found["problem"]:
        return [Check("conversation history", False, found["problem"],
                      "Learning waits meanwhile, so it cannot learn from a chat you deleted. If this stays, the file is "
                      f"damaged: move {location()} away to start over; chats deleted from it could then be learned from again.")]
    return [Check("conversation history", True, detail)]


def _app_check() -> Check:
    """The KnowItAll2 app's shortcut, installed by setup."""

    from .app.shortcut import describe

    try:
        ok, detail, fix = describe()
    except Exception as exc:
        return Check("app shortcut", False, str(exc), f"Run: {cli_command('app', '--shortcut')}")
    return Check("app shortcut", ok, detail, fix)


def _engine_check() -> Check:
    """Whether learning, when it is on, can find an engine: either one will do (the user, 2026-11-15)."""

    from .learning.extractor import find_claude_cli, find_codex_cli
    from .learning.runner import describe_engine
    from .learning.state import load_settings

    settings = load_settings()
    if not settings.enabled:
        return Check("learning engine", True, "learning is off")
    found = {"Claude Code": find_claude_cli(), "Codex": find_codex_cli()}
    present = {name: path for name, path in found.items() if path is not None}
    if not present:
        return Check("learning engine", False, "learning is on, but neither Claude Code nor Codex was found on this "
                     "computer, so nothing new is learned",
                     "Make sure Claude Code or Codex is installed and opens, then run doctor again.")
    detail = "; ".join(f"{name} at {describe_engine(path)}" for name, path in present.items())
    missing = [name for name in found if name not in present]
    if missing:
        detail += f"; {missing[0]} not found, so its chats are learned by {next(iter(present))}"
    return Check("learning engine", True, detail)


def _learning_progress_check() -> Check:
    from .learning.state import LearnerState

    conflicts = LearnerState().progress()["identity_conflicts"]
    if conflicts:
        return Check("learning progress", False, f"{conflicts} transcript checkpoint conflict(s) held for review.",
                     "Preserve the checkpoints and prepare an alias recovery plan.")
    return Check("learning progress", True, "no recorded transcript checkpoint conflicts")


def _learning_backlog_check() -> Check:
    """Whether learning keeps up with the user's chats.

    On 2026-11-12 Codex chats from November 5 had still not been learned, crowded out of the daily budget by
    headless runs, and chats then asked the user again for what those chats had settled, while doctor called
    KnowItAll2 healthy.
    """

    import time
    from datetime import datetime, timezone

    from .learning.learner import SET_ASIDE_DAYS
    from .learning.learner import WAITED_LONG_DAYS as LEARNING_BEHIND_DAYS  # from then on it is served first
    from .learning.state import LearnerState, load_settings

    name = "learning backlog"
    settings = load_settings()
    if not settings.enabled:
        return Check(name, True, "learning is off")
    now = time.time()
    from .learning import cover

    found = LearnerState().backlog(quiet_before=now - settings.settle_minutes * 60,
                                   engine_waits=lambda agent: cover.waits_for(agent, settings))
    count, oldest, set_aside, held = found["waiting"], found["oldest"], found["set_aside"], found["held"]
    unreadable = found.get("unreadable", 0)
    parts = []
    if count and oldest is not None:
        since = datetime.fromtimestamp(oldest, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        parts.append(f"{count} chat(s) wait for learning; the longest-waiting has been quiet since {since}")
    if found["engine_wait"]:
        parts.append(f"{found['engine_wait']} chat(s) wait until the agent that did the work is back")
    if set_aside:
        parts.append(f"{set_aside} chat(s) were set aside without being learned after waiting {SET_ASIDE_DAYS} days")
    if held:
        parts.append(f"{held} chat(s) are held for a history repair")
    if unreadable:
        parts.append(f"{unreadable} chat(s) Codex compressed cannot be read")
    if not parts:
        return Check(name, True, "every quiet chat has been learned")
    detail = "; ".join(parts)
    behind = count and oldest is not None and now - oldest >= LEARNING_BEHIND_DAYS * 86400
    if not behind and not set_aside and not held and not unreadable:
        return Check(name, True, detail)
    fixes = []
    if behind:
        fixes.append(f"Run: {cli_command('learn', '--ignore-daily-limit')} to learn them now (it uses the learning "
                     "engine's usage; each run takes a share, so run it again until this line clears), or check "
                     "the learning engine and the daily limit in the app's Learning page.")
    if set_aside:
        fixes.append(f"Run: {cli_command('learn', '--catch-up')} to list the set-aside chats by folder, then the "
                     "same command with a folder after --catch-up to learn them.")
    if held:
        fixes.append("Held chats wait for their history repair, not for learning runs: finish or prepare the repair "
                     "(learn --history-plan, then --repair-history; see the testing guide).")
    if unreadable:
        from .learning.codex_store import DECODER_HINT

        fixes.append(f"Compressed chats wait, with their progress kept, until they can be read: {DECODER_HINT}.")
    return Check(name, False, f"learning is behind: {detail}, so new chats cannot use what those settled",
                 " ".join(fixes))


def _maintenance_check() -> Check:
    """Whether maintenance, when learning is on, still tidies memories while groups of them wait for it.

    Read from the journal's learning runs: on 2026-10-11 maintenance had made no call in 13 days while 181
    groups waited, and nothing said so.
    """

    from .learning.state import load_settings

    name = "maintenance"
    settings = load_settings()
    if not settings.enabled:
        return Check(name, True, "learning is off, and tidying up memories with it")
    if not settings.maintenance_calls_per_day:
        return Check(name, True, "automatic maintenance is off on this computer")
    path = database_path()
    if not path.exists():
        return Check(name, True, "nothing to tidy up yet")
    from .learning import cover

    if out := cover.main_engine_out(settings):
        detail = f"waits for {out['name']}, the main engine, out since {out['since']:%Y-%m-%d %H:%M} UTC"
        return Check(name, False, detail, cover.main_engine_help(out)) if out["late"] else Check(name, True, detail)
    try:
        found = inspect_maintenance(path)
    except StoreError as exc:
        return Check(name, True, f"could not read the journal: {exc}")
    last, waiting = found["last_call"], found["waiting"]
    when = last[:16].replace("T", " ") + " UTC" if last else "never"
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=MAINTENANCE_STALLED_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queue = found.get("queue")
    live, pressure_issues = _maintenance_readiness(path, settings, now, queue)
    if queue is not None:
        by_version = "fresh_versions" in queue
        units = "versions" if by_version else "groups"
        fresh_key = "unreviewed_versions" if "unreviewed_versions" in queue else f"fresh_{units}"
        fresh, periodic = queue[fresh_key], queue[f"periodic_{units}"]
        expiring_key = "expiring_unreviewed_versions"
        fresh -= queue.get(expiring_key, 0)
        subject = "record version(s)" if by_version else "group(s)"
        sampling = queue.get("sample_interval_days") is not None
        routine = ("eligible for sampling" if sampling else "eligible for routine rotation"
                   if by_version else "due for periodic recheck")
        requested = queue.get("requested_versions", 0) if by_version else 0
        counts = (f"{fresh} unreviewed record version(s), {requested} targeted recheck(s), and {periodic} {routine}"
                  if by_version else f"{fresh} {subject} with unreviewed versions and {periodic} {routine}")
        detail = (f"{counts} after the plan recorded {found['queue_at'][:16].replace('T', ' ')} UTC; "
                  f"last model call {when}")
        dates = ((queue.get("oldest_fresh_record"), "oldest last update of an actionable unreviewed record"
                  if by_version else "oldest unreviewed record dated"),
                 (queue.get("oldest_requested_record"), "oldest record awaiting a targeted recheck dated"),
                 (queue.get("oldest_periodic_due"), "oldest routine candidate eligible since"
                  if by_version else "oldest periodic recheck due"))
        for at, label in dates:
            if isinstance(at, str) and len(at) >= 10:
                detail += f"; {label} {at[:10]}"
        waiting = queue[f"waiting_{units}"]
        if waiting:
            detail += f"; {waiting} waiting for the scope to settle"
        if sampling:
            attempt = queue.get("last_sample_at")
            detail += f"; last sampling attempt {attempt[:10] if isinstance(attempt, str) else 'never'}"
        earlier = found.get("earlier_queue")
        issues = list(pressure_issues)
        if earlier and (expiring_key in queue) == (expiring_key in earlier):
            earlier_fresh = earlier[fresh_key] - earlier.get(expiring_key, 0)
            detail += (f"; on {earlier['at'][:10]} the counts were "
                       f"{earlier_fresh} and {earlier[f'periodic_{units}']}")
            if fresh > earlier_fresh:
                issues.append("the queue of unreviewed versions grew")
            if by_version and not sampling and periodic > earlier["periodic_versions"]:
                issues.append("the number eligible for routine rotation grew")
        else:
            detail += "; no comparable snapshot from about a week earlier"
        fresh_old = queue.get("oldest_fresh_record")
        week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
        if by_version and "ready_versions" not in queue and isinstance(fresh_old, str) and fresh_old[:10] < week_ago:
            issues.append("actionable unreviewed records are more than a week old")
        gave_up = queue[f"gave_up_{units}"]
        held = queue.get("held_versions", 0) if by_version else 0
        if held:
            detail += f"; {held} held by open questions"
        expiring = queue.get("expiring_versions", 0) if by_version else 0
        if expiring:
            detail += f"; {expiring} waiting for normal status expiry"
        alone = queue.get("alone_versions", 0) if by_version else 0
        if alone:
            detail += f"; {alone} have no other eligible record in their scope"
        missing = queue.get("missing_evidence_versions", 0) if by_version else 0
        if missing:
            issues.append(f"{missing} targeted recheck(s) are missing their triggering evidence")
        unresolved = queue.get("unresolved_corrections", 0) if by_version else 0
        if unresolved:
            issues.append(f"{unresolved} conflict(s) still need a checked correction")
        if gave_up:
            issues.append(f"{gave_up} {subject} stopped after repeated failures")
        fix = _pressure_fix(issues)
        actionable = queue.get("actionable_priority_versions") if sampling else None
        if actionable is None:
            actionable = fresh + requested + periodic - gave_up - held - missing
        if actionable > 0 and (last or "") < since and (found["first_run"] or since) < since:
            issues.append(f"no model call since {when}")
            fix = (f"Run: {cli_command('maintain')} to tidy up now, or check why upkeep "
                   "has not run in KnowItAll2 activity.")
        if issues:
            return Check(name, True, detail + live + "; " + "; ".join(issues), fix)
        return Check(name, True, detail + live)
    if not waiting or (last or "") >= since or (found["first_run"] or since) >= since:
        detail = f"last tidied up memories {when}" + (f"; {waiting} groups wait for it" if waiting else "")
        if pressure_issues:
            return Check(name, True, detail + live + "; " + "; ".join(pressure_issues),
                         _pressure_fix(pressure_issues))
        return Check(name, True, detail + live)
    return Check(
        name, True,
        f"tidying up memories (merging duplicates, settling outdated ones) has made no model call since {when}, "
        f"and {waiting} groups of memories wait for it" + live,
        f"Run: {cli_command('maintain')} to tidy up now; each run reviews a few groups, so run it again until "
        "none wait.",
    )


def _pressure_fix(issues: list[str]) -> str:
    """What to do about maintenance issues: an allowance used up while the queue grew is fixed by raising it."""

    from .learning.maintenance import ALLOWANCE_USED_UP

    if ALLOWANCE_USED_UP in issues:
        return ("Tidy-up's own daily calls ran out while its queue grew: raise \"Most tidy-up calls a day\" on "
                "KnowItAll2's Learning page (it is a status of the allowance, not a failure).")
    return "Review recent upkeep and its failures in KnowItAll2 activity."


def _maintenance_readiness(path: Path, settings, now: datetime, last_queue: dict | None) -> tuple[str, list[str]]:
    from .learning.maintenance import MAINTENANCE_AGENT, maintain, pressure_issues
    from .learning.state import LearnerState, day_ago, maintenance_reserve_left
    from .memory import Memory

    recent = {"growing_at_cap": False}
    try:
        state = LearnerState()
        used = state.calls_since(day_ago(now), origins=("maintenance",))
        reserve = maintenance_reserve_left(settings, state, now)
        with closing(Store.open_read_only(path)) as store:
            recent = maintenance_pressure(store.connection, now)
            memory = Memory(store, agent=MAINTENANCE_AGENT, record_events=False)
            report = maintain(memory=memory, reviewer=None, state=None, budget=0, dry_run=True)
            seen = report.observed_ready(state, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
            report.oldest_observed_ready = min(seen.values(), default=None)
            queue = report.queue_details()
    except Exception:
        return "; current readiness unavailable, showing the last recorded signals", pressure_issues(last_queue or {}, recent, now)
    detail = (f"; current queue has {queue['ready_versions']} ready and {queue['waiting_versions']} waiting to batch"
              f"; ordinary rolling budget {used}/{settings.maintenance_calls_per_day} used, reserve {reserve} available")
    if oldest := queue["oldest_observed_ready"]:
        detail += f"; oldest continuously observed ready since {oldest[:16].replace('T', ' ')} UTC"
    if recent["normal_days"] or recent["reserve"] or recent["manual"]:
        intake = f"{recent['intake']} newly observed" if recent["observations"] else "intake baseline pending"
        detail += (f"; recorded observations over the last seven days include {intake}, {recent['expired']} statuses expired, "
                   f"{recent['normal_completed']} completed in {recent['normal']} ordinary calls and "
                   f"{recent['reserve_completed']} completed in {recent['reserve']} reserve calls")
        if recent["manual"]:
            detail += f", plus {recent['manual_completed']} completed in {recent['manual']} manual calls"
    issues = pressure_issues(queue, recent, now)
    last_scan = (state.maintenance_observation or {}).get("at")
    cutoff = (now - timedelta(days=MAINTENANCE_STALLED_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if queue["ready_versions"] and (not isinstance(last_scan, str) or last_scan < cutoff):
        issues.append("ready work has no recent maintenance observation")
    return detail, issues


def _sharing_check() -> Check:
    """Whether memory is kept here only, or shared through a server that answers."""

    from . import connected

    if not connected.is_connected():
        return Check("shared memory", True, "kept on this computer only (not connected to a KnowItAll2 server)")
    healthy, lines = connected.describe_status()
    detail = " ".join(lines)
    if healthy:
        return Check("shared memory", True, detail)
    if "no longer accepts" in detail or "No agent here" in detail:
        fix = ("Make a new join code on the server's page (Add an agent) and run: "
               + cli_command("server", "connect", "<agent>", "--join-code", "<code>"))
    elif "rejected change" in detail:
        fix = "Review them with: " + cli_command("sync", "--rejections")
    elif "cannot be reached" in detail:
        fix = "Check that the KnowItAll2 server is running and reachable; memories saved here are sent when it is back."
    else:
        fix = "Run " + cli_command("sync") + " to see the error the last sync met."
    return Check("shared memory", False, detail, fix)


def _known_files_check() -> Check:
    """The knowledge files in projects: on or off, where written, and any project where search may not see them."""

    from . import known

    name = "knowledge files"
    if not known.enabled():
        return Check(name, True, "off; `knowitall2 known --on` writes them into each project again")
    status = known.read_status()
    if status.get("failed"):
        return Check(name, True, f"the last refresh failed ({status.get('failed_at')}): {status['failed']}; the "
                                 "files are written again after the next change to memories",
                     f"Run: {cli_command('known')} to try now and see the error")
    if not status.get("at"):
        return Check(name, True, "not written yet; they are written after the next change to memories",
                     f"Run: {cli_command('known')} to write them now")
    folders = status.get("folders") or []
    detail = f"in {len(folders)} project folders ({known.FOLDER}/), last written {status['at']}"
    problems = [*status.get("problems", []), *status.get("notes", [])]
    if problems:
        return Check(name, True, detail + "; " + "; ".join(problems[:3]) +
                     (f"; and {len(problems) - 3} more" if len(problems) > 3 else ""),
                     f"See the notes above; then run: {cli_command('known')}")
    return Check(name, True, detail)


def _refused_folder_checks() -> list[Check]:
    """A note for each project folder the knowledge files should be in but the last refresh refused, with
    why and what to do: six projects kept stale files for days, and nothing said so (release-candidate
    review, R-M3)."""

    from . import known

    if not known.enabled():
        return []
    refused = known.read_status().get("refused")
    checks = []
    for item in refused if isinstance(refused, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("folder"), str):
            continue
        root = item["folder"]
        folder = str(Path(root) / known.FOLDER)
        why, fix = {
            "link": (f"{folder} is a link, or holds one, and KnowItAll2 never writes through a link",
                     f"Delete the link (what it points to is kept), then run: {cli_command('known')}"),
            "tracked": (f"Git tracks {known.FOLDER}/ there, so it is the repository's own",
                        f"If those files are KnowItAll2's, untrack them (git -C \"{root}\" rm -r --cached "
                        f"{known.FOLDER}) and commit, then run: {cli_command('known')}"),
            "git": (f"Git could not be run there to check that it does not track {known.FOLDER}/",
                    f"Check that Git works there (run: git -C \"{root}\" status), then run: {cli_command('known')}"),
        }.get(item.get("reason"), (
            f"{folder} was not written by KnowItAll2, or its {known.INDEX} is empty or damaged",
            f"If it holds only KnowItAll2's old files, delete that folder, then run: {cli_command('known')}"))
        checks.append(Check("knowledge files", True, f"not written in {root}: {why}", fix))
    held = known.read_status().get("held")
    for item in held if isinstance(held, list) else []:
        # A synced folder has its own note (``_cloud_folder_checks``); a package or image says what to add.
        if isinstance(item, dict) and isinstance(item.get("folder"), str) and "cloud" not in str(item.get("reason")):
            why, _, fix = str(item.get("reason")).partition("; ")
            checks.append(Check("knowledge files", True, f"not written in {item['folder']}: {why}",
                                (fix[:1].upper() + fix[1:] + ".") if fix else None))
    return checks


def _cloud_folder_checks(*, home: Path | None = None) -> list[Check]:
    """A note naming the project folders agents work in that OneDrive, Dropbox, Google Drive, or iCloud keeps
    in sync, so they can be moved; nothing when there are none."""

    from . import known

    synced = [place.rstrip("\\/") for place in known.synced_places(home)]
    found = []
    for folder in sorted(known.worked_folders()):
        if any(folder == place or folder.startswith(place + os.sep) for place in synced):
            try:
                found.append(str(Path(folder).resolve(strict=True)))
            except OSError:
                continue   # a folder since deleted or moved is no longer anywhere (seen 2026-10-12)
    if not found:
        return []
    written = "KnowItAll2 writes no knowledge files there" if not known._synced_allowed() else (
        "knowledge files are written there, as config.json allows")
    return [Check("project folders", True,
                  f"{len(found)} project folder{'s are' if len(found) > 1 else ' is'} in a folder that a cloud "
                  f"service keeps in sync ({written}): {'; '.join(found)}",
                  f"Move {'these projects' if len(found) > 1 else 'this project'} to a folder on this computer that "
                  "is not synced, and open it from there.")]


def _python_check() -> Check:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info < (3, 12):
        return Check("Python", False, f"{version} at {sys.executable}", "Install Python 3.12 or later.")
    return Check("Python", True, f"{version} at {sys.executable}")


def _fts5_check() -> Check:
    try:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5 (text)")
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return Check("SQLite full-text search", False, str(exc), "Use a Python build whose SQLite includes FTS5.")
    return Check("SQLite full-text search", True, f"FTS5 available (SQLite {sqlite3.sqlite_version})")


def _location_check() -> Check:
    """Fail when data or code sits in an app's private package storage on Windows."""

    code_root = Path(__file__).resolve().parents[1]
    trapped = [
        f"{label} ({os.path.realpath(path)})"
        for label, path in (("memories", data_home()), ("KnowItAll2 code", code_root))
        if in_package_storage(path)
    ]
    if trapped:
        return Check(
            "storage location", False,
            "inside a Windows app's private package storage: " + "; ".join(trapped)
            + ". Other agents cannot see it, and it is deleted if that app is uninstalled.",
            "Reinstall KnowItAll2 into %USERPROFILE%\\.knowitall2 by following docs/install-for-agents.md.",
        )
    return Check("storage location", True, f"memories in {data_home()}; code in {code_root}")


def _store_checks() -> list[Check]:
    """The memory store, looked at read-only (doctor never upgrades, repairs or writes it), and whether
    any memory in it now looks like a secret."""

    path = database_path()
    if not path.exists():
        return [Check("memory store", True, f"not created yet; it will be created at {path} on first use")]
    try:
        found = inspect_database(path)
    except StoreError as exc:
        return [Check("memory store", False, str(exc), _store_fix(exc.reason, path))]
    version = found["schema_version"]
    later = f" (schema {version}; KnowItAll2 upgrades it the next time it opens it)" if (
        version is not None and version < SCHEMA_VERSION) else ""
    return [Check("memory store", True, f"{found['active']} active memories in {path}{later}"),
            _secrets_check(found["memories"])]


def _store_fix(reason: str, path: Path) -> str:
    """What to do about a store that cannot be used; only an unreadable one is set aside."""

    if reason == "newer_schema":
        return ("The memories are safe. This copy of KnowItAll2 is older than the one that last opened them: update it "
                f"(run: {update_command()}), or run doctor with the KnowItAll2 your agents use.")
    if reason == "no_fts5":
        return "Use a Python build whose SQLite includes FTS5 full-text search (python.org builds do), then set up again."
    if reason == "busy":
        return "Another KnowItAll2 process is using the memory store; wait a moment, then run doctor again."
    if reason == "unreadable":
        return (f"Move {path} aside and let KnowItAll2 create a new one. If this computer shares memory through a "
                "KnowItAll2 server, the server's copy comes back with the next sync; otherwise a backup beside it "
                f"({path.stem}.*backup*.db, made before a schema upgrade or connecting to a server) can take its place.")
    return (f"Check that you can read and write {path} and its folder (permissions, free disk space, or another "
            "program holding it), then run doctor again.")


def _secrets_check(memories: list[tuple[str, str]]) -> Check:
    """Memories saved before the secret screening knew their shape, by id and kind only.

    ``memories`` are (id, the text ``remember`` screens). A note, not a
    failure, and nothing is changed: only the user can tell whether one
    really holds a secret.
    """

    held = []
    for record_id, screened in memories:
        findings = find_secrets(screened)
        if findings:
            held.append(f"{record_id} ({', '.join(sorted({finding.kind for finding in findings}))})")
    if not held:
        return Check("secrets in memories", True, "no active memory looks like it holds a secret")
    shown = "; ".join(held[:_SECRETS_SHOWN])
    if len(held) > _SECRETS_SHOWN:
        shown += f"; and {len(held) - _SECRETS_SHOWN} more"
    count = ("1 active memory looks like it" if len(held) == 1
             else f"{len(held)} active memories look like they")
    return Check(
        "secrets in memories", True, f"{count} may hold a secret: {shown}",
        "Look at each one in the KnowItAll2 app and forget any that holds a secret (knowitall2 forget <id>), "
        "then save where the secret is kept instead. doctor changes nothing itself.",
    )
