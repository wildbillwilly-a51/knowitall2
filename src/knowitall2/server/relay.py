"""Showing a computer's own app on the server's dashboard, live, without the server reaching into the computer.

A computer whose app runs keeps one request open to the server
(``GET /api/v1/relay``, with an agent's key). When the signed-in admin opens
that computer on the dashboard, each of the page's reads is handed to the
computer on that open request; the computer answers it from its own app
(``app.relay``), which only reads, and sends the answer back
(``POST /api/v1/relay``). The server never connects to a computer, and a
computer answers only the server it joined. Nothing here is stored: it is
held in memory while a page waits, and a computer that is asleep or has no
app running is simply not answering.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from typing import Any, Callable

# How long a computer's open request is held before it asks again, and how long after that it still counts as
# answering (the next request is usually on its way).
WAIT_SECONDS = 25
ONLINE_GRACE_SECONDS = 20
# How long a page's read waits for the computer's answer.
ASK_SECONDS = 20
# Reads handed to a computer at once, and reads waiting for one computer before more are refused.
BATCH = 16
MOST_WAITING = 64


class NotAnswering(RuntimeError):
    """The computer is not answering: it is asleep, off, or its app is not running."""


class Relay:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._changed = threading.Condition()
        self._waiting: dict[str, deque[dict[str, Any]]] = {}   # computer -> reads not yet handed over
        self._owners: dict[str, str] = {}                      # read -> the computer that must answer it
        self._answers: dict[str, dict[str, Any]] = {}
        self._holding: dict[str, int] = {}                     # computer -> its open requests
        self._last_poll: dict[str, float] = {}

    def online(self, computer: str) -> bool:
        with self._changed:
            return self._online(computer)

    def _online(self, computer: str) -> bool:
        if self._holding.get(computer):
            return True
        last = self._last_poll.get(computer)
        return last is not None and self._clock() - last < ONLINE_GRACE_SECONDS

    def wait(self, computer: str, seconds: float = WAIT_SECONDS) -> list[dict[str, Any]]:
        """A computer's open request: the reads waiting for it, as soon as there are any, or none after ``seconds``."""

        deadline = time.monotonic() + max(0.0, min(seconds, WAIT_SECONDS))
        with self._changed:
            self._holding[computer] = self._holding.get(computer, 0) + 1
            try:
                while not self._waiting.get(computer):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return []
                    self._changed.wait(left)
                queue = self._waiting[computer]
                return [queue.popleft() for _ in range(min(BATCH, len(queue)))]
            finally:
                self._holding[computer] -= 1
                self._last_poll[computer] = self._clock()

    def ask(self, computer: str, path: str, seconds: float = ASK_SECONDS) -> dict[str, Any]:
        """Hand one read (an app route with its query) to the computer and wait for its answer."""

        identifier = secrets.token_urlsafe(12)
        deadline = time.monotonic() + seconds
        with self._changed:
            if not self._online(computer):
                raise NotAnswering(computer)
            queue = self._waiting.setdefault(computer, deque())
            if len(queue) >= MOST_WAITING:
                raise NotAnswering(computer)
            queue.append({"id": identifier, "path": path})
            self._owners[identifier] = computer
            self._changed.notify_all()
            try:
                while identifier not in self._answers:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise NotAnswering(computer)
                    self._changed.wait(left)
                return self._answers.pop(identifier)
            finally:
                self._owners.pop(identifier, None)
                self._answers.pop(identifier, None)
                if queue and any(item["id"] == identifier for item in queue):
                    queue.remove(next(item for item in queue if item["id"] == identifier))

    def answer(self, computer: str, identifier: object, status: object, body: object) -> bool:
        """A computer's answer to a read it was handed; an answer to someone else's read, or a late one, is dropped."""

        if not isinstance(identifier, str) or not isinstance(status, int):
            return False
        with self._changed:
            if self._owners.get(identifier) != computer:
                return False
            self._answers[identifier] = {"status": status, "body": body}
            self._changed.notify_all()
            return True
