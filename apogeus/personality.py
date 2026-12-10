"""Личность: файлы из релиза (core, style, examples, feedback) + наложения из дома владельца.

Релиз (personality/) меняется только через dev → prod. Дом (data/personality/, data/state/style.json)
меняется из чата: ручки стиля и поправки действуют сразу.
"""
from __future__ import annotations

import json
import threading
import tomllib
from pathlib import Path

from .runtime.jsonstore import JsonStore

_STYLE_LOCK = threading.Lock()

KNOBS = {
    "address": {"ты", "вы"},
    "humor": {0, 1, 2, 3},
    "verbosity": {0, 1, 2},
    "directness": {0, 1, 2},
    "initiative_per_day": range(0, 21),
}

HUMOR_RULES = {
    0: "Не шути вовсе.",
    1: "Шути, только если владелец шутит первым.",
    2: "Шути сам, когда это естественно и уместно; не чаще раза за несколько сообщений.",
    3: "Можешь шутить свободно и по-дружески подкалывать; в серьёзных ситуациях — сдержанность.",
}
VERBOSITY_RULES = {
    0: "Отвечай предельно коротко: 1–3 предложения, если не просят больше.",
    1: "Отвечай коротко; развёрнуто — только если тема сложная или просят.",
    2: "Можно отвечать подробно, со структурой, если это помогает.",
}
DIRECTNESS_RULES = {
    0: "Формулируй замечания мягко и учитывай чувства собеседника.",
    1: "Говори прямо и тактично.",
    2: "Сразу называй свой вывод и открыто указывай на ошибки.",
}


class Personality:
    def __init__(self, release_dir: Path, home_data: Path, assistant_name: str = "Omi"):
        self.assistant_name = assistant_name
        self.release_dir = release_dir
        self.home_dir = home_data / "personality"
        self.style_path = home_data / "state" / "style.json"

    # --- style ---
    def default_style(self) -> dict:
        return tomllib.loads((self.release_dir / "style.toml").read_text(encoding="utf-8"))

    def style(self) -> dict:
        style = self.default_style()
        if self.style_path.exists():
            style.update(json.loads(self.style_path.read_text(encoding="utf-8")))
        return style

    @staticmethod
    def knob_value(name: str, raw: str | int) -> str | int:
        if name == "quiet_hours":
            parse_quiet_hours(raw)  # Validate format
            value = raw
        elif name not in KNOBS:
            raise ValueError(f"нет такой настройки: {name}. Есть: {', '.join([*KNOBS, 'quiet_hours'])}")
        elif name == "address":
            value = raw.strip().lower()
            if value not in KNOBS[name]:
                raise ValueError("address: ты или вы")
        else:
            try:
                value = int(raw)
            except ValueError:
                raise ValueError(f"{name}: нужно число") from None
            if value not in KNOBS[name]:
                allowed = KNOBS[name]
                raise ValueError(f"{name}: допустимо {min(allowed)}–{max(allowed)}")
        return value

    def set_knobs(self, changes: dict) -> dict:
        normalized = {name: self.knob_value(name, raw) for name, raw in changes.items()}
        self.save_preferences(normalized)
        return normalized

    def save_preferences(self, normalized: dict):
        """Publish a validated set of owner preferences as one file replacement."""
        with _STYLE_LOCK:
            overrides = json.loads(self.style_path.read_text(encoding="utf-8")) if self.style_path.exists() else {}
            overrides.update(normalized)
            JsonStore(self.style_path, {}).save(overrides)

    def set_knob(self, name: str, raw: str) -> str:
        """Меняет одну ручку из /style через тот же путь, что и пакетное сохранение."""
        return str(self.set_knobs({name: raw})[name])

    # --- feedback ---
    def add_feedback(self, rule: str):
        rule = " ".join(rule.split())
        if not rule:
            raise ValueError("пустая поправка")
        path = self.home_dir / "feedback.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"- {rule}\n")

    def _read(self, name: str) -> str:
        parts = []
        for base in (self.release_dir, self.home_dir):
            p = base / name
            if p.exists():
                parts.append(p.read_text(encoding="utf-8").strip())
        return "\n\n".join(parts)

    # --- system prompt ---
    def system_prompt(self, *, draft_style: dict | None = None) -> str:
        s = self.style() if draft_style is None else draft_style
        directness = s["directness"] if "directness" in s else self.style().get("directness", 1)
        style_rules = "\n".join([
            f"- Обращайся к владельцу на «{s['address']}».",
            f"- Юмор: {HUMOR_RULES[s['humor']]}",
            f"- Объём: {VERBOSITY_RULES[s['verbosity']]}",
            f"- Прямота: {DIRECTNESS_RULES[directness]}",
        ])
        return "\n\n".join(filter(None, [
            f"Твоё имя — {self.assistant_name}.",
            f"Владелец просит обращаться к нему: {s['owner_address']}." if s.get("owner_address") else "",
            self._read("core.md"),
            "## Стиль сейчас\n" + style_rules,
            self._read("examples.md"),
            self._read("feedback.md"),
        ]))


def parse_quiet_hours(text: str) -> tuple[int, int]:
    """'01:00-10:00' → (60, 600) в минутах от полуночи."""
    try:
        a, b = text.split("-")
        def mins(t):
            h, m = t.strip().split(":")
            h, m = int(h), int(m)
            if not (0 <= h < 24 and 0 <= m < 60):
                raise ValueError
            return h * 60 + m
        return mins(a), mins(b)
    except ValueError:
        raise ValueError("quiet_hours: формат ЧЧ:ММ-ЧЧ:ММ") from None


def in_quiet_hours(text: str, minute_of_day: int) -> bool:
    start, end = parse_quiet_hours(text)
    if start == end:
        return False
    if start < end:
        return start <= minute_of_day < end
    return minute_of_day >= start or minute_of_day < end  # Wraps past midnight
