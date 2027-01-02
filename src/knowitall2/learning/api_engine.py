"""Optional, tool-free Responses API calls for two specific learning steps.

Both jobs share a calendar-month allowance in this data home. Only confirmed
complimentary usage is exempt. Unknown payers count at the estimated cost,
and missing receipts keep the original reservation for the rest of the month.
"""
from __future__ import annotations

import http.client
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..paths import data_home
from . import availability, helper_key, ledger
from .helper_settings import EFFORTS
from .extractor import (MAX_CANDIDATES, OUTPUT_SCHEMA, SYSTEM_PROMPT, ExtractionError, payload_items,
                        render_input, strict_schema)
from .state import load_settings

KEY_ENV = helper_key.KEY_ENV
# Nanodollars per token, standard short context, including 30m cache writes.
# https://developers.openai.com/api/docs/pricing
RATES = {"gpt-6-luna": (125, 500), "gpt-5.6-luna": (250, 1200), "gpt-5.6-terra": (2500, 12000)}
DOLLAR = 1_000_000_000
MAX_INPUT = 60_000
OUTPUT_LIMITS = {"quick": 8192, "filing": 6144}
MAX_REPLY = 2_000_000
MAX_ALLOWANCE = 100


def _path():
    return data_home() / "learner" / "api-allowance.db"


def _now():
    return datetime.now(timezone.utc)


def _month(now):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, (start + timedelta(days=32)).replace(day=1)


@dataclass(frozen=True)
class _Totals:
    developer: int = 0
    unknown: int = 0
    reserved: int = 0
    complimentary: int = 0

    @property
    def used(self):
        return self.developer + self.unknown + self.reserved


def _totals(db, now):
    # Earlier versions wrote SQLite CURRENT_TIMESTAMP (UTC, no offset).
    # Only one exact label exempts a receipt. Unrecognized payers stay counted.
    start, end = _month(now)
    amounts = dict(db.execute(
        "SELECT payer, sum(amount) FROM calls WHERE at >= ? AND at < ? GROUP BY payer",
        (start.date().isoformat(), end.date().isoformat())))
    developer = amounts.pop("developer", 0)
    reserved = amounts.pop(None, 0)
    complimentary = amounts.pop("openai", 0)
    return _Totals(developer, sum(amounts.values()), reserved, complimentary)


def _usage(now):
    if not _path().exists():
        return _Totals()
    with closing(sqlite3.connect(_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return _totals(db, now)


def status() -> dict:
    """No prompt, key, account details or provider error body reach the dashboard."""
    now = _now()
    start, end = _month(now)
    try:
        totals = _usage(now)
    except (sqlite3.Error, OSError):
        totals = None
    return {"models": list(RATES), **helper_key.status(), "max_usd": MAX_ALLOWANCE,
            "month_utc": start.strftime("%Y-%m"), "resets_at": end.isoformat(),
            "used_usd": totals.used / DOLLAR if totals else None,
            "developer_usd": totals.developer / DOLLAR if totals else None,
            "unknown_usd": totals.unknown / DOLLAR if totals else None,
            "reserved_usd": totals.reserved / DOLLAR if totals else None,
            "complimentary_usd": totals.complimentary / DOLLAR if totals else None}


def _reserve(limit: int, model: str, amount: int, attempt: str) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS calls (attempt TEXT PRIMARY KEY, model TEXT NOT NULL, "
                   "amount INTEGER NOT NULL CHECK(amount >= 0), payer TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.execute("CREATE INDEX IF NOT EXISTS calls_at ON calls(at)")
        # Read the clock only after acquiring the writer lock. Use that same
        # instant for admission and insertion, even across a month boundary.
        now = _now()
        if _totals(db, now).used + amount > limit * DOLLAR:
            raise _blocked("monthly allowance too small for another call", category="budget")
        db.execute("INSERT INTO calls(attempt, model, amount, at) VALUES(?,?,?,?)",
                   (attempt, model, amount, now.strftime("%Y-%m-%d %H:%M:%S")))


def _settle(attempt: str, amount: int, payer: str) -> None:
    with closing(sqlite3.connect(_path(), timeout=3)) as db, db:
        updated = db.execute("UPDATE calls SET amount=?, payer=? WHERE attempt=? AND payer IS NULL AND amount>=?",
                             (amount, payer, attempt, amount))
        if updated.rowcount != 1:
            raise _blocked("usage exceeded the reservation or it could not be reconciled", attempted=True)


def _blocked(reason: str, *, category: str = "api", attempted: bool = False) -> ExtractionError:
    return ExtractionError("OpenAI API: " + reason, blocking=True, category=category, attempted=attempted)


def _post(path: str, payload: dict, key: str) -> dict:
    # Fixed destination. Do not follow redirects or log provider text.
    connection = http.client.HTTPSConnection("api.openai.com", timeout=180 if not path else 90)
    try:
        try:
            connection.connect()
        except (OSError, http.client.HTTPException):
            raise _blocked("connection failed before dispatch", category="connection") from None
        connection.request("POST", "/v1/responses" + path, json.dumps(payload).encode(),
                           {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        reply = connection.getresponse()
        if reply.status != 200:
            rejected = reply.status in (400, 401, 403, 429)
            raise _blocked(f"request failed (HTTP {reply.status})", category=f"http-{reply.status}",
                           attempted=not path and not rejected)
        raw = reply.read(MAX_REPLY + 1)
        if len(raw) > MAX_REPLY:
            raise ValueError
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError
        return result
    finally:
        connection.close()


def test_connection(models):
    """Only count a synthetic input. No generation, ledger entry or routing change."""
    _, key = helper_key.resolve()
    if not key:
        raise _blocked("no readable API key on this client")
    for model in dict.fromkeys(models):
        if model not in RATES:
            raise _blocked("select a supported model")
        try:
            count = _post("/input_tokens", {"model": model, "input": "Connection test."}, key)["input_tokens"]
            if type(count) is not int or count <= 0:
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError, OSError, http.client.HTTPException):
            raise _blocked("connection or token count failed") from None


def _matches(value: Any, schema: dict) -> bool:
    """The small schema subset used by quick extraction and filing, including local list limits."""
    if schema["type"] == "object":
        props = schema["properties"]
        return isinstance(value, dict) and value.keys() == props.keys() and all(
            _matches(value[k], sub) for k, sub in props.items())
    if schema["type"] == "array":
        return (isinstance(value, list) and len(value) >= schema.get("minItems", 0)
                and ("maxItems" not in schema or len(value) <= schema["maxItems"])
                and all(_matches(item, schema["items"]) for item in value))
    if schema["type"] == "boolean":
        return type(value) is bool
    return (schema["type"] == "string" and isinstance(value, str)
            and ("enum" not in schema or value in schema["enum"]))


def _answer(response: dict, schema: dict) -> dict:
    messages = [m for m in response["output"] if m["type"] != "reasoning"]
    if (response["status"] != "completed" or len(messages) != 1 or messages[0]["type"] != "message"
            or len(messages[0]["content"]) != 1 or messages[0]["content"][0]["type"] != "output_text"):
        raise ValueError
    answer = json.loads(messages[0]["content"][0]["text"])
    if not _matches(answer, schema):
        raise ValueError
    return answer


class ApiEngine:
    """One route per stage. The regular agent is never replaced on the engine registry."""

    check_availability = True
    _runner = None
    last_usage = last_attempt = resolved_model = None

    def __init__(self, settings, stage: str, native):
        self.stage = stage
        self.output_limit = OUTPUT_LIMITS[stage]
        self.name = "openai-" + stage
        self.model = getattr(settings, f"api_{stage}_model")
        self.effort = getattr(settings, f"api_{stage}_effort")
        self.settings = settings
        self.native = native

    def extract(self, dossier):
        result = self.run(render_input(dossier), schema=OUTPUT_SCHEMA, system_prompt=SYSTEM_PROMPT)
        return payload_items(result, "memories", MAX_CANDIDATES)

    def run(self, text: str, *, schema: dict, system_prompt: str) -> dict:
        from .cataloguer import FILE_PROMPT, FILE_SCHEMA
        expected = {"quick": (OUTPUT_SCHEMA, SYSTEM_PROMPT), "filing": (FILE_SCHEMA, FILE_PROMPT)}
        if (schema, system_prompt) != expected[self.stage]:
            raise _blocked("unapproved learning step")
        self.name = "openai-" + self.stage
        self.api_payer = None
        try:
            with ledger.context(route_reason=f"configured API {self.stage}", helper_effort=self.effort,
                                native_engine=getattr(self.native, "name", None)):
                return self._request(text, schema, system_prompt)
        except ExtractionError as exc:
            # An ambiguous launch must never cause a second request.
            current = load_settings()
            disabled = not current.api_active or not getattr(current, f"api_{self.stage}_model")
            if (exc.attempted or self.launch is not None or current.enabled is not True
                    or not (disabled or current.api_fallback and self._still_selected())):
                raise
            self.name = self.native.name
            with ledger.context(route_reason=f"API {self.stage} unavailable before generation",
                                helper_fallback=self.stage):
                try:
                    return self.native.run(text, schema=schema, system_prompt=system_prompt)
                finally:
                    self.last_attempt = getattr(self.native, "last_attempt", None)
                    self.last_usage = getattr(self.native, "last_usage", None)

    def _still_selected(self):
        # A sweep can outlive a change of settings. Check again after token counting.
        current = load_settings()
        return (current.api_active and getattr(current, f"api_{self.stage}_model") == self.model
                and getattr(current, f"api_{self.stage}_effort") == self.effort
                and current.api_limit_usd == self.settings.api_limit_usd
                and current.api_fallback == self.settings.api_fallback)

    @availability.guarded
    def _request(self, text: str, schema: dict, prompt: str) -> dict:
        try:
            return self._generate(text, schema, prompt)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, OverflowError,
                http.client.HTTPException, sqlite3.Error, OSError):
            raise _blocked("connection, response validation or accounting failed",
                           attempted=self.launch is not None) from None

    def _generate(self, text: str, schema: dict, prompt: str) -> dict:
        if not self._still_selected():
            raise _blocked("learning settings changed during this run")
        _, key = helper_key.resolve()
        if not key:
            raise _blocked(f"set {KEY_ENV} or connect a key for this client", category="key")
        limit = self.settings.api_limit_usd
        if (self.model not in RATES or self.effort not in EFFORTS
                or type(limit) is not int or not 1 <= limit <= MAX_ALLOWANCE):
            raise _blocked("select a supported model and set an allowance")
        incoming, outgoing = RATES[self.model]
        if _usage(_now()).used + self.output_limit * outgoing > limit * DOLLAR:
            raise _blocked("monthly allowance too small for another call", category="budget")
        request = dict(model=self.model, instructions=prompt, input=text,
                       text={"format": {"type": "json_schema", "name": self.stage,
                                        "strict": True, "schema": strict_schema(schema)}})
        count = _post("/input_tokens", request, key)["input_tokens"]
        if type(count) is not int or not 0 < count <= MAX_INPUT:
            raise _blocked("input does not fit this route")
        reserved = (count + 512) * incoming + self.output_limit * outgoing
        if not self._still_selected():
            raise _blocked("learning settings changed during this run")
        _reserve(limit, self.model, reserved, self.last_attempt)
        self.launch = "starting"
        try:
            response = _post("", dict(request, store=False, service_tier="default", max_output_tokens=self.output_limit,
                                      reasoning={"effort": self.effort}), key)
        except ExtractionError as exc:
            if not exc.attempted:  # Explicit rejection or connection failure before sending.
                _settle(self.last_attempt, 0, "rejected")
                self.launch = None
            raise
        self.launch = "confirmed"
        try:
            inputs, outputs, self.api_payer = self._receipt(response, count)
        except (KeyError, ValueError, TypeError, AttributeError):
            # A reply arrived, but its cost cannot be verified. Count the full
            # estimate as unknown this month, separately from in-flight calls.
            _settle(self.last_attempt, reserved, "unknown")
            raise
        self.resolved_model = self.model
        amount = inputs * incoming + outputs * outgoing
        _settle(self.last_attempt, amount, self.api_payer)
        self.last_usage = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": inputs + outputs,
                           "api_max_usd": amount / DOLLAR}
        details = response.get("usage", {}).get("output_tokens_details")
        if isinstance(details, dict) and type(details.get("reasoning_tokens")) is int:
            self.last_usage["reasoning_tokens"] = details["reasoning_tokens"]
        if response.get("status") == "incomplete":
            reason = response.get("incomplete_details")
            exhausted = isinstance(reason, dict) and reason.get("reason") == "max_output_tokens"
            message = "incomplete response (output limit reached)" if exhausted else "incomplete response"
            raise _blocked(message, category="incomplete", attempted=True)
        answer = _answer(response, schema)
        if self.stage == "filing":
            ids = [item["id"] for item in answer["notes"]]
            if set(ids) != self.expected_ids or len(ids) != len(self.expected_ids):
                raise ValueError
        return answer

    def _receipt(self, response, count):
        if response["model"] != self.model:
            raise ValueError
        usage = response["usage"]
        writes = (usage.get("input_tokens_details") or {}).get("cache_write_tokens_details") or {}
        if writes.get("ttl_12h_tokens"):
            raise ValueError
        inputs, outputs = usage["input_tokens"], usage["output_tokens"]
        if (type(inputs) is not int or type(outputs) is not int or not count <= inputs <= count + 512
                or not 0 <= outputs <= self.output_limit):
            raise ValueError
        payer = (response.get("billing") or {}).get("payer")
        return inputs, outputs, payer if payer in ("openai", "developer") else "unknown"
