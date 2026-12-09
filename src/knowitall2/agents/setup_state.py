"""Agent setup states shared by setup, update, Doctor, and the app."""

from enum import StrEnum
from pathlib import Path

from ..files import write_text_atomic
from ..paths import data_home
from . import instructions
from .base import MANAGED_MARKER, SKILL_NAME, AgentAdapter, Check, cli_command


class SetupState(StrEnum):
    MISSING = "missing"
    PENDING = "pending"
    SKIPPED = "skipped"
    CONFIGURED = "configured"


def _skip_file(name: str, user_home: Path | None) -> Path:
    profile = data_home() if user_home is None else user_home / ".knowitall2"
    return profile / "agent-setup" / f"{name}.skip"


def set_skipped(name: str, skipped: bool, *, user_home: Path | None = None) -> None:
    path = _skip_file(name, user_home)
    if skipped:
        write_text_atomic(path, "Skipped by choice.\n")
    else:
        path.unlink(missing_ok=True)


def setup_state(adapter: AgentAdapter, *, user_home: Path | None = None) -> SetupState:
    if not adapter.installed():
        return SetupState.MISSING
    # A failed setup can have written hooks or registered MCP before writing the Skill.
    marker = adapter.skills_dir / SKILL_NAME / MANAGED_MARKER
    if marker.is_file() or adapter.has_registration_or_hooks() or instructions.has_block(adapter.instructions_path):
        return SetupState.CONFIGURED
    if _skip_file(adapter.name, user_home).is_file():
        return SetupState.SKIPPED
    return SetupState.PENDING


def setup_note(adapter: AgentAdapter, state: SetupState, *, shared: bool) -> Check | None:
    if state == SetupState.SKIPPED:
        return Check(adapter.display_name, True, "setup skipped by choice")
    if state == SetupState.PENDING:
        setup = cli_command("setup", adapter.name, "--join-code", "<code>") if shared else adapter.setup_command()
        preface = "Make a separate join code for this agent on the server. " if shared else ""
        skip = cli_command("setup", "--skip", adapter.name)
        return Check(adapter.display_name, True, "installed but KnowItAll2 setup is pending",
                     f"{preface}Run {setup} to set it up, or {skip} to skip it.")
    return None
