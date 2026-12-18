"""Сборка экземпляра и основной цикл."""
from __future__ import annotations

import contextlib
import copy
import json
import os
import queue
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from uuid import uuid4

from . import HEALTH_PROTOCOL, __version__, public_data
from .media import attachments as att
from .selfdev.agents import Agents
from .assistant import Assistant, Reply
from .llm.coderunner import CodeRouter
from .config import Config
from .channels.contacts import Contacts
from .channels.messenger import MessengerContext
from .channels.telegram import connect as connect_telegram
from .channels.discord import Discord
from .channels.delivery import decode_report, encode_report
from .gateway import Gateway, GatewayError, load_secrets
from .channels.guests import Guests
from .selfdev.improve import Improver, Proposals, ServiceRecordText
from .selfdev.workspace import ProjectManager
from .memory import Memory
from .llm.models import ModelRegistry
from .modsystem.registry import initialize_custom_modules
from .modsystem.migrate import migrate_deployed_plugins
from .modsystem import Registry, Tool
from .runtime.notifier import BulletinText, Notifier, current_message_source, message_source
from .runtime.jsonstore import JsonStore
from .runtime.pause import ALLOWED_JOBS
from .permissions import Permissions
from .personality import Personality
from .llm.providers import Completion, make_provider
from .runtime.restart import Restarter
from .runtime.selfview import SelfView
from .media.sentfiles import SentFiles

RELEASE_DIR = Path(__file__).resolve().parent.parent  # Release root: personality/, modules/
BUILTIN_MESSENGERS = {"telegram": connect_telegram, "discord": Discord}
PROVIDER_CHECK_TIMEOUT_S = 45
PROVIDER_CHECK_REPLY = "APOGEUS_READY"


class App:
    def __init__(self, home: str | Path, provider=None, send=None, *, provider_kind=None):
        self.cfg = Config.load(home)
        if provider_kind is not None:
            settings = self.cfg.data["provider"]
            self.cfg.data["provider"] = {**settings, "kind": provider_kind}
        d = self.cfg.data_dir
        self.error_log = d / "logs" / "errors.log"
        migrate_deployed_plugins(self.cfg.home, RELEASE_DIR)
        initialize_custom_modules(self.cfg.home, RELEASE_DIR / "modules")
        secrets = load_secrets(self.cfg.secrets_dir)
        self.gateway = Gateway(secrets, self.cfg.get("gateway.allow", {}),
                               d / "logs" / "gateway.jsonl", log_max_bytes=self.cfg.get("gateway.log_max_bytes", 5242880),
                               secret_allow=self.cfg.get("gateway.secret_allow", {}))
        self._delivery_store = None
        assistant_name = self.cfg.get("contacts.assistant_name")
        self.personality = Personality(RELEASE_DIR / "personality", d, assistant_name)
        assistant_name = self.personality.style().get("assistant_name") or assistant_name
        self.personality.assistant_name = assistant_name
        self.memory = Memory(d)
        self.permissions = Permissions(d)
        self.notifier = Notifier(d, self.personality.style, send)
        self.registry = Registry(RELEASE_DIR / "modules", d, self.permissions, self.gateway, self.memory,
                                 lambda text, urgent=False: self.notifier.notify(text, urgent),
                                 plugins_dir=self.cfg.home / "plugins",
                                 custom_dir=self.cfg.home / "modules")
        self.registry.work_root = self.cfg.work_root
        self.registry.timezone = str(self.cfg.get("instance.timezone") or "").strip()
        self.registry.quiet_hours_fn = lambda: str(self.personality.style().get("quiet_hours", "01:00-10:00"))
        self.registry.routine_style = self.personality.style
        self.registry.nanobrain_source = str(self.cfg.get("nanobrain.source") or "apogeus")
        self.registry.on_error = self.log_error
        self.models = ModelRegistry.from_config(self.cfg, self.gateway, primary_provider=provider)
        self.provider = provider or self.models.primary_provider("dialog")
        self.proposals = Proposals(d)
        self.registry.propose = lambda title, text, module_id: self.proposals.add(title, text, module_id)
        self.assistant = Assistant(d, self.personality, self.memory, self.permissions, self.registry,
                                   self.provider, instance=self.cfg.get("instance.name"),
                                   proposals=self.proposals, changelog=RELEASE_DIR / "CHANGELOG.md",
                                   nanobrain_source=self.cfg.get("nanobrain.source") or "apogeus",
                                   models=self.models)
        self.improver = Improver(self.cfg, self.proposals,
                                 notify=self._improver_note,
                                 event=self.assistant.record_event,
                                 code_router=CodeRouter(self.models, self.cfg))
        self.registry.project_tests = self.improver.project_tests
        self.registry.code_agent = self._module_code_agent
        self.registry.code_agent_label = self._module_code_agent_label
        self.assistant.improver = self.improver
        self.restarter = Restarter(self.cfg.home, d, "v" + __version__, on_error=self.log_error)
        self.restarter.busy = lambda: [f"разработка №{p['id']}" if p["status"] == "building" else f"выкатка №{p['id']}"
                                       for p in self.proposals.all() if p.get("status") in ("building", "shipping")]
        self.assistant.restarter = self.restarter
        self.speaker = None  # tts.Speaker if [tts] is configured
        self.outbox = queue.Queue() # Background worker results (agents) with files — delivered by the main loop
        self.agents = Agents(self.cfg, RELEASE_DIR, deliver=self._agent_result, event=self.assistant.record_event,
                             models=self.models)
        self.assistant.cfg = self.cfg
        self.assistant.gateway = self.gateway
        self.assistant.reload_models = self.reload_models
        try:
            self.agents.seed()
        except OSError as e:
            self.log_error("agents.seed", e)
        self.agents.on_error = self.log_error
        self.improver.on_error = self.log_error
        import threading as _th
        self._triage_lock = _th.Lock()
        self.improver.on_failure = self.agents.on_failure = self._on_failure
        self.assistant.agents = self.agents
        self.contacts = Contacts(d, self.permissions, self.cfg.get("contacts.owner_name", "владельца"),
                                 assistant_name)
        self.contacts.on_error = self.log_error
        self.assistant.contacts = self.contacts
        self.guests = Guests(d, self.permissions, self.cfg.get("contacts.owner_name", "владельца"),
                             assistant_name)
        self.guests.contacts, self.guests.provider = self.contacts, self.provider
        self.guests.registry, self.guests.improver = self.registry, self.improver
        self.guests.complete_model = self.assistant.complete_model
        try:  # Release personality only: home overlays (owner feedback) must not leak to guests
            self.guests.core_prompt = (RELEASE_DIR / "personality" / "core.md").read_text(encoding="utf-8").strip()
        except OSError as e:
            self.log_error("guests.core_prompt", e)
        self.contacts.on_forget = self.guests.forget
        self.assistant.guests = self.guests
        self.registry.report = self._module_report
        self.registry.reflect = self._module_reflect
        self._reflecting = False
        self._followups_checked = 0.0
        self.registry.ask = self._module_ask
        # Save documents sent to the owner on disk so the model can reread its own output
        self.sent_files = SentFiles(d, self.permissions)
        self.registry.tools["sent_files"] = Tool(
            "sent_files", "список файлов: отправленных тобой владельцу и присланных им в чат (сохраняются): sent_files [часть имени]",
            self.sent_files.list_text, "core")
        self.registry.tools["sent_read"] = Tool(
            "sent_read", "прочитать текстовый файл или PDF из списка (твой — текст исходного HTML, или присланный владельцем); для голосового владельца — длительность и путь к оригиналу аудио: sent_read report.md [с 5500]",
            self.sent_files.read_text, "core")
        self.registry.tools["pdf_read"] = Tool(
            "pdf_read", "прочитать страницу сохранённого PDF с номером источника: pdf_read имя.pdf [| страница [| смещение]]",
            self.sent_files.pdf, "core")
        self.registry.tools["pdf_find"] = Tool(
            "pdf_find", "найти фразу в PDF и получить страницы и выдержки: pdf_find имя.pdf | фраза [| первая страница]",
            lambda args: self.sent_files.pdf(args, search=True), "core")
        # Core self-observation: conversation history, logs, backlog, models/agents, quick web search — read-only
        self.selfview = SelfView(d, self.proposals, self.agents, assistant_name=assistant_name,
                                 models=self.models, gateway=self.gateway, cfg=self.cfg)
        if callable(getattr(self.provider, "web", None)):
            self.selfview.web_fn = self._web_answer
        for tname, thelp, tfn in (
            ("tool_search", "найти инструмент по имени или теме, получить его сигнатуру; * — список доступных имён",
             self.assistant.search_tools),
            ("skill_search", "найти скилл агента по имени или назначению; * — каталог ID пакетов",
             self.assistant.search_skills),
            ("history_find", "поиск по всей переписке: найти слова в истории разговора — history_find отчёт [10.11]",
             self.selfview.history_find),
            ("history_at", "что было в разговоре в этот день / около времени: history_at 10.11 [18:00]",
             self.selfview.history_at),
            ("logs", "хвост своего журнала: logs errors|deploy|supervisor|service|reminders|workcopy|reflect|initiative|agents [фильтр]",
             self.selfview.logs),
            ("backlog", "доработки: backlog — открытые, backlog 58 — задание, статус и итог одной",
             self.selfview.backlog),
            ("failures", "сбои разработчиков за 30 дней по типам (агенты и доработки): failures — что чинить в обвязке",
             self.selfview.failures),
            ("models", "подключённые модели, роли и привязка агентов: models — текущее; models catalog — все доступные на машине провайдеры и модели",
             self.selfview.models_info),
            ("web", "быстрая справка из интернета со ссылками (10–60 с): web <запрос>. Для фактов, которые "
                    "устаревают: цены, законы, сервисы, версии. Большое исследование — researcher",
             self.selfview.web),
            ("public_data", public_data.HELP,
             lambda args: public_data.request(args, self.gateway, self.permissions)),
        ):
            if tname == "web" and self.selfview.web_fn is None:
                continue
            self.registry.tools[tname] = Tool(tname, thelp, tfn, "core", read_only=(tname == "failures"))
        # Carry the old daily marker and opt-out across the scheduler change.
        schedule = JsonStore(d / "modules/calendar/briefing_schedule.json", {})
        if not schedule.load():
            enabled = self.cfg.get("modules.enabled") or ()
            disabled = self.cfg.get("modules.disabled") or ()
            old = JsonStore(d / "modules/briefing/sent.json", {}).load()
            schedule.save({
                "enabled": "briefing" not in disabled and (not enabled or "briefing" in enabled),
                "start": self.registry.now().date().isoformat(),
                "last_date": old.get("date") if isinstance(old, dict) else None,
            })
        if "notes" in (self.cfg.get("modules.disabled") or ()) or (
                self.cfg.get("modules.enabled") and "notes" not in self.cfg.get("modules.enabled")):
            config_store = JsonStore(d / "modules/notes/config.json", {})
            note_config = config_store.load()
            if isinstance(note_config, dict) and "ai_write" not in note_config:
                config_store.save({**note_config, "ai_write": False})
        self.registry.load_all(reserved=Assistant.RESERVED,
                               enabled=self.cfg.get("modules.enabled"),
                               disabled=self.cfg.get("modules.disabled"),
                               active_channels={key for key, section in self.cfg.data.items()
                                                if isinstance(section, dict) and section.get("enabled") is True})
        self.messengers = {**self.registry.messengers, **BUILTIN_MESSENGERS}
        self.messenger_id = self.configured_messenger()
        # Project management module (#116): stable IDs, threads, machines, write-lock, handoff
        self.workspace = ProjectManager(
            d / "workspace",
            permissions=self.permissions,
            models=self.models,
            code_router=self.improver.code_router,
            home=self.cfg.home,
            project_root=self.cfg.work_root / "projects",
            server_device_id=self.cfg.get("workspace.server_device_id", ""),
            notify=lambda text: self.notifier.notify(text, urgent=True),
            on_error=self.log_error,
            known_projects_fn=self.registry.providers.get("projects"),
        )
        self.registry.providers["workspace.projects"] = self.workspace.list_projects
        self.registry.providers.setdefault("projects", self.workspace.server_project_folders)
        self.assistant.workspace = self.workspace
        for tname, thelp, tfn in (
            ("pm_lookup", "найти папку проекта по привязке к машине: pm_lookup <проект> | <имя машины>; при совпадении имён владелец выберет устройство",
             self.assistant.project_lookup),
            ("pm_projects", "сводка управляемых проектов, машин, активных чатов и занятых папок (№116)",
             lambda _a="": self.workspace.format_overview()),
            ("pm_resume", "«где мы остановились?» по проекту: pm_resume [проект] — самый свежий чат, открытые решения, следующий шаг",
             lambda a="": self.workspace.format_resume(a)),
            ("pm_thread", "подробности чата проекта (машина, папка, модель, блокировка, последние ходы): pm_thread <thr_id>",
             lambda a="": self.workspace.format_thread(a)),
        ):
            self.registry.tools[tname] = Tool(tname, thelp, tfn, "core")
        self.health_path = d / "health.json"
        import threading
        self._health_lock = threading.Lock()
        self._health = {"state": "starting", "loop_ts": time.time(), "protocol": HEALTH_PROTOCOL,
                        "launch_id": os.environ.get("APOGEUS_LAUNCH_ID"),
                        "release_sha": os.environ.get("APOGEUS_RELEASE_SHA"), "provider_ready": False}
        launch_id = self._health["launch_id"]
        self._deployment_trial = bool(launch_id and os.environ.get("APOGEUS_DEPLOY_TRIAL") == launch_id)
        self.started_at = time.time()
        self._loop_wake = threading.Event()
        self._note_version()

    def configured_messenger(self):
        enabled_channels = [name for name in self.messengers if self.cfg.get(f"{name}.enabled")]
        if len(enabled_channels) > 1:
            raise ValueError("Включено несколько каналов владельца: " + ", ".join(enabled_channels)
                             + ". Оставьте enabled = true у одного мессенджера.")
        return next(iter(enabled_channels), "")

    def wake_loop(self) -> None:
        """Мгновенно разбудить основной цикл (например, при API-запросе из bridge/)."""
        self._loop_wake.set()

    def pump_urgent(self) -> None:
        """Быстрая обработка срочной очереди (переопределяется в bridge.ChannelApp)."""
        return None

    def reload_models(self):
        """Горячая перезагрузка провайдеров и ролей из конфига без перезапуска сервиса."""
        self.cfg.data = Config.load(self.cfg.home).data
        self.models.reload_from_config(self.cfg, self.gateway)
        self.provider = self.models.primary_provider("dialog")
        self.assistant.provider = self.provider
        self.guests.provider = self.provider
        if callable(getattr(self.provider, "web", None)):
            self.selfview.web_fn = self._web_answer
            if "web" not in self.registry.tools:
                self.registry.tools["web"] = Tool(
                    "web",
                    "быстрая справка из интернета со ссылками (10–60 с): web <запрос>. Для фактов, которые "
                    "устаревают: цены, законы, сервисы, версии. Большое исследование — researcher",
                    self.selfview.web,
                    "core",
                )
        else:
            self.selfview.web_fn = None
            self.registry.tools.pop("web", None)
        return self.models.snapshot()

    def _improver_note(self, text: str, buttons=None, files=None):
        """Отчёт разработки; с превью — через outbox (картинки + текст + кнопки одним сообщением)."""
        record = getattr(text, "record", None)
        if files or (record and self.messenger_id):
            shots = [att.Attachment(n, d, "card") for n, d in files or []]
            reply = Reply(str(text), shots, buttons or [])
            reply.record = record
            self._queue_report(reply)
        else:
            self.notifier.notify(text, urgent=True, buttons=buttons)

    def _on_failure(self, key: str, facts: str, fallback: str, retry: str | None) -> bool:
        """Сбой разработки/агента: ход модели в фоне (читает backlog и логи, выносит вердикт), владельцу —
        одно сообщение через outbox. Тот же сбой (key) второй раз молчит. True — сообщение берём на себя."""
        path = self.cfg.data_dir / "state" / "failure_triage.json"
        store = self._delivery_store
        report_id = None
        record = None
        if key.startswith("dev:"):
            proposal = self.proposals.get(int(key.split(":")[1]))
            if proposal:
                record = ServiceRecordText.metadata(proposal)
        with self._triage_lock:
            try:
                seen = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                seen = {}
            except (OSError, ValueError) as e:
                self.log_error("failure_triage", f"{path.name}: {type(e).__name__}: {e}")
                seen = {}
            if key in seen:
                return True
            if store is not None:
                reply = Reply(fallback)
                reply.triage = (None, fallback, retry)
                reply.record = record
                report_id = store.save_report(encode_report(reply), event_key=f"triage:{key}", preparing=True)
                if report_id is None:
                    return True
            else:
                seen[key] = round(time.time())
                seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-200:])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(seen), encoding="utf-8")

        def work():
            raw = None
            try:
                raw = self.assistant.triage_raw(facts)
            except Exception as e:  # noqa: BLE001 — model unavailable: fallback text will be sent, failure is still recorded
                self.log_error("failure_triage", e)
            reply = Reply(fallback)
            reply.triage = (raw, fallback, retry)
            reply.record = record
            if store is None:
                self._queue_report(reply)
            else:
                store.finish_preparing_report(report_id, encode_report(reply))
        import threading
        threading.Thread(target=work, daemon=True, name="failure-triage").start()
        return True

    def _module_ask(self, module_id: str, system: str, prompt: str) -> str:
        """Вопрос модели от модуля: роль routine (или основная модель), расход — в model.jsonl."""
        return self.assistant.complete_model(system, prompt, source=f"module.{module_id}", role="routine").text

    def _module_code_agent(
        self,
        work_dir: Path,
        prompt: str,
        *,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
        via: str | None = None,
    ) -> dict:
        """Запуск кодового агента для модуля через единый CodeRouter (роль code, с fallback)."""
        res = self.improver.code_router.run(
            Path(work_dir),
            prompt,
            home=self.cfg.home,
            allowed_tools=allowed_tools,
            timeout_s=timeout_s,
            budget_usd=budget_usd,
            via=via,
        )
        return {
            "text": res.text,
            "cost_usd": res.cost_usd,
            "is_error": res.is_error,
            "subtype": res.subtype,
            "denials": list(res.denials),
            "runner_id": res.runner_id,
            "model": res.model,
            "raw": dict(res.raw),
        }

    def _module_code_agent_label(self) -> str:
        """Читаемое имя основного кодового раннера роли code для текстов подтверждения."""
        router = self.improver.code_router
        try:
            cands = router.select()
        except Exception:
            cands = list(router.available_runners().values())
        if not cands:
            return "кодового агента"
        r = cands[0]
        if r.kind == "claude_code":
            return f"Claude Code ({r.model})" if r.model else "Claude Code"
        return f"{r.id} ({r.model})" if r.model else r.id

    def _web_answer(self, query: str) -> tuple[str, float | None]:
        def search():
            text, cost = self.provider.web(query)
            return Completion(text, self.provider.name, cost_usd=cost)

        answer = self.assistant.model_attempt("web", search)
        return answer.text, answer.cost_usd

    def _note_version(self):
        """Сменилась версия с прошлого запуска — событие в ленту, чтобы модель знала, что её обновили."""
        p = self.cfg.data_dir / "state" / "version.json"
        prev = json.loads(p.read_text(encoding="utf-8")).get("version") if p.exists() else None
        if prev != __version__:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"version": __version__}), encoding="utf-8")
            if prev:
                self.assistant.record_event(f"Обновление {prev} → {__version__} (что нового — в истории версий)")

    def log_error(self, where: str, exc: BaseException | str):
        self.error_log.parent.mkdir(parents=True, exist_ok=True)
        text = exc if isinstance(exc, str) else "".join(traceback.format_exception(exc))
        with self.error_log.open("a", encoding="utf-8") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {where}\n{text}\n")

    def write_health(self, state: str | None = None, loop: bool = False):
        """ts — процесс жив (пишет фоновый поток); loop_ts — основной цикл не завис."""
        with self._health_lock:
            if state:
                self._health["state"] = state
            if loop:
                self._health["loop_ts"] = time.time()
            self._health.update(ts=time.time(), pid=os.getpid(), version=__version__)
            tmp = self.health_path.with_suffix(".tmp")
            # Windows blocks replacing a file while another process (supervisor) reads it: retry instead of
            # crashing the service — a missed heartbeat is safer than a crash (regression from v0.4.3)
            data = json.dumps(self._health)
            last: OSError | None = None
            for attempt in range(8):
                try:
                    tmp.write_text(data, encoding="utf-8")
                    tmp.replace(self.health_path)
                    return
                except PermissionError as e:
                    last = e
                    time.sleep(0.05 * (attempt + 1))
            # Fallback: overwrite directly (non-atomic, but the supervisor tolerates a few passes
            # of unreadable JSON — see UNREADABLE_LIMIT)
            try:
                self.health_path.write_text(data, encoding="utf-8")
                return
            except OSError as e:
                last = e
            # Heartbeat not written: log the reason to errors.log (at most once per 5 min), keep service running
            if time.time() - getattr(self, "_health_fail_logged", 0) > 300:
                self._health_fail_logged = time.time()
                try:
                    self.log_error("health_write", f"{type(last).__name__}: {last}")
                except OSError:
                    pass  # Log unavailable — nowhere left to write

    def _health_thread(self):
        import threading
        def beat():
            while True:
                try:
                    self.write_health()
                except OSError as e:
                    # A missed heartbeat is safer than crashing the loop, but log it (at most once per 10 min)
                    # so the supervisor does not see a hang with no explanation in the logs
                    if time.time() - getattr(self, "_beat_logged", 0) > 600:
                        self._beat_logged = time.time()
                        try:
                            self.log_error("health_beat", f"{type(e).__name__}: {e}")
                        except OSError:
                            pass  # Log unavailable — nowhere left to write
                time.sleep(15)
        threading.Thread(target=beat, daemon=True, name="health").start()

    def tick(self):
        """Работа без участия владельца: плановые задачи, пересмотры, дайджест, итоги выкаток."""
        if self.assistant.pause.paused:  # Paused: run only allowed jobs (e.g. date reminders)
            for err in self.registry.run_due_jobs(only=ALLOWED_JOBS):
                self.log_error("job", err)
            return
        try:
            self.improver.reconcile()
            self.improver.check_effects()
            self.improver.recover_interrupted(self.started_at)
            self.improver.pump()
        except Exception as e:
            self.log_error("reconcile", e)
        try:
            self.wake_deploy_followups()
        except Exception as e:  # noqa: BLE001 — due follow-ups will still trigger on time
            self.log_error("followups", e)
        for err in self.registry.run_due_jobs():
            self.log_error("job", err)
        self.registry.dispatch_events()  # After scheduled jobs: dispatch events produced during this pass in the same pass
        if self.cfg.get("modules.review_reminders", False) is True:
            for report in self.registry.due_reviews():
                self.notifier.notify(report)
        self.notifier.flush()
        self.notifier.release_reflections(lambda payload: self._queue_report(decode_report(payload)))

    def deliver(self, channel, reply):
        if reply.reaction and not (reply.text or reply.files or reply.cards or reply.buttons):
            return
        files = list(reply.files)
        try:
            src = getattr(reply, "source_html", None)
            self.sent_files.save(files, sources={src[0]: src[1]} if src else None)
        except OSError as e:  # Archiving is for model memory: do not fail delivery, but do not fail silently either
            self.log_error("sent_files", e)
        card = next((f for f in files if f.kind == "card"), None)
        record = getattr(reply, "record", None)
        if record and hasattr(channel, "send_record"):
            channel.send_record(record, reply.text, reply.buttons)
        elif getattr(reply, "file_caption", False) and len(files) == 1 and reply.text:  # Single file + caption as one message
            try:
                channel.send_file(files[0].name, files[0].data, reply.text)
                return
            except GatewayError as e:
                self.log_error("send_file", str(e))
                channel.send(f"{reply.text}\n\nНе смог отправить файл: {e}", reply.buttons or None)
                return
        elif card and reply.text:  # Card as one message: text becomes the photo caption
            files.remove(card)
            try:
                channel.send_card(card.name, card.data, reply.text, reply.buttons or None)
            except GatewayError as e:
                self.log_error("send_card", str(e))
                channel.send(reply.text, reply.buttons or None)
        elif getattr(reply, "telegram_reply_to", None) and not reply.buttons and hasattr(channel, "send_reply"):
            channel.send_reply(reply.text or "…", reply.telegram_reply_to)
        else:
            channel.send(reply.text or "…", reply.buttons or None)
        for f in files:
            try:
                (channel.send_photo if f.kind in ("card", "photo") else channel.send_file)(f.name, f.data)
            except GatewayError as e:
                self.log_error("send_file", str(e))
                channel.send(f"Не смог отправить {f.name}: {e}")

    def _agent_result(self, text: str, files: list):
        """Из потока агента: в очередь, отправит основной цикл (клиент мессенджера не потокобезопасен)."""
        out, pdf_src = [], None
        for name, data in files:
            if name.lower().endswith(".pdf"):  # HTML source: PDF will be built after the owner confirms on the first-page preview
                pdf_src = pdf_src or (name, data)
            elif name.lower().endswith(".svg"):
                out += att.render_card(name, data, self.assistant.render)
            elif name.lower().endswith(".png"):
                out.append(att.Attachment(name, data, "card"))
            else:
                out.append(att.Attachment(name, data))
        long = att.long_report(text) if not out and not pdf_src else None  # Do not duplicate an agent's own output file
        if long:
            text = long[0]
            out = [long[1]]
        reply = Reply(text, out, source=current_message_source())
        reply.file_caption = bool(long)  # Summary as caption on the MD attachment in a single message
        reply.pdf_src = pdf_src  # Main loop creates preview and buttons (proposal state is not thread-safe)
        self._queue_report(reply)
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        self.registry.emit("agent_done", f"Агент закончил: {first[:100]}" if first else "Агент закончил работу",
                           f"agent:{time.time_ns()}", "core")

    def _module_report(self, text: str, name: str, svg: str, buttons: list):
        """Итог из фонового потока модуля: карточка + подпись одним сообщением через outbox (шлёт основной цикл)."""
        files = att.render_card(name, svg.encode("utf-8"), self.assistant.render) if svg else []  # Without SVG, send text only
        reply = Reply(text, files, cards=list(getattr(text, "rich_cards", ())), source=current_message_source())
        reply.cmd_buttons = list(buttons)  # Main loop creates command buttons (proposal state is not thread-safe)
        self._queue_report(reply)

    def wake_deploy_followups(self) -> bool:
        """Хвост «после выкатки №N сделать X» поднимается сразу, как №N выкачено, а не в день срока.
        Было: ассистент обещал «запущу, когда выкатка пройдёт», ставил хвост на завтра, и после выкатки
        ничего не происходило — хода модели по событию выкатки не было."""
        now = time.time()
        if now - self._followups_checked < 30:
            return False
        self._followups_checked = now
        ready = []
        for item, nums in self.assistant.followups.waiting_for_deploy():
            done = [n for n in nums if (self.proposals.get(n) or {}).get("status") == "deployed"]
            if done:
                ready.append((item, done))
        if not ready:
            return False
        lines = "\n".join(f"- хвост №{i['id']} (ждал выкатки №{', №'.join(map(str, done))}): {i['text']}"
                           for i, done in ready)
        digest = ("Выкатка, которой ждали хвосты ниже, прошла. Выполни их сейчас сам (@agent, @develop, @offer), "
                  "не откладывая на срок хвоста, скажи одной строкой, что запустил, и закрой (@followup done N).\n"
                  + lines)
        fallback = "Выкатка прошла, ждут хвосты:\n" + lines
        if not self._module_reflect("Хвосты", digest, fallback, include_seeds=False, requested=True):
            return False  # Reflection pass is busy — retry on the next tick
        for item, _ in ready:
            self.assistant.followups.wake(item["id"])
        return True

    def _module_reflect(self, module_name: str, digest: str, fallback: str, *,
                        include_seeds: bool | None = None, requested: bool = False) -> bool:
        """Обход по наблюдениям модуля: модель — в фоне (десятки секунд), разбор ответа и отправка — в основном
        цикле через outbox. Один обход за раз."""
        if not requested and self.personality.style().get("initiative_mode") == "quiet":
            return False
        if self._reflecting:
            return False
        self._reflecting = True
        want_seeds = (not fallback) if include_seeds is None else bool(include_seeds)
        if want_seeds:
            extra = self.registry.call_service("nanobrain.seeds_for_reflect", default="")
            if extra:
                digest += extra
        nb = self.assistant.nanobrain
        started = nb.reflection_started(module_name) if nb is not None else None

        source = current_message_source()

        def work():
            raw = None
            try:
                raw = self.assistant.reflect_raw(digest, must=bool(fallback))
            except Exception as e:  # noqa: BLE001 — reflection must not crash the service; fallback text is sent below
                self.log_error("reflect", e)
            reply = Reply(f"[{module_name}] {fallback}" if fallback else "", source=source)
            reply.requested_followup = requested
            reply.reflect_raw = raw
            reply.nb_reflection = started
            self._queue_report(reply)
            self._reflecting = False
        import threading
        threading.Thread(target=work, daemon=True, name="reflect").start()
        return True

    def _queue_report(self, reply):
        if self._delivery_store is None:
            self.outbox.put(reply)
        else:
            self._delivery_store.save_report(encode_report(reply))

    def drain_outbox(self, channel):
        while True:
            try:
                reply = self.outbox.get_nowait()
            except queue.Empty:
                return
            self._deliver_report(channel, reply)

    def _deliver_report(self, channel, reply):
        recorded = False
        if getattr(reply, "triage", None):
            record = getattr(reply, "record", None)
            reply = self.assistant.finish_triage(*reply.triage, proposal_id=(record or {}).get("id"))
            reply.record = record
        if hasattr(reply, "reflect_raw"):
            if not getattr(reply, "requested_followup", False) and self.notifier.hold_reflection(reply, encode_report):
                return
            fallback = reply.text
            nb = self.assistant.nanobrain
            if nb is not None:
                raw, seed_id = nb.take_seed_mark(reply.reflect_raw or "")
            else:
                raw, seed_id = (reply.reflect_raw or ""), None
            own = self.assistant.finish_initiative(raw, source={**reply.source, "kind": "initiative"}) if raw else None
            started = getattr(reply, "nb_reflection", None)
            if nb is not None:
                nb.reflection_finished(
                    started, spoke=own is not None, fallback=own is None and bool(fallback),
                    sent_text=own.text if own is not None else fallback, seed_id=seed_id)
            if own is not None:
                reply, recorded = own, True  # Already recorded in history along with annotations
            elif not fallback:
                return  # Model chose to stay silent and there is no mandatory text
        if getattr(reply, "cmd_buttons", None):
            reply.buttons = self.assistant._cmd_buttons(reply.cmd_buttons)
        if getattr(reply, "pdf_src", None):
            name, data = reply.pdf_src
            pdf_files, pdf_buttons, problem = self.assistant.pdf_offer(name, data)
            if problem:
                self.log_error("pdf", problem)
                reply.text += f"\n\n({problem})"
            else:
                reply.files = [f for f in reply.files if f.kind != "card"] + pdf_files
                reply.buttons = reply.buttons + pdf_buttons
        if not recorded:
            self.assistant.record_initiative(reply.text + "".join(f"\n[отправлен файл {f.name}]" for f in reply.files),
                                             source=reply.source)
        if channel:
            self.deliver(channel, reply)
        else:
            with message_source(reply.source):
                self.notifier.notify(reply.text, urgent=True)

    def reply_by_voice(self, channel, reply, timing=None) -> bool:
        """Ответ на голосовое владельца голосом: короткий текст без кода/списков, без файлов и кнопок. True — ушло
        голосовым с текстом в подписи; False (нет движка, не подходит, сбой) — вызывающий шлёт как обычно.
        Сбой синтеза не молчит: причина в errors.log (tts) и logs/tts.log. Причина отказа (без текста ответа) —
        записывается в строку тайминга в service.log."""
        why = self._why_text(reply)
        if why:
            if timing is not None:
                timing.text_why = why
            return False
        speaker = self.speaker
        from .media.tts import VoiceFail
        try:
            channel.recording()
            t0 = time.time()
            data = speaker.speak(reply.text)
            t1 = time.time()
            if timing is not None:
                timing.add("синтез", t1 - t0)
            channel.send_voice(data, reply.text)
            if timing is not None:
                timing.add("отправка", time.time() - t1)
                timing.voiced = True
            return True
        except VoiceFail as e:
            if timing is not None:
                timing.text_why = f"сбой синтеза — {e}"
            self.log_error("tts", e)
        except GatewayError as e:
            if timing is not None:
                timing.text_why = "голосовое не ушло в мессенджер"
            self.log_error("tts", f"голосовое не ушло: {e}")
        return False

    def _why_text(self, reply) -> str:
        """Почему ответ на голосовое не озвучивается; пусто — можно пробовать."""
        speaker = getattr(self, "speaker", None)
        if not speaker:
            return getattr(self, "_tts_off", "") or "озвучка не настроена (нет [tts])"
        if reply.files or getattr(reply, "pdf_src", None):
            return "в ответе файл"
        if reply.buttons or getattr(reply, "cmd_buttons", None):
            return "в ответе кнопки"
        from .media.tts import why_not_speakable
        return why_not_speakable(reply.text, speaker.max_chars)

    def on_owner(self, channel, text, *, run_completion=None):
        actions = getattr(channel, "text_actions", None)
        if (actions is not None and not getattr(text, "forwarded", False) and not getattr(text, "incoming_pdfs", ())
                and text.split(maxsplit=1)[:1] == ["/action"]):
            data = actions.take(text.partition(" ")[2].strip())
            if data is None:
                self.deliver(channel, Reply("Действие устарело или уже выполнено."))
            else:
                reply, toast = self.assistant.handle_callback(data)
                self.deliver(channel, reply if reply.text or reply.files else Reply(toast))
            return
        if not text.startswith("/") and not self.assistant.pause.paused:
            channel.typing()
        timing = getattr(text, "timing", None)
        if (getattr(text, "voice_reply", False) and getattr(self.speaker, "engine", "") == "cosyvoice"
                and not self.speaker.worker.alive()):
            threading.Thread(target=self.speaker.warm, daemon=True, name="cosyvoice-warm").start()
        started = time.time()
        try:
            mid = getattr(text, "message_id", None)
            can_react = mid is not None and hasattr(channel, "react")
            reply = self.assistant.handle_full(text, **({"can_react": True} if can_react else {}), images=getattr(text, "images", ()), probe=timing,
                                               run_completion=run_completion)
            if (mid and (getattr(text, "telegram_material", None) or getattr(text, "incoming_pdfs", ()))
                    and not isinstance(reply.text, BulletinText)):
                reply.telegram_reply_to = mid
            if timing is not None:
                timing.add("модель", time.time() - started)
            if reply.reaction and can_react:
                standalone = not (reply.text or reply.files or reply.buttons or reply.cards)
                try:
                    channel.react(mid, reply.reaction, standalone=standalone)
                except GatewayError as exc:
                    self.log_error("reaction", exc)
                    if standalone:
                        reply.text = reply.reaction
                    reply.reaction = None
            if not (reply.text or reply.files or reply.reaction or reply.cards or reply.buttons):
                return
            if getattr(text, "voice_reply", False):
                if self.reply_by_voice(channel, reply, timing):
                    return
            elif timing is not None:
                timing.text_why = "не голосовое владельца (пересланное, аудиофайл или кружок)"
            heard = getattr(text, "transcript", "")
            if heard and reply.text:
                from .media.voice import with_transcript
                reply.text = with_transcript(heard, reply.text)
            started = time.time()
            self.deliver(channel, reply)
            if timing is not None:
                timing.add("отправка", time.time() - started)
        finally:
            if timing is not None:
                self.log_voice_timing(timing)

    def keep_voice(self, name: str, data: bytes, duration: int = 0):
        """Оригинал голосового владельца → data/files (sent_files/sent_read); строка в service.log без содержимого.
        Не сохранился (больше 20 МБ) — строка с причиной, ответ владельцу не меняется."""
        entry = self.sent_files.save_voice(name, data, duration)
        line = (f"голосовое сохранено: {entry['file']}, {len(data)} байт, {duration} с" if entry else
                f"голосовое не сохранено: {len(data)} байт больше предела")
        try:
            path = self.error_log.parent / "service.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        except OSError as e:
            self.log_error("voice_keep", e)

    def log_voice_timing(self, timing):
        """Одна строка в logs/service.log (читается инструментом logs service): секунды по этапам, без текста.
        Сбой записи — в errors.log, обработку голосового не ломает."""
        try:
            path = self.error_log.parent / "service.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + timing.line() + "\n")
        except OSError as e:
            self.log_error("voice_timing", e)

    def announce_restart(self, channel):
        """Новый процесс после /restart: одно сообщение «Сервис поднят» с версией (отметку снимает Restarter)."""
        if self._delivery_store is not None:
            text = self.restarter.take_started(
                lambda source, msg: self._channel_send(channel, channel.send, msg, source=source))
            if text:
                self.assistant.record_event(text)
            return
        text = self.restarter.take_started()
        if not text:
            return
        try:
            channel.send(text)
        except GatewayError as e:
            self.log_error("restart", f"«сервис поднят» не ушло: {e}")
        self.assistant.record_event(text)

    def publish_menu(self, channel):
        """Без меню мессенджер не подсказывает команды при наборе «/». Сбой не мешает работе — в лог."""
        items, _ = self.assistant.menu()
        try:
            skipped = channel.set_commands(items)
            if skipped:
                self.log_error("menu", "Не вошли в меню мессенджера: " + ", ".join(skipped))
        except GatewayError as e:
            self.log_error("menu", str(e))

    def on_callback(self, channel, cb: dict, *, acknowledge=True):
        """Нажатие кнопки: всплывашка, ответ; необратимые действия снимают кнопки с сообщения."""
        try:
            reply, toast = self.assistant.handle_callback(cb["data"])
        except Exception as e:
            self.log_error("callback", e)
            reply, toast = Reply("Не получилось обработать кнопку, подробности в логе."), "Ошибка"
        if acknowledge:
            channel.answer_callback(cb["id"], toast)
        kind = cb["data"].split(":")
        # One-shot buttons: deploy/cancel/reject, offered command, confirmation; diff keeps buttons
        if kind[1:2] in (["ship"], ["shipok"], ["cancel"], ["drop"]) or kind[0] in ("cmd", "perm", "ct"):
            channel.clear_buttons(cb["message_id"])
        if reply.text or reply.files:
            self.deliver(channel, reply)

    def on_stranger(self, channel, msg: dict):
        """Сообщение не от владельца. Модель, команды и память владельца не участвуют: решает Contacts, человеку
        уходит фиксированная фраза (не чаще одного раза), владельцу — одно сообщение с кнопками или цитатой.
        Исключение — гость (назначен владельцем, ID из метаданных): его ведёт Guests, со своей памятью."""
        if self.guests.is_guest(msg["chat_id"]):
            self.on_guest(channel, msg)
            return
        try:
            res = self.contacts.intake(msg)
        except Exception as e:
            self.log_error("contacts", e)
            return
        if res.skipped:
            self.log_error("contacts", res.skipped)
        if res.stranger:
            try:
                channel.send_to(msg["chat_id"], res.stranger)
            except GatewayError as e:
                self.log_error("contacts", f"фиксированный ответ не ушёл: {e}")
        shown = False
        if res.media:  # Send contact attachment image as one message; on failure, fall back to text instead of silence
            try:
                channel.send_media(res.media, res.media["label"], res.media["caption"])
                shown = True
            except (GatewayError, ValueError) as e:
                self.log_error("contacts", f"вложение контакта не показано картинкой: {e}")
        if res.owner and not shown:
            text, buttons = res.owner
            self.deliver(channel, Reply(text, buttons=buttons))
        if res.event:
            self.assistant.record_event(res.event)

    def on_guest(self, channel, msg: dict):
        """Сообщение гостя: ответ гостю простым текстом; запрос подтверждения (если есть) — владельцу."""
        if self.assistant.pause.paused:  # Paused: do not reply to guest or pass input to the model; the log entry is enough
            self.assistant.pause.skipped(f"сообщение гостя {msg['chat_id']}")
            return
        try:
            out = self.guests.handle(msg["chat_id"], msg.get("text", ""), media=bool(msg.get("media")))
        except Exception as e:
            self.log_error("guests", e)
            return
        if out.to_guest:
            try:
                channel.send_to(msg["chat_id"], out.to_guest)
            except GatewayError as e:
                self.log_error("guests", f"ответ гостю не ушёл: {e}")
        if out.to_owner:
            text, buttons = out.to_owner
            self.deliver(channel, Reply(text, buttons=buttons))

    def check_trial_provider(self):
        try:
            probe = copy.copy(self.provider)
            if hasattr(probe, "timeout_s"):
                probe.timeout_s = min(PROVIDER_CHECK_TIMEOUT_S, probe.timeout_s)
            reply = probe.complete("This is a service readiness check. Repeat the user text exactly.",
                                   PROVIDER_CHECK_REPLY)
            if PROVIDER_CHECK_REPLY not in reply.text:
                raise ValueError("unexpected readiness response")
        except Exception as exc:
            self.write_health("degraded", loop=True)
            self.log_error("provider_readiness", type(exc).__name__)
            raise RuntimeError("Проверка готовности провайдера не прошла.") from None
        with self._health_lock:
            self._health["provider_ready"] = True

    def _dispatch_messenger(self, channel, texts, *, acknowledge=True, run_completion=None):
        for text in texts:
            self.on_owner(channel, text, run_completion=run_completion)
        if channel.contact_namespace == self.contacts.namespace:
            for stranger in channel.take_strangers():
                self.on_stranger(channel, stranger)
        for reaction in channel.take_reactions():
            self.assistant.record_reaction(reaction["emoji"], reaction["text"])
        for callback in channel.take_callbacks():
            self.on_callback(channel, callback, acknowledge=acknowledge)

    def _channel_send(self, channel, method, *args, source=None):
        if self._delivery_store is None or channel.capturing:
            method(*args)
            return True
        with channel.capture() as operations:
            method(*args)
        return self._delivery_store.enqueue(source or f"notice:{uuid4()}", operations)

    def _messenger_poll_succeeded(self):
        with self._health_lock:
            first = "messenger_poll_ok_at" not in self._health
            stamp = time.time()
            self._health["messenger_poll_ok_at"] = stamp
            self._health[f"{self.messenger_id}_poll_ok_at"] = stamp
        if first:
            self.write_health()

    def _poll_durable(self, channel, stop, wake):
        store = self._delivery_store
        delay = 1
        while not stop.is_set():
            try:
                updates = channel.receive_batch(store, stop.is_set)
                if stop.is_set():
                    break
                self._messenger_poll_succeeded()
                if updates:
                    wake.set()
                delay = 1
            except Exception as e:  # Polling errors must not stop scheduled ticks
                self.log_error(f"{self.messenger_id}_poll", e)
                stop.wait(delay)
                delay = min(delay * 2, 300)

    def _send_durable(self, channel, stop, *, callbacks=False):
        while not stop.is_set():
            try:
                worked = self._delivery_store.send_one(channel, self.log_error, callbacks=callbacks)
            except Exception as e:
                self.log_error(f"{self.messenger_id}_outbox", e)
                stop.wait(1)
                continue
            if not worked:
                stop.wait(0.2)

    def _run_durable(self, channel, max_loops):
        store = self._delivery_store
        while True:
            try:
                reply = self.outbox.get_nowait()
            except queue.Empty:
                break
            try:
                self._queue_report(reply)
            except Exception:
                self.outbox.put(reply)
                raise
        for table, total in store.recover().items():
            if total:
                self.log_error(f"{self.messenger_id}_delivery_review", f"{table}: после перезапуска требуют проверки: {total}")
        stop, wake = threading.Event(), self._loop_wake
        wake.clear()
        workers = [
            threading.Thread(target=self._poll_durable, args=(channel, stop, wake), name=f"{self.messenger_id}-poll", daemon=True),
            threading.Thread(target=self._send_durable, args=(channel, stop), name=f"{self.messenger_id}-send", daemon=True),
            threading.Thread(target=self._send_durable, args=(channel, stop), kwargs={"callbacks": True},
                             name=f"{self.messenger_id}-callback", daemon=True),
        ]
        for worker in workers:
            worker.start()
        tick_at = time.monotonic()
        model = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.messenger_id}-model")

        def tick_if_due():
            nonlocal tick_at
            if time.monotonic() < tick_at:
                return
            try:
                with channel.without_capture():
                    self.tick()
            except Exception as e:
                self.log_error("tick", e)
                self.write_health("degraded", loop=True)
            else:
                self.write_health("ok", loop=True)
            tick_at = time.monotonic() + self.cfg.get("loop.tick_s")

        def run_completion(call):
            future = model.submit(call)
            while not wait((future,), timeout=0.05).done:
                self.pump_urgent()
                tick_if_due()
            return future.result()

        loops = 0
        try:
            while (max_loops is None or loops < max_loops) and not self.restarter.requested:
                loops += 1
                self.pump_urgent()
                tick_if_due()
                if update := store.claim_update():
                    update_id, payload = update
                    try:
                        with channel.capture() as operations:
                            self._dispatch_messenger(channel, channel.route_update(payload), acknowledge=False,
                                                    run_completion=run_completion)
                        store.finish_update(update_id, operations)
                    except Exception as e:
                        self.log_error(f"{self.messenger_id}_inbox_review", f"#{update_id} {type(e).__name__}: {e}")
                        store.review_update(update_id, type(e).__name__)
                if self.restarter.requested:
                    break
                if report := store.claim_report():
                    report_id, payload = report
                    try:
                        with channel.capture() as operations:
                            self._deliver_report(channel, decode_report(payload))
                        store.finish_report(report_id, operations)
                    except Exception as e:
                        self.log_error(f"{self.messenger_id}_report_review", f"#{report_id} {type(e).__name__}: {e}")
                        store.review_report(report_id, type(e).__name__)
                if not update and not report:
                    wake.wait(max(0, min(tick_at - time.monotonic(), 0.5)))
                    wake.clear()
        finally:
            stop.set()
            model.shutdown()
            for worker in workers:
                worker.join(timeout=1)

    def owner_transcriber(self):
        from .media.voice import Transcriber

        if not hasattr(self, "transcriber"):
            self.transcriber = Transcriber.from_config(self.cfg)
            if self.transcriber:
                self.transcriber.start_warm()
        return self.transcriber

    @contextlib.contextmanager
    def _runtime_lock(self):
        """Один процесс сервиса на дом — и с durable_delivery, и без него."""
        lock_path = self.cfg.data_dir / "state" / "runtime.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise RuntimeError("Экземпляр уже запущен в другом процессе") from e
            yield

    def run(self, max_loops: int | None = None):
        """Основной цикл. Без мессенджера — только плановые задачи;
        уведомления копятся в дайджест."""
        with self._runtime_lock():
            self._run_locked(max_loops)

    def _run_locked(self, max_loops: int | None = None):
        if self._deployment_trial:
            self.write_health("starting", loop=True)
            self.check_trial_provider()
        channel = None
        self.contacts.sender = None
        self.notifier.send_digest = None
        self.assistant.delivery_status = None
        self._delivery_store = None
        self.speaker = None
        self.assistant.speech_note = ""
        self.messenger_id = self.configured_messenger()
        if self.messenger_id:
            context = MessengerContext(self.cfg, self.gateway, self.log_error, self.sent_files.save_received_path,
                                       self.keep_voice)
            channel = self.messengers[self.messenger_id](context)
            self._delivery_store = channel.delivery_store
            if self._delivery_store is not None:
                self.assistant.delivery_status = self._delivery_store.summary
        voice_problem = ""
        if channel and channel.supports_voice:
            from .media.voice import PROMPT_NOTE, Transcriber
            channel.transcriber = self.owner_transcriber()
            self.assistant.speech_note = PROMPT_NOTE if channel.transcriber else ""  # Model knows voice transcription is enabled
            voice_problem = Transcriber.config_problem(self.cfg)
            if voice_problem:  # Section is configured but unusable: report it explicitly
                self.log_error("voice_config", voice_problem)
        if (channel and channel.supports_voice) or getattr(self, "voice_enabled", False):
            from .media.tts import Speaker
            self.speaker = Speaker.from_config(self.cfg)  # Without [tts], replies stay text-only
            tts_problem = Speaker.config_problem(self.cfg)
            if tts_problem:  # Section is configured but unusable: report it explicitly
                self.log_error("tts_config", tts_problem)
                self.speaker = None
                self._tts_off = "озвучка выключена: " + tts_problem
            if self.speaker:  # Warm up in background thread: first engine launch is slow, and failures surface immediately
                def _warm():
                    if not self.speaker.warm():
                        self.log_error("tts", "прогрев не удался, подробности в logs/tts.log")
                threading.Thread(target=_warm, daemon=True, name="tts-warm").start()
        if channel:
            if channel.contact_namespace == self.contacts.namespace:
                self.contacts.sender = lambda chat_id, text: self._channel_send(channel, channel.send_to, chat_id, text)
            def send_and_record(text, buttons=None):  # Everything sent proactively must be visible to the model in history
                if self._channel_send(channel, channel.send, text, buttons):
                    self.assistant.record_initiative(text, source=current_message_source())
            self.notifier.send = send_and_record
            if self._delivery_store is not None:
                def send_digest(source, text):
                    if self._channel_send(channel, channel.send, text, source=source):
                        self.assistant.record_initiative(text, source=current_message_source())
                self.notifier.send_digest = send_digest
            self.publish_menu(channel)
            self.announce_restart(channel)
            if voice_problem:
                self.notifier.notify("Распознавание голосовых: " + voice_problem, urgent=True)
        else:
            self.notifier.send = None
        if self.registry.errors:
            self.notifier.notify("Модули с ошибками при старте:\n" + "\n".join(self.registry.errors), urgent=True)
        self._health_thread()
        if self._delivery_store is not None:
            with self._delivery_store.runtime_lock():
                self._run_durable(channel, max_loops)
            return
        def wait_wakeable(seconds: float):
            deadline = time.monotonic() + max(0.0, float(seconds))
            while True:
                self.pump_urgent()
                rem = deadline - time.monotonic()
                if rem <= 0 or self.restarter.requested:
                    break
                self._loop_wake.wait(timeout=min(rem, 0.5))
                self._loop_wake.clear()

        backoff = 5
        loops = 0
        poll_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.messenger_id}-poll") if channel else None
        try:
            while max_loops is None or loops < max_loops:
                loops += 1
                self.write_health(loop=True)
                try:
                    if channel and poll_exec is not None:
                        poll_future = poll_exec.submit(channel.poll)
                        poll_future.add_done_callback(lambda _f: self._loop_wake.set())
                        while not poll_future.done() and not self.restarter.requested:
                            self.pump_urgent()
                            if poll_future.done() or self.restarter.requested:
                                break
                            self._loop_wake.wait(timeout=0.5)
                            self._loop_wake.clear()
                        self.pump_urgent()
                        if self.restarter.requested:
                            break
                        texts = poll_future.result()
                        self._messenger_poll_succeeded()
                        self._dispatch_messenger(channel, texts)
                    else:
                        wait_wakeable(float(self.cfg.get("loop.tick_s") or 5))
                    self.drain_outbox(channel)
                    if self.restarter.requested:  # Owner confirmed /restart: exit so the supervisor restarts the service
                        break
                    self.tick()
                    self.write_health("ok", loop=True)
                    backoff = 5
                except GatewayError as e:  # Network or messenger error: wait and retry
                    self.log_error(self.messenger_id or "channel", str(e))
                    self.write_health("degraded")
                    wait_wakeable(backoff)
                    backoff = min(backoff * 2, 300)
                except Exception as e:
                    self.log_error("loop", e)
                    self.write_health("degraded")
                    wait_wakeable(5)
        finally:
            if poll_exec is not None:
                poll_exec.shutdown(wait=False)
