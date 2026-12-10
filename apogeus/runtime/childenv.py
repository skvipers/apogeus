"""Окружение дочерних процессов: всё системное, кроме секретов.

Раньше модули передавали белый список переменных (ENV_KEEP) — и ломали программы, которым нужно что-то
системное сверх списка (было: v0.8.85, nvidia-smi без PROGRAMFILES не грузил NVML и отвечал кодом 255 —
«видеокарты нет» на RTX 4050). Белый список нельзя проверить заранее: неизвестно, что понадобится программе.
Поэтому наоборот: убираем всё, что похоже на секрет по имени, остальное оставляем.
Секреты экземпляра (secrets/*.env) в os.environ не попадают вообще — их держит Gateway; здесь отсекаются
ключи и токены, заданные в системе (ANTHROPIC_API_KEY, GITHUB_TOKEN и т. п.).
"""
from __future__ import annotations

import os

# Case-insensitive name substring — strip matching env vars
SECRET_WORDS = ("token", "secret", "password", "passwd", "credential", "auth", "cookie", "key", "private",
                "apogeus")  # Do not block 'session': it would strip Windows' SESSIONNAME
# Entire prefixes — cloud SDKs sometimes store credentials without 'key' in the name
SECRET_PREFIXES = ("anthropic", "openai", "claude_code", "aws_", "azure_", "gcp_", "google_application",
                   "github_", "gh_", "telegram", "tmdb")


def is_secret_name(name: str, keep_prefixes: tuple[str, ...] = ()) -> bool:
    n = name.lower()
    if keep_prefixes and n.startswith(keep_prefixes):
        return False
    return any(w in n for w in SECRET_WORDS) or n.startswith(SECRET_PREFIXES)


def child_env(extra: dict | None = None, python: bool = True, bytecode: bool = False,
              keep_prefixes: tuple[str, ...] = ()) -> dict:
    """Копия os.environ без секретов. python — дочерний Python пишет в pipe UTF-8 (иначе консольная кодировка);
    bytecode=False — без .pyc (устаревший .pyc скрывал правки). extra — переменные модуля поверх."""
    env = {k: v for k, v in os.environ.items() if not is_secret_name(k, keep_prefixes=keep_prefixes)}
    if python:
        env["PYTHONIOENCODING"] = "utf-8"
    if not bytecode:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env
