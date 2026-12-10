"""Внутренний движок Nano Brain: группировка мыслей, LLM-рефлексия в conversation_seeds и аналитика журнала.

Перенесено из автономного прототипа Nano Brain (prototype.py, model_stage.py, analyze_journal.py)
в чистый stdlib-модуль внутри Apogeus: вместо прямых HTTP-вызовов с ключами в os.environ
используется штатный api.ask (роль routine).
"""
from __future__ import annotations

import importlib.util
import json
import re
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable


def _load_bridge():
    spec = importlib.util.spec_from_file_location(
        "apogeus_mod_nanobrain_bridge", Path(__file__).resolve().parent / "bridge.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_bridge_mod = _load_bridge()
SCHEMA = _bridge_mod.SCHEMA
SEED_CONTENT_MAX = _bridge_mod.SEED_CONTENT_MAX

REFLECTION_SYSTEM_PROMPT = (
    "Ты — модуль рефлексии личного помощника. Находи разные поводы начать разговор: "
    "содержательные мысли, бытовые вопросы, приветствия и наблюдения. Не своди инициативу "
    "только к глубоким вопросам. Не выдавай предположения о пользователе за факты.\n"
    "Пиши естественно и прямо. Для простого контакта подходят короткие человеческие начала "
    "вроде «Привет, как проходит день?» или «Привет, как ты?» — не копируй их дословно, если "
    "есть более естественная формулировка. Избегай мета-фраз, которые объясняют сам факт "
    "сообщения («я тут», «захотелось просто начать разговор»), если за ними нет конкретного "
    "повода. Наблюдение должно содержать конкретную мысль или предмет; не говори расплывчато, "
    "будто не знаешь о чём поговорить. Используй только доступный контекст: если сведения "
    "устарели или недоступны, не выдумывай их.\n"
    'Верни ТОЛЬКО JSON вида {"seeds": [...]}. Каждый seed: '
    "content (короткая естественная реплика от первого лица), initiative_type, "
    "why_worth_discussing, thought_ids (только переданные id), "
    "novelty (new_angle / mostly_recall / uncertain / not_applicable), "
    "novelty_explanation, confidence (0..1). Не больше двух сильных seeds на группу. "
    "Если новых поводов нет — пустой список. Не перечисляй теги роботом и не начинай "
    "с «я возвращаюсь к нашим темам»."
)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.I)


def load_thoughts(path: Path) -> list[dict[str, Any]]:
    """Безопасное чтение thoughts.jsonl: битые строки пропускаются."""
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            note = json.loads(line)
        except ValueError:
            continue
        if isinstance(note, dict) and isinstance(note.get("id"), str) and isinstance(note.get("content"), str):
            out.append(note)
    return out


def group_thoughts(notes: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Компоненты связности: мысли, разделяющие хотя бы один тег, попадают в одну группу."""
    if not notes:
        return []
    parent = list(range(len(notes)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[rb] = ra

    owners: dict[str, int] = {}
    for i, note in enumerate(notes):
        tags = note.get("tags") or []
        if not isinstance(tags, list):
            continue
        for tag in tags:
            if not isinstance(tag, str) or not tag.strip():
                continue
            key = tag.strip().lower()
            if key in owners:
                union(i, owners[key])
            else:
                owners[key] = i

    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, note in enumerate(notes):
        groups[root(i)].append(note)
    return sorted(groups.values(), key=lambda g: min(str(n["id"]) for n in g))


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[а-яёa-z0-9]+", text, re.I) if len(w) > 2}


def lexical_novelty(candidate: str, notes: list[dict[str, Any]]) -> dict[str, Any]:
    """Базовая лексическая оценка новизны кандидата относительно прошлых мыслей."""
    c_words = _words(candidate)
    best, matched_id = 0.0, None
    for note in notes:
        n_words = _words(str(note.get("content", "")))
        score = len(c_words & n_words) / max(1, len(c_words | n_words))
        if score > best:
            best, matched_id = score, note.get("id")
    return {
        "label": "possibly_new" if best < 0.18 else "related_or_repeated",
        "lexical_similarity": round(best, 3),
        "closest_note_id": matched_id,
    }


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = _JSON_BLOCK_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def parse_llm_seeds(raw: str, group: list[dict[str, Any]], *, max_per_group: int = 2) -> list[dict[str, Any]]:
    """Разбор и строгая валидация ответа модели для одной группы мыслей."""
    data = _extract_json_obj(raw)
    if not data:
        return []
    raw_seeds = data.get("seeds")
    if not isinstance(raw_seeds, list):
        return []
    allowed = {str(n["id"]) for n in group}
    out: list[dict[str, Any]] = []
    for item in raw_seeds:
        if len(out) >= max_per_group:
            break
        if not isinstance(item, dict):
            continue
        content = " ".join(str(item.get("content") or "").split())[:SEED_CONTENT_MAX]
        if not content:
            continue
        evidence = item.get("thought_ids")
        if evidence is None:
            evidence = []
        if not isinstance(evidence, list) or not all(isinstance(x, str) and x in allowed for x in evidence):
            continue
        conf = item.get("confidence", 0.5)
        if isinstance(conf, bool) or not isinstance(conf, (int, float)):
            conf = 0.5
        conf = round(max(0.0, min(1.0, float(conf))), 3)
        out.append({
            "schema_version": SCHEMA,
            "id": f"nb-{time.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}",
            "content": content,
            "thought_ids": evidence,
            "initiative_type": str(item.get("initiative_type") or "unspecified")[:40],
            "confidence": conf,
        })
    return out


def generate_seeds(
    notes: list[dict[str, Any]],
    ask_fn: Callable[[str, str], str],
    *,
    max_groups: int = 5,
    max_per_group: int = 2,
) -> list[dict[str, Any]]:
    """Сгруппировать мысли по тегам и сгенерировать conversation_seeds через модель."""
    seeds: list[dict[str, Any]] = []
    for group in group_thoughts(notes)[:max_groups]:
        payload = json.dumps({"task": "reflection_to_conversation_seeds", "notes": group}, ensure_ascii=False)
        raw = ask_fn(REFLECTION_SYSTEM_PROMPT, payload)
        seeds.extend(parse_llm_seeds(raw, group, max_per_group=max_per_group))
    return seeds


def summarize_events(path: Path) -> dict[str, Any]:
    """Сводка по initiative.events.jsonl (адаптация analyze_journal.py)."""
    counts: Counter = Counter()
    decisions: Counter = Counter()
    feedback: Counter = Counter()
    sent_total = 0
    sent_with_seed = 0
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            et = str(ev.get("event_type") or "unknown")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            counts[et] += 1
            if et == "candidate_decided":
                decisions[str(payload.get("decision") or "unspecified")] += 1
            elif et == "message_sent":
                sent_total += 1
                if payload.get("seed_id"):
                    sent_with_seed += 1
            elif et == "user_response":
                feedback[str(payload.get("response") or "unspecified")] += 1
    return {
        "thoughts_recorded": counts["thought_recorded"],
        "reflections_started": counts["reflection_started"],
        "reflections_finished": counts["reflection_finished"],
        "candidates_created": counts["candidate_created"],
        "offered_seeds": decisions["offered"],
        "not_offered_seeds": decisions["not_offered"],
        "expired_seeds": decisions["expired"],
        "messages_sent": sent_total,
        "messages_with_seed": sent_with_seed,
        "explicit_feedback": dict(feedback),
    }


def format_stats(summary: dict[str, Any], *, total_thoughts: int, unreflected: int, pending_seeds: int) -> str:
    fb = summary["explicit_feedback"]
    fb_text = ", ".join(f"{k}: {v}" for k, v in sorted(fb.items())) if fb else "пока нет"
    lines = [
        "Nano Brain — сводка:",
        f"• Мыслей: {total_thoughts} (новых неразобранных: {unreflected})",
        f"• Обходов инициативы: {summary['reflections_started']} начато / {summary['reflections_finished']} завершено",
        f"• Тем (seeds): создано {summary['candidates_created']}, в очереди сейчас {pending_seeds}, "
        f"предложено {summary['offered_seeds']}, отклонено {summary['not_offered_seeds']}, "
        f"протухло {summary['expired_seeds']}",
        f"• Сообщений инициативы: {summary['messages_sent']} (из них по теме Nano Brain: {summary['messages_with_seed']})",
        f"• Явных откликов владельца: {fb_text}",
    ]
    return "\n".join(lines)
