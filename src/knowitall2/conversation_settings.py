"""Whether this computer keeps conversation history, and for how long: ``config.json``, section "conversations".

Off until the user turns it on. Keeping new chats and importing old ones are separate choices, and neither follows
from learning being on. Only what was said while history was on is kept; importing adds what was said before it was
first turned on, never what was said while the user had it turned off.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .files import changing, read_text, write_text_atomic
from .learning.state import config_path

SECTION = "conversations"
KEEP_DAYS = 365
MAX_MEGABYTES = 1024
DAYS_ALLOWED = (7, 3650)
MEGABYTES_ALLOWED = (50, 20_000)


@dataclass(frozen=True)
class ConversationSettings:
    on: bool = False
    periods: tuple[tuple[str, str | None], ...] = field(default=())  # when it was on: (from, until or still)
    old_chats: bool = False
    keep_days: int = KEEP_DAYS
    max_megabytes: int = MAX_MEGABYTES

    def allows(self, at: str | None) -> bool:
        """Whether something said then may be kept; nothing without a time is."""

        said = _moment(at)
        if said is None or not self.periods:
            return False
        spans = [(_moment(start), _moment(end)) for start, end in self.periods]
        if self.old_chats and spans[0][0] is not None and said < spans[0][0]:
            return True
        return any(start is not None and start <= said and (end is None or said < end) for start, end in spans)

    def terms(self) -> str:
        """Which logs must be read again although they did not change: importing was allowed since."""

        return "2:old" if self.old_chats else "2:new"


def load(*, to_change: bool = False) -> ConversationSettings:
    """The user's choices; off when none were saved or they cannot be read now. ``to_change``: for a caller that
    saves them again; choices that exist but cannot be read are then an ``OSError``, never taken as off."""

    try:
        data = json.loads(read_text(config_path()))
    except (FileNotFoundError, ValueError):
        return ConversationSettings()
    except OSError:
        if to_change:
            raise
        return ConversationSettings()
    section = data.get(SECTION) if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return ConversationSettings()
    periods = tuple((item[0], item[1]) for item in section.get("periods") or []
                    if isinstance(item, list) and len(item) == 2 and _moment(item[0]) is not None
                    and (item[1] is None or _moment(item[1]) is not None)) if isinstance(
                        section.get("periods"), list) else ()
    # Only a plain true turns it on, with a time it was turned on at: a damaged file never does.
    on = section.get("on") is True and bool(periods) and periods[-1][1] is None
    if not on and periods and periods[-1][1] is None:
        periods = periods[:-1]
    return ConversationSettings(on, periods, section.get("old_chats") is True and bool(periods),
                                _within(section.get("keep_days"), DAYS_ALLOWED, KEEP_DAYS),
                                _within(section.get("max_megabytes"), MEGABYTES_ALLOWED, MAX_MEGABYTES))


def save(settings: ConversationSettings) -> None:
    path = config_path()
    with changing(path):
        try:
            text = read_text(path)
        except FileNotFoundError:
            text = "{}"
        data = json.loads(text or "{}")   # a file that cannot be read is never replaced by this one choice
        if not isinstance(data, dict):
            raise ValueError(f"{path} does not hold settings")
        data[SECTION] = {"on": settings.on, "periods": [list(item) for item in settings.periods],
                         "old_chats": settings.old_chats, "keep_days": settings.keep_days,
                         "max_megabytes": settings.max_megabytes}
        write_text_atomic(path, json.dumps(data, indent=2) + "\n")


def active() -> bool:
    """Whether the background has anything to do for history: it is on, or a file remains to be kept within its
    limits and its deletions carried through. Light enough for a hook."""

    from .paths import data_home

    return load().on or (data_home() / "history" / "history.sqlite").is_file()


def turned_on(settings: ConversationSettings, *, now: datetime | None = None) -> ConversationSettings:
    if settings.on:
        return settings
    return replace(settings, on=True, periods=(*settings.periods, (_stamp(now), None)))


def turned_off(settings: ConversationSettings, *, now: datetime | None = None) -> ConversationSettings:
    if not settings.on:
        return settings
    return replace(settings, on=False, periods=(*settings.periods[:-1], (settings.periods[-1][0], _stamp(now))))


def limited(settings: ConversationSettings, *, keep_days: int | None = None,
            max_megabytes: int | None = None) -> ConversationSettings:
    for value, (low, high), what in ((keep_days, DAYS_ALLOWED, "days"),
                                     (max_megabytes, MEGABYTES_ALLOWED, "megabytes")):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high):
            raise ValueError(f"Choose between {low} and {high} {what}.")
    return replace(settings, keep_days=keep_days if keep_days is not None else settings.keep_days,
                   max_megabytes=max_megabytes if max_megabytes is not None else settings.max_megabytes)


def _stamp(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def _within(value: Any, allowed: tuple[int, int], default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(allowed[0], min(allowed[1], value))
