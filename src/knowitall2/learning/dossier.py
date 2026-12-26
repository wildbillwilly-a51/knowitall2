"""Turn a session into bounded, redacted text chunks for fact extraction."""

from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, field
from typing import Callable, Iterable

from ..identity import ProjectIdentity, identify
from ..secrets import redact
from .transcripts import Event, Session, is_delegated_task

MAX_DOSSIER_CHARACTERS = 48_000
USER_CHARACTERS = 2_000
ASSISTANT_CHARACTERS = 1_500
AGENT_REPORT_CHARACTERS = 3_000
# Agents wrap what they do in long scripts. Cut after 800 characters, learning missed one in five better ways of working in
# crowded made-up chats, and more of what it saved was wrong, for want of the part that mattered
# (docs/research/2026-12-25-learning-better-ways).
COMMAND_CHARACTERS = 3_000
OUTPUT_CHARACTERS = 1_500
FAILURE_CHARACTERS = 300
# A document the agent read keeps more: host lists and procedures sit in the middle of state files.
DOCUMENT_CHARACTERS = 6_000
# What a failed job prints even when the command around it reports success (a pipe into ``tail``, a wrapper).
# Only wording that a successful run does not print: "0 errors" and "error handling" are not failures.
FAILURE = re.compile(
    r"^[ \t]*(?:FAILED\b|FAIL:|Traceback \(most recent call last\)|fatal: |npm ERR!|(?:error|Error|ERROR)(?:\[\w+\])?: |"
    r"BUILD FAILED\b|Unhandled exception\b|panic: )"
    r"|\b(?:Connection (?:refused|reset|closed)|No route to host|Failed to connect|Could not resolve|Host unreachable)\b"
    r"|\bcommand not found\b|\bis not recognized as (?:an internal|the name of|a name of)\b|\bPermission denied\b"
    r"|\bParserError\b|\bexit(?:ed with)?(?: code|=)\s*[1-9]\d*\b|\b[1-9]\d* (?:tests? )?failed\b|\btimed out\b",
    re.MULTILINE)
_DOCUMENT_COMMAND = re.compile(
    r"(?:\bGet-Content\b|\bcat\b|\btype\b|\bhead\b|\btail\b|\bsed\s+-n\b|\bless\b|\bmore\b)[^|;&\n]{0,200}?"
    r"\.(?:md|markdown|txt|rst|adoc)\b", re.IGNORECASE)
_DOCUMENT_SEARCH = re.compile(
    r"(?:\bgrep\b|\begrep\b|\brg\b|\bSelect-String\b|\bsls\b|\bfindstr\b)[^|;&\n]{0,200}?"
    r"\.(?:md|markdown|txt|rst|adoc)\b", re.IGNORECASE)
# Tools whose output is what a command printed: Claude Code's shells, and Codex's (see transcripts).
_COMMAND_TOOLS = frozenset({"Bash", "PowerShell", "shell"})
# A command that fetches from the network, or shows what a repository's authors wrote (commits, diffs).
_FETCHES = re.compile(
    r"https?://|\b(?:curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|Start-BitsTransfer)\b"
    r"|\bgh\s+api\b|\bgit\s+(?:show|log|diff|blame|cat-file)\b", re.IGNORECASE)
# A positive list of command shapes whose output describes system state. Unknown
# commands, searches, pipelines and scripts remain unverified: absence from a
# blacklist is never proof of provenance.
_PRINTERS = frozenset({"cat", "type", "get-content", "gc", "head", "tail", "less", "more", "bat", "tac", "nl"})
# Complete argv shapes: unknown arguments can echo literals, select authored
# content or invoke a formatter. A command name alone is not a trust boundary.
_STATUS_SHAPES = {
    "uname": {(), ("-a",), ("-r",)}, "uptime": {()}, "hostname": {()},
    "whoami": {()}, "id": {()}, "ls": {()}, "df": {(), ("-h",)},
    "free": {(), ("-h",)}, "ss": {(), ("-lnt",), ("-lntp",)},
    "get-service": {()}, "get-process": {()}, "get-computerinfo": {()},
    "get-netipaddress": {()}, "get-date": {()},
    "git": {("status",), ("status", "--short"), ("status", "--porcelain"),
            ("rev-parse", "HEAD"), ("rev-parse", "--show-toplevel"),
            ("rev-parse", "--is-inside-work-tree"), ("ls-files",)},
    "docker": {("ps",), ("ps", "-a"), ("version",), ("info",)},
    "podman": {("ps",), ("ps", "-a"), ("version",), ("info",)},
    "ip": {("addr",), ("address",), ("route",), ("link",)},
    "ubus": {("call", "system", "board")},
}
_VERSION_COMMANDS = frozenset({"python", "python3", "git", "docker", "podman", "node", "npm"})


@dataclass
class Dossier:
    session_id: str
    agent: str
    cwd: str | None
    project: ProjectIdentity | None
    chunk: int
    text: str = ""
    user_texts: list[str] = field(default_factory=list)
    tool_outputs: list[str] = field(default_factory=list)
    # The tool outputs that show what a command printed (see ``_trusted_output``); only these make a memory observed.
    trusted_outputs: list[str] = field(default_factory=list)
    # The same calls as (command, output): a memory whose details a command printed is observed (``learner.validate``).
    trusted_calls: list[tuple[str, str]] = field(default_factory=list)
    body_start: int = 0
    end_offset: int = 0  # log offset just past this dossier's last event, for resuming
    end_event_index: int = 0  # when inside a record, number of its events already consumed
    known: list = field(default_factory=list)  # related existing memories shown to the model
    tool_inputs: list[str] = field(default_factory=list)  # commands, paths, and folders its tool calls used
    worked_elsewhere: bool = False  # filed under the project its work was in, not the session folder's
    from_documents: bool = False  # a project's own documents, not a session: what it teaches stays with that project
    user_times: list = field(default_factory=list)  # when each of ``user_texts`` was said, as the log recorded it
    ended_at: str | None = None  # when its last event was recorded
    source_path: str | None = None
    start_offset: int | None = None
    start_event_index: int = 0
    source_events: list[Event] = field(default_factory=list, repr=False)

    @property
    def known_ids(self) -> set[str]:
        return {record.id for record in self.known}

    @property
    def fingerprint(self) -> str:
        """Identifies the content regardless of which session file it came from."""

        return hashlib.sha256(self.text[self.body_start:].encode("utf-8")).hexdigest()


def build_dossiers(
    session: Session, *, budget: int = MAX_DOSSIER_CHARACTERS, require_user: bool = True,
) -> list[Dossier]:
    """Chunk a session's events into redacted dossiers; empty when nothing is worth learning.

    ``require_user`` is relaxed when continuing a session from a saved offset,
    because a later stretch of a long session may hold only tool work. A
    task another agent handed the chat (a Codex desktop chat opened from
    ChatGPT through Work Partners) starts it as the user's words would.
    """

    if not session.events or (require_user and
            (len(session.events) < 2 or not any(event.kind == "user" or is_delegated_task(event)
                                                for event in session.events))):
        return []
    project = identify(session.cwd) if session.cwd else None
    header = _header(session, project)
    dossiers: list[Dossier] = []
    current = _new_dossier(session, project, header, 0)
    for position, event in enumerate(session.events):
        entry, user_text, output = _render(event)
        if not entry:
            continue
        if len(current.text) + len(entry) > budget and current.text != header:
            dossiers.append(current)
            current = _new_dossier(session, project, header, len(dossiers))
        if current.start_offset is None:
            current.source_path = str(session.path)
            current.start_offset, current.start_event_index = event.start, event.index
        current.text += entry
        current.source_events.append(event)
        following = session.events[position + 1] if position + 1 < len(session.events) else None
        if event.end and following is not None and following.end == event.end:
            current.end_offset, current.end_event_index = event.start, event.index + 1
        else:
            current.end_offset, current.end_event_index = event.end, 0
        current.ended_at = event.at or current.ended_at
        if user_text:
            current.user_texts.append(user_text)
            current.user_times.append(event.at)
        if output:
            current.tool_outputs.append(output)
            if _trusted_output(event, session.cwd):
                current.trusted_outputs.append(output)
                current.trusted_calls.append((redact(event.text or ""), output))
        if event.kind == "tool":
            current.tool_inputs += [part for part in (event.text, event.cwd) if part]
    if current.text != header:
        dossiers.append(current)
    return dossiers


def file_by_work(
    dossiers: Iterable[Dossier], *, known: Iterable[tuple[str, str, str]],
    resolve: Callable[[str], ProjectIdentity | None], started: str | None = None, ended: str | None = None,
) -> None:
    """File each dossier under the project its tool calls worked in, when that is not the session folder's.

    A chat opened in one folder often works in another project, so what it
    learns belongs there. A dossier moves when at least ``WORK_CALLS`` of its
    tool calls touch another known project's folder, more than touch its own.
    ``known`` holds (project id, name, folder) for every folder a project was
    seen in; ``resolve`` gives a project by its id.
    """

    from ..chats import WORK_CALLS, projects_worked_in

    known = list(known)
    for dossier in dossiers:
        counts = projects_worked_in(dossier.tool_inputs, known)
        if not counts:
            continue
        own = dossier.project.id if dossier.project is not None else None
        best, calls = max(counts.items(), key=lambda item: item[1])
        if best == own or calls < WORK_CALLS or calls <= counts.get(own, 0):
            continue
        project = resolve(best)
        if project is None:
            continue
        where = f"folder {dossier.cwd or 'unknown'}"
        span = f"{started or '?'} to {ended or '?'}"
        header = (f"Session {dossier.session_id} ({dossier.agent}) in {where}; this part of it worked in project "
                  f"{project.name} ({project.root}), so 'project' scope means project {project.name}, {span}\n\n")
        dossier.text = header + dossier.text[dossier.body_start:]
        dossier.body_start = len(header)
        dossier.project, dossier.worked_elsewhere = project, True


def _new_dossier(session: Session, project: ProjectIdentity | None, header: str, chunk: int) -> Dossier:
    return Dossier(session.session_id, session.agent, session.cwd, project, chunk, text=header, body_start=len(header))


def _header(session: Session, project: ProjectIdentity | None) -> str:
    where = f"project {project.name} ({session.cwd})" if project else f"folder {session.cwd or 'unknown'}"
    span = f"{session.started_at or '?'} to {session.ended_at or '?'}"
    return f"Session {session.session_id} ({session.agent}) in {where}, {span}\n\n"


def _render(event: Event) -> tuple[str, str | None, str | None]:
    """Return the dossier entry, the user text it holds, and the tool output it holds."""

    if event.kind == "user":
        text = _excerpt(redact(event.text), USER_CHARACTERS)
        return f"[user] {text}\n\n", text, None
    if event.kind == "assistant":
        return f"[assistant] {_excerpt(redact(event.text), ASSISTANT_CHARACTERS)}\n\n", None, None
    if event.kind == "agent_report":
        label = ("task handed to this chat by another agent (not the user's own words)" if is_delegated_task(event)
                 else "helper agent report")
        return f"[{label}] {_excerpt(redact(event.text), AGENT_REPORT_CHARACTERS)}\n\n", None, None
    detail = start_and_end(redact(event.text), COMMAND_CHARACTERS)
    entry = f"[tool {event.tool}] {detail}\n"
    output = None
    if event.output:
        limit = DOCUMENT_CHARACTERS if _reads_document(event) else OUTPUT_CHARACTERS
        output = start_and_end(redact(event.output), limit)
        entry += f"  output: {output}\n"
    return entry + "\n", None, output


def _reads_document(event: Event) -> bool:
    """Whether a tool call read a document (a handoff, state file, or notes), whose details matter."""

    if event.tool == "Read":
        return True  # only documents keep their contents (see transcripts)
    return bool(_DOCUMENT_COMMAND.search(event.text or ""))


def _trusted_output(event: Event, folder: str | None = None) -> bool:
    """Whether a tool call's output shows what a command printed, not what someone wrote.

    A document the agent read (with Read or a shell command), a search of
    files or documents, an MCP tool's answer, and a helper agent's report hold
    what a repository's authors or another model wrote, which may be wrong or
    planted, so a memory resting on them stays unverified. So does anything
    fetched from the network, and any file printed from the session's folder
    (a cloned repository's settings files, say). A file printed by its
    absolute path outside that folder, such as a system's own settings
    (``cat /etc/openwrt_release``), is what that system holds, and counts.
    """

    if event.tool not in _COMMAND_TOOLS:
        return False
    command = event.text or ""
    if _reads_document(event) or _DOCUMENT_SEARCH.search(command) or _FETCHES.search(command):
        return False
    return _trusted_command(command, event.cwd or folder)


def _trusted_command(command: str, folder: str | None, *, remote: bool = False) -> bool:
    if not command.strip() or re.search(r"[\n\r;&|()`$<>]", command):
        return False  # compound commands and expansion need a shell parser, not a provenance guess
    try:
        parser = shlex.shlex(command, posix=True)
        parser.whitespace_split, parser.escape, parser.commenters = True, "", ""
        tokens = list(parser)
    except ValueError:
        return False
    if not tokens:
        return False
    name = tokens[0].casefold()
    arguments = tokens[1:]
    if name == "ssh" and not remote:
        # Skip only options with known arity, then the destination. Quoted remote
        # commands are parsed again; arbitrary wrappers and nested ssh are not trusted.
        while arguments and arguments[0].startswith("-"):
            option = arguments.pop(0)
            if option == "-p" and arguments and arguments[0].isdigit():
                arguments.pop(0)
            elif option == "-l" and arguments and re.fullmatch(r"[A-Za-z0-9_.-]+", arguments[0]):
                arguments.pop(0)
            elif option not in {"-T", "-t", "-n", "-q"}:
                return False
        if len(arguments) < 2:
            return False
        rest = arguments[1:]
        return _trusted_command(rest[0] if len(rest) == 1 else shlex.join(rest), folder, remote=True)
    if name in _PRINTERS:
        # What a printed file holds is what someone wrote there, and which file a path names depends on the host and
        # the file system that read it, which the transcript does not tell: each way of telling it from the spelling
        # let a file someone wrote pass for a system's own (a review in a home folder, /proc/self/cwd/.., a backslash
        # Bash drops, C:/ read by Linux, or ssh back to this computer).
        # A command that reports state (uname, ip, getent, a reply to ping) still counts.
        return False
    if name in _VERSION_COMMANDS and arguments == ["--version"]:
        return True
    if name in {"ping", "getent"}:
        host = arguments[-1] if arguments else ""
        prefix = tuple(arguments[:-1])
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", host)) and (
            (name == "ping" and prefix in {("-c1",), ("-c", "1"), ("-n", "1")})
            or (name == "getent" and prefix == ("hosts",)))
    return tuple(arguments) in _STATUS_SHAPES.get(name, set())


def program_of(command: str) -> str | None:
    """The program a command ran, through one ssh hop ("ssh nas01 ping -c 1 db01" ran ping), as
    ``_trusted_command`` reads it; None when it cannot be told."""

    tokens = _words(command)
    if not tokens:
        return None
    if tokens[0].casefold() == "ssh":
        _, rest = _ssh_parts(tokens[1:])
        if not rest:
            return None
        return program_of(rest[0]) if len(rest) == 1 else program_of(shlex.join(rest))
    name = re.split(r"[\\/]", tokens[0])[-1].casefold()
    return name[:-4] if name.endswith(".exe") else name


def _words(command: str) -> list[str]:
    try:
        parser = shlex.shlex(command, posix=True)
        parser.whitespace_split, parser.escape, parser.commenters = True, "", ""
        return list(parser)
    except ValueError:
        return []


def _ssh_parts(arguments: list[str]) -> tuple[str | None, list[str]]:
    """An ssh command's destination and the remote command's words, options of known arity skipped."""

    arguments = list(arguments)
    while arguments and arguments[0].startswith("-"):
        option = arguments.pop(0)
        if option in {"-p", "-l"} and arguments:
            arguments.pop(0)
    if not arguments:
        return None, []
    return arguments[0], arguments[1:]


def _excerpt(text: str, limit: int) -> str:
    compact = text.strip()
    return compact if len(compact) <= limit else compact[: limit - 3].rstrip() + "..."


def start_and_end(text: str, limit: int) -> str:
    """The start and end of a long command or output, with the first message in between that tells of a failure: it
    is what the work turned on."""

    compact = text.strip()
    if len(compact) <= limit:
        return compact
    half = (limit - 20) // 2
    kept = ""
    if found := FAILURE.search(compact, half, len(compact) - half):
        line = max(half, compact.rfind("\n", 0, found.start()) + 1, found.start() - FAILURE_CHARACTERS // 2)
        kept = compact[line:min(line + FAILURE_CHARACTERS, len(compact) - half)].strip() + "\n  [...]\n  "
    return compact[:half].rstrip() + "\n  [...]\n  " + kept + compact[-half:].lstrip()
