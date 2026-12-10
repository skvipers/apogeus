"""Статическая AST-проверка границ модулей (ARCHITECTURE §3).

Проверяет код подключаемых (installed) и самописных (custom) модулей до загрузки и при верификации /improve:
- запрет прямого импорта внутренних модулей ядра (`apogeus.*`);
- запрет выхода за пределы `api.data_dir` через `.parent` / `.parents`;
- запрет выхода за пределы папки модуля через `Path(__file__)...parents`.
Системные модули (`tier == "system"`) — часть релиза и не ограничиваются этой проверкой.

Граница доверия: плагины (`plugins/`) и самописные модули (`modules/`) исполняются в одном процессе Python
с правами учётной записи сервиса Apogeus и НЕ изолируются песочницей ОС. Эта проверка — статический
архитектурный предохранитель от случайной связанности с ядром, а не защита от недоверенного или вредоносного
кода (она не блокирует `open`, `os`, `subprocess`, `importlib`, `sys.modules` и произвольный I/O).
"""
from __future__ import annotations

import ast
from pathlib import Path


def _is_data_dir_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "data_dir":
        return True
    return False


def _uses_dunder_file(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == "__file__":
            return True
    return False


def check_source_boundaries(source: str, filename: str, tier: str) -> list[str]:
    """Проверить один Python-файл модуля. Возвращает список нарушений (пусто = OK)."""
    if tier == "system":
        return []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno or 0}: синтаксическая ошибка ({exc.msg})"]

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "apogeus" or alias.name.startswith("apogeus."):
                    violations.append(
                        f"{filename}:{node.lineno}: прямой импорт «{alias.name}» запрещён для tier={tier}; используй ModuleAPI"
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "apogeus" or mod.startswith("apogeus."):
                violations.append(
                    f"{filename}:{node.lineno}: прямой импорт из «{mod}» запрещён для tier={tier}; используй ModuleAPI"
                )
        elif isinstance(node, ast.Attribute) and node.attr in ("parent", "parents"):
            if _is_data_dir_expr(node.value):
                violations.append(
                    f"{filename}:{node.lineno}: выход за пределы api.data_dir (.{node.attr}) запрещён для tier={tier}"
                )
            elif node.attr == "parents" and _uses_dunder_file(node.value):
                violations.append(
                    f"{filename}:{node.lineno}: выход за пределы папки модуля через __file__.parents запрещён для tier={tier}"
                )
    return violations


def check_module_boundaries(module_dir: Path, tier: str) -> list[str]:
    """Проверить все .py-файлы в папке модуля (кроме __pycache__)."""
    if tier == "system":
        return []
    violations: list[str] = []
    if not module_dir.is_dir():
        return violations
    for pyf in sorted(module_dir.rglob("*.py")):
        if "__pycache__" in pyf.parts:
            continue
        rel = pyf.relative_to(module_dir).as_posix()
        try:
            src = pyf.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(f"{rel}: не удалось прочитать ({type(exc).__name__})")
            continue
        violations.extend(check_source_boundaries(src, rel, tier))
    return violations
