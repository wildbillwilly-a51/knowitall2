"""Install one native Windows learner wakeup for the installed profile."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

from .. import journal
from ..agents import AGENT_NAMES, Check, adapter_for
from ..agents.base import cli_command, console_python, was_set_up
from ..app.shortcut import ShortcutError, _powershell, quoted
from ..files import is_file, read_text, write_text_atomic
from ..paths import HOME_ENVIRONMENT_VARIABLE, data_home
from .state import load_settings

_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_NS = {"": _NAMESPACE}
_DESCRIPTION = "KnowItAll2 background learning wakeup"
_SCRIPT = "knowitall2-wakeup.pyw"
_INTERVAL = "PT10M"


def _installed_home() -> Path | None:
    home = data_home().resolve()
    source = Path(__file__).resolve().parents[2]
    return home if sys.platform == "win32" and source == home / "app" / "src" else None


def _active() -> bool:
    from ..conversation_settings import active

    return (load_settings().enabled or active()) and any(was_set_up(adapter_for(name)) for name in AGENT_NAMES)


def _name(home: Path) -> str:
    key = hashlib.sha256(os.path.normcase(str(home)).encode("utf-8")).hexdigest()[:12]
    return f"KnowItAll2 learner {key}"


def _arguments(home: Path) -> str:
    return f'-I -B "{home / _SCRIPT}"'


def _launcher(home: Path) -> str:
    interpreter = Path(console_python()).resolve()
    return (
        "import os, sys\n"
        f"os.environ[{HOME_ENVIRONMENT_VARIABLE!r}] = {str(home)!r}\n"
        f"sys.path.insert(0, {str(home / 'app' / 'src')!r})\n"
        f"sys.executable = {str(interpreter)!r}\n"
        "from knowitall2.learning.wakeup import tick\n"
        "raise SystemExit(tick())\n"
    )


def _field(task: ET.Element, path: str, default: str = "") -> str:
    return task.findtext(path, default, _NS)


def _query(home: Path) -> ET.Element | None:
    name = quoted(_name(home))
    output = _powershell(
        f"$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; "
        f"$task = Get-ScheduledTask -TaskPath '\\' -TaskName {name} -ErrorAction SilentlyContinue; "
        f"if ($task) {{ Export-ScheduledTask -TaskPath '\\' -TaskName {name} }}; exit 0",
        failure="Windows could not read the learning wakeup")
    return ET.fromstring(output.strip().lstrip("\ufeff")) if output.strip() else None


def _owned(task: ET.Element, home: Path) -> bool:
    return (_field(task, "RegistrationInfo/Description") == _DESCRIPTION
            and _field(task, "Actions/Exec/Arguments") == _arguments(home))


def _xml(home: Path, pythonw: Path, sid: str, *, start: datetime) -> str:
    root = ET.fromstring(f"""<Task version="1.2">
  <RegistrationInfo><Description>{_DESCRIPTION}</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger><StartBoundary /><Repetition><Interval>{_INTERVAL}</Interval></Repetition></TimeTrigger>
    <LogonTrigger><UserId /></LogonTrigger>
  </Triggers>
  <Principals><Principal id="Owner"><UserId /><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable><WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit><Enabled>true</Enabled><Priority>6</Priority></Settings>
  <Actions Context="Owner"><Exec><Command /><Arguments /><WorkingDirectory /></Exec></Actions>
</Task>""")
    root.set("xmlns", _NAMESPACE)
    for path, value in {
        "Triggers/TimeTrigger/StartBoundary": start.isoformat(timespec="seconds"),
        "Triggers/LogonTrigger/UserId": sid, "Principals/Principal/UserId": sid,
        "Actions/Exec/Command": str(pythonw), "Actions/Exec/Arguments": _arguments(home),
        "Actions/Exec/WorkingDirectory": str(home),
    }.items():
        root.find(path).text = value
    return ET.tostring(root, encoding="unicode")


def _matches(task: ET.Element, home: Path, pythonw: Path, sid: str, account: str) -> bool:
    fields = {
        "Principals/Principal/UserId": sid, "Principals/Principal/LogonType": "InteractiveToken",
        "Triggers/TimeTrigger/Repetition/Interval": _INTERVAL,
        "Actions/Exec/Command": str(pythonw), "Actions/Exec/WorkingDirectory": str(home),
        "Settings/MultipleInstancesPolicy": "IgnoreNew", "Settings/StartWhenAvailable": "true",
        "Settings/ExecutionTimeLimit": "PT5M", "Settings/DisallowStartIfOnBatteries": "false",
        "Settings/StopIfGoingOnBatteries": "false", "Settings/Priority": "6",
    }
    return (_owned(task, home) and _field(task, "Settings/Enabled", "true") == "true"
            and _field(task, "Settings/WakeToRun", "false") == "false"
            and _field(task, "Principals/Principal/RunLevel", "LeastPrivilege") == "LeastPrivilege"
            and _field(task, "Triggers/LogonTrigger/UserId").casefold() in (sid.casefold(), account.casefold())
            and all(_field(task, f"Triggers/{name}/Enabled", "true") == "true"
                    for name in ("TimeTrigger", "LogonTrigger"))
            and len(task.findall("Triggers/*", _NS)) == 2 and len(task.findall("Actions/*", _NS)) == 1
            and all(_field(task, path) == value for path, value in fields.items()))


def _identity() -> tuple[str, str]:
    result = _powershell("$owner = [Security.Principal.WindowsIdentity]::GetCurrent(); "
                         "$owner.User.Value; $owner.Name",
                         failure="Windows could not identify the learning account").strip().splitlines()
    if len(result) != 2 or not all(result):
        raise ShortcutError("Windows did not identify the learning account")
    return result[0], result[1]


def reconcile() -> str | None:
    """Apply the installed profile's consent and agent setup to its native task."""
    home = _installed_home()
    if home is None:
        return None
    try:
        task = _query(home)
        if task is not None and not _owned(task, home):
            raise ShortcutError("a different Windows task has the learning wakeup's name")
        name = quoted(_name(home))
        if not _active():
            if task is not None:
                _powershell(f"$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; "
                            f"Unregister-ScheduledTask -TaskPath '\\' -TaskName {name} -Confirm:$false",
                            failure="Windows could not remove the learning wakeup")
                return "removed the Windows learning wakeup"
            return None
        pythonw = Path(console_python()).with_name("pythonw.exe")
        if not pythonw.is_file():
            raise ShortcutError("pythonw.exe is unavailable beside this installation's Python")
        launcher = home / _SCRIPT
        text = _launcher(home)
        if not is_file(launcher) or read_text(launcher) != text:
            write_text_atomic(launcher, text)
        sid, account = _identity()
        if task is not None and _matches(task, home, pythonw, sid, account):
            return None
        start = datetime.now(timezone.utc) + timedelta(minutes=1)
        definition = quoted(_xml(home, pythonw, sid, start=start))
        force = " -Force" if task is not None else ""
        _powershell(f"$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; "
                    f"Register-ScheduledTask -TaskPath '\\' -TaskName {name} "
                    f"-Xml {definition}{force} | Out-Null", failure="Windows could not register the learning wakeup")
        return "set up the Windows learning wakeup"
    except (OSError, ShortcutError, ET.ParseError) as exc:
        journal.problem("learning wakeup", str(exc))
        return f"The Windows learning wakeup needs attention. {exc}. Run {cli_command('doctor')}."


def _receipt(home: Path) -> Path:
    return home / "learner" / "wakeup.json"


def tick() -> int:
    """Put in a new version when one is due, else nudge the normal learner; report whether the task could check."""
    from ..hooks import maybe_start_learner
    from ..update_check import maybe_update

    now = datetime.now(timezone.utc).isoformat()
    path = _receipt(data_home())
    if updating := maybe_update():
        # The update refreshes this task and starts learning again itself; learning now would run the old code.
        write_text_atomic(path, json.dumps({"at": now, "started": False, "update": updating}) + "\n")
        return 0
    try:
        started = maybe_start_learner()
    except Exception as exc:
        write_text_atomic(path, json.dumps({"at": now, "error": type(exc).__name__}) + "\n")
        return 1
    write_text_atomic(path, json.dumps({"at": now, "started": started}) + "\n")
    return 0


def check() -> Check | None:
    """Read back the native task and its most recent invocation without repairing it."""
    home = _installed_home()
    if home is None or not _active():
        return None
    label = "learning wakeup"
    repair = ("learn", "--enable") if load_settings().enabled else ("conversations", "on", "--yes")
    fix = f"Run {cli_command(*repair)} to repair the task."
    try:
        task = _query(home)
        if task is None:
            return Check(label, False, "the Windows task is missing", fix)
        if not _matches(task, home, Path(console_python()).with_name("pythonw.exe"), *_identity()):
            return Check(label, False, "the Windows task is disabled or changed", fix)
        if not is_file(home / _SCRIPT) or read_text(home / _SCRIPT) != _launcher(home):
            return Check(label, False, "the Windows launcher is missing or changed", fix)
        path = _receipt(home)
        if not is_file(path):
            due = datetime.fromisoformat(_field(task, "Triggers/TimeTrigger/StartBoundary")).astimezone(timezone.utc)
            if datetime.now(timezone.utc) - due >= timedelta(minutes=30):
                return Check(label, False, "the task has never checked despite being due", fix)
            return Check(label, True, "the task is registered and awaits its first tick")
        last = json.loads(read_text(path))
        at = datetime.fromisoformat(last["at"])
        if last.get("error") or datetime.now(timezone.utc) - at >= timedelta(minutes=30):
            return Check(label, False, f"the most recent tick failed or is stale ({at.isoformat()})", fix)
        return Check(label, True, f"the task checked at {at.isoformat()}")
    except (OSError, ShortcutError, ET.ParseError, KeyError, TypeError, ValueError):
        return Check(label, False, "Windows could not verify the learning task or its last tick", fix)
