"""Единый учёт вызовов модели и денежных расходов экземпляра.

Источники: logs/model.jsonl, state/agent_runs.json, state/proposals.json и extra-записи модулей.
UsageLedger сохраняет дневной снимок расходов через JsonStore (чистка журналов не стирает историю).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import time
from pathlib import Path

from ..runtime.jsonstore import JsonStore


def model_events(path: Path):
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # Intentional: a truncated entry does not break the whole report
                if isinstance(row, dict) and _number(row.get("ts")):
                    yield row
    except FileNotFoundError:
        return  # Log does not exist before the first model call


def _number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _pos_num(value) -> float:
    return float(value) if _number(value) and value > 0 else 0.0


def _load_json_list(path: Path) -> list:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def model_cost(row: dict) -> float | None:
    cost = row.get("cost_usd")
    if not _number(cost) or cost < 0:
        return None
    if cost == 0 and not row.get("cost_source") and row.get("provider") in (
        "codex", "codex_web", "openai", "openai_web",
    ):
        return None  # Legacy adapters left zero by default
    return float(cost)


def usage_since(model_log: Path, since_ts: float) -> tuple[int, float, int, int]:
    """Сводка по model.jsonl с since_ts: (attempts, cost_usd, unknown_cost_count, errors)."""
    attempts, cost, unknown, errors = 0, 0.0, 0, 0
    for row in model_events(model_log):
        if row["ts"] < since_ts:
            continue
        attempts += 1
        errors += row.get("outcome") == "error"
        price = model_cost(row)
        if price is None:
            unknown += 1
        else:
            cost += price
    return attempts, cost, unknown, errors


def spend_breakdown(root: Path, since_ts: float, extra=()) -> dict:
    """Расход в $ с since_ts по категориям: model, agents, dev, extra, total, unknown_model_cost."""
    model, unknown = 0.0, 0
    for row in model_events(root / "logs" / "model.jsonl"):
        if row["ts"] >= since_ts:
            price = model_cost(row)
            if price is None:
                unknown += 1
            else:
                model += price
    agents = sum(
        _pos_num(r.get("cost_usd")) for r in _load_json_list(root / "state" / "agent_runs.json")
        if isinstance(r, dict) and _number(r.get("ts")) and r["ts"] >= since_ts
    )
    dev = sum(
        _pos_num(p.get("cost_usd")) for p in _load_json_list(root / "state" / "proposals.json")
        if isinstance(p, dict) and _number(p.get("ready_ts")) and p["ready_ts"] >= since_ts
    )
    extra_sum = sum(
        _pos_num(r.get("cost_usd")) for r in (extra if isinstance(extra, (list, tuple)) else ())
        if isinstance(r, dict) and _number(r.get("ts")) and r["ts"] >= since_ts
    )
    return {
        "model": model, "agents": agents, "dev": dev, "extra": extra_sum,
        "total": model + agents + dev + extra_sum, "unknown_model_cost": unknown,
    }


def spend_by_day(root: Path, days: int = 60, extra=(), *,
                 unknown: dict | None = None, now: float | None = None) -> dict[dt.date, float]:
    """{дата: $} из logs/model.jsonl, state/agent_runs.json, state/proposals.json и extra."""
    out: dict[dt.date, float] = {}
    since = (time.time() if now is None else now) - days * 86400

    def add(ts, cost):
        c = _pos_num(cost)
        if _number(ts) and ts >= since and c > 0:
            try:
                day = dt.date.fromtimestamp(ts)
            except (OSError, OverflowError, ValueError):
                return
            out[day] = out.get(day, 0.0) + c

    for r in model_events(root / "logs" / "model.jsonl"):
        ts, price = r["ts"], model_cost(r)
        if ts < since:
            continue
        try:
            day = dt.date.fromtimestamp(ts)
        except (OSError, OverflowError, ValueError):
            continue  # Intentional: invalid entry timestamp
        if price is None and unknown is not None:
            unknown[day] = unknown.get(day, 0) + 1
        elif price:
            out[day] = out.get(day, 0.0) + price

    for r in _load_json_list(root / "state" / "agent_runs.json"):
        if isinstance(r, dict):
            add(r.get("ts"), r.get("cost_usd"))
    for p in _load_json_list(root / "state" / "proposals.json"):
        if isinstance(p, dict):
            add(p.get("ready_ts"), p.get("cost_usd"))
    for r in extra if isinstance(extra, (list, tuple)) else ():
        if isinstance(r, dict):
            add(r.get("ts"), r.get("cost_usd"))
    return out


def merge_spend(ledger: dict, live: dict) -> dict[dt.date, float]:
    """Снимок дней ({ISO: $}) + свежее чтение ({date: $}): по каждому дню берётся максимум."""
    out: dict[dt.date, float] = {}
    if isinstance(ledger, dict):
        for k, v in ledger.items():
            try:
                out[dt.date.fromisoformat(k)] = _pos_num(v)
            except (TypeError, ValueError):
                continue
    for d, v in live.items():
        out[d] = max(out.get(d, 0.0), v)
    return out


class UsageLedger:
    """Персистентный снимок дневных расходов поверх JsonStore."""

    def __init__(self, path: Path):
        self.store = JsonStore(path, {})

    def load(self) -> dict:
        data = self.store.load()
        return data if isinstance(data, dict) else {}

    def merged(self, root: Path, days: int = 60, extra=(), *,
               unknown: dict | None = None, now: float | None = None) -> dict[dt.date, float]:
        live = spend_by_day(root, days=days, extra=extra, unknown=unknown, now=now)
        return merge_spend(self.load(), live)

    def snapshot(self, by_day: dict[dt.date, float]) -> None:
        self.store.save({k.isoformat(): round(v, 4) for k, v in by_day.items()})
