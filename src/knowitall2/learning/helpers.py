"""The same client-local helper actions for the dashboard and headless clients."""
from __future__ import annotations

import json
from dataclasses import asdict

from ..memory import MemoryInputError
from . import api_engine, availability, helper_key, helper_settings, helper_usage
from .extractor import ExtractionError
from .state import LockBusy, load_settings


def status():
    try:
        config = helper_settings._config()
        settings = load_settings()
        choices = helper_settings.choices(config)
    except MemoryInputError:
        return {"error": "Repair the local learning settings.", "active": False}
    pauses = {}
    for stage in ("quick", "filing"):
        pause = availability.active("openai-" + stage)
        if pause:
            pauses[stage] = {"category": pause.get("category"), "until": pause.get("retry_at")}
    usage = api_engine.status()
    remaining = None if usage["used_usd"] is None else max(0, round(choices.limit_usd - usage["used_usd"], 9))
    return {"version": 1, "active": settings.api_active, "remaining_usd": remaining, "learning": settings.enabled is True,
            "preferences": asdict(choices), "efforts": list(helper_settings.EFFORTS),
            "recent": helper_usage.recent(json.dumps(config.get("api_helper_baseline", {}))),
            "pauses": pauses, **usage}


def action(name, values, *, expected=None):
    if name == "configure":
        if not values:
            raise MemoryInputError("Choose a helper setting to change.")
        helper_settings.configure(values, expected=expected)
    elif name in ("connect", "remove"):
        if name == "connect":
            helper_key.save(values.get("key"))
        else:
            helper_key.remove()
        helper_settings.clear_pauses()
    elif name == "test":
        c = helper_settings.choices()
        models = values.get("models", [m for m in (c.quick_model, c.filing_model) if m])
        if (not isinstance(models, list) or not models or len(models) > 2
                or any(not isinstance(m, str) or m not in api_engine.RATES for m in models)):
            raise MemoryInputError("Choose a listed helper model to test.")
        try:
            api_engine.test_connection(models)
        except ExtractionError as exc:
            raise MemoryInputError(str(exc)) from None
        return {"version": 1, "message": "Token count accepted for " + ", ".join(dict.fromkeys(models))
                + ". Generation was not tested."}
    elif name != "status":
        raise MemoryInputError("Unknown AI helper action.")
    return status()


def add_parser(commands):
    parser = commands.add_parser("helpers", help="configure AI helpers on this client (JSON)")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    actions.add_parser("test", help="count synthetic input tokens without generating an answer")
    config = actions.add_parser("configure")
    for field in ("enabled", "fallback"):
        config.add_argument("--" + field, choices=("on", "off"))
    config.add_argument("--limit-usd", type=int)
    for stage in ("quick", "filing"):
        config.add_argument("--" + stage, dest=stage + "_model", choices=["agent", *api_engine.RATES])
        config.add_argument("--" + stage + "-effort", choices=helper_settings.EFFORTS)


def main(args):
    changes = {}
    for key in asdict(helper_settings.Choices()):
        value = getattr(args, key, None)
        if value is not None:
            if key in ("enabled", "fallback"):
                value = value == "on"
            changes[key] = "" if value == "agent" else value
    try:
        result = action(args.action, changes)
    except MemoryInputError as exc:
        result = {"error": str(exc)}
    except (OSError, LockBusy):
        result = {"error": "Local AI helper settings unavailable. Try again."}
    print(json.dumps(result))
    return int("error" in result)
