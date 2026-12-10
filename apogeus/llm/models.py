"""Реестр подключённых моделей, слоты ролей и двухуровневые лимиты (ARCHITECTURE §9).

Разделяет подключение провайдеров ([providers.<id>]) и их назначение на роли ([roles]: dialog,
routine, code, agents), с поддержкой:
- пула моделей на роль и автоматического fallback при rate/usage limit (cooldown);
- двухуровневых квот: уровень подключения ([providers.<id>.limits]) + персональный уровень
  экземпляра ([limits] для распределения одной модели между семьёй/командой, с fallback на
  локальную модель или паузой);
- полной обратной совместимости со старым конфигом ([provider] + [local_model]).
"""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..config import Config
from .model_catalog import (
    CONN_ID_RE,
    SUPPORTED_KINDS,
    sanitize_connection_options,
    save_models_config,
)
from .modelusage import model_cost, model_events
from .providers import Completion, Provider, ProviderError, ProviderExcluded, make_provider, make_provider_from_spec

ROLES = ("dialog", "routine", "code", "agents")
DEFAULT_COOLDOWN_S = 900

DEFAULT_CAPABILITIES: dict[str, frozenset[str]] = {
    "claude_code": frozenset({"dialog", "vision", "web", "code_agent"}),
    "codex": frozenset({"dialog", "vision", "web", "code_agent"}),
    "antigravity": frozenset({"dialog", "vision", "web", "code_agent"}),
    "kimi": frozenset({"dialog", "vision", "code_agent"}),
    "gemini": frozenset({"dialog", "web", "code_agent"}),
    "opencode": frozenset({"dialog", "code_agent"}),
    "acp": frozenset({"dialog", "code_agent"}),
    "openai": frozenset({"dialog", "vision", "web"}),
    "ollama": frozenset({"dialog", "local"}),
    "echo": frozenset({"dialog", "local"}),
}

_RATE_LIMIT_RE = re.compile(
    r"rate.?limit|usage.?limit|hit your limit|quota|too many requests|\b429\b|overloaded|capacity",
    re.I,
)


_RUNNER_FALLBACK_RE = re.compile(
    r"failed to initialize|authentication required|\bunauthorized\b|mcp server.*failed|ACP session configuration:|"
    r"не найден.*(?:исполняемый|codex|claude|gemini|opencode|acp)",
    re.IGNORECASE,
)


class QuotaExceeded(ProviderError):
    """Исчерпана квота подключения/экземпляра или роль запрещена настройками."""


def is_rate_limit_error(err: BaseException | str) -> bool:
    return bool(_RATE_LIMIT_RE.search(str(err)))


def is_runner_fallback_error(err: BaseException | str) -> bool:
    """Сбой старта/лимита/авторизации/MCP раннера, при котором стоит переключиться на следующий в роли."""
    text = str(err)
    return is_rate_limit_error(text) or bool(_RUNNER_FALLBACK_RE.search(text))


def _as_id_list(raw) -> list[str]:
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _pos_int(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def _pos_float(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0.0


@dataclass
class LimitSpec:
    max_requests_per_day: int = 0
    max_usd_per_day: float = 0.0

    @classmethod
    def from_dict(cls, raw) -> "LimitSpec":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            max_requests_per_day=_pos_int(raw.get("max_requests_per_day")),
            max_usd_per_day=_pos_float(raw.get("max_usd_per_day")),
        )

    @property
    def active(self) -> bool:
        return self.max_requests_per_day > 0 or self.max_usd_per_day > 0


@dataclass
class InstanceLimits:
    max_requests_per_day: int = 0
    max_usd_per_day: float = 0.0
    allowed_roles: frozenset[str] = frozenset()
    on_limit: str = "fallback"  # "fallback" | "pause"
    fallback: str = ""

    @classmethod
    def from_dict(cls, raw) -> "InstanceLimits":
        if not isinstance(raw, dict):
            return cls()
        mode = str(raw.get("on_limit") or "fallback").strip().lower()
        if mode not in ("fallback", "pause"):
            mode = "fallback"
        return cls(
            max_requests_per_day=_pos_int(raw.get("max_requests_per_day")),
            max_usd_per_day=_pos_float(raw.get("max_usd_per_day")),
            allowed_roles=frozenset(_as_id_list(raw.get("allowed_roles"))),
            on_limit=mode,
            fallback=str(raw.get("fallback") or "").strip(),
        )

    @property
    def active(self) -> bool:
        return self.max_requests_per_day > 0 or self.max_usd_per_day > 0 or bool(self.allowed_roles)


@dataclass
class Connection:
    id: str
    kind: str
    model: str = ""
    capabilities: frozenset[str] = field(default_factory=frozenset)
    limits: LimitSpec = field(default_factory=LimitSpec)
    cooldown_s: int = DEFAULT_COOLDOWN_S
    options: dict = field(default_factory=dict)
    provider: Provider | None = None
    cooldown_until: float = 0.0
    cooldown_reason: str = ""

    def in_cooldown(self, now: float) -> bool:
        return self.cooldown_until > now

    def is_local(self) -> bool:
        return "local" in self.capabilities


def custom_binary_summary(spec: dict | Connection) -> str:
    """Describe executable overrides without exposing command-line arguments."""
    if isinstance(spec, Connection):
        spec = spec.options
    details = []
    for key in ("path", "claude_path", "codex_path", "antigravity_path", "kimi_path",
                "gemini_path", "opencode_path", "command", "args"):
        value = spec.get(key)
        if not value:
            continue
        if key == "args":
            details.append("args")
        elif key == "command":
            details.append(f"command={value[0]}" if isinstance(value, list) else "command")
        else:
            details.append(f"{key}={value}")
    return ", ".join(details)


def has_custom_binary(spec: dict | Connection) -> bool:
    return bool(custom_binary_summary(spec))


def clean_connection_spec(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("параметры подключения должны быть объектом")
    kind = str(spec.get("kind") or "").strip()
    if kind not in SUPPORTED_KINDS:
        raise ValueError(f"неизвестный тип «{kind}». Доступны: {', '.join(SUPPORTED_KINDS)}")

    clean: dict = {"kind": kind}
    if kind == "antigravity" and "thought_level" not in spec and "thinking_level" in spec:
        spec = {**spec, "thought_level": spec["thinking_level"]}
    for key in (
        "model", "url", "path",
        "claude_path", "codex_path", "antigravity_path", "kimi_path", "gemini_path", "opencode_path",
        "reasoning_effort", "thought_level", "thinking", "mode", "reply",
    ):
        val = spec.get(key)
        if isinstance(val, str) and val.strip():
            clean[key] = val.strip()
    for key in ("args", "command"):
        val = spec.get(key)
        if isinstance(val, list):
            items = [str(x).strip() for x in val if str(x).strip()]
            if items:
                clean[key] = items
    if isinstance(spec.get("session_options"), dict):
        sopts = {str(k).strip(): str(v).strip() for k, v in spec["session_options"].items() if str(k).strip() and str(v).strip()}
        if sopts:
            clean["session_options"] = sopts
    for key in ("timeout_s", "cooldown_s"):
        val = spec.get(key)
        if val is not None and str(val).strip() != "":
            iv = _pos_int(int(val) if isinstance(val, str) and val.strip().isdigit() else val)
            if iv:
                clean[key] = iv
    if "capabilities" in spec and spec["capabilities"] is not None:
        caps = _as_id_list(spec["capabilities"])
        if caps:
            clean["capabilities"] = caps
    if isinstance(spec.get("limits"), dict):
        lim = LimitSpec.from_dict(spec["limits"])
        if lim.active:
            clean["limits"] = {
                k: v for k, v in (
                    ("max_requests_per_day", lim.max_requests_per_day),
                    ("max_usd_per_day", lim.max_usd_per_day),
                ) if v
            }

    return clean


class ModelRegistry:
    """Единый реестр подключений, ролей и квот экземпляра."""

    def __init__(
        self,
        connections: dict[str, Connection],
        roles: dict[str, list[str]],
        instance_limits: InstanceLimits,
        *,
        model_log: Path | None = None,
        clock: Callable[[], float] = time.time,
        explicit: bool = False,
    ):
        self.connections = dict(connections)
        self.roles = {r: list(ids) for r, ids in roles.items()}
        self.instance_limits = instance_limits
        self.model_log = model_log
        self.clock = clock
        self.explicit = explicit  # True if [providers], [roles], or [limits] are configured
        self._lock = threading.Lock()
        self._day = ""
        self._inst_req = 0
        self._inst_usd = 0.0
        self._conn_req: dict[str, int] = {}
        self._conn_usd: dict[str, float] = {}

    @classmethod
    def from_config(
        cls,
        cfg,
        gateway,
        *,
        primary_provider: Provider | None = None,
        clock: Callable[[], float] = time.time,
    ) -> "ModelRegistry":
        raw_providers = cfg.get("providers") or {}
        raw_roles = cfg.get("roles") or {}
        raw_limits = cfg.get("limits") or {}
        explicit = bool(
            (isinstance(raw_providers, dict) and raw_providers)
            or (isinstance(raw_roles, dict) and raw_roles)
            or (isinstance(raw_limits, dict) and raw_limits)
        )

        connections: dict[str, Connection] = {}
        if isinstance(raw_providers, dict) and raw_providers:
            for cid, spec in raw_providers.items():
                if not isinstance(spec, dict):
                    continue
                kind = str(spec.get("kind") or "").strip()
                if not kind:
                    continue
                caps_raw = _as_id_list(spec.get("capabilities"))
                caps = frozenset(caps_raw) if caps_raw else DEFAULT_CAPABILITIES.get(kind, frozenset({"dialog"}))
                prov = make_provider_from_spec(spec, cfg, gateway, conn_id=cid)
                model_name = str(getattr(prov, "model", "") or spec.get("model") or "")
                connections[cid] = Connection(
                    id=cid,
                    kind=kind,
                    model=model_name,
                    capabilities=caps,
                    limits=LimitSpec.from_dict(spec.get("limits")),
                    cooldown_s=_pos_int(spec.get("cooldown_s")) or DEFAULT_COOLDOWN_S,
                    options=dict(spec),
                    provider=prov,
                )

        if not connections:
            prov = primary_provider or make_provider(cfg, gateway)
            kind = getattr(prov, "name", None) or str(cfg.get("provider.kind") or "echo")
            model_name = str(getattr(prov, "model", "") or "")
            connections["default"] = Connection(
                id="default",
                kind=kind,
                model=model_name,
                capabilities=DEFAULT_CAPABILITIES.get(kind, frozenset({"dialog"})),
                provider=prov,
            )
        elif primary_provider is not None:
            # An explicitly passed provider (e.g. in tests) overrides the primary dialog connection
            first_id = _as_id_list(raw_roles.get("dialog"))[0] if _as_id_list(raw_roles.get("dialog")) else next(iter(connections))
            if first_id in connections:
                connections[first_id].provider = primary_provider

        first_id = next(iter(connections))
        dialog_ids = [i for i in _as_id_list(raw_roles.get("dialog")) if i in connections] or [first_id]
        roles: dict[str, list[str]] = {"dialog": dialog_ids}
        for role in ROLES:
            if role == "dialog":
                continue
            ids = [i for i in _as_id_list(raw_roles.get(role)) if i in connections]
            roles[role] = ids or list(dialog_ids)

        return cls(
            connections,
            roles,
            InstanceLimits.from_dict(raw_limits),
            model_log=cfg.data_dir / "logs" / "model.jsonl",
            clock=clock,
            explicit=explicit,
        )

    def primary_provider(self, role: str = "dialog") -> Provider:
        ids = self.roles.get(role) or list(self.connections)
        for cid in ids:
            conn = self.connections.get(cid)
            if conn and conn.provider is not None:
                return conn.provider
        raise ProviderError(f"нет подключённого провайдера для роли {role}")

    def role_ids(self, role: str) -> list[str]:
        return list(self.roles.get(role) or self.roles.get("dialog") or list(self.connections))

    def has_routing(self, role: str | None = None, via: str | None = None) -> bool:
        if via:
            return True
        if self.explicit or self.instance_limits.active:
            return True
        if role and role in self.roles and self.roles[role] != self.roles.get("dialog"):
            return True
        return len(self.connections) > 1

    # --- daily quota accounting ---
    def _ensure_day_locked(self, now: float) -> None:
        today = dt.date.fromtimestamp(now).isoformat()
        if self._day == today:
            return
        self._day = today
        self._inst_req = 0
        self._inst_usd = 0.0
        self._conn_req = {}
        self._conn_usd = {}
        if self.model_log is None:
            return
        start = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()
        for row in model_events(self.model_log):
            if row["ts"] < start:
                continue
            self._inst_req += 1
            price = model_cost(row) or 0.0
            self._inst_usd += price
            cid = row.get("connection_id")
            if isinstance(cid, str) and cid:
                self._conn_req[cid] = self._conn_req.get(cid, 0) + 1
                self._conn_usd[cid] = self._conn_usd.get(cid, 0.0) + price

    def record_usage(self, conn_id: str, cost_usd: float | None = None, *, count_instance: bool = True) -> None:
        now = self.clock()
        price = float(cost_usd) if isinstance(cost_usd, (int, float)) and cost_usd > 0 else 0.0
        with self._lock:
            self._ensure_day_locked(now)
            if count_instance:
                self._inst_req += 1
                self._inst_usd += price
            self._conn_req[conn_id] = self._conn_req.get(conn_id, 0) + 1
            self._conn_usd[conn_id] = self._conn_usd.get(conn_id, 0.0) + price

    def mark_cooldown(self, conn_id: str, reason: str, seconds: int | None = None) -> None:
        conn = self.connections.get(conn_id)
        if conn is None:
            return
        now = self.clock()
        dur = conn.cooldown_s if seconds is None else max(1, int(seconds))
        with self._lock:
            conn.cooldown_until = now + dur
            conn.cooldown_reason = str(reason)[:200]

    def _conn_limit_reason_locked(self, conn: Connection) -> str:
        lim = conn.limits
        if not lim.active:
            return ""
        req = self._conn_req.get(conn.id, 0)
        usd = self._conn_usd.get(conn.id, 0.0)
        if lim.max_requests_per_day and req >= lim.max_requests_per_day:
            return f"лимит подключённой модели {conn.id} ({req}/{lim.max_requests_per_day} запросов в сутки)"
        if lim.max_usd_per_day and usd >= lim.max_usd_per_day:
            return f"бюджет подключённой модели {conn.id} (${usd:.2f}/${lim.max_usd_per_day:.2f} в сутки)"
        return ""

    def _instance_limit_reason_locked(self) -> str:
        lim = self.instance_limits
        if lim.max_requests_per_day and self._inst_req >= lim.max_requests_per_day:
            return f"дневной лимит экземпляра ({self._inst_req}/{lim.max_requests_per_day} запросов)"
        if lim.max_usd_per_day and self._inst_usd >= lim.max_usd_per_day:
            return f"дневной бюджет экземпляра (${self._inst_usd:.2f}/${lim.max_usd_per_day:.2f})"
        return ""

    def _local_fallback_ids(self) -> list[str]:
        fb = self.instance_limits.fallback
        if fb and fb in self.connections:
            return [fb]
        return [c.id for c in self.connections.values() if c.is_local() and c.provider is not None]

    def select_candidates(self, role: str = "dialog", *, via: str | None = None,
                          need_vision: bool = False, need_capability: str | None = None) -> tuple[list[Connection], bool]:
        """Возвращает (список доступных Connection по приоритету, fallback_used).
        Бросает QuotaExceeded, если роль запрещена или все варианты исчерпали лимит."""
        now = self.clock()
        with self._lock:
            self._ensure_day_locked(now)
            if self.instance_limits.allowed_roles and role not in self.instance_limits.allowed_roles:
                raise QuotaExceeded(f"Роль «{role}» отключена лимитами экземпляра.")

            inst_reason = self._instance_limit_reason_locked()
            fallback_used = False
            if via:
                if via not in self.connections:
                    raise ProviderError(f"неизвестная модель «{via}». Доступны: {', '.join(self.connections)}")
                raw_ids = [via]
                if inst_reason and not self.connections[via].is_local():
                    raise QuotaExceeded(f"Исчерпан {inst_reason}.")
            elif inst_reason:
                if self.instance_limits.on_limit == "pause":
                    raise QuotaExceeded(f"Исчерпан {inst_reason}.")
                raw_ids = self._local_fallback_ids()
                if not raw_ids:
                    raise QuotaExceeded(f"Исчерпан {inst_reason}, а локальной запасной модели нет.")
                fallback_used = True
            else:
                raw_ids = self.role_ids(role)

            eligible: list[Connection] = []
            reasons: list[str] = []
            for cid in raw_ids:
                conn = self.connections.get(cid)
                if conn is None or conn.provider is None:
                    continue
                if need_capability and need_capability not in conn.capabilities:
                    continue
                if conn.in_cooldown(now):
                    left = max(1, int(conn.cooldown_until - now))
                    reasons.append(f"{cid}: пауза ещё {left} с")
                    continue
                lim_why = self._conn_limit_reason_locked(conn)
                if lim_why:
                    reasons.append(lim_why)
                    continue
                eligible.append(conn)

            if not eligible:
                detail = "; ".join(reasons) or f"нет доступных подключений для роли {role}"
                raise QuotaExceeded(f"Нет доступной модели ({detail}).")

            if need_vision:
                vision = [c for c in eligible if "vision" in c.capabilities]
                if vision:
                    eligible = vision + [c for c in eligible if c not in vision]
            return eligible, fallback_used

    def complete(
        self,
        role: str,
        system: str,
        prompt: str,
        *,
        images: list | tuple | None = None,
        on_delta=None,
        via: str | None = None,
        exclude_kinds: frozenset[str] = frozenset(),
    ) -> tuple[Completion, Connection]:
        """Выполнить запрос через роутер роли с fallback при cooldown / ошибке."""
        candidates, fallback_used = self.select_candidates(
            role, via=via, need_vision=bool(images),
        )
        if exclude_kinds:
            candidates = [c for c in candidates if c.kind not in exclude_kinds]
            if not candidates:
                raise ProviderExcluded(f"Для роли {role} нужна подключённая модель.")
        last_err: Exception | None = None
        for idx, conn in enumerate(candidates):
            prov = conn.provider
            assert prov is not None
            try:
                if on_delta and hasattr(prov, "complete_stream"):
                    res = prov.complete_stream(system, prompt, on_delta=on_delta, images=images)
                else:
                    res = prov.complete(system, prompt, images=images)
            except ProviderError as err:
                last_err = err
                if is_rate_limit_error(err):
                    self.mark_cooldown(conn.id, str(err))
                if idx + 1 < len(candidates):
                    continue
                raise
            # Local fallback after exhausting the instance quota must not be blocked by the same counter
            self.record_usage(conn.id, res.cost_usd, count_instance=not (fallback_used and conn.is_local()))
            return res, conn
        assert last_err is not None
        raise last_err

    # --- hot reload and connection/role management ---
    def export_specs(self) -> dict[str, dict]:
        """Экспортировать текущие подключения в словарь спецификаций для сохранения в apogeus.toml."""
        out: dict[str, dict] = {}
        for cid, conn in self.connections.items():
            spec = dict(sanitize_connection_options(conn.options))
            spec["kind"] = conn.kind
            if conn.model:
                spec["model"] = conn.model
            elif "model" in spec and not spec["model"]:
                spec.pop("model", None)
            if conn.cooldown_s and conn.cooldown_s != DEFAULT_COOLDOWN_S:
                spec["cooldown_s"] = conn.cooldown_s
            default_caps = DEFAULT_CAPABILITIES.get(conn.kind, frozenset({"dialog"}))
            if conn.capabilities and conn.capabilities != default_caps:
                spec["capabilities"] = sorted(conn.capabilities)
            if conn.limits.active:
                lim: dict = {}
                if conn.limits.max_requests_per_day:
                    lim["max_requests_per_day"] = conn.limits.max_requests_per_day
                if conn.limits.max_usd_per_day:
                    lim["max_usd_per_day"] = conn.limits.max_usd_per_day
                spec["limits"] = lim
            if conn.kind == "echo" and conn.options.get("reply") is not None:
                spec["reply"] = conn.options["reply"]
            out[cid] = spec
        return out

    def reload_from_config(self, cfg, gateway, *, primary_provider: Provider | None = None) -> None:
        """Пересобрать подключения и роли из обновлённого Config без перезапуска, сохранив активные cooldown."""
        fresh = type(self).from_config(cfg, gateway, primary_provider=primary_provider, clock=self.clock)
        now = self.clock()
        with self._lock:
            for cid, conn in fresh.connections.items():
                prev = self.connections.get(cid)
                if prev is not None and prev.in_cooldown(now):
                    conn.cooldown_until = prev.cooldown_until
                    conn.cooldown_reason = prev.cooldown_reason
            self.connections = fresh.connections
            self.roles = fresh.roles
            self.instance_limits = fresh.instance_limits
            self.explicit = fresh.explicit
            self.model_log = fresh.model_log

    def _sync_cfg(self, home: Path, cfg) -> None:
        fresh_cfg = Config.load(home)
        cfg.data = fresh_cfg.data

    def validate_connection(self, conn_id: str, spec: dict, cfg, gateway) -> tuple[str, dict]:
        cid = str(conn_id or "").strip()
        if not CONN_ID_RE.match(cid):
            raise ValueError("id подключения: латиница, цифры, - и _, 2–32 символа (например claude_main)")
        clean = clean_connection_spec(spec)

        # Verify the provider builds cleanly before writing to disk
        make_provider_from_spec(clean, cfg, gateway, conn_id=cid)
        return cid, clean

    def upsert_connection(self, home: Path, cfg, gateway, conn_id: str, spec: dict) -> dict:
        """Persist a validated connection and reload provider configuration."""
        cid, clean = self.validate_connection(conn_id, spec, cfg, gateway)
        providers = self.export_specs()
        providers[cid] = clean
        roles = {r: list(self.roles.get(r) or []) for r in ROLES}
        for r in ROLES:
            if not roles[r]:
                roles[r] = [cid]
        save_models_config(home, providers, roles)
        self._sync_cfg(home, cfg)
        self.reload_from_config(cfg, gateway)
        return self.snapshot()

    def remove_connection(self, home: Path, cfg, gateway, conn_id: str) -> dict:
        """Удалить подключение [providers.<conn_id>] и очистить ссылки в [roles] с hot-reload."""
        cid = str(conn_id or "").strip()
        if cid not in self.connections:
            raise KeyError(f"подключение «{cid}» не найдено")
        providers = self.export_specs()
        if len(providers) <= 1:
            raise ValueError("нельзя удалить последнее подключение — сначала добавьте замену")
        providers.pop(cid, None)
        fallback_first = next(iter(providers))
        roles: dict[str, list[str]] = {}
        for r in ROLES:
            kept = [x for x in (self.roles.get(r) or ()) if x in providers]
            roles[r] = kept
        if not roles["dialog"]:
            roles["dialog"] = [fallback_first]
        for r in ROLES:
            if not roles[r]:
                roles[r] = list(roles["dialog"])
        save_models_config(home, providers, roles)
        self._sync_cfg(home, cfg)
        self.reload_from_config(cfg, gateway)
        return self.snapshot()

    def set_roles(self, home: Path, cfg, gateway, roles_patch: dict[str, list[str]]) -> dict:
        """Обновить назначение подключений по ролям [roles] с валидацией и hot-reload."""
        if not isinstance(roles_patch, dict) or not roles_patch:
            raise ValueError("нужно указать хотя бы одну роль")
        providers = self.export_specs()
        roles = {r: [x for x in (self.roles.get(r) or ()) if x in providers] for r in ROLES}
        for role, raw_ids in roles_patch.items():
            if role not in ROLES:
                raise ValueError(f"неизвестная роль «{role}». Доступны: {', '.join(ROLES)}")
            ids = _as_id_list(raw_ids)
            if not ids:
                raise ValueError(f"роль «{role}» должна содержать хотя бы одно подключение")
            unknown = [x for x in ids if x not in providers]
            if unknown:
                raise ValueError(f"неизвестные подключения для роли {role}: {', '.join(unknown)}")
            # Deduplicate while preserving priority order
            roles[role] = list(dict.fromkeys(ids))
        for r in ROLES:
            if not roles[r]:
                roles[r] = list(roles["dialog"] or [next(iter(providers))])
        save_models_config(home, providers, roles)
        self._sync_cfg(home, cfg)
        self.reload_from_config(cfg, gateway)
        return self.snapshot()

    # --- diagnostics and snapshot for UI / /models command ---
    def snapshot(self) -> dict:
        now = self.clock()
        with self._lock:
            self._ensure_day_locked(now)
            conns = {}
            for cid, c in self.connections.items():
                conns[cid] = {
                    "id": cid,
                    "kind": c.kind,
                    "model": c.model,
                    "capabilities": sorted(c.capabilities),
                    "cooldown_s": max(0, int(c.cooldown_until - now)) if c.in_cooldown(now) else 0,
                    "cooldown_reason": c.cooldown_reason if c.in_cooldown(now) else "",
                    "options": sanitize_connection_options(c.options),
                    "usage_today": {
                        "requests": self._conn_req.get(cid, 0),
                        "cost_usd": round(self._conn_usd.get(cid, 0.0), 4),
                    },
                    "limits": {
                        "max_requests_per_day": c.limits.max_requests_per_day,
                        "max_usd_per_day": c.limits.max_usd_per_day,
                    },
                }
            return {
                "connections": conns,
                "roles": {r: list(ids) for r, ids in self.roles.items()},
                "instance_limits": {
                    "max_requests_per_day": self.instance_limits.max_requests_per_day,
                    "max_usd_per_day": self.instance_limits.max_usd_per_day,
                    "allowed_roles": sorted(self.instance_limits.allowed_roles),
                    "on_limit": self.instance_limits.on_limit,
                    "fallback": self.instance_limits.fallback,
                    "usage_today": {
                        "requests": self._inst_req,
                        "cost_usd": round(self._inst_usd, 4),
                    },
                },
            }

    def format_report(self) -> str:
        s = self.snapshot()
        lines = ["Подключённые модели:"]
        for cid, c in s["connections"].items():
            label = f"{c['kind']}" + (f" ({c['model']})" if c["model"] else "")
            caps = ", ".join(c["capabilities"])
            u = c["usage_today"]
            lim = c["limits"]
            lim_parts = []
            if lim["max_requests_per_day"]:
                lim_parts.append(f"{u['requests']}/{lim['max_requests_per_day']} запр.")
            if lim["max_usd_per_day"]:
                lim_parts.append(f"${u['cost_usd']:.2f}/${lim['max_usd_per_day']:.2f}")
            status = f"пауза {c['cooldown_s']} с" if c["cooldown_s"] else "доступна"
            tail = (f" · лимит: {', '.join(lim_parts)}" if lim_parts else "")
            lines.append(f"• {cid}: {label} [{caps}] — {status}{tail}")
        lines.append("")
        lines.append("Назначение по ролям:")
        for r in ROLES:
            ids = s["roles"].get(r) or []
            lines.append(f"• {r}: {' → '.join(ids) if ids else '—'}")
        il = s["instance_limits"]
        if il["max_requests_per_day"] or il["max_usd_per_day"] or il["allowed_roles"]:
            iu = il["usage_today"]
            parts = []
            if il["max_requests_per_day"]:
                parts.append(f"{iu['requests']}/{il['max_requests_per_day']} запр.")
            if il["max_usd_per_day"]:
                parts.append(f"${iu['cost_usd']:.2f}/${il['max_usd_per_day']:.2f}")
            if il["allowed_roles"]:
                parts.append("роли: " + ", ".join(il["allowed_roles"]))
            parts.append(f"при лимите: {il['on_limit']}")
            lines.append("")
            lines.append("Квота экземпляра: " + "; ".join(parts) + ".")
        return "\n".join(lines)
