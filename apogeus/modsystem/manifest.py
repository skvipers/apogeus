"""Манифесты модулей и поиск их директорий."""
from __future__ import annotations

import datetime as dt
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
STATUSES = ("experimental", "active", "deprecated")
TIERS = ("system", "installed", "custom")
ORIGINS = ("release", "plugins", "custom")
RESTRICTED_LICENSES = frozenset({"proprietary", "all-rights-reserved", "closed"})
CORE_SCOPES = frozenset({
    "history", "proposals", "failures", "errors", "messenger",
    "model_usage", "agent_runs", "feedback", "usage", "followups",
})
SIGNAL_TOPIC = "initiative.signal"
REQUIRED = ("id", "name", "status", "hypothesis", "created")


def find_module_dir(root: Path, module_id: str) -> Path:
    """Найти папку модуля в плоской (modules/<id>) или уровневой (modules/system|installed/<id>) раскладке."""
    for candidate in (root / module_id, root / "system" / module_id, root / "installed" / module_id):
        if (candidate / "module.toml").is_file() or (candidate / "module.py").is_file():
            return candidate
    return root / module_id


def iter_manifest_paths(root: Path, *, origin: str = "release") -> list[tuple[Path, str | None]]:
    """Список (path_to_module_toml, expected_tier|None) для корня модулей.

    Для release поддерживает уровневую структуру modules/system/<id>/ и modules/installed/<id>/,
    а также плоскую modules/<id>/ (для обратной совместимости и тестов).
    """
    if not root.is_dir():
        return []
    out: list[tuple[Path, str | None]] = []
    if origin == "release":
        for sub_tier in ("system", "installed"):
            sub = root / sub_tier
            if sub.is_dir():
                for mf in sorted(sub.glob("*/module.toml")):
                    out.append((mf, sub_tier))
    for mf in sorted(root.glob("*/module.toml")):
        if origin == "release" and mf.parent.name in ("system", "installed"):
            continue
        out.append((mf, None))
    return out


class ManifestError(ValueError):
    pass


def _str_list(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


@dataclass
class Manifest:
    id: str
    name: str
    status: str
    hypothesis: str
    created: str
    review_after: str = ""
    network: list[str] = field(default_factory=list)
    path: Path | None = None
    tier: str = "installed"
    origin: str = "release"
    license: str = ""
    allow_fork: bool = True
    forked_from: dict = field(default_factory=dict)
    core_permissions: list[str] = field(default_factory=list)
    contracts: dict[str, list[str]] = field(default_factory=dict)
    config_descriptions: dict[str, str] = field(default_factory=dict)
    onboarding_fields: list[str] = field(default_factory=list)

    @property
    def modifiable(self) -> bool:
        """Может ли ассистент дорабатывать модуль напрямую."""
        return self.tier == "custom"

    @property
    def forkable(self) -> bool:
        """Можно ли перевести подключаемый модуль в самописный (с отвязкой от обновлений)."""
        if self.tier != "installed" or not self.allow_fork:
            return False
        return self.license.strip().lower() not in RESTRICTED_LICENSES

    @classmethod
    def load(cls, path: Path, *, origin: str = "release") -> "Manifest":
        if origin not in ORIGINS:
            raise ManifestError(f"{path}: неизвестный origin «{origin}»")
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ManifestError(f"{path}: {e}") from None
        missing = [k for k in REQUIRED if not raw.get(k)]
        if missing:
            raise ManifestError(f"{path}: нет полей {', '.join(missing)}")
        if not ID_RE.match(raw["id"]):
            raise ManifestError(f"{path}: id должен быть [a-z][a-z0-9_]")
        if raw["id"] != path.parent.name:
            raise ManifestError(f"{path}: id «{raw['id']}» не совпадает с папкой «{path.parent.name}»")
        if raw["status"] not in STATUSES:
            raise ManifestError(f"{path}: status — одно из {STATUSES}")
        for key in ("created", "review_after"):
            if raw.get(key):
                try:
                    dt.date.fromisoformat(str(raw[key]))
                except ValueError:
                    raise ManifestError(f"{path}: {key} — дата YYYY-MM-DD") from None
        declared_tier = str(raw.get("tier") or "").strip().lower()
        if declared_tier and declared_tier not in TIERS:
            raise ManifestError(f"{path}: tier — одно из {TIERS}")
        # Actual tier is verified by load directory: a home module cannot declare itself 'system'
        if origin == "custom":
            tier = "custom"
        elif origin == "plugins":
            tier = "installed"
        else:
            tier = declared_tier if declared_tier in ("system", "installed") else "installed"
        lic = str(raw.get("license") or "").strip()
        if tier == "system":
            allow_fork = False
        else:
            raw_fork = raw.get("allow_fork", True)
            allow_fork = bool(raw_fork) and lic.lower() not in RESTRICTED_LICENSES
        forked = raw.get("forked_from")
        forked_from = {str(k): str(v) for k, v in forked.items()} if isinstance(forked, dict) else {}
        perms = raw.get("permissions", {})
        core_perms = _str_list(perms.get("core")) if (tier == "system" and isinstance(perms, dict)) else []
        bad_core = [s for s in core_perms if s not in CORE_SCOPES]
        if bad_core:
            raise ManifestError(f"{path}: неизвестные permissions.core: {', '.join(bad_core)}")
        raw_contracts = raw.get("contracts")
        contracts: dict[str, list[str]] = {}
        if isinstance(raw_contracts, dict):
            for key in ("provides", "consumes", "emits", "subscribes"):
                vals = _str_list(raw_contracts.get(key))
                if vals:
                    contracts[key] = vals
        descriptions = raw.get("config_descriptions", {})
        if not isinstance(descriptions, dict) or not all(isinstance(v, str) for v in descriptions.values()):
            raise ManifestError(f"{path}: config_descriptions — таблица текстовых описаний полей")
        onboarding = raw.get("onboarding", {})
        fields = onboarding.get("fields", []) if isinstance(onboarding, dict) else None
        if not isinstance(fields, list) or not all(isinstance(k, str) and k.strip() for k in fields):
            raise ManifestError(f"{path}: onboarding.fields — список имён полей конфигурации")
        return cls(
            id=raw["id"], name=raw["name"], status=raw["status"], hypothesis=raw["hypothesis"].strip(),
            created=str(raw["created"]), review_after=str(raw.get("review_after", "")),
            network=list(perms.get("network", [])) if isinstance(perms, dict) else [],
            path=path, tier=tier, origin=origin, license=lic, allow_fork=allow_fork,
            forked_from=forked_from, core_permissions=core_perms, contracts=contracts,
            onboarding_fields=list(dict.fromkeys(fields)),
            config_descriptions={k: v.strip() for k, v in descriptions.items() if v.strip()},
        )
