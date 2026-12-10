"""Обвязка модели (harness): трасса вызовов инструментов и типы сбоев разработчиков.

Зачем (docs/HARNESS.md): качество пары «модель + обвязка» измеряют по траекториям, а не по итоговому
ответу, а повторяющийся тип сбоя подсказывает, какой компонент чинить. Журналы лежат отдельно от того,
что видит модель (история диалога), и не должны ломать ответ при сбое записи.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()

TOOL_TRACE = Path("logs") / "tool_trace.jsonl"

FAILURE_TYPES = ("verification", "no_result", "budget", "timeout", "context", "runner", "policy", "unknown")
FAILURE_RU = {
    "verification": "тесты не прошли",
    "no_result": "нет результата",
    "budget": "лимит расходов или квота",
    "timeout": "не уложился в срок",
    "context": "переполнение контекста",
    "runner": "сбой раннера (запуск, авторизация, MCP)",
    "policy": "нарушена граница прав",
    "unknown": "неизвестно",
}


def append_jsonl(path: Path, row: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def trace_tool(logs_dir: Path, *, source: str, role: str, round_no: int, tool: str, args: str,
               out: str, seconds: float, repeat: int) -> None:
    append_jsonl(logs_dir / "tool_trace.jsonl", {
        "ts": round(time.time(), 3), "source": source, "role": role, "round": round_no,
        "tool": tool, "args": args[:200], "chars": len(out), "error": out.startswith("ошибка:"),
        "seconds": round(seconds, 3), "repeat": repeat,
    })


def classify_failure(text: str) -> str:
    """Тип сбоя по тексту ошибки раннера или агента."""
    t = str(text or "").lower()
    if "не уложился" in t or "timed out" in t or "timeout" in t or "время тестов истекло" in t:
        return "timeout"
    if "prompt is too long" in t or "context length" in t or "context window" in t or "exceeds the context" in t:
        return "context"
    if any(s in t for s in ("rate limit", "429", "квот", "usage limit", "лимит запросов", "лимит расходов",
                            "упёрся в лимит", "budget")):
        return "budget"
    if any(s in t for s in ("не найден", "not found", "failed to initialize", "authentication required",
                            "unauthorized", "не авториз", "нет codex", "mcp server")):
        return "runner"
    if "пустой ответ" in t or "no output" in t:
        return "no_result"
    return "unknown"


def classify_dev_failure(*, policy: bool, runner_early: bool, runner_text: str, tests_ok: bool,
                         has_commits: bool, at_limit: bool) -> str:
    """Тип сбоя доработки (/improve) по результатам _verify — в порядке строгости причины."""
    if policy:
        return "policy"
    if runner_early:
        return classify_failure(runner_text)
    if not tests_ok:
        return "verification"
    if not has_commits:
        return "no_result"
    if at_limit:
        return "budget"
    return "unknown"


def failure_summary(path: Path) -> dict[str, dict[str, int]]:
    """Число сбоев по типам за последние 30 дней: {where: {type: n}} — для отчёта и решений, что чинить."""
    out: dict[str, dict[str, int]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    since = time.time() - 30 * 86400
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("ts", 0) >= since:
            out.setdefault(row.get("where", "?"), {})
            kind = row.get("type", "unknown")
            out[row.get("where", "?")][kind] = out[row.get("where", "?")].get(kind, 0) + 1
    return out
