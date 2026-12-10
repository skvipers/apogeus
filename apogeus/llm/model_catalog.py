"""Каталог провайдеров, автообнаружение CLI/Codex/ACP/Ollama/ключей, тест подключений и запись в apogeus.toml.

Работает только на стандартной библиотеке Python 3.11+ (при наличии tomlkit сохраняет комментарии
в конфиге, без него использует чистый stdlib-редактор TOML-секций).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .acp_client import _looks_like_auth_error, probe_acp_models
from ..runtime.childenv import child_env
from .codex_client import codex_home, find_codex
from .provider_installer import INSTALLABLE_PROVIDERS, catalog_models, managed_info, provider_dir
from .providers import (
    ProviderError,
    find_antigravity,
    find_claude,
    find_gemini,
    find_kimi,
    find_opencode,
)

CONN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
SUPPORTED_KINDS = (
    "claude_code",
    "codex",
    "antigravity",
    "kimi",
    "gemini",
    "opencode",
    "acp",
    "ollama",
    "openai",
    "echo",
)
NEON_THOUGHT_LEVELS = ("low", "medium", "high", "xhigh")

ROLE_META: dict[str, dict[str, str]] = {
    "dialog": {
        "label": "Диалог",
        "description": "Основной собеседник и команды с моделью (приоритет + fallback при лимите)",
    },
    "routine": {
        "label": "Рутина",
        "description": "Фоновые задачи, инициатива, triage сбоев, выжимки и модули",
    },
    "code": {
        "label": "Разработка",
        "description": "Пул кодовых агентов для /improve и проверок в worktree",
    },
    "agents": {
        "label": "Агенты",
        "description": "Исполнители по умолчанию (/agent designer, researcher и др.)",
    },
}

PROVIDER_CATALOG: tuple[dict, ...] = (
    {
        "kind": "codex",
        "label": "Codex",
        "category": "cli_agent",
        "capabilities": ["dialog", "vision", "web", "code_agent"],
        "suggested_models": ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-5.4", "gpt-5.4-mini"],
        "default_model": "gpt-6.2-sol",
        "requires_secret": None,
        "hint": "OpenAI Codex CLI (живой список моделей из ~/.codex/models_cache.json)",
    },
    {
        "kind": "antigravity",
        "label": "Antigravity (Gemini)",
        "category": "cli_agent",
        "capabilities": ["dialog", "vision", "web", "code_agent"],
        "suggested_models": [
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
        ],
        "default_model": "gemini-4-neon",
        "requires_secret": None,
        "hint": "Google Antigravity через ACP (`agy acp` или path к ACP-бинарнику)",
    },
    {
        "kind": "kimi",
        "label": "Kimi Code",
        "category": "cli_agent",
        "capabilities": ["dialog", "vision", "code_agent"],
        "suggested_models": [
            "kimi-code/k3.1-pro",
            "kimi-code/k3",
            "kimi-code/k3-256k",
            "kimi-code/kimi-for-coding",
            "kimi-k2.5",
        ],
        "default_model": "kimi-code/k3.1-pro",
        "requires_secret": "KIMI_API_KEY",
        "hint": "Kimi Code CLI (`kimi acp`, сессия ~/.kimi-code) или Moonshot API (KIMI_API_KEY)",
    },
    {
        "kind": "claude_code",
        "label": "Claude Code",
        "category": "cli_agent",
        "capabilities": ["dialog", "vision", "web", "code_agent"],
        "suggested_models": ["sonnet", "opus", "haiku", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
        "default_model": "sonnet",
        "requires_secret": None,
        "hint": "Claude Code CLI (подписка Anthropic Pro/Max или вход через claude login)",
    },
    {
        "kind": "gemini",
        "label": "Gemini CLI",
        "category": "cli_agent",
        "capabilities": ["dialog", "web", "code_agent"],
        "suggested_models": ["gemini-2.5-pro", "gemini-2.5-flash"],
        "default_model": "gemini-2.5-pro",
        "requires_secret": None,
        "hint": "Google Gemini CLI (@google/gemini-cli)",
    },
    {
        "kind": "opencode",
        "label": "OpenCode",
        "category": "cli_agent",
        "capabilities": ["dialog", "code_agent"],
        "suggested_models": [],
        "default_model": "",
        "requires_secret": None,
        "hint": "OpenCode CLI (мультимодельный локальный/облачный агент)",
    },
    {
        "kind": "acp",
        "label": "ACP-агент (пользовательский)",
        "category": "acp",
        "capabilities": ["dialog", "code_agent"],
        "suggested_models": [],
        "default_model": "",
        "requires_secret": None,
        "hint": "Любой агент с поддержкой Agent Client Protocol (укажите command или path + args)",
    },
    {
        "kind": "ollama",
        "label": "Ollama (локально)",
        "category": "local",
        "capabilities": ["dialog", "local"],
        "suggested_models": ["qwen3:8b", "llama3.1:8b", "deepseek-r1:8b"],
        "default_model": "qwen3:8b",
        "requires_secret": None,
        "hint": "Локальные модели через Ollama (http://localhost:11434)",
    },
    {
        "kind": "openai",
        "label": "OpenAI API",
        "category": "api",
        "capabilities": ["dialog", "vision", "web"],
        "suggested_models": ["gpt-5.4", "gpt-5.4-mini", "gpt-4.1", "o4-mini"],
        "default_model": "gpt-5.4",
        "requires_secret": "OPENAI_API_KEY",
        "hint": "Прямой OpenAI Responses API (ключ OPENAI_API_KEY в secrets/*.env)",
    },
)

_SAFE_OPTION_KEYS = frozenset({
    "kind", "model", "url", "path",
    "claude_path", "codex_path", "antigravity_path", "kimi_path", "gemini_path", "opencode_path",
    "reasoning_effort", "thought_level", "thinking", "mode",
    "args", "command", "session_options",
    "timeout_s", "cooldown_s", "capabilities", "limits",
})

_PERSIST_SCALAR_KEYS = (
    "kind", "model", "url", "path",
    "claude_path", "codex_path", "antigravity_path", "kimi_path", "gemini_path", "opencode_path",
    "reasoning_effort", "thought_level", "thinking", "mode",
    "timeout_s", "cooldown_s", "capabilities", "args", "command", "reply",
)


def sanitize_connection_options(options: dict) -> dict:
    """Оставить только безопасные поля настроек подключения без секретов."""
    return {k: v for k, v in (options or {}).items() if k in _SAFE_OPTION_KEYS and v not in (None, "", [], {})}


def _simple_models(ids: list[str], extra_options: list[dict] | None = None) -> list[dict]:
    out = []
    for mid in ids:
        item: dict = {"id": mid, "label": mid}
        if extra_options:
            item["options"] = [dict(o) for o in extra_options]
        out.append(item)
    return out


def discover_codex_models(home_dir: Path | None = None) -> list[dict]:
    """Прочитать живой список моделей Codex из ~/.codex/models_cache.json (как в T3 Code)."""
    cache = (home_dir or codex_home()) / "models_cache.json"
    if not cache.is_file():
        return []
    try:
        raw = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("models") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(rows, list):
        return []
    visible: list[tuple[int, dict]] = []
    for idx, m in enumerate(rows):
        if not isinstance(m, dict):
            continue
        slug = str(m.get("slug") or m.get("id") or "").strip()
        if not slug:
            continue
        if str(m.get("visibility") or "list").lower() == "hide":
            continue
        prio = m.get("priority")
        order = int(prio) if isinstance(prio, (int, float)) else 1000 + idx
        levels_raw = m.get("supported_reasoning_levels") or []
        levels = [
            str(lv.get("effort") if isinstance(lv, dict) else lv).strip()
            for lv in levels_raw
            if (isinstance(lv, dict) and lv.get("effort")) or (isinstance(lv, str) and lv.strip())
        ]
        opts: list[dict] = []
        if levels:
            opts.append({
                "id": "reasoning_effort",
                "label": "Reasoning effort",
                "values": list(dict.fromkeys(levels)),
                "default": str(m.get("default_reasoning_level") or levels[0]),
            })
        item: dict = {
            "id": slug,
            "label": str(m.get("display_name") or slug),
            "description": str(m.get("description") or ""),
        }
        if isinstance(m.get("context_window"), int) and m["context_window"] > 0:
            item["context_window"] = m["context_window"]
        if opts:
            item["options"] = opts
        visible.append((order, item))
    visible.sort(key=lambda x: x[0])
    return [item for _order, item in visible]


def _probe_ollama_tags(url: str, timeout_s: float = 1.5) -> tuple[bool, list[str]]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        return False, []
    target = url.rstrip("/") + "/api/tags"
    req = urllib.request.Request(target, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return False, []
            data = json.loads(resp.read().decode("utf-8", "replace"))
            models = [
                str(item.get("name") or "").strip()
                for item in (data.get("models") or ())
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            return True, models
    except (OSError, ValueError, urllib.error.URLError):
        return False, []


def discover_providers(cfg, gateway=None, *, probe_ollama: bool = True, probe_acp: bool = False) -> list[dict]:
    """Определить доступные на этой машине CLI/ACP-агенты, живые модели Codex/Ollama и API-ключи."""
    ollama_url = str(cfg.get("local_model.url") or "http://localhost:11434").strip()
    out: list[dict] = []
    for item in PROVIDER_CATALOG:
        kind = item["kind"]
        managed = managed_info(getattr(cfg, "data_dir", None), kind)
        entry = {
            **item,
            "capabilities": list(item["capabilities"]),
            "suggested_models": list(item["suggested_models"]),
            "detected_models": [],
            "models": _simple_models(list(item["suggested_models"])),
            "installed": False,
            "installable": kind in INSTALLABLE_PROVIDERS,
            "managed_installed": managed is not None,
            "managed_version": str((managed or {}).get("version") or ""),
            "auth_supported": managed is not None and kind in INSTALLABLE_PROVIDERS,
            "auth_methods": list((managed or {}).get("auth_methods") or []),
            "status": "missing",  # ready | needs_auth | needs_key | installed | missing
            "binary": "",
            "detail": "",
        }
        if kind == "claude_code":
            effort_opt = [{"id": "effort", "label": "Effort", "values": ["low", "medium", "high", "max"], "default": "medium"}]
            entry["models"] = _simple_models(entry["suggested_models"], effort_opt)
            try:
                exe = find_claude(str(cfg.get("provider.claude_path") or ""))
                entry["installed"] = True
                entry["binary"] = str(exe)
                entry["status"] = "ready"
                entry["detail"] = "CLI найден"
            except ProviderError:
                entry["status"] = "missing"
                entry["detail"] = "claude не найден в PATH или расширениях VS Code"

        elif kind == "codex":
            exe = find_codex({"codex_exe": str(cfg.get("provider.codex_path") or "")})
            cached = discover_codex_models()
            if cached:
                slugs = [m["id"] for m in cached]
                entry["models"] = cached
                entry["detected_models"] = slugs
                entry["suggested_models"] = slugs
                entry["default_model"] = slugs[0]
            if exe:
                entry["installed"] = True
                entry["binary"] = str(exe)
                auth_ok = (codex_home() / "auth.json").is_file()
                entry["status"] = "ready" if auth_ok else "needs_auth"
                cnt = f", моделей в кэше: {len(cached)}" if cached else ""
                entry["detail"] = (f"CLI и сессия найдены{cnt}" if auth_ok else f"CLI найден, нужен вход (codex login){cnt}")
            else:
                entry["status"] = "missing"
                entry["detail"] = "codex.exe не найден"

        elif kind == "antigravity":
            for model in entry["models"]:
                if model["id"] == "gemini-4-neon":
                    model["options"] = [{"id": "thought_level", "label": "Thought level",
                                         "values": list(NEON_THOUGHT_LEVELS), "default": "high"}]
            found = find_antigravity(str(cfg.get("provider.antigravity_path") or ""), data_dir=getattr(cfg, "data_dir", None))
            ag_desktop = (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity").is_dir()
            ag_state = (Path.home() / ".gemini" / "antigravity").is_dir()
            if found:
                exe, args = found
                entry["installed"] = True
                entry["binary"] = str(exe)
                cached_models = list((managed or {}).get("models") or [])
                if cached_models:
                    entry["models"] = cached_models
                    slugs = [m["id"] for m in cached_models if isinstance(m, dict) and m.get("id")]
                    if slugs:
                        entry["detected_models"] = slugs
                        entry["suggested_models"] = slugs
                        entry["default_model"] = slugs[0]
                needs_auth = bool((managed or {}).get("needs_auth"))
                entry["status"] = "needs_auth" if needs_auth else "ready"
                ver = f" v{managed['version']}" if managed and managed.get("version") else ""
                entry["detail"] = (
                    f"Antigravity ACP{ver} установлен, требуется вход"
                    if needs_auth
                    else f"Antigravity ACP{ver} готов" + (f", моделей: {len(entry['detected_models'])}" if entry["detected_models"] else "")
                )
                if probe_acp:
                    probed = probe_acp_models(
                        [exe, *args],
                        cfg.data_dir / "tmp" / "probe-antigravity",
                        env=child_env(python=False, bytecode=True),
                    )
                    if probed.get("auth_methods"):
                        entry["auth_methods"] = probed["auth_methods"]
                        entry["auth_supported"] = True
                    if probed["ok"] and probed["models"]:
                        entry["models"] = probed["models"]
                        slugs = [m["id"] for m in probed["models"]]
                        entry["detected_models"] = slugs
                        entry["suggested_models"] = slugs
                        entry["default_model"] = slugs[0]
                        entry["status"] = "ready"
                        entry["detail"] = f"Antigravity ACP{ver} готов, моделей: {len(slugs)}"
                    elif probed.get("needs_auth"):
                        entry["status"] = "needs_auth"
                        entry["detail"] = f"Antigravity ACP{ver} установлен, нажмите «Войти»"
            elif ag_desktop or ag_state:
                entry["installed"] = True
                entry["status"] = "installed"
                entry["detail"] = "Нажмите «Установить», чтобы загрузить официальный Antigravity ACP-сервер"
            else:
                entry["status"] = "missing"
                entry["detail"] = "Нажмите «Установить», чтобы загрузить официальный Antigravity ACP-сервер"

        elif kind == "kimi":
            kimi_opts = [
                {"id": "thinking", "label": "Thinking", "values": ["low", "high", "max"], "default": "high"},
                {"id": "mode", "label": "Mode", "values": ["default", "plan", "auto", "yolo"], "default": "auto"},
            ]
            entry["models"] = _simple_models(entry["suggested_models"], kimi_opts)
            found = find_kimi(str(cfg.get("provider.kimi_path") or ""), data_dir=getattr(cfg, "data_dir", None))
            kimi_creds = (Path.home() / ".kimi-code" / "credentials").exists()
            has_key = bool(gateway is not None and (gateway.has_secret("KIMI_API_KEY") or gateway.has_secret("MOONSHOT_API_KEY")))
            if found:
                exe, args = found
                entry["installed"] = True
                entry["binary"] = str(exe)
                cached_models = list((managed or {}).get("models") or [])
                if cached_models:
                    entry["models"] = cached_models
                    slugs = [m["id"] for m in cached_models if isinstance(m, dict) and m.get("id")]
                    if slugs:
                        entry["detected_models"] = slugs
                        entry["suggested_models"] = slugs
                        entry["default_model"] = slugs[0]
                needs_auth = bool((managed or {}).get("needs_auth")) or not (kimi_creds or has_key)
                entry["status"] = "needs_auth" if needs_auth else "ready"
                ver = f" v{managed['version']}" if managed and managed.get("version") else ""
                entry["detail"] = (
                    f"Kimi Code{ver} установлен, нажмите «Войти»"
                    if needs_auth
                    else f"Kimi Code{ver} готов" + (f", моделей: {len(entry['detected_models'])}" if entry["detected_models"] else "")
                )
                if probe_acp and not needs_auth:
                    probed = probe_acp_models(
                        [exe, *args],
                        cfg.data_dir / "tmp" / "probe-kimi",
                        env=child_env(python=False, bytecode=True, keep_prefixes=("kimi", "moonshot")),
                    )
                    if probed.get("auth_methods"):
                        entry["auth_methods"] = probed["auth_methods"]
                        entry["auth_supported"] = True
                    if probed["ok"] and probed["models"]:
                        entry["models"] = probed["models"]
                        slugs = [m["id"] for m in probed["models"]]
                        entry["detected_models"] = slugs
                        entry["suggested_models"] = slugs
                        entry["default_model"] = slugs[0]
                        entry["status"] = "ready"
                        entry["detail"] = f"Kimi Code{ver} готов, моделей: {len(slugs)}"
            elif has_key:
                entry["installed"] = True
                entry["status"] = "ready"
                entry["detail"] = "API-ключ Kimi/Moonshot найден в secrets/"
            elif kimi_creds:
                entry["installed"] = True
                entry["status"] = "installed"
                entry["detail"] = "Сессия ~/.kimi-code найдена — нажмите «Установить» для загрузки Kimi Code ACP"
            else:
                entry["status"] = "missing"
                entry["detail"] = "Нажмите «Установить» для загрузки Kimi Code или добавьте KIMI_API_KEY в secrets/"

        elif kind == "gemini":
            exe = find_gemini(str(cfg.get("provider.gemini_path") or ""), data_dir=getattr(cfg, "data_dir", None))
            if exe:
                entry["installed"] = True
                entry["binary"] = str(exe)
                has_cfg = (Path.home() / ".gemini").exists()
                ver = f" v{managed['version']}" if managed and managed.get("version") else ""
                entry["status"] = "ready" if has_cfg else "needs_auth"
                entry["detail"] = f"Gemini CLI{ver} готов" if has_cfg else f"Gemini CLI{ver} установлен, требуется вход"
            else:
                entry["status"] = "missing"
                entry["detail"] = "Нажмите «Установить» для загрузки Gemini CLI"

        elif kind == "opencode":
            exe = find_opencode(str(cfg.get("provider.opencode_path") or ""), data_dir=getattr(cfg, "data_dir", None))
            if exe:
                entry["installed"] = True
                entry["binary"] = str(exe)
                ver = f" v{managed['version']}" if managed and managed.get("version") else ""
                entry["status"] = "ready"
                entry["detail"] = f"OpenCode{ver} готов"
            else:
                entry["status"] = "missing"
                entry["detail"] = "Нажмите «Установить» для загрузки OpenCode"

        elif kind == "acp":
            entry["installed"] = True
            entry["status"] = "ready"
            entry["detail"] = "универсальный ACP-коннектор: укажите command = [\"<exe>\", \"acp\"]"

        elif kind == "ollama":
            exe = shutil.which("ollama") or ""
            entry["installed"] = bool(exe)
            entry["binary"] = str(exe)
            entry["default_url"] = ollama_url
            reachable, detected = _probe_ollama_tags(ollama_url) if probe_ollama else (False, [])
            if reachable:
                entry["installed"] = True
                entry["detected_models"] = detected
                if detected:
                    merged = list(dict.fromkeys(detected + entry["suggested_models"]))
                    entry["suggested_models"] = merged
                    entry["models"] = _simple_models(merged)
                    entry["default_model"] = detected[0]
                    entry["status"] = "ready"
                    entry["detail"] = f"сервер отвечает, моделей: {len(detected)}"
                else:
                    entry["status"] = "installed"
                    entry["detail"] = "сервер отвечает, но локальные модели ещё не загружены (ollama pull)"
            elif exe:
                entry["status"] = "installed"
                entry["detail"] = f"ollama установлен, но {ollama_url} сейчас не отвечает"
            else:
                entry["status"] = "missing"
                entry["detail"] = "ollama не найден"

        elif kind == "openai":
            has_key = bool(gateway is not None and gateway.has_secret("OPENAI_API_KEY"))
            entry["installed"] = has_key
            entry["status"] = "ready" if has_key else "needs_key"
            entry["detail"] = "OPENAI_API_KEY найден в secrets/" if has_key else "добавьте OPENAI_API_KEY в secrets/*.env"

        if kind == "antigravity":
            entry["models"] = catalog_models(kind, entry["models"])
        out.append(entry)
    return out


def test_connection(models, conn_id: str, *, data_dir: Path | None = None) -> dict:
    """Короткий синтетический тест подключения без записи в историю диалога."""
    conn = models.connections.get(conn_id)
    if conn is None or conn.provider is None:
        return {"id": conn_id, "ok": False, "latency_ms": 0, "model": "", "reply": "", "needs_auth": False, "error": f"подключение «{conn_id}» не найдено"}
    t0 = time.monotonic()
    try:
        res = conn.provider.complete(
            "Проверка доступности модели. Ответь кратко.",
            "Ответь ровно одним словом: OK",
        )
        return {
            "id": conn_id,
            "ok": True,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "model": str(res.model or conn.model or ""),
            "reply": (res.text or "").strip()[:120],
            "needs_auth": False,
            "error": "",
        }
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"[:360]
        needs_auth = _looks_like_auth_error(err_text)
        if needs_auth and data_dir is not None:
            info = managed_info(data_dir, conn.kind)
            if info is not None and not info.get("needs_auth"):
                info["needs_auth"] = True
                try:
                    meta = provider_dir(data_dir, conn.kind) / "install.json"
                    meta.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                except OSError:
                    pass
        return {
            "id": conn_id,
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "model": str(conn.model or ""),
            "reply": "",
            "needs_auth": needs_auth,
            "error": err_text,
        }


# --- writing [providers.*] and [roles] sections to config/apogeus.toml ---

def _toml_val(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return str(val)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def _render_models_sections_stdlib(providers: dict[str, dict], roles: dict[str, list[str]]) -> str:
    lines: list[str] = []
    for cid, spec in providers.items():
        lines.append(f"[providers.{cid}]")
        for key in _PERSIST_SCALAR_KEYS:
            if key in spec and spec[key] not in (None, "", []):
                lines.append(f"{key} = {_toml_val(spec[key])}")
        sopts = spec.get("session_options")
        if isinstance(sopts, dict) and sopts:
            lines.append(f"[providers.{cid}.session_options]")
            for sk, sv in sopts.items():
                if sv not in (None, ""):
                    lines.append(f"{sk} = {_toml_val(sv)}")
        lim = spec.get("limits")
        if isinstance(lim, dict) and any(lim.get(k) for k in ("max_requests_per_day", "max_usd_per_day")):
            lines.append(f"[providers.{cid}.limits]")
            for lk in ("max_requests_per_day", "max_usd_per_day"):
                if lim.get(lk):
                    lines.append(f"{lk} = {_toml_val(lim[lk])}")
        lines.append("")
    if roles:
        lines.append("[roles]")
        for role, ids in roles.items():
            lines.append(f"{role} = {_toml_val(list(ids))}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _strip_toml_sections_stdlib(text: str, prefixes: tuple[str, ...]) -> str:
    out: list[str] = []
    skip = False
    for line in text.splitlines(keepends=True):
        m = re.match(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$", line)
        if m:
            hdr = m.group(1).strip()
            skip = any(hdr == p or hdr.startswith(p + ".") for p in prefixes)
        if not skip:
            out.append(line)
    return "".join(out).rstrip()


def save_models_config(home: Path, providers: dict[str, dict], roles: dict[str, list[str]]) -> Path:
    """Атомарно сохранить [providers.*] и [roles] в <home>/config/apogeus.toml."""
    path = Path(home) / "config" / "apogeus.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.read_text(encoding="utf-8") if path.exists() else ""

    try:
        import tomlkit  # type: ignore
    except ImportError:
        tomlkit = None

    if tomlkit is not None:
        doc = tomlkit.parse(raw) if raw.strip() else tomlkit.document()
        if "providers" in doc:
            del doc["providers"]
        prov_tbl = tomlkit.table(is_super_table=True)
        for cid, spec in providers.items():
            t = tomlkit.table()
            for key in _PERSIST_SCALAR_KEYS:
                if key in spec and spec[key] not in (None, "", []):
                    t[key] = spec[key]
            sopts = spec.get("session_options")
            if isinstance(sopts, dict) and sopts:
                st = tomlkit.table()
                for sk, sv in sopts.items():
                    if sv not in (None, ""):
                        st[str(sk)] = sv
                if st:
                    t["session_options"] = st
            lim = spec.get("limits")
            if isinstance(lim, dict) and any(lim.get(k) for k in ("max_requests_per_day", "max_usd_per_day")):
                lt = tomlkit.table()
                for lk in ("max_requests_per_day", "max_usd_per_day"):
                    if lim.get(lk):
                        lt[lk] = lim[lk]
                t["limits"] = lt
            prov_tbl[cid] = t
        doc["providers"] = prov_tbl
        roles_tbl = tomlkit.table()
        for role, ids in roles.items():
            roles_tbl[role] = list(ids)
        doc["roles"] = roles_tbl
        rendered = tomlkit.dumps(doc)
    else:
        kept = _strip_toml_sections_stdlib(raw, ("providers", "roles"))
        rendered = (kept + "\n\n" if kept else "") + _render_models_sections_stdlib(providers, roles)

    tmp = path.with_suffix(".models.tmp")
    tmp.write_text(rendered, encoding="utf-8")
    tmp.replace(path)
    return path
