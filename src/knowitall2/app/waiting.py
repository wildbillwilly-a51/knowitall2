"""The app's count of chats waiting for learning, made in a process of its own.

The count is the learner's own dry run over every chat file on the computer:
about 14 seconds of steady Python work on a computer with years of chats.
Inside the app's process it held the interpreter, so every screen answered
slowly while it ran (Home took about 9 seconds instead of 3, 2026-12-05).
The app starts this module instead, at a lower priority, and reads the
answer from the file it writes.

    python -m knowitall2.app.waiting --out <file>

It also works out KnowItAll2's share of the user's Claude use (``learning/share.py``), which reads the same logs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def count() -> dict:
    """How many chats look ready for learning, and how many are still going (an estimate)."""

    from ..learning.learner import learn
    from ..learning.state import LearnerState, load_settings
    from ..learning.transcripts import session_logs

    report = learn(logs=session_logs(), state=LearnerState(), settings=load_settings(), memory_factory=None,
                   extractor=None, dry_run=True)
    return {"logs": report.logs, "active": report.active, "ready": len(report.ready),
            "characters": sum(item.characters for item in report.ready)}


def claude_share() -> dict | None:
    """KnowItAll2's share of the Claude use on this computer; None when it cannot be told, which never stops the count."""

    from ..learning.share import share

    try:
        return share()
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m knowitall2.app.waiting")
    parser.add_argument("--out", required=True, help="the file the count is written to, as JSON")
    arguments = parser.parse_args(argv)
    if hasattr(os, "nice"):
        try:
            os.nice(10)   # a background count gives way to the user's own work (Windows starts it below normal)
        except OSError:
            pass
    try:
        found = {**count(), "share": claude_share()}
    except Exception as exc:   # the app shows it beside the last good count
        found = {"error": str(exc) or type(exc).__name__}
    out = Path(arguments.out)
    temporary = out.with_name(out.name + ".tmp")
    temporary.write_text(json.dumps(found), encoding="utf-8")
    os.replace(temporary, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
