"""Вывод чужих программ (stderr Piper, ffmpeg, распознавания) — байты в читаемый текст.

Родные программы Windows пишут в кодировке консоли: OEM (cp866) или ANSI (cp1251), Python-скрипты с
PYTHONIOENCODING — в UTF-8. Пробуем UTF-8 строго, потом кодовые страницы системы и cp866/cp1251; из
однобайтовых берём ту, где больше похоже на русский текст (буквы, а не псевдографика). Символ-заменитель
«�» появляется только если не подошло ничего.
"""
from __future__ import annotations

import os
import re

_LETTER = re.compile(r"[А-Яа-яЁё]")
_ODD = re.compile(r"[^\x00-\x7fА-Яа-яЁё«»—–№…]")   # Other non-ASCII characters: box-drawing, stray glyphs, etc.
# In cp866, lowercase Cyrillic r-ya overlap cp1251 lowercase a-p so wrong decodings still look like letters;
# also penalize uppercase letters mid-word, which rarely occur in real text.
_MIDCAP = re.compile(r"(?<=[а-яё])[А-ЯЁ]")


def _codepages() -> list[str]:
    pages = []
    if os.name == "nt":
        try:
            import ctypes
            k = ctypes.windll.kernel32
            pages = [f"cp{k.GetOEMCP()}", f"cp{k.GetACP()}"]
        except (AttributeError, OSError):  # Intentional: no WinAPI available — fall back to cp866/cp1251 below
            pages = []
    out = []
    for p in [*pages, "cp866", "cp1251"]:
        if p not in out and p not in ("cp65001", "cp0"):
            out.append(p)
    return out


CODEPAGES = _codepages()


def _score(s: str) -> int:
    return len(_LETTER.findall(s)) - 3 * len(_ODD.findall(s)) - 2 * len(_MIDCAP.findall(s))


def decode(raw: bytes | str | None, pages: list[str] | None = None) -> str:
    """Байты вывода → текст: UTF-8, иначе лучшая из кодовых страниц консоли; в крайнем случае — с «�»."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    best, best_score = None, None
    for p in pages or CODEPAGES:
        try:
            s = raw.decode(p)
        except (UnicodeDecodeError, LookupError):
            continue
        sc = _score(s)
        if best_score is None or sc > best_score:
            best, best_score = s, sc
    return best if best is not None else raw.decode("utf-8", "replace")


def tail(raw, limit: int) -> str:
    """Последняя непустая строка вывода, не длиннее limit."""
    lines = [ln.strip() for ln in decode(raw).splitlines() if ln.strip()]
    return lines[-1][:limit] if lines else ""
