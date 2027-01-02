"""One local helper policy. Keep disabled routes blank for older clients."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from ..files import read_text, write_text_atomic
from ..memory import MemoryInputError
from . import availability
from .state import config_path, settings_lock

DEFAULT_MODEL = "gpt-5.6-luna"
EFFORTS = ("medium", "high", "xhigh")


@dataclass
class Choices:
    enabled: bool = False
    quick_model: str = DEFAULT_MODEL
    filing_model: str = DEFAULT_MODEL
    quick_effort: str = "high"
    filing_effort: str = "high"
    limit_usd: int = 0
    fallback: bool = True


def validate(values):
    from .api_engine import MAX_ALLOWANCE, RATES

    if not isinstance(values, dict) or values.keys() != asdict(Choices()).keys():
        raise MemoryInputError("Invalid AI helper settings.")
    c = Choices(**values)
    if type(c.enabled) is not bool or type(c.fallback) is not bool:
        raise MemoryInputError("Choose on or off for helpers and fallback.")
    for model in (c.quick_model, c.filing_model):
        if not isinstance(model, str) or model and model not in RATES:
            raise MemoryInputError("Choose the agent or a listed OpenAI model.")
    if c.quick_effort not in EFFORTS or c.filing_effort not in EFFORTS:
        raise MemoryInputError("Choose a listed reasoning effort.")
    if type(c.limit_usd) is not int or not 0 <= c.limit_usd <= MAX_ALLOWANCE:
        raise MemoryInputError(f"Choose a whole dollar allowance from 0 to {MAX_ALLOWANCE}.")
    if c.enabled and not (c.quick_model or c.filing_model):
        raise MemoryInputError("Choose at least one helper model or turn helpers off.")
    if c.enabled and not c.limit_usd:
        raise MemoryInputError("Set a monthly API allowance of at least $1 or turn helpers off.")
    return c


def effective(settings, saved):
    try:
        c = validate(saved)
    except MemoryInputError:
        c = Choices()
    for name, value in mirror(c).items():
        setattr(settings, name, value)


def mirror(c):
    return {"api_" + k: "" if k.endswith("_model") and not c.enabled else v
            for k, v in asdict(c).items() if k != "enabled"}


def _config():
    try:
        data = json.loads(read_text(config_path()))
    except FileNotFoundError:
        return {}
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("learning", {}), dict):
        raise MemoryInputError("Repair this client's settings before configuring helpers.")
    return data


def choices(data=None):
    data = _config() if data is None else data
    try:
        if "api_helpers" in data:
            return validate(data["api_helpers"])
        # 0.39 saved every field even if the user never touched these controls.
        old = data.get("learning", {})
        q, f = old.get("api_quick_model", ""), old.get("api_filing_model", "")
        limit = old.get("api_limit_usd", 0)
        if q or f or limit:
            return validate(asdict(Choices(bool(q or f), q, f, "medium", "medium", limit,
                                           old.get("api_fallback", False))))
    except MemoryInputError:
        pass  # Never infer permission from a corrupt switch.
    return Choices()


def clear_pauses():
    for stage in ("quick", "filing"):
        availability.clear("openai-" + stage)


def configure(changes, *, expected=None):
    path = config_path()
    with settings_lock(path):
        data = _config()
        previous = choices(data)
        if expected is not None and expected != asdict(previous):
            raise MemoryInputError("Helper settings changed elsewhere. Reload this page before saving.")
        new = validate({**asdict(previous), **changes})
        if new.enabled and (not previous.enabled or "api_helper_baseline" not in data):
            from .helper_usage import baseline
            data["api_helper_baseline"] = baseline()
        data["api_helpers"] = asdict(new)
        data.setdefault("learning", {}).update(mirror(new))
        write_text_atomic(path, json.dumps(data, indent=2) + "\n")
    if new != previous:
        clear_pauses()
    return new
