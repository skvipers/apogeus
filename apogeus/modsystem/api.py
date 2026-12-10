"""SDK для модулей — единственный интерфейс взаимодействия модуля с ядром."""
from __future__ import annotations

import datetime as dt
import re
import time
import threading
from functools import wraps
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..runtime.childenv import child_env as _child_env
from ..runtime import procout
from ..llm.modelusage import spend_breakdown
from ..config import Config
from ..runtime.jsonstore import JsonStore, item_store as _item_store
from ..runtime.notifier import BulletinText, message_source, owner_time
from ..permissions import Action, Level, Outcome
from ..personality import in_quiet_hours as _in_quiet_hours, parse_quiet_hours as _parse_quiet_hours
from ..runtime.proc import BackgroundSlot, run_process as _run_process
from ..runtime.selfview import SECRET_RE as _SECRET_RE
from ..selfdev.test_runner import RunnerUnavailable
from .core_facade import CoreFacade
from .manifest import ID_RE, SIGNAL_TOPIC, Manifest, ManifestError
from .responses import (
    ButtonText,
    CardText,
    Command,
    ConfirmText,
    Directive,
    FileText,
    ImageText,
    Job,
    Tool,
)

if TYPE_CHECKING:
    from .registry import Registry


module_ui_language = ContextVar("module_ui_language", default="ru")


@contextmanager
def module_language(language):
    token = module_ui_language.set(language)
    try:
        yield
    finally:
        module_ui_language.reset(token)


class ModuleAPI:
    """Всё, что доступно модулю. Ничего сверх этого модуль не получает."""

    def __init__(self, manifest: Manifest, registry: "Registry"):
        self.manifest = manifest
        self._reg = registry
        self._active = True
        self._gate = threading.RLock()
        self._preparing = False
        self._calls = 0
        self._slots = []
        self._named = {"providers": {}, "offer_labels": {}}
        self._previous = {"providers": {}, "offer_labels": {}}
        self.data_dir = registry.data_dir / "modules" / manifest.id
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._core = CoreFacade(manifest, registry.data_dir, registry.on_error) if manifest.tier == "system" else None

    @property
    def ui_language(self) -> str:
        """Display language of the owner request currently being processed."""
        return module_ui_language.get()

    def _require_running(self):
        if not self._active or self._preparing:
            raise RuntimeError("module_disabled")

    def _guard(self, fn):
        if not self._active:
            raise RuntimeError("module_disabled")
        if self.manifest.tier != "installed":
            return fn

        @wraps(fn)
        def dispatch(*args, **kwargs):
            with self._gate:
                if not self._active:
                    raise RuntimeError("module_disabled")
                self._calls += 1
            try:
                return fn(*args, **kwargs)
            finally:
                with self._gate:
                    self._calls -= 1
        return dispatch

    def busy(self):
        with self._gate:
            return self._calls > 0 or any(slot.running for slot in self._slots)

    def retire(self):
        with self._gate:
            self._active = False
        for slot in self._slots:
            slot.close()

    def messenger(self, factory: Callable):
        """Подключить транспорт владельца. ID канала совпадает с ID системного модуля."""
        if self.manifest.tier != "system" or "messenger" not in self.manifest.core_permissions:
            raise PermissionError("Канал владельца требует системный модуль с правом messenger")
        self._reg.messengers[self.manifest.id] = factory

    def _scoped_path(self, name: str) -> Path:
        root = self.data_dir.resolve()
        target = (self.data_dir / name).resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError(f"путь «{name}» выходит за пределы папки модуля")
        return target

    def store(self, name: str, default=None) -> JsonStore:
        """Атомарное JSON-хранилище внутри data/modules/<id>/ (путь не может выйти за data_dir)."""
        return JsonStore(self._scoped_path(name), {} if default is None else default)

    def item_store(self, name: str) -> JsonStore:
        """Хранилище списка записей {next, items} внутри data/modules/<id>/."""
        return _item_store(self._scoped_path(name))

    def mask_secrets(self, text: str) -> str:
        """Скрыть шаблоны токенов и известные секреты экземпляра в строке."""
        out = _SECRET_RE.sub("[скрыто]", str(text))
        secrets_map = getattr(self._reg.gateway, "_secrets", None)
        if isinstance(secrets_map, dict):
            for val in secrets_map.values():
                if isinstance(val, str) and len(val) >= 6 and val in out:
                    out = out.replace(val, "[скрыто]")
        return out

    def log(self, event: str, **fields) -> None:
        """Записать строку события модуля в data/logs/service.log (секреты маскируются)."""
        parts = [f"[module.{self.manifest.id}] {event}"]
        for k, v in fields.items():
            parts.append(f"{k}={v}")
        line = self.mask_secrets(" ".join(parts))[:500]
        path = self._reg.data_dir / "logs" / "service.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass

    @staticmethod
    def child_env(extra: dict | None = None, *, python: bool = True, bytecode: bool = False,
                  keep_prefixes: tuple[str, ...] = ()) -> dict:
        """Очищенное окружение дочернего процесса без секретов."""
        return _child_env(extra=extra, python=python, bytecode=bytecode, keep_prefixes=keep_prefixes)

    def run_process(self, cmd: list, cwd: Path | str | None = None, **kw):
        """Запуск дочернего процесса с чистым окружением, таймаутом и отменой."""
        self._require_running()
        return _run_process(cmd, self.data_dir if cwd is None else cwd, **kw)

    decode_output = staticmethod(procout.decode)
    output_tail = staticmethod(procout.tail)

    def _require_builtin(self, *ids):
        m = self.manifest
        release_fork = (m.origin == "custom" and m.forked_from.get("origin") == "release"
                        and m.forked_from.get("id") == m.id)
        if m.id not in ids or not (m.origin == "release" or release_fork):
            raise PermissionError("Операция недоступна этому модулю")

    def review_input(self, name):
        """Прочитать только фиксированные источники обзора, указанные в манифесте модуля."""
        self._require_builtin("value", "selfreview")
        sources = {"history": "state/history.jsonl", "feedback": "personality/feedback.md",
                   "proposals": "state/proposals.json", "failures": "state/failures.jsonl",
                   "errors": "logs/errors.log"}
        if name not in sources or (self.manifest.id == "value" and name != "history"):
            raise PermissionError("Источник недоступен этому модулю")
        try:
            return (self._reg.data_dir / sources[name]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def spending_since(self, since):
        self._require_builtin("value")
        return spend_breakdown(self._reg.data_dir, since)

    def silero_command(self):
        self._require_builtin("cosyvoice")
        return Config.load(self._reg.data_dir.parent).get("tts.silero_command")

    def folder_copy_targets(self):
        self._require_builtin("folders")
        return {"nanobrain": self._reg.data_dir / "nanobrain"}

    @property
    def core(self) -> CoreFacade:
        """Read-only фасад ядра: доступен только системным модулям (tier = 'system')."""
        if self._core is None:
            raise PermissionError(
                f"api.core доступен только системным модулям (у «{self.manifest.id}» tier={self.manifest.tier})"
            )
        return self._core

    def command(self, name: str, help: str):
        def deco(fn):
            self._reg.add_command(Command(name, help, self._guard(fn), self.manifest.id))
            return fn
        return deco

    def tool(self, name: str, help: str, *, read_only: bool = False):
        """Инструмент для модели: fn(аргументы) → текст результата. Только чтение и без побочных
        эффектов — действия с последствиями идут через submit() и права владельца.
        read_only=True допускает ссылки на повтор результата. Включай для полного чтения,
        которое не возвращает обрезанные данные или произвольную текстовую диагностику."""
        def deco(fn):
            if not ID_RE.match(name):
                raise ManifestError(f"имя инструмента «{name}»: [a-z][a-z0-9_]")
            if name in self._reg.tools:
                raise ManifestError(f"инструмент {name} уже есть у модуля {self._reg.tools[name].module_id}")
            self._reg.tools[name] = Tool(name, help, self._guard(fn), self.manifest.id, read_only=read_only)
            return fn
        return deco

    def every(self, seconds: int, name: str = ""):
        def deco(fn):
            self._reg.jobs.append(Job(name or fn.__name__, max(30, int(seconds)), self._guard(fn), self.manifest.id))
            return fn
        return deco

    @property
    def initiative_mode(self) -> str:
        return self._reg.routine_style().get("initiative_mode", "")

    def routine_now(self) -> dt.datetime:
        return owner_time(self.now(), self._reg.routine_style())

    def suggestions_allowed(self) -> bool:
        """Only for spontaneous recommendations; requested jobs and reminders run normally."""
        mode = self.initiative_mode
        return not mode or (mode != "quiet" and not self.is_quiet(now=self.routine_now()))

    def now(self) -> dt.datetime:
        """Текущее локальное время через часы реестра (можно подменять в тестах)."""
        return self._reg.now()

    def daily(self, hour: int, name: str = "", *, minute: int = 0, every_s: int = 1800, state_file: str = ""):
        """Задача раз в календарный день не раньше hour:minute. Если fn(now) вернёт False — день не гасится."""
        def deco(fn):
            jname = name or fn.__name__
            store = self.store(state_file or f"{jname}_schedule.json", {})

            def tick():
                now = self.now()
                if (now.hour, now.minute) < (hour, minute):
                    return
                today = now.date().isoformat()
                st = store.load()
                if isinstance(st, dict) and st.get("date") == today:
                    return
                res = fn(now)
                if res is False:
                    return
                payload = {"date": today, **(res if isinstance(res, dict) else {})}
                store.save(payload)

            self._reg.jobs.append(Job(jname, max(30, int(every_s)), self._guard(tick), self.manifest.id))
            return fn
        return deco

    def weekly(self, weekday: int, hour: int = 0, name: str = "", *, minute: int = 0,
               every_s: int = 3600, state_file: str = ""):
        """Задача раз в ISO-неделю в день weekday (0=Пн..6=Вс) не раньше hour:minute. Возврат False не гасит неделю."""
        def deco(fn):
            jname = name or fn.__name__
            store = self.store(state_file or f"{jname}_schedule.json", {})

            def tick():
                now = self.now()
                if now.weekday() != weekday or (now.hour, now.minute) < (hour, minute):
                    return
                iso = now.isocalendar()
                week = f"{iso.year}-W{iso.week:02d}"
                st = store.load()
                if isinstance(st, dict) and st.get("week") == week:
                    return
                res = fn(now)
                if res is False:
                    return
                payload = {"week": week, "date": now.date().isoformat(), **(res if isinstance(res, dict) else {})}
                store.save(payload)

            self._reg.jobs.append(Job(jname, max(30, int(every_s)), self._guard(tick), self.manifest.id))
            return fn
        return deco

    def background(self, name: str = "") -> BackgroundSlot:
        """Слот одиночной фоновой задачи с защитой от двойного запуска и флагом отмены."""
        slot = BackgroundSlot(f"{self.manifest.id}-{name}" if name else self.manifest.id)
        with self._gate:
            if not self._active:
                raise RuntimeError("module_disabled")
            self._slots.append(slot)
        return slot

    def submit(self, name: str, level: Level, description: str, run: Callable[[], str],
               external: bool = False, terse: bool = False, risk=None, fingerprint: str | None = None) -> Outcome:
        """Единая точка действий с последствиями (диспетчер): частота → права → подтверждение.
        risk — Risk.TRIVIAL/LOW/MEDIUM/HIGH (по умолчанию MEDIUM, внешнее всегда HIGH);
        fingerprint — что именно разрешается (по умолчанию отпечаток описания)."""
        if not self._active or self._preparing:
            return Outcome("failed", "module_disabled")
        return self._reg.permissions.submit(
            Action(f"{self.manifest.id}.{name}", level, description, self._guard(run), external, terse=terse,
                   risk=risk, fingerprint=fingerprint))

    def http(self, method: str, url: str, **kw):
        self._require_running()
        return self._reg.gateway.request(f"module.{self.manifest.id}", method, url, **kw)

    def context(self, fn: Callable[[str], str | None]):
        """Поставщик контекста для диалога: fn(вопрос) → короткий текст или None, если не по теме."""
        self._reg.contexts.append((self.manifest.id, self._guard(fn)))
        return fn

    def card(self, text: str, name: str, svg: str) -> CardText:
        """Ответ команды: текст + карточка (SVG, имя вида weather.svg). Ядро отрисует её в PNG и пришлёт картинкой."""
        return CardText(text, name, svg)

    def buttons(self, text: str, buttons: list) -> ButtonText:
        """Ответ команды: текст + кнопки [(команда, подпись)]."""
        return ButtonText(text, buttons)

    def confirm(self, text: str, outcome: Outcome, yes_label: str) -> str:
        """Вопрос с кнопкой для отложенного действия; уже выполненное действие возвращает свой результат."""
        if outcome.pending_id is None:
            return outcome.text
        return ConfirmText(text, outcome.pending_id, yes_label)

    def offer_label(self, command: str, fn: Callable[[str], str | None]):
        """Подпись кнопки для @offer /<command> <аргументы> от модели: fn(аргументы) → подпись или None."""
        fn = self._guard(fn)
        self._previous["offer_labels"].setdefault(command, self._reg.offer_labels.get(command))
        self._named["offer_labels"][command] = fn
        self._reg.offer_labels[command] = fn

    def directive(self, name: str, pattern: re.Pattern | str, prompt: str = "", *,
                  reminder: str = "", card_only: bool = False, no_card_log: bool = False, with_request: bool = False):
        """Директива модели (@имя ...), обрабатываемая модулем. Регулярка должна иметь 1 группу захвата аргументов."""
        def deco(fn):
            if not ID_RE.match(name):
                raise ManifestError(f"имя директивы «{name}»: [a-z][a-z0-9_]")
            if name in self._reg.directives:
                raise ManifestError(f"директива @{name} уже есть у модуля {self._reg.directives[name].module_id}")
            pat = re.compile(pattern, re.MULTILINE) if isinstance(pattern, str) else pattern
            self._reg.directives[name] = Directive(
                name, pat, self._guard(fn), self.manifest.id, prompt=prompt.strip(),
                reminder=reminder.strip(), card_only=card_only, no_card_log=no_card_log, with_request=with_request)
            return fn
        return deco

    def run_command(self, name: str, args: str):
        """Выполнить команду через реестр (None, если команды нет)."""
        if not self._active or self._preparing or name not in self._reg.commands:
            return None
        return self._reg.run_command(name, args)

    def file(self, text: str, name: str, data: bytes) -> FileText:
        """Ответ команды: один файл-документ, текст (короткий) — подпись к нему, одним сообщением."""
        return FileText(text, name, data)

    def on_owner(self, fn: Callable[[str], None]):
        """Хук: владелец написал (текст сообщения или команды). Только наблюдение; сбой хука в журнал ошибок."""
        self._reg.owner_hooks.append((self.manifest.id, self._guard(fn)))
        return fn

    def on_reaction(self, fn: Callable[[str, str], None]):
        """Хук: владелец поставил реакцию (emoji, message_text). Только наблюдение; сбой хука в журнал ошибок."""
        self._reg.reaction_hooks.append((self.manifest.id, self._guard(fn)))
        return fn

    @property
    def nanobrain_source(self) -> str:
        return self._reg.nanobrain_source

    def log_error(self, where: str, exc):
        if self._reg.on_error is not None:
            self._reg.on_error(where, exc)

    def images(self, text: str, images: list) -> ImageText:
        """Ответ команды: текст + готовые картинки [(имя.jpg|png, байты)], уходят фото."""
        return ImageText(text, images)

    def emit(self, kind: str, text: str, key: str = ""):
        """Событие для подписок (из любого потока): встаёт в очередь, раздаёт основной цикл (`Registry.dispatch_events`).
        key — признак «то же событие» (повторы с тем же key подписки не показывают)."""
        if self._active:
            self._reg.emit(kind, text, key, self.manifest.id)

    def on_event(self, fn: Callable[[list], None]):
        """Обработчик пачки событий [(kind, text, key, источник)] — зовёт основной цикл, не чаще раза за проход."""
        self._reg.event_handlers.append((self.manifest.id, self._guard(fn)))
        return fn

    def on(self, topic: str):
        """Подписка на конкретный топик шины событий (или '*' для всех): fn(event_dict)."""
        topic = str(topic).strip()
        if not topic:
            raise ManifestError("пустое имя топика подписки")

        def deco(fn: Callable[[dict], None]):
            self._reg.topic_handlers.setdefault(topic, []).append((self.manifest.id, self._guard(fn)))
            return fn
        return deco

    def has_subscribers(self, topic: str) -> bool:
        """Есть ли живые подписчики на топик (через @api.on(topic) или @api.on('*'))."""
        return bool(self._reg.topic_handlers.get(topic) or self._reg.topic_handlers.get("*"))

    def expose(self, name: str, fn: Callable):
        """Опубликовать именованный сервис модуля для вызова другими модулями через api.call()."""
        if not name or not isinstance(name, str):
            raise ManifestError("пустое имя сервиса")
        prev = self._reg.services.get(name)
        if prev is not None and prev[0] != self.manifest.id:
            raise ManifestError(f"сервис «{name}» уже занят модулем {prev[0]}")
        self._reg.services[name] = (self.manifest.id, self._guard(fn))
        return fn

    def call(self, service_name: str, /, *args, default=None, **kwargs):
        """Вызвать именованный сервис другого модуля. Нет сервиса или сбой → default (мягкая деградация)."""
        if not self._active or self._preparing:
            return default
        entry = self._reg.services.get(service_name)
        if entry is None:
            return default
        _owner, fn = entry
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            self._reg.note_failure("service", service_name, self.manifest.id, f"{type(e).__name__}: {e}")
            return default

    def has_service(self, name: str) -> bool:
        return name in self._reg.services

    def signal(self, category: str, text: str, *, key: str = "", weight: float | None = None,
               ttl_h: float | None = None, urgent: bool = False) -> bool:
        """Отправить сигнал в шину инициативы ('initiative.signal').

        Если модуль инициативы выключен (нет подписчиков), сигнал мягко игнорируется и возвращается False.
        """
        if not self._active or not self.has_subscribers(SIGNAL_TOPIC):
            return False
        cat = str(category or "").strip().lower() or "news"
        txt = str(text or "").strip()
        if not txt:
            return False
        sig_key = str(key or "").strip() or f"{cat}:{self.manifest.id}:{abs(hash(txt)) & 0xFFFFFFFF:x}"
        payload = {
            "cat": cat,
            "text": txt,
            "key": sig_key,
            "source": self.manifest.id,
            "weight": float(weight) if weight is not None else None,
            "ttl_h": float(ttl_h) if ttl_h is not None else None,
            "urgent": bool(urgent),
        }
        self._reg.emit(SIGNAL_TOPIC, payload, sig_key, self.manifest.id)
        return True

    def provide(self, name: str, fn: Callable[[], object]):
        """Отдать другим модулям данные только для чтения: fn() → список/словарь (без побочных эффектов)."""
        fn = self._guard(fn)
        self._previous["providers"].setdefault(name, self._reg.providers.get(name))
        self._named["providers"][name] = fn
        self._reg.providers[name] = fn

    def provided(self, name: str):
        """Данные, которые отдал другой модуль через provide(); нет поставщика или он упал — None."""
        fn = self._reg.providers.get(name)
        if fn is None:
            return None
        try:
            return fn()
        except Exception as e:  # Provider failed: consumer runs without data, and the failure is logged to failures.jsonl
            self._reg.note_failure("provider", name, self.manifest.id, f"{type(e).__name__}: {e}")
            return None

    def provided_all(self, prefix: str) -> dict:
        """Все поставщики с именем на prefix: {имя: данные}. Упавшие пропускаются (сбой — в failures.jsonl)."""
        out = {}
        for name in sorted(self._reg.providers):
            if name.startswith(prefix):
                val = self.provided(name)
                if val is not None:
                    out[name] = val
        return out

    def reflect(self, digest: str, fallback: str = "", *, include_seeds: bool | None = None) -> bool:
        """Обход: отдать ассистенту наблюдения (digest), он сам решит, писать ли владельцу, и напишет в своём
        характере (с инструментами и директивами). fallback — готовый текст: если он задан, сообщение уйдёт
        в любом случае (модель недоступна или ответила «НЕТ» — уйдёт fallback). Возвращает, принят ли обход."""
        if not self._active or self._preparing or self._reg.reflect is None:
            if fallback:
                self.notify(fallback)
            return bool(fallback)
        with message_source(self._reg.module_source(self.manifest)):
            if include_seeds is not None:
                try:
                    return self._reg.reflect(self.manifest.name, digest, fallback, include_seeds=include_seeds)
                except TypeError:
                    pass
            return self._reg.reflect(self.manifest.name, digest, fallback)

    def bulletin(self, text: str) -> BulletinText:
        return BulletinText(text)

    def notify(self, text: str, urgent: bool = False):
        if not self._active or self._preparing:
            return
        with message_source(self._reg.module_source(self.manifest)):
            body = text if isinstance(text, BulletinText) else f"[{self.manifest.name}] {text}"
            self._reg.notify(body, urgent)

    def report(self, text: str, name: str, svg: str, buttons: list | None = None):
        """Итог фоновой работы одним сообщением: карточка (SVG) + короткая подпись [+ кнопки (команда, подпись)].
        Без подключённой доставки уходит обычным уведомлением (текст)."""
        if not self._active or self._preparing:
            return
        if self._reg.report is None:
            self.notify(text, True)
            return
        with message_source(self._reg.module_source(self.manifest)):
            self._reg.report(text, name, svg, buttons or [])

    def propose(self, title: str, text: str) -> dict | None:
        """Предложение в бэклог (/proposals) без запуска разработки. Владелец решает сам: /improve N или /drop N."""
        if not self._active or self._preparing or self._reg.propose is None:
            return None
        return self._reg.propose(title, text, self.manifest.id)

    def ask(self, system: str, prompt: str) -> str:
        """Вопрос модели (тот же провайдер, что в диалоге; вызов попадает в model.jsonl). Без подключённой модели — ошибка.
        Секреты и личные данные вычищает вызывающий модуль: сюда приходит ровно то, что уйдёт провайдеру."""
        self._require_running()
        if self._reg.ask is None:
            raise RuntimeError("модель не подключена")
        return self._reg.ask(self.manifest.id, system, prompt)

    def code_agent_name(self) -> str:
        """Читаемое имя активного кодового агента (роль code) для описаний и подтверждений."""
        if self._reg.code_agent_label is None:
            return "кодового агента"
        try:
            return str(self._reg.code_agent_label() or "кодового агента")
        except Exception:
            return "кодового агента"

    def run_code_agent(
        self,
        work_dir: Path,
        prompt: str,
        *,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
        via: str | None = None,
    ) -> dict | None:
        """Запустить кодового агента роли `code` (через CodeRouter с fallback) строго на копии внутри data_dir модуля."""
        if not Path(work_dir).resolve().is_relative_to(self.data_dir.resolve()):
            raise RunnerUnavailable("кодовый агент запускается только на копии внутри папки модуля")
        self._require_running()
        if self._reg.code_agent is None:
            return None
        return self._reg.code_agent(
            Path(work_dir),
            prompt,
            allowed_tools=tuple(allowed_tools),
            timeout_s=int(timeout_s),
            budget_usd=float(budget_usd),
            via=via,
        )

    @property
    def isolated_tests_required(self) -> bool:
        return self._reg.project_tests.required

    def run_isolated_tests(self, command: list, source: Path, timeout: float) -> tuple[int | None, str]:
        if not source.resolve().is_relative_to(self.data_dir.resolve()):
            raise RunnerUnavailable("для тестов нужна копия проекта в папке модуля")
        return self._reg.project_tests.run(command, source, timeout)

    @property
    def memory(self):
        return self._reg.memory

    @property
    def work_root(self) -> Path | None:
        return self._reg.work_root

    @property
    def timezone(self) -> str:
        return self._reg.timezone

    @property
    def quiet_hours(self) -> str:
        """Системные тихие часы экземпляра ('ЧЧ:ММ-ЧЧ:ММ', по умолчанию '01:00-10:00')."""
        return self._reg.quiet_hours()

    def effective_quiet_hours(self, override: str = "") -> tuple[str, bool]:
        """Итоговые тихие часы для модуля: локальное переопределение или системные.

        Возвращает (значение, is_overridden). Пустой override — наследуются системные;
        'off' или '00:00-00:00' — явно отключены для этого модуля.
        """
        raw = str(override or "").strip()
        if not raw:
            return self.quiet_hours, False
        if raw.lower() in ("off", "выкл", "нет", "none", "00:00-00:00"):
            return "00:00-00:00", True
        try:
            _parse_quiet_hours(raw)
        except ValueError:
            return self.quiet_hours, False
        return raw, True

    def is_quiet(self, override: str = "", now: dt.datetime | None = None) -> bool:
        """Находятся ли сейчас тихие часы (с учётом локального переопределения модуля)."""
        rng, _ = self.effective_quiet_hours(override)
        if not rng or rng == "00:00-00:00":
            return False
        t = now or self.now()
        try:
            return _in_quiet_hours(rng, t.hour * 60 + t.minute)
        except ValueError:
            return False
