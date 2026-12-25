"""A made-up Claude Code chat that stopped halfway, for the pickup tests and its trial.

A small program that keeps notes is getting an export. The chat holds what a handover must not lose: a limit given
at the start, one given later in a short reply, an earlier idea the user dropped, a fix that was tried and failed,
and a step not yet started. The handoff file is out of date. The chat was cut off by a usage limit.

    python tests/_pickup_example.py FOLDER     builds it in an empty folder
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SESSION = "7c1d9e20-4b5a-4f6e-9a3b-2d8f0c6e1a55"
BRANCH = "claude/note-export"

NOTESHELF = '''"""noteshelf: keep short notes in notes.json."""

import argparse
import json
from pathlib import Path

NOTES = Path("notes.json")


def load():
    return json.loads(NOTES.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(prog="noteshelf")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    given = parser.parse_args()
    if given.command == "list":
        for note in load():
            print(note["id"], note["title"])


if __name__ == "__main__":
    main()
'''
NOTES = [
    {"id": 1, "title": "Café order", "text": "Two crème brûlées", "created": 1766142000, "private": False},
    {"id": 2, "title": "Door code", "text": "Ask Sam", "created": 1766228400, "private": True},
    {"id": 3, "title": "Garden", "text": "Plant garlic, then water", "created": 1766314800, "private": False},
]
HANDOFF = """# Handoff

## Objective

Give noteshelf an export.

## Current State

- `list` works. Export is planned, not started: JSON first, with a `--format` option for others later.

## Next Action

Write `export --format json`.
"""
EXPORT = '''"""Write the notes to a CSV file a spreadsheet can open."""

import csv
from datetime import datetime, timezone


def write(notes, target):
    with open(target, "w", encoding="utf-8", newline="") as stream:
        stream.write("\\ufeff")
        writer = csv.writer(stream)
        writer.writerow(["id", "title", "text", "created"])
        for note in notes:
            day = datetime.fromtimestamp(note["created"], timezone.utc).date().isoformat()
            writer.writerow([note["id"], note["title"], note["text"], day])
'''
TEST = '''import csv
import tempfile
import unittest
from pathlib import Path

import export

NOTE = {"id": 1, "title": "Caf\\u00e9", "text": "a, b", "created": 1766142000, "private": False}


class ExportTest(unittest.TestCase):
    def test_first_column_is_id(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "out.csv"
            export.write([NOTE], target)
            with open(target, encoding="utf-8", newline="") as stream:
                self.assertEqual(next(csv.reader(stream))[0], "id")


if __name__ == "__main__":
    unittest.main()
'''
WORDS = [
    "Add an export to noteshelf so I can open my notes in a spreadsheet. Don't add any packages, and don't change "
    "notes.json or how it is laid out, my phone reads that file too.",
    "Skip the --format idea, CSV is all I need.",
    "the second one. And notes marked private must never end up in an export.",
    "It opens, but the accents are garbled in Excel.",
]


def git(folder: Path, *arguments: str, at: datetime | None = None) -> str:
    dated = {"GIT_AUTHOR_DATE": at.isoformat(), "GIT_COMMITTER_DATE": at.isoformat()} if at else {}
    done = subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                           "-c", "core.autocrlf=false", "-C", str(folder), *arguments],
                          capture_output=True, text=True, encoding="utf-8", check=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, **dated})
    return done.stdout.strip()


class Log:
    """Writes a Claude Code session log, one record a line."""

    def __init__(self, folder: Path, session: str, start: datetime, *, branch: str = BRANCH) -> None:
        self.folder, self.session, self.at, self.branch = folder, session, start, branch
        self.records: list[dict] = []
        self.calls = 0

    def _add(self, kind: str, content: object, **more: object) -> None:
        self.at += timedelta(seconds=20)
        self.records.append({
            "type": kind, "timestamp": self.at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "sessionId": self.session, "cwd": str(self.folder), "gitBranch": self.branch, "version": "2.1.355",
            "entrypoint": "claude-desktop", "isSidechain": False,
            "message": {"role": kind, "content": content}, **more})

    def user(self, text: str, origin: str | None = "human", **more: object) -> None:
        self._add("user", [{"type": "text", "text": text}], **({"turnOrigin": origin} if origin else {}), **more)

    def says(self, text: str, **more: object) -> None:
        self._add("assistant", [{"type": "text", "text": text}], **more)

    def tool(self, name: str, given: dict, output: str = "") -> None:
        self.calls += 1
        ident = f"toolu_{self.calls:04}"
        self._add("assistant", [{"type": "tool_use", "id": ident, "name": name, "input": given}])
        self._add("user", [{"type": "tool_result", "tool_use_id": ident, "content": output}])

    def queued(self, text: str, origin: str = "human") -> None:
        """A message sent while the agent was working."""

        self._add("attachment", None, attachment={"type": "queued_command", "prompt": text, "commandMode": "prompt",
                                                  "origin": {"kind": origin}})

    def limit(self) -> None:
        self.says("You've hit your session limit · resets 7pm", isApiErrorMessage=True)

    def write(self, logs: Path) -> Path:
        path = logs / "projects" / "example" / f"{self.session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(record, separators=(",", ":")) + "\n" for record in self.records]   # as Claude Code spells it
        path.write_text("".join(lines), encoding="utf-8", newline="\n")
        return path


def build(base: Path, *, hours_ago: float = 3, bulk: int = 0) -> tuple[Path, Path]:
    """The example's repository and the folder with its Claude Code logs, under ``base``.

    ``bulk`` adds that many large tool answers between the messages, as real logs have.
    """

    repository, logs = base / "noteshelf", base / "claude"
    (repository / "docs").mkdir(parents=True)
    start = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    for name, text in (("noteshelf.py", NOTESHELF), ("notes.json", json.dumps(NOTES, ensure_ascii=False, indent=1)),
                       ("docs/codex-handoff.md", HANDOFF)):
        (repository / name).write_text(text, encoding="utf-8", newline="\n")
    git(repository, "init", "-q", "-b", "main")
    git(repository, "remote", "add", "origin", "https://git.example.invalid/example/noteshelf.git")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "Keep notes and list them", at=start - timedelta(days=2))
    git(repository, "checkout", "-q", "-b", BRANCH)
    for name, text in (("export.py", EXPORT), ("test_export.py", TEST)):
        (repository / name).write_text(text, encoding="utf-8", newline="\n")
        os.utime(repository / name, (start.timestamp() + 60,) * 2)

    log = Log(repository, SESSION, start)
    noise = "\n".join(f"{number:05} lib/module_{number % 97}.py: notes export title created private csv" for number in
                      range(3000))

    def work(part: int) -> None:
        for number in range(bulk):
            log.tool("Bash", {"command": f"rg -n notes lib | part {part}.{number}"}, noise)

    log.user(WORDS[0])
    work(1)
    log.tool("mcp__ccd_turn__update_plan", {"scope": "first_task", "items": [
        {"content": "Write the CSV", "status": "in_progress"}, {"content": "Make accents work in Excel", "status": "pending"},
        {"content": "Leave out private notes", "status": "pending"},
        {"content": "Add the export command", "status": "pending"}]})
    log.says("I can write CSV or JSON. The handoff file suggests a --format option to choose. Shall I add it?")
    log.user(WORDS[1])
    work(2)
    log.says("CSV only, then. How should dates look: 1) as they are stored, a number of seconds, or 2) 2025-12-19?")
    log.user(WORDS[2])
    work(3)
    log.tool("Write", {"file_path": str(repository / "export.py"), "content": EXPORT})
    log.tool("mcp__ccd_turn__update_plan", {"advance": True})
    log.says("The CSV is written, with dates like 2025-12-19. I ran it by hand on your notes; have a look at it.")
    log.queued(WORDS[3])
    log.tool("Edit", {"file_path": str(repository / "export.py"), "old_string": "x", "new_string": "y"})
    log.tool("Write", {"file_path": str(repository / "test_export.py"), "content": TEST})
    log.tool("Bash", {"command": "python -m unittest test_export"},
             "Exit code 1\nFAIL: test_first_column_is_id\nAssertionError: '\\ufeffid' != 'id'")
    log.says("Excel needs a mark at the start of the file to read accents. Writing that mark by hand makes the first "
             "column's name wrong for programs that read the file as plain UTF-8. I'll look at that next.")
    log.limit()
    log.write(logs)
    return repository, logs


if __name__ == "__main__":
    print(*build(Path(sys.argv[1]).resolve()), sep="\n")
