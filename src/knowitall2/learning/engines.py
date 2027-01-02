"""Which engine learns a chat: the one that did the work, on a lighter model, or whichever one can.

The user's decisions: "keep the same design of a lesser/cheaper model doing the learning, but it happens with the
app/agent doing the work. So codex work learns via a codex model. Claude work learns via a claude model."
(2026-11-13); and no engine may be a requirement: a user may have only Claude or only Codex, so each engine is a
learner in its own right, never gated on matching the other (2026-11-15).

``Engines`` is built once per learner run. ``for_source`` gives a transcript's engine with the reason for the
choice, which the call ledger records (``preferred_engine``, ``actual_engine``, ``route_reason``):

- Each chat learns on the engine of its source: Claude with ``claude_model``, Codex with ``codex_model`` at
  ``codex_effort``. When Codex no longer lists that model, its everyday model is used and the reason says so.
- When that engine is paused (signed out, a usage limit, until its reset) or became unusable in this run, the chat
  waits for it, with its place kept. No engine takes over by itself ("I don't want falling back on by default",
  2026-12-25): the other one learns the chat only while the user said so for this pause (``cover``).
- When that engine is not installed on this computer, waiting would never end, so the other one learns the chat. A
  chat from an unknown source learns on the primary engine.
- With ``route_by_source`` off (the user's choice) every chat learns on the primary engine, and waits for it alike.
- Shared background upkeep follows recent interactive prompts on this computer. It never authorizes chat cover.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from .moments import learner_dir

CLAUDE, CODEX = "claude-cli", "codex-cli"
# The engine of each transcript source, as the transcript readers name sources (``Session.agent``).
SOURCE_ENGINES = {"claude-code": CLAUDE, "codex": CODEX}
ACTIVE_MINUTES = 90  # the ordinary quiet period for a chat, independent of review scheduling


def note_prompt(agent: str) -> None:
    """One empty local file per agent. Its modification time is the entire signal.

    Independent touches need no read-modify-write, even when both hooks run together.
    Never infer user activity from a learner call, a tool, or the age of a transcript.
    """
    if backend := SOURCE_ENGINES.get(agent):
        path = learner_dir() / f"prompt-{backend}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


def upkeep_order(settings: Any, primary: str) -> list[str]:
    """Newest first, primary breaks ties. Only recent agents can cover shared work for one another.

    When idle or explicitly using one engine, keep the original primary-and-wait policy.
    """
    recent = {}
    if settings.enabled and (settings.route_by_source or settings.api_active):
        now = time.time_ns()
        for backend in SOURCE_ENGINES.values():
            try:
                stamp = (learner_dir() / f"prompt-{backend}").stat().st_mtime_ns
            except OSError:
                continue
            if 0 <= now - stamp < ACTIVE_MINUTES * 60 * 1_000_000_000:
                recent[backend] = stamp
    return sorted(recent, key=lambda name: (recent[name], name == primary), reverse=True) or [primary]


def upkeep_target(settings: Any, installed: set[str], paused: set[str]) -> str | None:
    """Preview the next choice without constructing a CLI engine or probing a model."""
    if not settings.enabled or not installed:
        return None
    primary = settings.backend if settings.backend in installed else next(iter(installed))
    return next((name for name in upkeep_order(settings, primary) if name in installed and name not in paused), None)


def qualification_id(model: str, effort: str) -> str:
    """What the quality gate qualifies: the Codex model, its effort, and the prompts and schemas it was judged on."""

    return f"{model}@{effort}#{prompts_fingerprint()}"


def prompts_fingerprint() -> str:
    from . import cataloguer, extractor, prompts

    parts = [prompts.QUICK_PROMPT, prompts.QUICK_SCHEMA, prompts.FINAL_PROMPT, prompts.FINAL_SCHEMA,
             prompts.RECONCILE_PROMPT, prompts.RECONCILE_SCHEMA, extractor.CODEX_PREAMBLE, extractor.OUTPUT_SCHEMA,
             # the filing that follows learning from work runs on the chat's engine too
             cataloguer.FILE_PROMPT, cataloguer.FILE_SCHEMA, cataloguer.PROFILE_PROMPT, cataloguer.PROFILE_SCHEMA,
             cataloguer.REVIEW_PROMPT, cataloguer.REVIEW_SCHEMA,
             # how a Codex learning call is set up: the learning prompt as its base instructions (lean)
             "codex-context: lean"]
    text = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass
class Route:
    engine: Any            # the extractor to use; None when the chat must wait (its engine is unusable now)
    preferred: str | None  # the engine of the chat's source; None when the source is unknown
    reason: str


class Engines:
    """The engines one learner run may use, built when first needed."""

    def __init__(self, settings: Any, primary: Any, *, build: Callable[[str, str | None, str | None], Any] | None = None,
                 paused: Callable[[str], dict | None] | None = None,
                 covered: Callable[[str], bool] | None = None) -> None:
        self.settings, self.primary = settings, primary
        self._build = build or _build
        self._paused = paused or _paused
        self._covered = covered or _covered
        # ``learn --retry-backend``: the user asked to try a paused engine once; its pause is not a reason to route
        # around it (``availability.before_call`` spends the one try).
        self.retry = bool(getattr(primary, "retry_backend_once", False))
        self._engines: dict[str, Any] = {}
        self._eligible: dict[str, tuple[bool, str]] = {}
        self.models: dict[str, str] = {}   # how each engine's learning model was chosen, for the ledger and status
        self.blocked: dict[str, str] = {}

    # --- what one chat learns on

    def for_source(self, agent: str | None) -> Route:
        source = SOURCE_ENGINES.get(agent or "")
        if source and self.settings.api_active:
            # A preliminary API answer must always be reviewed by the original agent.
            return self._try(source, source, "original agent for API-assisted learning")
        preferred, first, reason = self._first(agent)
        primary = getattr(self.primary, "name", None)
        # The primary as configured (its own model) when the chat goes to it; the source's learning model otherwise
        as_primary = first == primary and (preferred is None or reason.startswith("routing off"))
        order = [name for name in (first, _other(first)) if name in (CLAUDE, CODEX)]
        problems: list[str] = []
        # Read once: a pause that ends between two looks must not send the chat to the other engine.
        waits = self._waits(first)
        for position, backend in enumerate(order):
            if position and (waits or self._waits(first)):
                problems.append("the chat waits for it")
                break
            route = self._try(backend, preferred, reason if position == 0 else f"{'; '.join(problems)}; on the other engine",
                              as_primary=as_primary and position == 0)
            if route.engine is not None:
                return route
            problems.append(route.reason)
        return Route(None, preferred, f"{'; '.join(problems) or 'no engine'}; no engine can learn it now")

    def _first(self, agent: str | None) -> tuple[str | None, str | None, str]:
        """The engine of the chat's source, the one that should learn it, and why that one."""

        preferred, primary = SOURCE_ENGINES.get(agent or ""), getattr(self.primary, "name", None)
        if preferred is None:
            return None, primary, "source unknown: primary engine"
        if not getattr(self.settings, "route_by_source", True):
            return preferred, primary, "routing off: primary engine"
        return preferred, preferred, "routed to the chat's engine"

    def _waits(self, backend: str | None) -> bool:
        """Whether ``backend``'s chats wait for it: it cannot run now, and the user did not let the other cover."""

        return backend in (CLAUDE, CODEX) and self._unusable(backend) is not None and not self._covered(backend)

    def waits_for(self, agent: str | None) -> str | None:
        """The engine a chat of ``agent`` has to wait for now, or None when one can learn it: told without reading
        the chat or building an engine."""

        source = SOURCE_ENGINES.get(agent or "")
        if source and self.settings.api_active:
            return source if self._unusable(source) or not self.eligible(source)[0] else None
        _preferred, first, _reason = self._first(agent)
        if self._waits(first):
            return first
        if first in (CLAUDE, CODEX) and self._unusable(first) and self._unusable(_other(first)):
            return first   # the user let the other one cover, but it cannot run either
        # One that is not installed is covered by the other, so its chats wait for that one.
        stand_in = _other(first)
        if (first in (CLAUDE, CODEX) and first != getattr(self.primary, "name", None) and self._unusable(stand_in)
                and not self._unusable(first) and not self.eligible(first)[0]):
            return stand_in
        return None

    def upkeep(self) -> Any:
        """Choose once for this turn. No retry on a second engine after a call starts."""

        primary = getattr(self.primary, "name", None)
        for name in upkeep_order(self.settings, primary or CLAUDE):
            route = self._try(name, name, "shared upkeep", as_primary=name == primary)
            if route.engine is not None:
                return route.engine
        return None

    def filing_on(self, backend: str | None) -> Any:
        """Reuse this run's primary or resolve a deferred batch's original native engine."""
        if not backend or backend in self.blocked:
            return None
        if backend == getattr(self.primary, "name", None):
            return self.primary if self._unusable(backend) is None else None
        if backend in (CLAUDE, CODEX):
            return self._try(backend, backend, "attached filing").engine
        return None

    def _unusable(self, backend: str) -> str | None:
        """Why ``backend`` cannot run now, read before it is built (no engine process for a paused engine)."""

        if backend in self.blocked:
            return f"{_NAMES[backend]} unusable in this run ({self.blocked[backend]})"
        paused = None if self.retry else self._paused(backend)
        if paused:
            return f"{_NAMES[backend]} paused until {paused.get('retry_at')}"
        return None

    def _try(self, backend: str, preferred: str | None, reason: str, *, as_primary: bool = False) -> Route:
        problem = self._unusable(backend)
        if problem:
            return Route(None, preferred, problem)
        if as_primary and self.primary is not None:
            return Route(self.primary, preferred, reason)
        ok, why = self.eligible(backend)
        if not ok:
            return Route(None, preferred, why)
        note = self.models.get(backend)
        return Route(self.engine(backend), preferred, f"{reason} ({note})" if note else reason)

    # --- the engines

    def engine(self, backend: str) -> Any:
        """The extractor for ``backend`` at its learning model; the primary when it is the same engine and model."""

        if backend not in self._engines:
            model, effort = self._model(backend)
            primary = self.primary
            if (getattr(primary, "name", None) == backend and getattr(primary, "model", None) == model
                    and (backend != CODEX or getattr(primary, "effort", None) == effort)):
                self._engines[backend] = primary
            else:
                engine = self._build(backend, model, effort)
                if engine is not None and self.retry:
                    engine.retry_backend_once = True
                self._engines[backend] = engine
        return self._engines[backend]

    def _model(self, backend: str) -> tuple[str | None, str | None]:
        if backend == CODEX:
            return self.settings.codex_model or None, self.settings.codex_effort
        return self.settings.claude_model or None, None

    def eligible(self, backend: str) -> tuple[bool, str]:
        """Whether ``backend`` can learn chats on this computer, and why not; each engine on its own."""

        if backend not in self._eligible:
            self._eligible[backend] = self._check(backend)
        return self._eligible[backend]

    def _check(self, backend: str) -> tuple[bool, str]:
        if backend == CLAUDE:
            return (True, "") if self.engine(CLAUDE) is not None else (False, "Claude Code is not installed")
        engine = self.engine(CODEX)
        if engine is None:
            return False, "Codex is not installed"
        model = self.settings.codex_model
        # ``command.build_engine`` reads Codex's model list once and puts its everyday model in place of a renamed
        # or retired one, so learning never stops on a model name; the reason travels with every route.
        if model and getattr(engine, "model", model) != model:
            self.models[CODEX] = f"Codex no longer lists {model}; its default model {engine.model or 'is used'}"
        return True, ""

    def built(self, name: str) -> Any:
        """The engine already built for ``name`` in this run, if any."""

        return self._engines.get(name)

    def block(self, name: str, reason: str) -> None:
        """``name`` turned out unusable (signed out, a usage limit): its chats wait for it, or move to the other
        engine when the user said so for this pause."""

        self.blocked[name] = str(reason)[:200]

    def all_blocked(self) -> bool:
        """Whether no engine is left that could learn: every installed engine and the primary blocked or paused
        (a blocked first engine must not stop chats a healthy one has not reached)."""

        primary = getattr(self.primary, "name", None)
        if primary is not None and primary not in (CLAUDE, CODEX) and primary not in self.blocked:
            return False   # an engine of another kind (a stand-in) is judged by this run's blocks only
        for backend in (CLAUDE, CODEX):
            # The same retry-aware reading as routing, and before anything is built: a paused engine is not built.
            if self._unusable(backend) is None and (backend == primary or self.eligible(backend)[0]):
                return False
        return True


_NAMES = {CLAUDE: "Claude Code", CODEX: "Codex"}


def _other(backend: str | None) -> str | None:
    return {CLAUDE: CODEX, CODEX: CLAUDE}.get(backend or "")


def _build(backend: str, model: str | None, effort: str | None) -> Any:
    # Through the one place engines are made (``command.build_engine``), so every route builds them alike.
    from .command import build_engine

    engine = build_engine(backend, model)
    if engine is not None and backend == CODEX and effort:
        engine.effort = effort
    return engine


def _covered(backend: str) -> bool:
    from . import cover

    return cover.covered(backend)


def _paused(backend: str) -> dict | None:
    from . import availability

    return availability.active(backend)
