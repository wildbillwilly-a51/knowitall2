"""Codex adapter: an MCP entry in ``config.toml``, the knowitall2 Skill, session hooks, and a block in AGENTS.md.

- In ``config.toml``, KnowItAll2 edits only the tables of its own server
  entry, found by their headers and recognized by what they start (a Python
  running ``-m knowitall2 serve``), never by comment markers: Codex rewrites
  the file and moves or drops comments. Setup rewrites the entry where its
  first table was; uninstall removes every table of it. Keys and tables of
  the entry that setup does not write, such as ``enabled`` or a tool's
  approval, are kept. Every other byte of the file is preserved, and the
  edited file is validated before it replaces the original. No copy of the
  file is made, because agent configuration can hold other servers' credentials.
- A short block in the user's global ``AGENTS.md`` (or ``AGENTS.override.md``
  when there is one, since Codex then reads only that) makes KnowItAll2 part
  of how every chat orients itself.
- The SessionStart, Stop, UserPromptSubmit, and PostToolUse hooks are entries in ``hooks.json`` that run a
  small launcher in the KnowItAll2 data home. Codex hands hook commands to the
  session shell (PowerShell or cmd on Windows), so the Windows command avoids
  quoting: it uses the short form of folders whose names contain spaces. When
  a path has a character that one of those shells would misread (such as
  ``'`` or ``&``), no command works in both, and the hooks are left out.
  Codex runs a hook only after the user has trusted it once with ``/hooks``.
  Such a command cannot test for a missing launcher, so uninstalling leaves
  the launcher in place, doing nothing, for chats still open with the hooks.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import shlex
import string
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any

from ..files import is_file, read_bytes, read_text, short_path as _short_path, write_text_over
from ..paths import data_home
from . import instructions
from .base import (
    SERVER_NAME,
    AgentAdapter,
    AgentError,
    Check,
    JsonFile,
    ServerLaunch,
    cli_command,
    ensure_skill_installable,
    install_skill,
    json_object,
    launch_matches,
    launcher_matches,
    remove_skill,
    render_hook_launcher,
    skill_check,
    write_hook_launcher,
    write_text_atomic,
)

# A label above KnowItAll2's server entry, for a person reading the file; nothing depends on it.
LABEL = "# knowitall2: written by `knowitall2 setup codex`; remove with `knowitall2 uninstall codex`"
# Before 0.14.8 the entry sat between these lines. Codex treats a comment above a table as part of that table, so
# deleting and re-adding the entry dropped BEGIN and left END (GitHub issue 2), and Codex inserts new tables above
# the file's last comment, inside the block. The entry is now found by its tables; setup removes these lines.
LEGACY_BEGIN = "# BEGIN knowitall2 (managed by `knowitall2 setup codex`; remove with `knowitall2 uninstall codex`)"
LEGACY_END = "# END knowitall2"
HOOK_LAUNCHER = "codex_session_start.py"
HOOK_MATCHER = "startup|resume|clear|compact"
HOOK_TIMEOUT_SECONDS = 30
HOOK_STATUS = "Loading KnowItAll2 memory"
INERT_LAUNCHER = ('"""Left by `knowitall2 uninstall codex` for Codex chats still open with its hooks: '
                  'it does nothing."""\nraise SystemExit(0)\n')
# Session start adds the briefing; a turn's end learns after a commit and shows
# what was learned; the user's message adds what is new since the chat began;
# after each shell command, the tool rules and lessons it calls for (``commands``,
# 0.11.2: the hook test of 2026-10-15 found Codex runs PostToolUse after every
# shell command, with tool_name "Bash", and gives the model its additionalContext).
# Codex has no hook for a session's end.
HOOK_EVENTS = ("SessionStart", "Stop", "UserPromptSubmit", "PostToolUse")
_EVENT_ARGUMENTS = {"SessionStart": [], "Stop": ["stop"], "UserPromptSubmit": ["prompt-submit"],
                    "PostToolUse": ["command"]}
_EVENT_WORDS = {"SessionStart": "session-start", "Stop": "end-of-turn", "UserPromptSubmit": "message",
                "PostToolUse": "after-command"}
_TRUST_NAMES = {"SessionStart": "session_start", "Stop": "stop", "UserPromptSubmit": "user_prompt_submit",
                "PostToolUse": "post_tool_use"}
_EVENT_TIMEOUTS = {"SessionStart": HOOK_TIMEOUT_SECONDS, "Stop": 15, "UserPromptSubmit": 10, "PostToolUse": 5}
_WRITE_ATTEMPTS = 3


class CodexAdapter(AgentAdapter):
    name = "codex"
    display_name = "Codex"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self.user_home = user_home
        if user_home is not None:
            self.home = user_home / ".codex"
        else:
            configured = os.environ.get("CODEX_HOME")
            self.home = Path(configured).expanduser() if configured else Path.home() / ".codex"
        self.config_path = self.home / "config.toml"
        self.skills_dir = self.home / "skills"
        self.hooks_path = self.home / "hooks.json"
        self._hooks = JsonFile(self.hooks_path)
        self._hooks_skipped: str | None = None

    def installed(self) -> bool:
        return self.home.is_dir()

    def has_registration_or_hooks(self) -> bool:
        try:
            text = self._read_config()
            parsed = _parse(text, self.config_path)
            servers = parsed.get("mcp_servers")
            if isinstance(servers, dict) and _own_entry(servers.get(SERVER_NAME)):
                return True
            # Recognize legacy owned markers even when their registration is damaged.
            if (LEGACY_BEGIN in text or LEGACY_END in text) and _find_ours(
                    text, parsed, self.config_path).markers is not None:
                return True
        except (AgentError, OSError):
            pass
        try:
            settings = self._hooks.load()[1]
            return any(_find_hooks(_event_groups(settings, event, self.hooks_path)) for event in HOOK_EVENTS)
        except (AgentError, OSError):
            return False

    @property
    def instructions_path(self) -> Path:
        override = self.home / "AGENTS.override.md"
        return override if override.is_file() else self.home / "AGENTS.md"

    def restart_hint(self) -> str:
        doctor = f"then run `{cli_command('doctor')}` to confirm the registration."
        if self._hooks_skipped:
            return f"Start a new Codex session to load KnowItAll2, {doctor}"
        return ("Start Codex, open /hooks and trust the KnowItAll2 SessionStart, Stop, UserPromptSubmit, and PostToolUse "
                "hooks once, " + doctor)

    def preflight(self, launch: ServerLaunch | None = None) -> None:
        if not self.installed():
            raise AgentError(f"Codex does not appear to be installed: {self.home} does not exist.")
        ensure_skill_installable(self.skills_dir)
        hooks = self._hooks.load()[1]
        for event in HOOK_EVENTS:
            _event_groups(hooks, event, self.hooks_path)
        text = self._read_config()
        parsed = _parse(text, self.config_path)
        _foreign_server_check(parsed, self.config_path)
        if launch is not None:
            # The same plan setup carries out, so a one-use join code is spent only when setup can finish.
            _registration(text, parsed, launch, self.config_path)
        instructions.ensure_editable(self.instructions_path)

    def tidy_needed(self) -> bool:
        """Whether config.toml still holds the old BEGIN/END lines around a working entry: update removes them."""

        try:
            text = self._read_config()
            parsed = _parse(text, self.config_path)
            entry = (parsed.get("mcp_servers") or {}).get(SERVER_NAME)
            return not (entry is not None and _foreign_entry(entry)) and \
                _find_ours(text, parsed, self.config_path).markers is not None
        except AgentError:
            return False

    def setup(self, launch: ServerLaunch) -> list[str]:
        self.preflight(launch)
        changes = [change for change in (self._register_server(launch), self._install_hook(launch)) if change]
        skill_change = install_skill(self.skills_dir)
        if skill_change:
            changes.append(skill_change)
        instructions_change = instructions.install(self.instructions_path)
        if instructions_change:
            changes.append(instructions_change)
        return changes

    def uninstall(self) -> list[str]:
        # Codex reads only AGENTS.override.md when there is one, but the block may also be
        # in AGENTS.md from before that file appeared: remove it from both.
        instruction_files = [self.home / "AGENTS.override.md", self.home / "AGENTS.md"]
        for path in instruction_files:
            instructions.ensure_editable(path)
        server_change = self._unregister_server()
        hook_change = self._remove_hook()
        if hook_change and self.user_home is None:
            # A Codex chat open since before keeps running the hooks until Codex reloads them, and the Windows
            # command cannot test for a missing file: the launcher stays, doing nothing. The data home is left
            # alone when testing against another home.
            write_text_atomic(hook_launcher_path(), INERT_LAUNCHER)
        changes = [change for change in (server_change, hook_change) if change]
        skill_change = remove_skill(self.skills_dir)
        if skill_change:
            changes.append(skill_change)
        for path in instruction_files:
            instructions_change = instructions.remove(path)
            if instructions_change:
                changes.append(instructions_change)
        return changes

    def _register_server(self, launch: ServerLaunch) -> str | None:
        for _ in range(_WRITE_ATTEMPTS):
            text = self._read_config()
            plan = _registration(text, _parse(text, self.config_path), launch, self.config_path)
            if plan is None:
                return None
            # Codex may have saved its settings meanwhile; then start again from what it wrote.
            if self._read_config() == text and write_text_over(self.config_path, text, plan[0]):
                return plan[1]
        raise AgentError(f"{self.config_path} kept changing while setup ran; close Codex and run setup again.")

    def _unregister_server(self) -> str | None:
        for _ in range(_WRITE_ATTEMPTS):
            if not self.config_path.is_file():
                return None
            text = self._read_config()
            original = _parse(text, self.config_path)
            entry = (original.get("mcp_servers") or {}).get(SERVER_NAME)
            if entry is not None and _foreign_entry(entry):
                return None   # another program's entry, and the file, are left exactly as they are
            found = _find_ours(text, original, self.config_path)
            if entry is None and found.markers is None:
                return None
            # Every table of the entry goes: one left with no command would stop Codex from loading its settings.
            updated = found.markers if entry is None else found.removed()
            parsed = _parse(updated, self.config_path, after_edit=True)
            if SERVER_NAME in (parsed.get("mcp_servers") or {}):
                raise AgentError(f"Part of mcp_servers.{SERVER_NAME} in {self.config_path} is not in a table of its own, "
                                 "so it cannot be removed safely; nothing was changed. Remove those lines by hand.")
            if _without_ours(parsed) != _without_ours(original):
                raise AgentError("Removing KnowItAll2 would change other Codex settings; nothing was changed.")
            if self._read_config() != text:
                continue
            if updated.strip():
                write_text_atomic(self.config_path, updated)
            else:
                # Only KnowItAll2's entry was in the file; Codex treats a
                # missing config the same as an empty one.
                self.config_path.unlink()
            if entry is None:
                return f"removed the old KnowItAll2 marker lines from {self.config_path}"
            if "command" in entry:
                return f"removed the knowitall2 MCP server from {self.config_path}"
            return f"removed the mcp_servers.{SERVER_NAME} settings left in {self.config_path}"
        raise AgentError(f"{self.config_path} kept changing; close Codex and run uninstall again.")

    def checks(self, launch: ServerLaunch) -> list[Check]:
        if not self.installed():
            return [Check("Codex", True, f"not installed ({self.home} not found); skipped")]
        try:
            text = self._read_config()
            parsed = _parse(text, self.config_path)
            entry = (parsed.get("mcp_servers") or {}).get(SERVER_NAME)
            if not (entry is not None and _foreign_entry(entry)):
                _registration(text, parsed, launch, self.config_path)   # promise a setup only if it could finish
        except AgentError as exc:
            return [Check("Codex config", False, str(exc), f"Fix {self.config_path}, then run: {self.setup_command()}")]
        if entry is not None and _foreign_entry(entry):
            registration = Check("Codex registration", False,
                                 f"mcp_servers.{SERVER_NAME} in {self.config_path} starts another program",
                                 f"Remove or rename that entry, then run: {self.setup_command()}")
        elif entry is None:
            registration = Check("Codex registration", False, "KnowItAll2 is not registered", f"Run: {self.setup_command()}")
        elif not launch_matches(entry, launch):
            registration = Check(
                "Codex registration", False,
                "registered with a different Python or options than this installation",
                f"Run: {self.setup_command()}",
            )
        elif not Path(str(entry.get("command"))).is_file():
            registration = Check(
                "Codex registration", False, f"the registered Python is missing: {entry.get('command')}",
                f"Run: {self.setup_command()}",
            )
        else:
            registration = Check("Codex registration", True, f"registered in {self.config_path}")
        return [registration, self._hook_check(launch), skill_check(self, self.skills_dir),
                instructions.check(self.display_name, self.instructions_path, f"Run: {self.setup_command()}")]

    # Hooks ----------------------------------------------------------------

    def refresh_hook_launcher(self, launch: ServerLaunch) -> str | None:
        launcher = hook_launcher_path()
        if write_hook_launcher(launcher, launch, "codex", create=False):
            return f"refreshed the KnowItAll2 session hook launcher at {launcher}"
        return None

    def _install_hook(self, launch: ServerLaunch) -> str | None:
        self._hooks_skipped = hooks_unavailable(launch)
        if self._hooks_skipped:
            # A hook command that one of Codex's shells would misread could run something else.
            removed = self._remove_hook()
            hook_launcher_path().unlink(missing_ok=True)
            skipped = (f"did not add the KnowItAll2 session hooks: {self._hooks_skipped}. Codex still reaches "
                       "KnowItAll2 through its tools, but without the automatic briefing or learning after a commit")
            return f"{removed}; {skipped}" if removed else skipped
        launcher = hook_launcher_path()
        launcher_changed = write_hook_launcher(launcher, launch, "codex")
        for _ in range(_WRITE_ATTEMPTS):
            text, data = self._hooks.load()
            if all(_find_hooks(_event_groups(data, event, self.hooks_path)) == [hook_entry(launch, event)]
                   for event in HOOK_EVENTS):
                return f"refreshed the KnowItAll2 session hook launcher at {launcher}" if launcher_changed else None
            json_object(data, "hooks", self.hooks_path)
            for event in HOOK_EVENTS:
                groups = _event_groups(data, event, self.hooks_path)
                fields = {"matcher": HOOK_MATCHER} if event == "SessionStart" else {}
                _put_our_hook(groups, hook_entry(launch, event), fields)
                data.setdefault("hooks", {})[event] = groups
            if self._hooks.write_if_unchanged(text, data):
                persisted = self._hooks.load()[1]
                if any(_find_hooks(_event_groups(persisted, event, self.hooks_path)) != [hook_entry(launch, event)]
                       for event in HOOK_EVENTS):
                    raise AgentError(f"The KnowItAll2 session hooks did not persist in {self.hooks_path}; run setup again.")
                return f"added the KnowItAll2 session hooks to {self.hooks_path} (trust them once in Codex with /hooks)"
        raise AgentError(f"{self.hooks_path} kept changing while setup ran; close Codex and run setup again.")

    def _remove_hook(self) -> str | None:
        change = None
        if self.hooks_path.is_file():
            for _ in range(_WRITE_ATTEMPTS):
                text, data = self._hooks.load()
                if not any(_find_hooks(_event_groups(data, event, self.hooks_path)) for event in HOOK_EVENTS):
                    break
                hooks = data["hooks"]
                for event in HOOK_EVENTS:
                    groups = _event_groups(data, event, self.hooks_path)
                    _drop_our_hooks(groups)
                    if groups:
                        hooks[event] = groups
                    else:
                        hooks.pop(event, None)
                if not hooks:
                    data.pop("hooks")
                if self._hooks.write_if_unchanged(text, data):
                    change = f"removed the KnowItAll2 session hooks from {self.hooks_path}"
                    break
            else:
                raise AgentError(f"{self.hooks_path} kept changing; close Codex and run uninstall again.")
        return change

    def _hook_check(self, launch: ServerLaunch) -> Check:
        name = "Codex session hook"
        try:
            data = self._hooks.load()[1]
            found = {event: _find_hooks(_event_groups(data, event, self.hooks_path)) for event in HOOK_EVENTS}
        except AgentError as exc:
            return Check(name, False, str(exc), "Fix or restore that file, then run setup again.")
        skipped = hooks_unavailable(launch)
        if skipped and any(found.values()):
            return Check(name, False, f"the hooks registered cannot run as intended: {skipped}",
                         f"Run: {self.setup_command()}")
        if skipped:
            return Check(name, True, f"not added: {skipped}. Codex reaches KnowItAll2 through its tools, without the "
                                     "automatic briefing or learning after a commit")
        launcher = hook_launcher_path()
        for event in HOOK_EVENTS:
            if found[event] != [hook_entry(launch, event)]:
                what = _EVENT_WORDS[event]
                detail = f"the {what} hook is not installed" if not found[event] else (
                    f"the {what} hook is installed with different options than this installation")
                return Check(name, False, detail, f"Run: {self.setup_command()}")
        if not is_file(launcher) or not launcher_matches(read_text(launcher), launch, "codex"):
            return Check(name, False, f"the hook launcher is missing or outdated: {launcher}", f"Run: {self.setup_command()}")
        untrusted = [_EVENT_WORDS[event] for event in HOOK_EVENTS if not self._hook_trusted(event)]
        if not untrusted:
            return Check(name, True, f"installed in {self.hooks_path} and trusted in Codex")
        noun = "hook once you trust it" if len(untrusted) == 1 else "hooks once you trust them"
        named = untrusted[0] if len(untrusted) == 1 else (
            f"{untrusted[0]} and {untrusted[1]}" if len(untrusted) == 2 else f"{', '.join(untrusted[:-1])}, and {untrusted[-1]}")
        return Check(name, True, f"installed in {self.hooks_path}; Codex runs the {named} "
                                 f"{noun} with /hooks")

    def _hook_trusted(self, event: str = "SessionStart") -> bool:
        """Whether Codex recorded trust for the hook at KnowItAll2's position in hooks.json.

        Codex keys trust by file, event, group, and position, with a hash of the
        definition; a changed definition needs trusting again.
        """

        try:
            groups = _event_groups(self._hooks.load()[1], event, self.hooks_path)
            state = ((_parse(self._read_config(), self.config_path).get("hooks") or {}).get("state") or {})
        except AgentError:
            return False
        for group_index, group in enumerate(groups):
            hooks = group.get("hooks") if isinstance(group, dict) else None
            for hook_index, hook in enumerate(hooks if isinstance(hooks, list) else []):
                if _is_our_hook(hook):
                    position = f":{_TRUST_NAMES[event]}:{group_index}:{hook_index}"
                    return any(
                        isinstance(value, dict) and value.get("trusted_hash") and str(key).endswith(position)
                        and os.path.normcase(str(key)[: -len(position)]) == os.path.normcase(str(self.hooks_path))
                        for key, value in state.items()
                    )
        return False

    def _read_config(self) -> str:
        try:
            return read_bytes(self.config_path).decode("utf-8")
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as exc:
            raise AgentError(f"cannot read {self.config_path}: {exc}") from exc


def hook_launcher_path() -> Path:
    return data_home() / "hooks" / HOOK_LAUNCHER


def hook_entry(launch: ServerLaunch, event: str = "SessionStart") -> dict[str, Any]:
    """The hook for this platform: a POSIX shell command, plus a Windows variant on Windows."""

    launcher = hook_launcher_path()
    extra = _EVENT_ARGUMENTS[event]
    entry: dict[str, Any] = {"type": "command", "command": shlex.join([launch.command, "-B", str(launcher), *extra])}
    if sys.platform == "win32":
        command = windows_command(launch.command, str(launcher))
        if command is None:
            raise AgentError(f"No Windows command runs the KnowItAll2 hook: {hooks_unavailable(launch)}.")
        entry["commandWindows"] = " ".join([command, *extra])
    if event == "SessionStart":
        entry.update({"timeout": HOOK_TIMEOUT_SECONDS, "statusMessage": HOOK_STATUS})
    else:
        # No status message: these hooks run on every turn and are quick.
        entry["timeout"] = _EVENT_TIMEOUTS[event]
    return entry


def windows_command(python: str, launcher: str | PurePath, *, shorten=None) -> str | None:
    """A command PowerShell and cmd both run as intended, or None when there is none.

    Paths are written without quotes, using the short (8.3) form of any folder
    whose name has a space; file names keep their long form. Without short
    names, PowerShell's call operator is used, since Codex prefers PowerShell.
    Any other character must be plain to both shells: short names keep
    characters such as ' & $ % ( ), which PowerShell or cmd reads as part of
    the command, and no quoting works in both.
    """

    shorten = shorten or _short_path
    parts = [_without_spaces(PureWindowsPath(python), shorten), _without_spaces(PureWindowsPath(launcher), shorten)]
    if all(part is not None for part in parts):
        # What counts is the command as written: "Program Files (x86)" is C:\PROGRA~2, which both shells run.
        return f"{parts[0]} -B {parts[1]}" if all(_plain(part) for part in parts) else None
    if not all(_plain(str(path).replace(" ", "")) for path in (python, launcher)):
        return None
    return f"& {_powershell_quote(python)} -B {_powershell_quote(str(launcher))}"


def hooks_unavailable(launch: ServerLaunch) -> str | None:
    """Why the session hooks cannot be registered on this computer, or None when they can."""

    if sys.platform != "win32":
        return None
    launcher = str(hook_launcher_path())
    if windows_command(launch.command, launcher) is not None:
        return None
    misread = [path for path in (launch.command, launcher) if not _plain(path.replace(" ", ""))] or [launch.command]
    return (f"{' and '.join(misread)} {'contains' if len(misread) == 1 else 'contain'} a character (such as ', &, $ "
            "or %) that PowerShell or cmd would read as part of the command, and no hook command works in both")


# What PowerShell and cmd both read as part of a plain word, besides letters and digits outside ASCII.
_PLAIN = frozenset(string.ascii_letters + string.digits + "._~:\\-")


def _plain(text: str) -> bool:
    return all(character in _PLAIN or (not character.isascii() and character.isalnum()) for character in text)


def _without_spaces(path: PureWindowsPath, shorten) -> str | None:
    if " " not in str(path):
        return str(path)
    if " " in path.name:
        return None
    folder = shorten(str(path.parent))
    if not folder or " " in folder:
        return None
    return str(PureWindowsPath(folder) / path.name)


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_our_hook(hook: object) -> bool:
    return isinstance(hook, dict) and any(HOOK_LAUNCHER in str(hook.get(key) or "") for key in ("command", "commandWindows"))


def _event_groups(data: dict[str, Any], event: str, path: Path) -> list[Any]:
    groups = json_object(data, "hooks", path).get(event)
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise AgentError(f"{path} has a {event} value that is not a list; nothing was changed.")
    return groups


def _find_hooks(groups: list[Any]) -> list[dict[str, Any]]:
    return [
        hook
        for group in groups if isinstance(group, dict) and isinstance(group.get("hooks"), list)
        for hook in group["hooks"] if _is_our_hook(hook)
    ]


def _put_our_hook(groups: list[Any], hook: dict[str, Any], fields: dict[str, Any]) -> None:
    """Put KnowItAll2's hook where it already is, or in a new group at the end when there is none.

    Codex keys its trust in each hook by its group's and its own position, so
    replacing the hook in place keeps the user's hook groups after it where
    they were, and trusted. A second copy of KnowItAll2's hook is removed.
    """

    placed = False
    index = 0
    while index < len(groups):
        group = groups[index]
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if isinstance(hooks, list) and any(_is_our_hook(item) for item in hooks):
            if placed:
                group["hooks"] = [item for item in hooks if not _is_our_hook(item)]
            elif all(_is_our_hook(item) for item in hooks):
                group = groups[index] = {**group, **fields, "hooks": [hook]}
            else:
                position = next(number for number, item in enumerate(hooks) if _is_our_hook(item))
                group["hooks"] = [item for item in hooks if not _is_our_hook(item)]
                group["hooks"].insert(position, hook)
            placed = True
            if not group["hooks"]:
                del groups[index]
                continue
        index += 1
    if not placed:
        groups.append({**fields, "hooks": [hook]})


def _drop_our_hooks(groups: list[Any]) -> None:
    for group in list(groups):
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            group["hooks"] = [hook for hook in group["hooks"] if not _is_our_hook(hook)]
            if not group["hooks"]:
                groups.remove(group)


def render_block(launch: ServerLaunch, newline: str = "\n", kept: dict[str, Any] | None = None) -> str:
    """KnowItAll2's block: its server entry for ``launch``, with ``kept``, the entry's other keys and tables."""

    kept = kept or {}
    lines = [
        LABEL,
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {_toml_string(launch.command)}",
        "args = [" + ", ".join(_toml_string(argument) for argument in launch.args) + "]",
        *(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in kept.items() if not isinstance(value, dict)),
    ]
    if launch.env:
        lines.append(f"[mcp_servers.{SERVER_NAME}.env]")
        lines.extend(f"{key} = {_toml_string(value)}" for key, value in sorted(launch.env.items()))
    for key, value in kept.items():
        if isinstance(value, dict):
            lines.extend(_toml_table(("mcp_servers", SERVER_NAME, key), value))
    return newline.join(lines)


# The keys of the server entry that setup writes; any other key or table in it is kept.
_OWN_KEYS = ("command", "args", "env")


def _kept_settings(parsed: dict) -> dict[str, Any]:
    entry = (parsed.get("mcp_servers") or {}).get(SERVER_NAME)
    return {key: value for key, value in entry.items() if key not in _OWN_KEYS} if isinstance(entry, dict) else {}


def _toml_table(path: tuple[str, ...], table: dict) -> list[str]:
    values = {key: value for key, value in table.items() if not isinstance(value, dict)}
    lines = []
    if values or not table:  # a table holding only tables needs no header of its own
        lines.append("[" + ".".join(_toml_key(part) for part in path) + "]")
        lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in values.items())
    for key, value in table.items():
        if isinstance(value, dict):
            lines.extend(_toml_table((*path, key), value))
    return lines


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_string(key)


def _toml_value(value: Any) -> str:
    """A value as ``tomllib`` read it, written back in TOML; the edited file is read again to check it."""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf") if math.isinf(value) else repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(key)} = {_toml_value(item)}" for key, item in value.items()) + "}"
    raise AgentError(f"KnowItAll2's Codex entry holds a value it cannot write again ({value!r}); nothing was changed.")


_TABLE_HEADER = re.compile(r"^\s*\[\[?\s*(.+?)\s*\]\]?\s*(#.*)?$")


def _foreign_server_check(parsed: dict, path: Path) -> None:
    """Refuse a server named knowitall2 that is not KnowItAll2's. Tables of KnowItAll2's own entry left behind
    (such as a tool's approval, with no command) are taken into the entry."""

    entry = (parsed.get("mcp_servers") or {}).get(SERVER_NAME)
    if entry is not None and _foreign_entry(entry):
        raise AgentError(
            f"{path} already defines mcp_servers.{SERVER_NAME} for another program; nothing was changed. "
            "Remove or rename that entry, then run setup again."
        )


def _foreign_entry(entry: object) -> bool:
    """Whether an entry named knowitall2 starts some other server. One with nothing to start (no command, url,
    args or env, such as a tool's approval left behind) is KnowItAll2's leftover; one that starts anything is
    KnowItAll2's only when setup could have written it."""

    if not isinstance(entry, dict):
        return True
    if not {"command", "url", "args", "env"} & entry.keys():
        return False
    return not _own_entry(entry)


@dataclass(frozen=True)
class _Found:
    """KnowItAll2's server entry in config.toml's text, found by its table headers."""

    kept: list[str]      # the file's lines without KnowItAll2's tables, their label, and old marker lines
    at: int | None       # the index in ``kept`` where its first table was (None: it has no table)
    markers: str | None  # the text with only the old marker lines removed (None: there were none)
    problem: str | None  # why its tables cannot be removed safely (None: they can)
    at_end: bool         # whether its last table ended the file

    def removed(self) -> str:
        """The file without KnowItAll2's entry, and without the blank lines that separated it from the end of the
        file; refused when that would not be exactly the entry."""

        if self.problem:
            raise AgentError(self.problem)
        kept = list(self.kept)
        while self.at_end and kept and not kept[-1].strip():
            kept.pop()
        return "".join(kept)


def _find_ours(text: str, parsed: dict, path: Path) -> _Found:
    """Where KnowItAll2's entry is, and whether it can be removed safely: without its tables the file must have none
    of the entry and every other setting unchanged. Each table goes from its header (with the label just above it)
    to its last line before the next table, with the blank lines after it; comments just before the next table
    stay with that table. Every other line, blank ones included, is kept as it is."""

    lines = _physical_lines(text)
    # Old BEGIN/END lines go, but only those TOML agrees are comments (one inside a multiline string is not).
    marker_lines = {index for index, line in enumerate(lines) if line.strip() in (LEGACY_BEGIN, LEGACY_END)
                    and _loads("".join(lines[:index] + lines[index + 1:])) == parsed}
    markers = "".join(line for index, line in enumerate(lines) if index not in marker_lines) if marker_lines else None
    lines = [line for index, line in enumerate(lines) if index not in marker_lines]
    drop = [False] * len(lines)
    starts: list[int] = []

    def close(start: int, last: int) -> None:
        end = last + 1
        while end < len(lines) and not lines[end].strip():
            end += 1
        if start > 0 and lines[start - 1].strip() == LABEL:
            start -= 1
        drop[start:end] = [True] * (end - start)
        starts.append(start)

    start: int | None = None
    last = 0
    for index, line in enumerate(lines):
        table = _table_path(line)
        if table is None:
            stripped = line.strip()
            if start is not None and stripped and not stripped.startswith("#"):
                last = index
            continue
        if start is not None:
            close(start, last)
            start = None
        if table[:2] == ("mcp_servers", SERVER_NAME):
            start = last = index
    if start is not None:
        close(start, last)
    kept = [line for line, dropped in zip(lines, drop) if not dropped]
    rest = _loads("".join(kept))
    problem = None
    if rest is not None and SERVER_NAME in (rest.get("mcp_servers") or {}):
        problem = (f"Part of mcp_servers.{SERVER_NAME} in {path} is not in a table of its own, so KnowItAll2 "
                   "cannot edit it safely; nothing was changed. Remove those knowitall2 lines by hand, then "
                   "run setup again.")
    elif rest is None or _without_ours(rest) != _without_ours(parsed):
        problem = (f"Removing KnowItAll2's tables from {path} would also change other settings (a value there "
                   "looks like one of its tables), so nothing was changed. Remove the mcp_servers.knowitall2 "
                   "tables by hand, then run setup again.")
    at = sum(1 for dropped in drop[:min(starts)] if not dropped) if starts else None
    return _Found(kept, at, markers, problem, bool(drop) and drop[-1])


def _physical_lines(text: str) -> list[str]:
    """The lines of ``text`` as TOML ends them, at LF (CRLF ends with it): unlike ``str.splitlines``, never at a
    character such as U+2028 that TOML keeps inside a comment or string."""

    lines = [line + "\n" for line in text.split("\n")]
    lines[-1] = lines[-1][:-1]
    return lines if lines[-1] else lines[:-1]


def _registration(text: str, parsed: dict, launch: ServerLaunch, path: Path) -> tuple[str, str] | None:
    """What setup writes to config.toml for ``launch`` and how to describe it, or None when nothing needs writing.

    Raises when setup cannot finish; preflight runs it to know that before anything changes.
    """

    _foreign_server_check(parsed, path)
    found = _find_ours(text, parsed, path)
    # Keys and tables of the entry that setup does not write (such as `enabled`, or a tool's approval) are the
    # user's or Codex's: they are written into the entry again, and any found elsewhere move into it.
    kept = _kept_settings(parsed)
    if launch_matches((parsed.get("mcp_servers") or {}).get(SERVER_NAME), launch):
        if found.markers is None:
            return None   # registered as it should be, wherever its tables are and with or without its label
        # Only the old lines go: whether the rest could be rewritten does not matter.
        updated, change = found.markers, f"removed the old KnowItAll2 marker lines from {path}"
    else:
        if not _own_entry({"command": launch.command, "args": list(launch.args)}):
            raise AgentError(f"KnowItAll2 would register {launch.command}, which it would not recognize as its own "
                             "afterwards; nothing was changed.")
        found.removed()
        newline = "\r\n" if "\r\n" in text else "\n"
        updated = _with_block(found, render_block(launch, newline, kept), newline)
        change = f"registered the knowitall2 MCP server in {path}"
    edited = _parse(updated, path, after_edit=True)
    if (not launch_matches((edited.get("mcp_servers") or {}).get(SERVER_NAME), launch)
            or _kept_settings(edited) != kept):
        raise AgentError("The rendered Codex entry did not read back as expected; nothing was changed.")
    if _without_ours(edited) != _without_ours(parsed):
        raise AgentError("Editing the Codex settings would change more than KnowItAll2's entry; nothing was changed.")
    return updated, change


def _with_block(found: _Found, block: str, newline: str) -> str:
    """The file with KnowItAll2's tables where its first table was (at the end if it had none)."""

    at = len(found.kept) if found.at is None else found.at
    before, after = "".join(found.kept[:at]), "".join(found.kept[at:])
    if before and not before.endswith(newline):
        before += newline
    # A blank line (even one holding spaces) already separates it from what comes before.
    lead = "" if not before or not found.kept[at - 1].strip() else newline
    trail = newline if after.strip() and not after.startswith(newline) else ""
    return before + lead + block + newline + trail + after


def _loads(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _table_path(line: str) -> tuple[str, ...] | None:
    """The keys a table header names (``[a."b".c]`` names a, b, c), or None for any other line."""

    header = _TABLE_HEADER.match(line.rstrip("\r\n"))
    if header is None:
        return None
    try:
        table: object = tomllib.loads(f"[{header.group(1)}]")
    except tomllib.TOMLDecodeError:
        return None
    path = []
    while isinstance(table, dict) and len(table) == 1:
        key, table = next(iter(table.items()))
        path.append(key)
    return tuple(path)


def _without_ours(parsed: dict) -> dict:
    """The parsed settings without KnowItAll2's entry, to prove an edit touched nothing else."""

    others = dict(parsed)
    servers = {name: value for name, value in (parsed.get("mcp_servers") or {}).items() if name != SERVER_NAME}
    if servers:
        others["mcp_servers"] = servers
    else:
        others.pop("mcp_servers", None)
    return others


def _toml_string(value: str) -> str:
    # A JSON string without ASCII escaping is a valid TOML basic string, once DEL is escaped too.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


# What setup has written as KnowItAll2's server: a Python (which changes with each installation) running
# ``-m knowitall2 serve`` after Python's own flags (-B, and -P in later versions).
_OWN_FLAGS = ("-B", "-P")
# python.exe, pythonw.exe, python3.12, python3.13t, python_d.exe, pypy3; setup refuses to write any other.
_PYTHON = re.compile(r"(python|pypy)w?[0-9.]*[td]?(_d)?(\.exe)?", re.IGNORECASE)


def _own_entry(entry: object) -> bool:
    """Whether a server entry is one KnowItAll2's setup wrote: some Python running ``-m knowitall2 serve``."""

    if not isinstance(entry, dict) or "url" in entry:
        return False
    command, args = entry.get("command"), entry.get("args")
    if not isinstance(command, str) or not _PYTHON.fullmatch(PureWindowsPath(command).name):
        return False
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return False
    return args[-3:] == ["-m", "knowitall2", "serve"] and all(arg in _OWN_FLAGS for arg in args[:-3])


def _parse(text: str, path: Path, *, after_edit: bool = False) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        if after_edit:
            raise AgentError(f"editing {path} would produce invalid TOML ({exc}); nothing was changed.") from exc
        raise AgentError(f"{path} is not valid TOML ({exc}); fix it before running setup.") from exc
