"""Конфигурация экземпляра.

Экземпляр живёт в «доме» (home): там конфиг, секреты и данные. Код (релиз) лежит отдельно
и при выкатке меняется, дом — нет.

home/
  config/apogeus.toml   настройки (необязателен: есть значения по умолчанию)
  secrets/*.env        KEY=value; читает только gateway и сторож
  data/                память, история, журналы, состояние
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "instance": {"name": "prod", "language": "ru", "timezone": ""},
    "paths": {"work_root": ""},
    "modules": {"enabled": [], "disabled": []},
    "nanobrain": {"source": "apogeus"},
    "provider": {
        "kind": "claude_code",  # claude_code | codex | openai | ollama | echo
        "model": "sonnet",
        "openai_model": "gpt-5.4",
        "codex_model": "",
        "codex_path": "",
        "claude_path": "",  # empty — auto-detect
        "timeout_s": 180,
    },
    "local_model": {"url": "http://localhost:11434", "model": "qwen3:8b"},
    "providers": {},
    "roles": {},
    "limits": {},
    "execution": {"require_isolated_tests": False, "test_image": ""},
    "discord": {"enabled": False},
    "telegram": {"enabled": False, "owner_chat_id": 0, "poll_timeout_s": 10, "durable_delivery": False},
    "contacts": {"owner_name": "владельца", "assistant_name": "Omi"},  # Used for introductions like 'I am Omi, the owner's assistant'
    "loop": {"tick_s": 5},
    "gateway": {
        "log_max_bytes": 5242880,
        # Allowed hosts per caller; modules add their own via module.toml
        "allow": {
            "channel.discord": ["discord.com"],
            "channel.telegram": ["api.telegram.org"],
            "provider.ollama": ["localhost", "127.0.0.1"],
            "provider.openai": ["api.openai.com"],
            "provider.kimi": ["api.moonshot.ai", "api.moonshot.cn", "api.kimi.com"],
            "provider.installer": [
                "cdn.agentclientprotocol.com",
                "dl.google.com",
                "github.com",
                "objects.githubusercontent.com",
                "release-assets.githubusercontent.com",
            ],
        },
        # Allowed secrets per (caller, target host) pair; modules cannot grant themselves secret access
        "secret_allow": {
            "channel.discord": {"DISCORD_TOKEN": ["discord.com"]},
            "channel.telegram": {"TELEGRAM_TOKEN": ["api.telegram.org"]},
            "provider.openai": {"OPENAI_API_KEY": ["api.openai.com"]},
            "provider.kimi": {
                "KIMI_API_KEY": ["api.moonshot.ai", "api.moonshot.cn", "api.kimi.com"],
                "MOONSHOT_API_KEY": ["api.moonshot.ai", "api.moonshot.cn", "api.kimi.com"],
            },
            "module.cinema": {"TMDB_API_KEY": ["api.themoviedb.org"]},
        },
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    home: Path
    data: dict = field(default_factory=dict)

    @classmethod
    def load(cls, home: str | Path) -> "Config":
        home = Path(home).resolve()
        path = home / "config" / "apogeus.toml"
        user = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        cfg = cls(home=home, data=_merge(DEFAULTS, user))
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        return cfg

    def get(self, dotted: str, default=None):
        node = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def secrets_dir(self) -> Path:
        return self.home / "secrets"

    @property
    def work_root(self) -> Path:
        raw = str(self.get("paths.work_root") or self.get("agents.work_root") or "").strip()
        return Path(raw) if raw else self.home.parent / f"{self.home.name}-work"
