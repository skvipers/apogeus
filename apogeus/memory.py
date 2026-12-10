"""Память (ARCHITECTURE §6): читаемые markdown-файлы + полнотекстовый индекс.

data/memory/
  profile.md        факты о владельце — в контекст попадают целиком (должны быть короткими)
  world.md          проекты, задачи, где что лежит — в контекст по релевантности
  journal/YYYY-MM.md что делали и решили — последние записи + по релевантности

Запись — строка «- [YYYY-MM-DD] текст». Файлы можно править руками: индекс строится из них.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
import threading
from pathlib import Path

from .runtime.memaudit import near_duplicate

LAYERS = ("profile", "world", "journal")
ENTRY_RE = re.compile(r"^- (?:\[(\d{4}-\d{2}-\d{2})\] )?(.+)$")
WORD_RE = re.compile(r"[\wё]+", re.IGNORECASE)
PROFILE_LABELS = {"name": "Обращаться ко мне: ", "birthday": "Мой день рождения: ", "about": "Мои интересы и планы: "}


def _today() -> str:
    return dt.date.today().isoformat()


def _fts_query(text: str) -> str:
    """Грубая «морфология» для русского: префиксный поиск по основам слов, через OR."""
    terms = []
    for w in WORD_RE.findall(text.lower()):
        if len(w) < 3 or w.isdigit():
            continue
        stem = w[: max(4, len(w) - 2)] if len(w) > 5 else w
        terms.append('"' + stem.replace('"', "") + '"*')
    return " OR ".join(dict.fromkeys(terms))


class Memory:
    def __init__(self, data_dir: Path):
        self.root = data_dir / "memory"
        (self.root / "journal").mkdir(parents=True, exist_ok=True)
        self._db: sqlite3.Connection | None = None
        # Index is shared across threads: dialog (main loop) and reflection (background thread).
        # Connection is created on whichever thread searches first, so it is not bound to one
        # thread (check_same_thread=False), and all builds and queries are serialized under a lock.
        self._lock = threading.RLock()

    # --- files ---
    def _path(self, layer: str, date: str | None = None) -> Path:
        if layer not in LAYERS:
            raise ValueError(f"нет слоя памяти {layer}")
        if layer == "journal":
            return self.root / "journal" / f"{(date or _today())[:7]}.md"
        return self.root / f"{layer}.md"

    def _files(self, layer: str) -> list[Path]:
        if layer == "journal":
            return sorted((self.root / "journal").glob("*.md"))
        p = self._path(layer)
        return [p] if p.exists() else []

    def entries(self, layer: str) -> list[tuple[str, str]]:
        """[(дата, текст)] в порядке файлов."""
        with self._lock:
            out = []
            for f in self._files(layer):
                for line in f.read_text(encoding="utf-8").splitlines():
                    m = ENTRY_RE.match(line.strip())
                    if m:
                        out.append((m.group(1) or "", m.group(2).strip()))
            return out

    def add(self, layer: str, text: str, dedupe: bool = False) -> str:
        """dedupe=True (запись от модели): почти такая же запись уже есть → не дублируем, возвращаем её."""
        with self._lock:
            text = " ".join(text.split())
            if not text:
                raise ValueError("пустая запись")
            have = [t for _, t in self.entries(layer)]
            if text in have:
                return text  # Already remembered
            if dedupe:
                near = near_duplicate(text, have)
                if near:
                    return near
            path = self._path(layer)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                title = {"profile": "Профиль владельца", "world": "Мир: проекты, задачи, где что лежит",
                         "journal": f"Журнал {path.stem}"}[layer]
                path.write_text(f"# {title}\n\n", encoding="utf-8")
            with path.open("a", encoding="utf-8") as f:
                f.write(f"- [{_today()}] {text}\n")
            self._db = None  # Mark index stale
            return text

    def remove(self, layer: str, text: str) -> bool:
        """Удаляет одну запись слоя с точно таким текстом (для аудита); есть ли — False, если уже нет."""
        with self._lock:
            for f in self._files(layer):
                lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
                for k, line in enumerate(lines):
                    m = ENTRY_RE.match(line.strip())
                    if m and m.group(2).strip() == text:
                        del lines[k]
                        f.write_text("".join(lines), encoding="utf-8")
                        self._db = None
                        return True
            return False

    def forget(self, needle: str) -> list[str]:
        """Удаляет записи, содержащие needle (без учёта регистра). Возвращает удалённые."""
        with self._lock:
            needle = needle.strip().lower()
            if len(needle) < 3:
                raise ValueError("слишком короткий фрагмент — уточни, что забыть")
            removed = []
            for layer in LAYERS:
                for f in self._files(layer):
                    lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
                    keep = []
                    for line in lines:
                        m = ENTRY_RE.match(line.strip())
                        if m and needle in m.group(2).lower():
                            removed.append(m.group(2))
                        else:
                            keep.append(line)
                    if len(keep) != len(lines):
                        f.write_text("".join(keep), encoding="utf-8")
            self._db = None
            return removed

    def owner_profile(self) -> dict[str, str]:
        fields = dict.fromkeys(PROFILE_LABELS, "")
        for _, text in self.entries("profile"):
            for key, label in PROFILE_LABELS.items():
                if text.startswith(label):
                    fields[key] = text[len(label):]
        return fields

    def update_owner_profile(self, fields: dict[str, str], expected: dict) -> dict | None:
        """Меняет только переданные поля; свободные записи владельца сохраняются."""
        with self._lock:
            current = self.owner_profile()
            if any(expected.get(key) != current[key] and value != current[key] for key, value in fields.items()):
                return None
            changed = {key: value for key, value in fields.items() if current[key] != value}
            if changed:
                path = self._path("profile")
                lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else ["# Профиль владельца", ""]
                labels = tuple(PROFILE_LABELS[key] for key in changed)
                keep = [line for line in lines if not ((entry := ENTRY_RE.match(line.strip()))
                        and entry.group(2).startswith(labels))]
                keep.extend(f"- [{_today()}] {PROFILE_LABELS[key]}{value}" for key, value in changed.items() if value)
                tmp = path.with_suffix(".profile.tmp")
                tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
                tmp.replace(path)
                self._db = None
            return {**current, **changed}

    # --- search ---
    def _index(self) -> sqlite3.Connection:
        """Вызывать под self._lock."""
        if self._db is None:
            db = sqlite3.connect(":memory:", check_same_thread=False)
            db.execute("create virtual table m using fts5(layer unindexed, date unindexed, text, "
                       "tokenize='unicode61 remove_diacritics 0')")
            for layer in LAYERS:
                db.executemany("insert into m values (?,?,?)",
                               [(layer, d, t) for d, t in self.entries(layer)])
            self._db = db
        return self._db

    def search(self, query: str, layers=("world", "journal"), limit: int = 8) -> list[tuple[str, str, str]]:
        q = _fts_query(query)
        if not q:
            return []
        marks = ",".join("?" * len(layers))
        try:
            with self._lock:
                rows = self._index().execute(
                    f"select layer, date, text from m where m match ? and layer in ({marks}) "
                    f"order by rank limit ?", (q, *layers, limit)).fetchall()
        except sqlite3.OperationalError as e:
            # Invalid FTS query syntax or unavailable index: return empty results, keep reason in process log
            logging.getLogger("apogeus.memory").warning("search %r: %s", query[:60], e)
            return []
        return rows

    # --- model context ---
    def context(self, query: str, recent_journal: int = 5) -> str:
        parts = []
        profile = self.entries("profile")
        if profile:
            parts.append("### О владельце\n" + "\n".join(f"- {t}" for _, t in profile))
        hits = self.search(query)
        world = [t for layer, _, t in hits if layer == "world"]
        if world:
            parts.append("### Относится к вопросу\n" + "\n".join(f"- {t}" for t in world))
        journal = self.entries("journal")[-recent_journal:]
        journal_hits = [(d, t) for layer, d, t in hits if layer == "journal" and (d, t) not in journal]
        if journal or journal_hits:
            parts.append("### Журнал (недавнее и связанное)\n" +
                         "\n".join(f"- [{d}] {t}" for d, t in journal_hits + journal))
        return "\n\n".join(parts)
