"""Грейдер текста до вычитки: длинные тире, шаблонные антитезы, штампы, объём.

  python tools/textgrade.py файл.md [--min СЛОВ] [--max СЛОВ]
  python tools/textgrade.py -            читает stdin
Печатает короткий отчёт; код возврата 0 — чисто, 1 — есть что править, 2 — ошибка запуска.
Правила — modules/installed/textgrade/rules.py, модель и сеть не нужны.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from modules.installed.textgrade import rules as textgrade  # noqa: E402
except ImportError:
    textgrade = None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("path", help="файл с текстом или - для stdin")
    ap.add_argument("--min", type=int, default=0, dest="min_words", help="нижняя граница объёма, слов")
    ap.add_argument("--max", type=int, default=0, dest="max_words", help="верхняя граница объёма, слов")
    args = ap.parse_args(argv)
    try:
        text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"Не прочитал текст: {e}")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if textgrade is None:
        print("Модуль textgrade не установлен (modules/installed/textgrade/rules.py отсутствует).")
        return 2
    res = textgrade.grade(text, args.min_words, args.max_words)
    print(textgrade.report(res))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
