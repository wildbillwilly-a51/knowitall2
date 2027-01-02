"""Local, bounded estimates. Never equate token counts with plan credits."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from statistics import median

from . import ledger

STAGES = {"transcript-quick": "quick", "catalog-file": "filing"}
AGENTS = ("claude-cli", "codex-cli")


def _tokens(usage):
    def count(key):
        n = usage.get(key)
        return n if type(n) is int and n > 0 else 0

    return count("total_tokens") or count("input_tokens") + count("output_tokens")


def _attempts(since):
    events = ledger.read(since)
    ends = {e["id"]: e for e in events if e.get("event") == "end" and isinstance(e.get("id"), str)}
    for event in events:
        if event.get("event") in ("start", "deferred") and isinstance(event.get("id"), str):
            yield event, ends.get(event["id"], {})


def baseline():
    now = datetime.now(timezone.utc)
    samples = {}
    for start, end in _attempts(now - timedelta(days=14)):
        stage, agent = STAGES.get(str(start.get("purpose"))), start.get("backend")
        if stage and agent in AGENTS and end.get("outcome") == "ok" and isinstance(end.get("usage"), dict):
            total = _tokens(end["usage"])
            if total:
                samples.setdefault(f"{agent}/{stage}", []).append(total)
    return {name: {"date": now.date().isoformat(), "samples": len(items), "median": round(median(items))}
            for name, items in samples.items()}


def recent(reference):
    try:
        path = ledger.path()
        stamp = path.stat().st_mtime_ns
    except OSError:
        return []
    return _recent(path, stamp, int(datetime.now(timezone.utc).timestamp() // 60), reference)


@lru_cache(maxsize=4)
def _recent(path, stamp, minute, reference):
    import json
    from .api_engine import RATES

    history = json.loads(reference)
    rows = {}
    for start, end in _attempts(datetime.fromtimestamp(minute * 60, timezone.utc) - timedelta(days=7)):
        backend = start.get("backend")
        if backend not in ("openai-quick", "openai-filing") and not start.get("helper_fallback"):
            continue
        stage = start.get("helper_fallback") or backend[7:]
        if stage not in ("quick", "filing"):
            continue
        fallback = bool(start.get("helper_fallback"))
        native = backend if fallback else start.get("native_engine")
        agent = native if native in AGENTS else "unknown"
        model = start.get("model_configured")
        if fallback:
            model = "agent"
        elif not isinstance(model, str) or model not in RATES:
            model = "unknown"
        effort = start.get("helper_effort")
        if effort not in ("medium", "high", "xhigh"):
            effort = ""
        row = rows.setdefault((stage, model, effort, agent), Counter())
        if fallback:
            row["fallbacks"] += 1
            if end.get("outcome") != "ok":
                row["fallback_failed"] += 1
            continue
        if start["event"] == "deferred":
            row["paused"] += 1
            continue
        if end.get("outcome") == "ok":
            row["avoided_calls"] += 1
        elif not end or end.get("launch") == "unknown":
            row["unconfirmed"] += 1
        else:
            row["failed"] += 1
            if end.get("category") == "incomplete":
                row["incomplete"] += 1
        usage = end.get("usage")
        if isinstance(usage, dict):
            row["tokens"] += _tokens(usage)
            payer = end.get("api_payer")
            row[payer if payer in ("openai", "developer") else "unknown"] += 1
            if isinstance(usage.get("api_max_usd"), (float, int)):
                row["gross_usd"] += usage["api_max_usd"]
    results = []
    for (stage, model, effort, agent), row in rows.items():
        sample = history.get(f"{agent}/{stage}") if isinstance(history, dict) else None
        estimate = None
        if (isinstance(sample, dict) and type(sample.get("samples")) is int and sample["samples"] >= 3
                and type(sample.get("median")) is int and row["avoided_calls"]):
            estimate = row["avoided_calls"] * sample["median"]
            sample = {k: sample.get(k) for k in ("date", "median", "samples")}
        results.append(dict(row, stage=stage, model=model, effort=effort, agent=agent,
                            estimated_native_tokens=estimate, baseline=sample if estimate else None))
    return results
