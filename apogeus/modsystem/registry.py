"""Реестр модулей: загрузка, форк, события, сервисы, задачи и пересмотр."""
from __future__ import annotations

from contextlib import nullcontext
import copy
import datetime as dt
import importlib.util
import json
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .modcheck import check_module_boundaries
from ..personality import parse_quiet_hours as _parse_quiet_hours
from ..selfdev.test_runner import ProjectTestRunner
from .api import ModuleAPI
from .manifest import ID_RE, RESTRICTED_LICENSES, Manifest, ManifestError, iter_manifest_paths
from .responses import Command, Directive, Job, Tool, ToolResult


DEFAULT_CUSTOM_MODULES = ("cosyvoice", "folders", "recs", "selfreview", "textgrade", "value")
PREVIOUS_RELEASE_PLUGINS = ".previous-release"


def _copy_fork(m: Manifest, dst: Path) -> Manifest:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".fork-") as tmp:
        stage = Path(tmp) / m.id
        shutil.copytree(m.path.parent, stage, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        toml_path = stage / "module.toml"
        text = toml_path.read_text(encoding="utf-8")
        text = re.sub(r"(?m)^tier\s*=\s*.*$", 'tier = "custom"', text)
        if not re.search(r"(?m)^tier\s*=", text):
            text = 'tier = "custom"\n' + text
        text = re.sub(r"(?m)^allow_fork\s*=\s*.*$", "allow_fork = false", text)
        today = dt.date.today().isoformat()
        fork_block = (
            f'\n[forked_from]\n'
            f'id = "{m.id}"\n'
            f'origin = "{m.origin}"\n'
            f'license = {json.dumps(m.license)}\n'
            f'forked_at = "{today}"\n'
        )
        text = re.sub(r"(?ms)\n?\[forked_from\].*?(?=\n\[|\Z)", "", text).rstrip() + "\n" + fork_block
        toml_path.write_text(text, encoding="utf-8")
        stage.rename(dst)
    return Manifest.load(dst / "module.toml", origin="custom")


def initialize_custom_modules(home: Path, modules_dir: Path):
    """Populate only missing copies during installation of a new instance.

    Missing private default sources in ``modules_dir/installed/`` are skipped so
    clean public installations do not fail when optional defaults are absent.
    """
    if (home / "data/state").exists() or (home / "data/health.json").exists():
        return
    for mid in DEFAULT_CUSTOM_MODULES:
        dst = home / "modules" / mid
        if dst.exists() or (home / "plugins" / mid).exists():
            continue
        manifest_path = modules_dir / "installed" / mid / "module.toml"
        if not manifest_path.is_file():
            continue
        source = Manifest.load(manifest_path)
        if not source.forkable:
            raise ManifestError(f"Модуль {mid} нельзя форкнуть")
        try:
            _copy_fork(source, dst)
        except OSError:
            if not (dst / "module.toml").is_file():
                raise


class Registry:
    always_enabled = frozenset({"notes"})

    def __init__(self, modules_dir: Path, data_dir: Path, permissions, gateway, memory,
                 notify: Callable[[str, bool], None], *,
                 plugins_dir: Path | None = None, custom_dir: Path | None = None):
        self.modules_dir = modules_dir
        self.plugins_dir = plugins_dir
        self.custom_dir = custom_dir
        self._apis = {}
        self._draining = {}
        self.messengers = {}
        self.data_dir = data_dir
        self.permissions = permissions
        self.gateway = gateway
        self.memory = memory
        self.notify = notify
        self.work_root: Path | None = None
        self.timezone: str = ""
        self.nanobrain_source: str = "apogeus"
        self.on_error: Callable[[str, object], None] | None = None
        self.project_tests = ProjectTestRunner()
        self.manifests: dict[str, Manifest] = {}
        self.commands: dict[str, Command] = {}
        self.jobs: list[Job] = []
        self.contexts: list[tuple[str, Callable[[str], str | None]]] = []
        self.tools: dict[str, Tool] = {}
        self.directives: dict[str, Directive] = {}
        self.offer_labels: dict[str, Callable[[str], str | None]] = {}
        self.providers: dict[str, Callable[[], object]] = {}
        self.services: dict[str, tuple[str, Callable]] = {}
        self.owner_hooks: list[tuple[str, Callable[[str], None]]] = []
        self.reaction_hooks: list[tuple[str, Callable[[str, str], None]]] = []
        self.event_handlers: list[tuple[str, Callable[[list], None]]] = []
        self.topic_handlers: dict[str, list[tuple[str, Callable[[dict], None]]]] = {}
        self.events: list[tuple[str, object, str, str]] = []
        self._events_lock = threading.Lock()
        self.clock: Callable[[], dt.datetime] = dt.datetime.now
        self.quiet_hours_fn: Callable[[], str] = lambda: "01:00-10:00"
        self.routine_style: Callable[[], dict] = dict
        self.errors: list[str] = []
        self.ask: Callable[[str, str, str], str] | None = None  # (module_id, system, prompt) -> text; attached by App
        self.code_agent: Callable[..., dict] | None = None     # Code runner (CodeRouter) operating on a copy inside the module's data_dir
        self.code_agent_label: Callable[[], str] | None = None
        self.reflect: Callable[[str, str, str], bool] | None = None  # (module_name, observations, fallback_text)
        self.propose: Callable[[str, str, str], dict] | None = None  # (title, text, module_id); attached by App
        self.report: Callable[[str, str, str, list], None] | None = None  # (caption, name.svg, svg, buttons); attached by App
        self.failures_path = data_dir / "state" / "failures.jsonl"
        self.usage_path = data_dir / "state" / "usage.json"
        self.reviews_path = data_dir / "state" / "reviews.json"

    def module_source(self, module: Manifest | str, *, kind: str = "module") -> dict[str, str]:
        if isinstance(module, str):
            manifest = self.manifests.get(module)
            return {"kind": kind, "module_id": module, "label": manifest.name if manifest else module}
        return {"kind": kind, "module_id": module.id, "label": module.name}

    def add_command(self, cmd: Command):
        if cmd.name in self.commands:
            raise ManifestError(f"команда /{cmd.name} уже занята модулем {self.commands[cmd.name].module_id}")
        self.commands[cmd.name] = cmd

    def discover_manifests(self) -> tuple[dict[str, Manifest], list[str]]:
        """Собрать манифесты из всех корней: release -> plugins -> custom.

        Системные модули (tier == "system") защищены от перекрытия из plugins/ или custom/.
        Самописный модуль (custom) перекрывает подключаемый (форк).
        """
        found: dict[str, Manifest] = {}
        errors: list[str] = []
        roots: list[tuple[str, Path | None]] = [
            ("plugins", self.plugins_dir / PREVIOUS_RELEASE_PLUGINS if self.plugins_dir else None),
            ("release", self.modules_dir),
            ("plugins", self.plugins_dir),
            ("custom", self.custom_dir),
        ]
        for origin, root in roots:
            if root is None or not root.is_dir():
                continue
            paths = iter_manifest_paths(root, origin=origin)
            if origin == "plugins" and root == self.plugins_dir:
                from .catalog import active_packages
                paths.extend(active_packages(root, errors))
            for mf, folder_tier in paths:
                try:
                    m = Manifest.load(mf, origin=origin)
                    if folder_tier is not None and m.tier != folder_tier:
                        raise ManifestError(
                            f"{mf}: модуль в modules/{folder_tier}/ должен иметь tier = \"{folder_tier}\" (сейчас \"{m.tier}\")"
                        )
                except Exception as e:
                    errors.append(f"{mf.parent.name}: {type(e).__name__}: {e}")
                    continue
                # Old homes retain the editable copy seeded from the retired release package.
                if (m.id == "architect" and m.forked_from.get("origin") == "release"
                        and m.forked_from.get("id") == m.id):
                    continue
                prev = found.get(m.id)
                if prev is not None and prev.tier == "system":
                    errors.append(
                        f"{m.id}: системный модуль нельзя перекрыть из {origin} ({mf.parent.name})"
                    )
                    continue
                found[m.id] = m
        return dict(sorted(found.items())), errors

    def _snapshot_registrations(self) -> dict:
        with self._events_lock:
            events_copy = list(self.events)
        return {
            "messengers": dict(self.messengers),
            "commands": dict(self.commands),
            "jobs": list(self.jobs),
            "contexts": list(self.contexts),
            "tools": dict(self.tools),
            "directives": dict(self.directives),
            "offer_labels": dict(self.offer_labels),
            "providers": dict(self.providers),
            "services": dict(self.services),
            "owner_hooks": list(self.owner_hooks),
            "reaction_hooks": list(self.reaction_hooks),
            "event_handlers": list(self.event_handlers),
            "topic_handlers": {k: list(v) for k, v in self.topic_handlers.items()},
            "events": events_copy,
        }

    def _restore_registrations(self, snap: dict):
        self.messengers.clear()
        self.messengers.update(snap["messengers"])
        self.commands.clear()
        self.commands.update(snap["commands"])
        self.jobs[:] = snap["jobs"]
        self.contexts[:] = snap["contexts"]
        self.tools.clear()
        self.tools.update(snap["tools"])
        self.directives.clear()
        self.directives.update(snap["directives"])
        self.offer_labels.clear()
        self.offer_labels.update(snap["offer_labels"])
        self.providers.clear()
        self.providers.update(snap["providers"])
        self.services.clear()
        self.services.update(snap["services"])
        self.owner_hooks[:] = snap["owner_hooks"]
        self.reaction_hooks[:] = snap["reaction_hooks"]
        self.event_handlers[:] = snap["event_handlers"]
        self.topic_handlers.clear()
        self.topic_handlers.update(snap["topic_handlers"])
        with self._events_lock:
            self.events[:] = snap["events"]

    def _setup_one(self, m, reserved, *, preparing=False):
        assert m.path is not None
        if m.origin in ("plugins", "custom"):
            violations = check_module_boundaries(m.path.parent, m.tier)
            if violations:
                raise ManifestError("нарушены границы модуля: " + "; ".join(violations[:3]))
        code = m.path.parent / "module.py"
        spec = importlib.util.spec_from_file_location(f"apogeus_mod_{m.id}", code)
        if spec is None or spec.loader is None:
            raise ManifestError(f"не удалось загрузить {code.name}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        before = set(self.commands)
        api = ModuleAPI(m, self)
        api._preparing = preparing
        try:
            mod.setup(api)
            clash = (set(self.commands) - before) & reserved
            if clash:
                raise ManifestError(f"команды {clash} зарезервированы ядром")
        except Exception:
            api.retire()
            raise
        return api

    def load_all(self, reserved: set[str] = frozenset(), enabled=None, disabled=None, *, active_channels=()):
        """Грузит модули из release, plugins и custom. Сломанный модуль не валит остальных: ошибка — в self.errors.
        enabled — белый список id (пусто = все); disabled — чёрный список id."""
        discovered, disc_errors = self.discover_manifests()
        self.errors.extend(disc_errors)
        self.always_enabled = type(self).always_enabled | {
            m.id for m in discovered.values() if m.id in active_channels and "messenger" in m.core_permissions
        }
        allow = {str(x).strip() for x in (enabled or ()) if str(x).strip()}
        deny = {str(x).strip() for x in (disabled or ()) if str(x).strip()}
        for m in discovered.values():
            snap = None
            try:
                if m.status == "deprecated":
                    self.manifests[m.id] = m
                    continue
                if m.id not in self.always_enabled and (m.id in deny or (allow and m.id not in allow)):
                    continue
                snap = self._snapshot_registrations()
                api = self._setup_one(m, reserved)
                self._apis[m.id] = api
                self.gateway.allow(f"module.{m.id}", m.network)
                self.manifests[m.id] = m
            except Exception as e:
                if snap is not None:
                    self._restore_registrations(snap)
                else:
                    self.messengers.pop(m.id, None)
                self.errors.append(f"{m.id}: {type(e).__name__}: {e}")

    def draining(self, mid):
        old = self._draining.get(mid)
        return old is not None and old.busy()

    def prepare_change(self, mid, manifest, reserved):
        """Prepare optional module registrations off-registry; publish on the owner loop."""
        old = self._apis.get(mid)
        if manifest and (self.draining(mid) or (old and old.busy())):
            raise ManifestError("module_busy")
        stage = copy.copy(self)
        tables = self._snapshot_registrations()
        tables.pop("events")
        for key, value in tables.items():
            setattr(stage, key, value)
        stage.events = []
        stage.manifests = dict(self.manifests)
        stage.manifests.pop(mid, None)
        for key in ("commands", "tools", "directives"):
            table = getattr(stage, key)
            for name in [name for name, row in table.items() if row.module_id == mid]:
                del table[name]
        stage.jobs = [job for job in stage.jobs if job.module_id != mid]
        stage.services = {name: row for name, row in stage.services.items() if row[0] != mid}
        for key in ("contexts", "owner_hooks", "reaction_hooks", "event_handlers"):
            setattr(stage, key, [row for row in getattr(stage, key) if row[0] != mid])
        for topic, handlers in list(stage.topic_handlers.items()):
            remaining = [row for row in handlers if row[0] != mid]
            if remaining:
                stage.topic_handlers[topic] = remaining
            else:
                del stage.topic_handlers[topic]
        if old:
            for key, owned in old._named.items():
                table = getattr(stage, key)
                for name, fn in owned.items():
                    if table.get(name) is fn:
                        previous = old._previous[key][name]
                        if previous is None:
                            del table[name]
                        else:
                            table[name] = previous
        api = None
        if manifest:
            protected = {key: set(getattr(stage, key)) for key in ("providers", "offer_labels")}
            api = stage._setup_one(manifest, reserved, preparing=True)
            if any(protected[key].intersection(names) for key, names in api._named.items()):
                api.retire()
                raise ManifestError("module_registration_conflict")
            stage.manifests[mid] = manifest

        def publish(persist):
            # Prevent a fresh worker entering the old generation during the disk commit.
            try:
                with old._gate if old else nullcontext():
                    if manifest and old and old.busy():
                        raise ManifestError("module_busy")
                    persist()
                    if old:
                        old.retire()
            except Exception:
                if api:
                    api.retire()
                raise
            if old:
                for pid, action in list(self.permissions.pending.items()):
                    if action.name.startswith(mid + "."):
                        self.permissions.pending.pop(pid, None)
                # A later startup registration may have shadowed this module's provider.
                for other in self._apis.values():
                    for key, names in other._previous.items():
                        for name, previous in names.items():
                            if previous is not None and old._named[key].get(name) is previous:
                                names[name] = old._previous[key][name]
                if old.busy():
                    self._draining[mid] = old
                else:
                    self._draining.pop(mid, None)
            if api:
                api._reg = self
                api._preparing = False
                self._draining.pop(mid, None)
                self._apis[mid] = api
            else:
                self._apis.pop(mid, None)
            self.gateway.set_module_hosts(mid, manifest.network if manifest else None)
            self.__dict__.update({key: getattr(stage, key) for key in (*tables, "manifests")})
            with self._events_lock:
                self.events[:] = [event for event in self.events if event[3] != mid] + stage.events
        return publish

    def fork_module(self, module_id: str) -> Manifest:
        """Перевести подключаемый модуль (installed) в самописный (custom) в <home>/modules/<id>.

        После форка экземпляр загружает самописную копию, а обновления исходного пакета её не затирают.
        """
        if not ID_RE.match(module_id or ""):
            raise ManifestError(f"неверное имя модуля «{module_id}»")
        if self.custom_dir is None:
            raise ManifestError("папка самописных модулей не настроена")
        discovered, _ = self.discover_manifests()
        m = discovered.get(module_id)
        if m is None or m.path is None:
            raise ManifestError(f"модуль «{module_id}» не найден")
        if m.tier == "system":
            raise ManifestError(f"системный модуль «{module_id}» нельзя форкнуть или изменять")
        if m.tier == "custom":
            raise ManifestError(f"модуль «{module_id}» уже является самописным")
        if not m.forkable:
            why = f"лицензия «{m.license}»" if m.license.lower() in RESTRICTED_LICENSES else "запрещено манифестом (allow_fork = false)"
            raise ManifestError(f"модуль «{module_id}» нельзя форкнуть: {why}")
        dst = self.custom_dir / module_id
        if dst.exists():
            raise ManifestError(f"самописная копия модуля «{module_id}» уже существует")
        try:
            return _copy_fork(m, dst)
        except OSError as exc:
            if dst.exists():
                raise ManifestError(f"самописная копия модуля «{module_id}» уже существует") from exc
            raise

    # --- usage ---
    def _usage(self) -> dict:
        if self.usage_path.exists():
            return json.loads(self.usage_path.read_text(encoding="utf-8"))
        return {}

    def record_use(self, module_id: str, kind: str = "calls"):
        u = self._usage()
        rec = u.setdefault(module_id, {"calls": 0, "up": 0, "down": 0, "last": ""})
        rec[kind] = rec.get(kind, 0) + 1
        rec["last"] = dt.date.today().isoformat()
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        self.usage_path.write_text(json.dumps(u, ensure_ascii=False, indent=1), encoding="utf-8")

    def note_failure(self, kind: str, name: str, module_id: str, error: str):
        """Падение инструмента/команды — в журнал для разбора («Самоанализ»). Сам журнал не должен ронять вызов."""
        try:
            self.failures_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {"ts": round(time.time()), "kind": kind, "name": name, "module": module_id, "error": error[:300]}
            with self.failures_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            self.errors.append(f"failures.jsonl: {e}")

    def run_command(self, name: str, args: str) -> str | None:
        cmd = self.commands.get(name)
        if cmd is None:
            return None
        self.record_use(cmd.module_id)
        try:
            return cmd.handler(args)
        except Exception as e:
            self.note_failure("command", name, cmd.module_id, f"{type(e).__name__}: {e}")
            return f"Модуль {cmd.module_id} упал на /{name}: {type(e).__name__}: {e}"

    def owner_message(self, text: str):
        """Сообщить хукам модулей, что владелец написал. Хук не должен ронять обработку сообщения."""
        for mid, fn in self.owner_hooks:
            try:
                fn(text)
            except Exception as e:
                self.note_failure("hook", "on_owner", mid, f"{type(e).__name__}: {e}")

    def owner_reaction(self, emoji: str, target: str):
        """Сообщить хукам модулей, что владелец поставил реакцию. Хук не должен ронять обработку."""
        for mid, fn in self.reaction_hooks:
            try:
                fn(emoji, target)
            except Exception as e:
                self.note_failure("hook", "on_reaction", mid, f"{type(e).__name__}: {e}")

    EVENTS_MAX = 100

    def emit(self, kind: str, text, key: str = "", source: str = "core"):
        """Положить событие в очередь (потокобезопасно). Очередь ограничена: при пересыпе теряются самые старые."""
        with self._events_lock:
            self.events.append((kind, text, key, source))
            del self.events[:-self.EVENTS_MAX]

    def dispatch_events(self):
        """Раздать накопленные события обработчикам одной пачкой. Сбой обработчика — в failures.jsonl, не в цикл."""
        with self._events_lock:
            batch, self.events = self.events, []
        if not batch:
            return
        str_batch = [e for e in batch if isinstance(e[1], str)]
        if str_batch:
            for mid, fn in self.event_handlers:
                try:
                    fn(list(str_batch))
                except Exception as e:
                    self.note_failure("hook", "on_event", mid, f"{type(e).__name__}: {e}")
        if self.topic_handlers:
            for kind, payload, key, source in batch:
                evt = {"topic": kind, "payload": payload, "key": key, "source": source}
                targets = list(self.topic_handlers.get(kind, ())) + list(self.topic_handlers.get("*", ()))
                for mid, fn in targets:
                    try:
                        fn(evt)
                    except Exception as e:
                        self.note_failure("hook", f"on:{kind}", mid, f"{type(e).__name__}: {e}")

    def call_service(self, service_name: str, /, *args, default=None, caller: str = "core", **kwargs):
        """Вызвать зарегистрированный сервис модуля; если сервиса нет или он упал — вернуть default."""
        entry = self.services.get(service_name)
        if entry is None:
            return default
        _owner, fn = entry
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            self.note_failure("service", service_name, caller, f"{type(e).__name__}: {e}")
            return default

    def contract_graph(self) -> dict[str, dict]:
        """Граф контрактов загруженных модулей: кто что предоставляет/потребляет и каких контрактов сейчас нет."""
        live_provides = set(self.providers) | set(self.services)
        live_subscribes = set(self.topic_handlers)
        for m in self.manifests.values():
            if m.status == "deprecated":
                continue
            live_provides.update(m.contracts.get("provides", ()))
            live_subscribes.update(m.contracts.get("subscribes", ()))
        out: dict[str, dict] = {}
        for mid, m in self.manifests.items():
            c = m.contracts or {}
            missing_consumes = [x for x in c.get("consumes", ()) if x not in live_provides]
            missing_subs = [x for x in c.get("emits", ()) if x not in live_subscribes and "*" not in live_subscribes]
            missing: dict[str, list[str]] = {}
            if missing_consumes:
                missing["consumes"] = missing_consumes
            if missing_subs:
                missing["emits_without_subscribers"] = missing_subs
            out[mid] = {"contracts": c, "missing": missing}
        return out

    def run_tool(self, name: str, args: str, limit_chars: int = 6000) -> str:
        return self.run_tool_result(name, args, limit_chars).text

    def run_tool_result(self, name: str, args: str, limit_chars: int = 6000) -> ToolResult:
        tool = self.tools.get(name)
        if tool is None:
            return ToolResult(f"нет инструмента {name}")
        self.record_use(tool.module_id, "tool")
        try:
            out = tool.fn(args) or "(пусто)"
        except Exception as e:
            self.note_failure("tool", name, tool.module_id, f"{type(e).__name__}: {e}")
            return ToolResult(f"ошибка: {type(e).__name__}: {e}")
        if len(out) > limit_chars:
            return ToolResult(out[:limit_chars] + f"\n…(обрезано, всего {len(out)} симв.)", complete=False)
        return ToolResult(out, tool.read_only and not out.lstrip().casefold().startswith("ошибка:"))

    def context_for(self, query: str, limit_chars: int = 3000) -> str:
        """Контекст от модулей к вопросу. Упавший поставщик пропускается (ошибка — в errors)."""
        parts = []
        for module_id, fn in self.contexts:
            try:
                text = fn(query)
            except Exception as e:
                self.errors.append(f"{module_id}.context: {type(e).__name__}: {e}")
                continue
            if text:
                parts.append(text.strip()[:limit_chars])
                self.record_use(module_id, "context")
        return "\n\n".join(parts)

    def directives_prompt(self) -> str:
        """Описания директив загруженных модулей для системного промпта."""
        return "\n\n".join(d.prompt for d in self.directives.values() if d.prompt)

    def directive_reminders(self) -> str:
        """Короткие памятки директив модулей в хвост системного промпта."""
        return "\n".join(d.reminder for d in self.directives.values() if d.reminder)

    def quiet_hours(self) -> str:
        """Текущие системные тихие часы экземпляра ('ЧЧ:ММ-ЧЧ:ММ')."""
        try:
            val = str(self.quiet_hours_fn() or "").strip()
            if val:
                _parse_quiet_hours(val)
                return val
        except (ValueError, TypeError):
            pass
        return "01:00-10:00"

    def now(self) -> dt.datetime:
        return self.clock()

    # --- scheduled jobs ---
    def run_due_jobs(self, now: float | None = None, only: frozenset | set | None = None) -> list[str]:
        """only — ids модулей, чьи задачи разрешено запускать (пауза); остальные ждут, срок не сдвигается."""
        now = now or time.time()
        errors = []
        for job in self.jobs:
            if only is not None and job.module_id not in only:
                continue
            if job.next_at <= now:
                job.next_at = now + job.every_s
                try:
                    job.fn()
                except Exception as e:
                    errors.append(f"{job.module_id}.{job.name}: {type(e).__name__}: {e}")
        return errors

    # --- review ---
    def due_reviews(self, today: dt.date | None = None) -> list[str]:
        """Отчёты «оставить или снести» для модулей, у которых наступил review_after. Каждый — один раз."""
        today = today or dt.date.today()
        done = json.loads(self.reviews_path.read_text(encoding="utf-8")) if self.reviews_path.exists() else {}
        usage = self._usage()
        out = []
        for m in self.manifests.values():
            if not m.review_after or m.status == "deprecated":
                continue
            if dt.date.fromisoformat(m.review_after) > today or done.get(m.id) == m.review_after:
                continue
            u = usage.get(m.id, {})
            out.append(f"Пора решить про модуль «{m.name}» ({m.status}).\n"
                       f"Гипотеза: {m.hypothesis}\n"
                       f"С {m.created}: вызовов {u.get('calls', 0)}, 👍 {u.get('up', 0)}, 👎 {u.get('down', 0)}, "
                       f"последний раз {u.get('last') or 'никогда'}.\n"
                       f"Оставить, доработать или снести?")
            done[m.id] = m.review_after
        if out:
            self.reviews_path.parent.mkdir(parents=True, exist_ok=True)
            self.reviews_path.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")
        return out
