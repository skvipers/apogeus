"""Самоулучшение (ARCHITECTURE §8): бэклог предложений → разработка агентом в dev-копии → выкатка по слову владельца.

Цикл:
  @propose (модель) или /propose (владелец) → бэклог data/state/proposals.json
  /improve N  → git worktree от текущего prod-тега, Claude Code с инструментами только внутри копии;
               затем НАШИ проверки: тесты, коммиты, diff — отчёту агента не верим на слово
  /ship N     → версия +0.0.1, CHANGELOG, тег, tools/deploy.py; сторож перезапускает prod.
               Итог сверяет уже новый (или откаченный) процесс при старте: reconcile().
Запуск разработки и выкатки — только командой владельца. Модель лишь предлагает.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from functools import wraps
from pathlib import Path
from uuid import uuid4

from . import devsight, external_changes
from ..runtime.childenv import child_env
from ..runtime.harness import FAILURE_RU, append_jsonl, classify_dev_failure
from ..llm.coderunner import CodeRouter
from ..modsystem.modcheck import check_module_boundaries
from ..llm.models import QuotaExceeded
from ..modsystem import Manifest, ManifestError
from ..runtime.proc import kill_tree
from ..llm.providers import find_claude
from .test_runner import ProjectTestRunner

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RELEASE_DIR = Path(__file__).resolve().parents[2]
TEST_COMMAND = ["python", "-m", "unittest", "discover", "-s", "tests"]
ISOLATED_DEVELOPER_UNAVAILABLE = "изолированный агент разработки недоступен (execution.require_isolated_tests)"
PROPOSE_RE = re.compile(r"^@propose\s+([^:\n]{3,80}):\s*(.+)$", re.MULTILINE)
DEVELOP_RE = re.compile(r"^@develop\s+([^:\n]{3,80}):\s*(.+)$", re.MULTILINE)
# Explicit references to the separate app implementation in the work requested of the core runner.
CLIENT_SOURCE_RE = re.compile(
    r"\blib/[\w./-]+\.dart\b|\b(?:код|исходники|репозиторий)\s+(?:графического клиента|Flutter-клиента|aethon-app)\b"
    r"|\b(?:источник|реализацию|виджет|диалог|экран)\b[^.;:\n]{0,64}\bв (?:графическом |Flutter-)?клиенте\b", re.I)
OPEN = ("new", "building", "ready", "failed", "shipping")

# File tools stay inside the worktree (reads outside are rejected).
# Commands are limited to tests and git; on Windows the agent runs via PowerShell, so allow both forms.
# Skill — project skills (.claude/skills) and owner skills (home/skills, staged during development).
# tools/preview.py — renders cards to PNG so the agent can inspect them via Read.
# tools/probe.py — runs diagnostic probes from owner's [dev.probes] (prod diagnostics, see devsight).
_CMDS = ["python -m unittest", "python tools/preview.py", "python tools/probe.py", "git status", "git diff", "git add",
         "git commit", "git log"]
AGENT_TOOLS = (["Read(./**)", "Edit(./**)", "Write(./**)", "Glob(./**)", "Grep(./**)", "Skill"]
               + [f"{shell}({c}:*)" for shell in ("Bash", "PowerShell") for c in _CMDS])

AGENT_PROMPT = """Ты дорабатываешь APOGEUS — личного ассистента. Рабочая копия репозитория — текущая папка
(ветка {branch}, от prod-версии {base}). Прочитай AGENTS.md и docs/ARCHITECTURE.md.
Сначала посмотри доступные скиллы (.claude/skills) и примени подходящие: в них стиль и правила владельца,
на которых уже обжигались. Задача меняет то, что владелец получает в Telegram (ответ, картинки, файлы,
кнопки, уведомления), — скилл apogeus-output обязателен, даже если в задаче про вид ни слова: «присылать X»
значит «присылать X в принятом виде». Картинки и карточки — по apogeus-visual. Для карточки вызови её
настоящий рендерер на тестовых данных через tools/preview.py. Для экрана приложения проверь настоящий
компонент в проекте клиента. Если исходник экрана вне рабочей копии, сообщи об этом в резюме.
Самостоятельно нарисованный макет не подтверждает результат. Финальные PNG из .preview/ попадут в отчёт.

Задача из бэклога №{id}: {title}
{text}

Живая система: в ./.prod/ — снимок prod на момент запуска (только чтение, в git не попадает, секреты скрыты):
config/apogeus.toml, последние строки журналов data/logs, deploy.json и внешние файлы, на которые ссылается
конфиг (скрипты, их соседи по папке) — список в .prod/README.md. Дом экземпляра напрямую тебе не виден.
Если задача про поведение prod (медленно, падает, не срабатывает), сначала сверься со снимком: какая секция
конфига на самом деле включена, что пишут журналы, как устроены внешние программы, — и чини то, что видно
там, а не то, что предполагается. Чего не видно ни в снимке, ни в копии, — не угадывай: в РЕЗЮМЕ прямо
напиши, что не проверено и чего не хватило.
Пробный запуск: python tools/probe.py — список программ, которые владелец разрешил запускать;
python tools/probe.py <имя> <аргументы> — запуск с тем же окружением, что у модулей, показывает код, stdout и
stderr. Если задача про внешнюю программу (не находит, падает, медленно), сначала запусти её так и прочитай
настоящую ошибку, потом чини. Гипотеза в тексте задачи — только гипотеза: проверь её пробой, прежде чем
реализовывать. Только диагностика (версия, запрос состояния, разбор тестового файла): ничего не ставь, не
удаляй, не меняй настройки, не ходи в сеть. Нужной программы нет в списке — напиши в РЕЗЮМЕ, какую добавить.

Правила:
- Меняй только файлы в этой папке (кроме ./.prod — это снимок). Сеть недоступна, сторонние пакеты не добавляй.
- tools/supervisor.py и tools/deploy.py не трогай.
- Системные модули (tier = "system") менять запрещено всегда. Подключаемые модули (tier = "installed") не меняй напрямую: их можно дорабатывать только после перевода в самописные (/modules fork <id>).
- Добавь или обнови тесты; прогони: python -m unittest discover -s tests — должно быть OK.
- Команды запускай по одной и ровно в таком виде, без cd, пайпов, перенаправлений и ;/&&:
  python -m unittest discover -s tests · python tools/preview.py weather · git status · git diff ·
  git add -A · git commit -m "..."
  Составные команды будут отклонены.
- Тексты для пользователя — по-русски. Версию и CHANGELOG не меняй (это делает выкатка).
- Закоммить результат (git add, git commit) понятным сообщением.
- Папки скиллов владельца в .claude/skills подложены системой на время работы: в коммит их не добавляй,
  но и не переживай, если они попали в индекс, — перед проверкой система уберёт их сама и сама закоммитит
  то, что осталось незакоммиченным. Владельцу git-команд не предлагай: он не должен ничего коммитить руками.
- Действия с последствиями (копировать, запускать программы, писать на диск, отправлять) — только через
  api.submit с уровнем ASK (подтверждение владельца) и только в отдельной рабочей папке модуля
  (api.data_dir или указанной в конфиге), с таймаутом и журналом. Секреты (.env, ключи) не копировать.
- Если задача неясна или опасна — не делай её, объясни почему.
Если результат виден в журнале prod (data/logs), перед резюме напиши строку
«ПРОВЕРКА: logs/<файл>.log | <текст, который появится в этом журнале, когда доработка сработает>» —
система после выкатки сама поищет его в новых строках журнала и скажет владельцу, сработало ли. Текст бери из
кода, который пишет эту строку (дословный кусок, без переменных частей), и эта строка должна быть добавлена
твоим патчем и писаться ТОЛЬКО при успехе: строка-итог, которая пишется и при провале («итог: не тянет»),
даст ложное «сработала». Признак, которого нет в добавленных строках патча, система отбросит. Если после выкатки нужно действие
владельца (правка конфига, установка), напиши это в РЕЗЮМЕ первой фразой — иначе доработка молча не включится.
В конце напиши строку «РЕЗЮМЕ: …» — 1–3 предложения для владельца: что изменилось для него
(если менялся вывод — что он теперь увидит в Telegram)."""


AUTO_PER_DAY = 8      # Autonomous @develop runs per day; owner still approves every deploy
BUDGET_NEAR = 0.9     # Spend >= 90% of dev.budget_usd — assume the agent stopped due to budget limit
EFFECT_EVERY_S = 60   # How often to check logs for post-deploy effect markers
SHIP_WINDOW_S = 900   # Stuck in 'shipping' longer than this — treat as stalled so the queue is not blocked


def repair_diagnostic(output: str) -> str:
    """Only unittest failure IDs and counts are suitable for the repair prompt."""
    tail = output[-65536:].replace("\r\n", "\n").strip()
    count = r"(?:failures|errors|skipped|expected failures|unexpected successes)=\d{1,8}"
    failed = re.fullmatch(rf"FAILED \({count}(?:, {count}){{0,4}}\)", tail.rpartition("\n")[2])
    if not failed or not re.search(r"^Ran [1-9]\d* tests? in [0-9.]+s$", tail, re.MULTILINE):
        return ""
    names = re.findall(r"^(?:FAIL|ERROR): (\w{1,100}) \(([\w.]{1,180})\)", tail, re.MULTILINE)
    # Omit exception text, assertion values, paths and free-form subtest parameters.
    cases = list(dict.fromkeys(f"{path} ({method})" for method, path in names))[:4]
    return "\n".join([failed[0], *cases])


GIT_DEV = ["-c", "user.name=APOGEUS dev", "-c", "user.email=apogeus@localhost"]
CONFLICT_RE = re.compile(r"^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n",
                         re.S | re.M)


def resolve_both_added(path: Path) -> bool:
    """Конфликт (diff3), где в базе на этом месте пусто, а обе стороны что-то дописали, — оставить обе
    вставки: сначала prod, потом патч. Любой другой конфликт — False, файл не трогаем.
    Так переносятся параллельные доработки, дописавшие по классу тестов или строке карты (было: №14)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    hunks = CONFLICT_RE.findall(text)
    if not hunks or any(base.strip() for _ours, base, _theirs in hunks):
        return False

    def glue(m):
        ours, theirs = m.group(1), m.group(3)
        sep = "\n\n" if path.suffix == ".py" and ours.strip() and theirs.strip() else ""
        return ours.rstrip("\n") + "\n" + sep + theirs if ours.strip() else theirs

    out = CONFLICT_RE.sub(glue, text)
    if "<<<<<<<" in out or ">>>>>>>" in out:
        return False
    path.write_text(out, encoding="utf-8", newline="")
    return True


def duplicate_tests(tests_dir: Path) -> list[str]:
    """Одноимённые классы/методы в тестах (или файл не парсится) — признак плохой склейки при переносе."""
    import ast
    out = []
    for f in sorted(tests_dir.glob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (SyntaxError, OSError, ValueError):
            out.append(f"{f.name}: не парсится")
            continue
        seen = set()
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                if node.name in seen:
                    out.append(f"{f.name}:{node.name}")
                seen.add(node.name)
                names = [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                out += [f"{f.name}:{node.name}.{n}" for n in sorted({n for n in names if names.count(n) > 1})]
    return out


def newest_mtime(root: Path) -> float:
    """Самый свежий файл копии (без .git). Агент может удалять файлы прямо во время обхода — не падать."""
    newest = 0.0
    for f in root.rglob("*"):
        if ".git" in f.parts:
            continue
        try:
            if f.is_file():
                newest = max(newest, f.stat().st_mtime)
        except OSError:
            pass  # Intentional: file vanished during walk — irrelevant for last-modified timestamp
    return newest


DEPLOY_TIMEOUT = 900


PROTECTED_CORE_FILES = frozenset({"tools/supervisor.py", "tools/deploy.py"})


def protected_edit_violations(repo: Path, changed_files: list[str]) -> list[str]:
    """Проверка патча на правку защищённых файлов (сторож/выкатка и system/installed модули)."""
    violations: list[str] = []
    seen_mods: set[str] = set()
    for raw in changed_files:
        rel = raw.replace("\\", "/").strip()
        if not rel:
            continue
        if rel in PROTECTED_CORE_FILES:
            violations.append(f"защищённый файл ядра «{rel}» нельзя изменять через /improve")
            continue
        parts = rel.split("/")
        if len(parts) >= 2 and parts[0] == "modules":
            if len(parts) >= 3 and parts[1] in ("system", "installed"):
                mid = parts[2]
                key = "/".join(parts[:3])
                if key not in seen_mods:
                    seen_mods.add(key)
                    if parts[1] == "system":
                        violations.append(f"системный модуль «{mid}» нельзя изменять через /improve")
                    else:
                        violations.append(f"подключаемый модуль «{mid}» нельзя менять в релизном дереве")
                continue
            mid = parts[1]
            mf = repo / "modules" / mid / "module.toml"
            if mid in seen_mods:
                continue
            seen_mods.add(mid)
            if not mf.is_file():
                continue
            try:
                m = Manifest.load(mf, origin="release")
            except ManifestError:
                continue
            if m.tier == "system":
                violations.append(f"системный модуль «{mid}» нельзя изменять через /improve")
            elif m.tier == "installed":
                violations.append(
                    f"подключаемый модуль «{mid}» нельзя менять напрямую "
                    f"(сначала переведите в самописный: /modules fork {mid})"
                )
            elif m.tier == "custom":
                ast_errs = check_module_boundaries(mf.parent, "custom")
                violations.extend(f"модуль «{mid}»: {e}" for e in ast_errs[:5])
    return violations


def git(repo: Path, *args, timeout=120, check=True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=timeout,
                       creationflags=NO_WINDOW)
    out = r.stdout.decode("utf-8", "replace").strip()
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip()[-400:]}")
    return out


class ServiceRecordText(str):
    """Текстовый отчёт с привязкой к версии записи бэклога."""

    def __new__(cls, text, proposal):
        value = super().__new__(cls, text)
        value.record = cls.metadata(proposal)
        return value

    @staticmethod
    def metadata(p):
        return {"schema_version": 1, "type": "service_record", "id": p["id"],
                "revision": p.get("revision", 0), "title": p["title"], "status": p["status"]}


class Proposals:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "state" / "proposals.json"
        self._lock = threading.Lock()

    def all(self) -> list[dict]:
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []

    def _save(self, items):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(self.path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.04)

    def add(self, title: str, text: str, source: str) -> dict:
        with self._lock:
            items = self.all()
            for p in items:  # Deduplicate open proposals with the same title
                if not p.get("external") and p["status"] in OPEN and p["title"].lower() == title.strip().lower():
                    return p
            p = {"id": max([x["id"] for x in items], default=0) + 1, "ts": round(time.time()),
                 "title": title.strip(), "text": text.strip(), "source": source, "status": "new"}
            items.append(p)
            self._save(items)
            return p

    def get(self, pid: int) -> dict | None:
        return next((p for p in self.all() if p["id"] == pid), None)

    def add_external(self, request: dict) -> dict:
        with self._lock:
            items = self.all()
            for item in items:
                if (item.get("external") or {}).get("id") == request["id"]:
                    return item
            now = round(time.time())
            proposal = {"id": max((item["id"] for item in items), default=0) + 1, "ts": now,
                        "title": request["title"], "text": request["summary"], "source": "external",
                        "external": request, "external_phase": "queued", "status": "new", "queued": now}
            items.append(proposal)
            self._save(items)
            return proposal

    def update(self, pid: int, **fields) -> dict:
        with self._lock:
            items = self.all()
            for p in items:
                if p["id"] == pid:
                    p["revision"] = p.get("revision", 0) + 1
                    p.update(fields)
                    self._save(items)
                    return p
        raise KeyError(pid)

    def open_items(self) -> list[dict]:
        return [p for p in self.all() if p["status"] in OPEN]


def serialized(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._queue_lock:
            return method(self, *args, **kwargs)
    return run


class Improver:
    def __init__(self, cfg, proposals: Proposals, notify, event, *, code_router=None):
        self.cfg = cfg
        self.proposals = proposals
        self.notify = notify          # notify(text) — urgent message to the owner
        self.event = event            # event(text) — record entry in conversation history
        self.code_router = code_router or CodeRouter(None, cfg)
        raw = (cfg.get("dev.repo") or "").strip()
        self.repo = Path(raw) if raw else None  # Avoid Path('') == '.' which would point to the current working directory
        home_key = f"{cfg.home.name}-{hashlib.sha1(str(cfg.home.resolve()).encode('utf-8')).hexdigest()[:8]}"
        root = (cfg.get("dev.worktrees") or "").strip() or str(Path(tempfile.gettempdir()) / "apogeus-dev" / home_key)
        self.worktrees = Path(root)
        self.project_tests = ProjectTestRunner.from_config(cfg.get("execution", {}))
        inbox = cfg.get("dev.external_inbox")
        self.external_inbox = Path(inbox) if isinstance(inbox, str) and Path(inbox).is_absolute() else None
        self._queue_lock = threading.RLock()
        self.busy: int | None = None
        self._rebasing: set[int] = set()  # Proposal IDs currently rebasing onto prod (shipping before tag creation)

    def _record_notice(self, pid, text, **kwargs):
        self.notify(ServiceRecordText(text, self.proposals.get(pid)), **kwargs)

    # --- readiness ---
    def problem(self) -> str | None:
        return self.repo_problem() or (ISOLATED_DEVELOPER_UNAVAILABLE if self.project_tests.required else None)

    def repo_problem(self) -> str | None:
        if self.repo is None or not self.repo.is_absolute() or not (self.repo / ".git").exists():
            return "не задан dev.repo в config/apogeus.toml (путь к репозиторию APOGEUS)"
        home = self.cfg.home.resolve()
        if self.worktrees.resolve().is_relative_to(home):
            return "dev.worktrees внутри дома экземпляра — агент оказался бы рядом с secrets/"
        return None

    def _deploy_pending(self) -> bool:
        p = self.cfg.home / "deploy.json"
        return p.exists() and bool(json.loads(p.read_text(encoding="utf-8")).get("pending"))

    def prod_tag(self) -> str | None:
        p = self.cfg.home / "deploy.json"
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8")).get("current")

    # --- development ---
    def auto_builds_today(self) -> int:
        today = dt.date.today()
        return sum(1 for p in self.proposals.all()
                   if p.get("auto") and dt.date.fromtimestamp(p.get("started", 0)) == today)

    def auto_left(self) -> int:
        return max(0, int(self.cfg.get("dev.auto_per_day", AUTO_PER_DAY)) - self.auto_builds_today())

    def _deploy_in_progress(self) -> bool:
        """Выкатка идёт с нажатия, а не с записи deploy.json: до неё deploy.py ещё гоняет тесты (было: №18
        стартовал в этом окне и оборвался перезапуском)."""
        if self._deploy_pending():
            return True
        now = time.time()
        return any(p["status"] == "shipping" and now - (p.get("ship_ts") or 0) < SHIP_WINDOW_S
                   for p in self.proposals.all())

    def already_done(self, p: dict) -> str | None:
        """Готово ли уже то, что просят разработать: выкачено, выкатывается или ждёт /ship (у самого
        предложения или у другого с тем же заголовком). Тогда разработку не запускаем и попытку не тратим."""
        pid = p["id"]
        title = p["title"].strip().lower()
        same_title = [x for x in self.proposals.all()
                      if not x.get("external") and x["id"] != pid and x["title"].strip().lower() == title]
        for q in [p, *same_title]:
            n = q["id"]
            who = f"№{pid}" if n == pid else f"№{pid} (это №{n})"
            if q["status"] == "deployed":
                return f"{who} уже выкачен в {q.get('tag') or 'prod'}, повторно не запускаю."
            if q["status"] == "shipping":
                return f"{who} уже выкатывается ({q.get('tag') or 'тег'}), повторно не запускаю."
            if q["status"] == "ready":
                return f"{who} уже готов к выкатке, повторно не запускаю: /ship {n}"
        return None

    @serialized
    def start_build(self, pid: int, auto: bool = False, via: str | None = None) -> str:
        """auto — разработку запустил сам ассистент (@develop): есть дневной лимит, итог тот же — ship за владельцем."""
        if (why := self.problem()):
            return f"Не могу запустить разработку: {why}."
        p = self.proposals.get(pid)
        if not p:
            return f"Нет предложения №{pid}."
        if p.get("external"):
            return f"№{pid} — внешний патч. Посмотри /diff {pid} и проверь через /verify {pid}."
        if (dup := self.already_done(p)):
            self.proposals.update(pid, queued=None)
            return dup
        if p["status"] not in ("new", "failed"):
            return f"№{pid} сейчас в статусе {p['status']}."
        if via:
            try:
                self.code_router.select(via=via)
            except (ValueError, QuotaExceeded) as e:
                return f"Не могу запустить разработку: {e}."
        limit = int(self.cfg.get("dev.auto_per_day", AUTO_PER_DAY))
        if auto and self.auto_builds_today() >= limit:
            return (f"№{pid} «{p['title']}» в бэклоге; сам сегодня уже запускал {limit} разработок "
                    f"(лимит dev.auto_per_day) — запусти: /improve {pid}")
        if self.busy or self._deploy_in_progress():
            # Queue instead of rejecting: pump() will start it once the slot is free
            self.proposals.update(pid, queued=round(time.time()), auto=auto, runner=via)
            now = f"идёт разработка №{self.busy}" if self.busy else "идёт выкатка"
            return f"№{pid} «{p['title']}» в очереди: {now}, начну сразу после."
        self.busy = pid
        self.proposals.update(pid, queued=None)
        building = self.proposals.update(pid, status="building", started=round(time.time()), auto=auto, runner=via,
                                         repair_attempted=False, cost_usd=0.0, probes=0)
        threading.Thread(target=self._build_safe, args=(pid,), daemon=True, name=f"improve-{pid}").start()
        via_note = f" (раннер: {via})" if via else ""
        return ServiceRecordText(f"Запустил разработку №{pid} «{p['title']}»{via_note}. Это займёт до "
                f"{self.cfg.get('dev.timeout_min', 30)} минут — пришлю итог. "
                "Тесты идут от имени владельца (прежний режим).", building)

    def _build_safe(self, pid):
        try:
            self._build(pid)
        except Exception as e:
            cur = self.proposals.get(pid)
            if cur and cur["status"] in ("deployed", "shipping", "ready"):
                return  # Already deployed — do not mark as failed
            self.proposals.update(pid, status="failed", error=f"{type(e).__name__}: {e}"[:500])
            self.report_failure(pid, "ошибка запуска", f"{type(e).__name__}: {e}"[:500])
        finally:
            self.busy = None
            threading.Thread(target=self.pump, daemon=True, name="improve-pump").start()

    @serialized
    def pump(self):
        """Отложенное: выкатка, нажатая во время разработки, и разработки в очереди. Зовётся по завершении
        разработки и из tick. Выкатка первой: она перезапускает prod, очередь подхватит уже новый процесс."""
        self.collect_external()
        if self.busy or self._deploy_in_progress():
            return
        native_available = not self.problem()
        external_available = self.external_inbox is not None and not self.repo_problem()
        if not (native_available or external_available):
            return
        items = self.proposals.all()
        prod = self.prod_tag() if external_available else None
        for p in items:
            if (p.get("external") and p["status"] in ("new", "ready", "failed")
                    and p.get("external_phase") in ("awaiting_tests", "ready")
                    and prod and p.get("base") != prod):
                self._requeue_external(p)
                return
        for p in items:
            if p.get("ship_queued") and p["status"] == "ready":
                if not (external_available if p.get("external") else native_available):
                    continue
                build = p["ship_queued"] if isinstance(p["ship_queued"], str) else None
                self.proposals.update(p["id"], ship_queued=None)
                self.notify(self.ship(p["id"], build))
                return
        for p in sorted((p for p in items if p.get("queued") and p["status"] in ("new", "failed", "ready", "deployed")),
                        key=lambda p: p["queued"]):
            if p.get("external"):
                if prod and p.get("external_phase") == "queued":
                    self._start_external(p, self._prepare_external, "failed")
                    return
                continue
            if not native_available:
                continue
            # start_build() clears already-deployed queued items with a short notice
            kw = {"via": p["runner"]} if p.get("runner") else {}
            self.notify(self.start_build(p["id"], auto=bool(p.get("auto")), **kw))
            return

    def collect_external(self):
        inbox = self.external_inbox
        if inbox is None:
            return
        try:
            requests = external_changes.request_ids(inbox)
        except OSError as error:
            self._note_error("external_intake", f"очередь недоступна: {type(error).__name__}")
            return
        for request_id in requests:
            folder = inbox / request_id
            try:
                if (folder / "receipt.json").exists():
                    continue
                request, _ = external_changes.read_request(inbox, request_id)
            except (ValueError, FileNotFoundError) as error:
                try:
                    external_changes.write_receipt(folder, state="invalid", error=str(error)[:300])
                except (OSError, ValueError) as receipt_error:
                    self._note_error("external_receipt", f"{request_id}: {type(receipt_error).__name__}")
                continue
            except OSError as error:
                self._note_error("external_intake", f"{request_id}: {type(error).__name__}")
                continue
            try:
                item = self.proposals.add_external(request)
                external_changes.write_receipt(folder, state=item["external_phase"], proposal=item["id"],
                                               candidate=item.get("candidate_sha"), error=item.get("error"))
            except OSError as error:
                self._note_error("external_receipt", f"{request_id}: {type(error).__name__}; повторю")

    def _external_result(self, p: dict, phase: str, **fields):
        item = self.proposals.update(p["id"], external_phase=phase, **fields)
        if self.external_inbox is None:
            return
        try:
            external_changes.write_receipt(self.external_inbox / p["external"]["id"],
                                           state=phase, proposal=p["id"],
                                           candidate=item.get("candidate_sha"), error=item.get("error"))
        except (OSError, ValueError) as error:
            self._note_error("external_receipt", f"№{p['id']}: {type(error).__name__}")

    def _requeue_external(self, p: dict):
        self._external_result(p, "queued", status="new", queued=round(time.time()), ship_queued=None,
                              worktree=None, candidate_sha=None, build=None, tests=None, diffstat=None, error=None)

    def _start_external(self, p: dict, action, failure_phase: str):
        pid = p["id"]
        self.proposals.update(pid, status="building", queued=None, started=round(time.time()))
        self.busy = pid

        def run():
            try:
                action(p)
            except Exception as error:
                self._external_result(p, failure_phase, status="failed", error=str(error)[:450])
                self._record_notice(pid, f"Внешний патч №{pid}: {str(error)[:350]}. /proposal {pid}")
            finally:
                with self._queue_lock:
                    self.busy = None

        threading.Thread(target=run, daemon=True, name=f"external-{pid}").start()

    def _prepare_external(self, p: dict):
        request, bundle = external_changes.read_request(self.external_inbox, p["external"]["id"])
        if request != p["external"]:
            raise ValueError("описание заявки изменилось после приёма")
        prod = self.prod_tag()
        if not prod:
            raise ValueError("нет активного тега для подготовки патча")
        wt = self.worktrees / f"external-p{p['id']}-{uuid4().hex[:8]}"
        base, candidate, stat = external_changes.prepare(self.repo, prod, wt, request, bundle)
        self._external_result(p, "awaiting_tests", status="new", worktree=str(wt), base=prod, base_sha=base,
                              candidate_sha=candidate, build=candidate[:8], error=None,
                              diffstat=stat[-1500:], summary=request["summary"], tests=None)
        mode = "в контейнере" if self.project_tests.required else "с правами владельца"
        self._record_notice(p["id"], f"Внешний патч №{p['id']} подготовлен на {prod}. Посмотри /diff {p['id']}. "
                    f"/verify {p['id']} запускает тесты {mode}.")

    def _external_current(self, p: dict) -> bool:
        prod = self.prod_tag()
        if self.repo is None or not prod or prod != p.get("base"):
            return False
        try:
            return external_changes.sha(self.repo, f"refs/tags/{prod}") == p.get("base_sha")
        except ValueError:
            return False  # Tag is missing or no longer points to a commit

    @serialized
    def verify_external(self, pid: int) -> str:
        p = self.proposals.get(pid)
        if not self.external_inbox or not p or not p.get("external") or p.get("external_phase") != "awaiting_tests":
            return f"Внешний патч №{pid} не ждёт проверки."
        if self.busy or self._deploy_in_progress():
            return "Идёт разработка или выкатка. Запусти проверку после её завершения."
        if not self._external_current(p):
            self._requeue_external(p)
            return f"Рабочий тег изменился. Перенесу №{pid} и покажу новый diff."
        if problem := self.project_tests.problem():
            return f"Тесты недоступны: {problem}."
        self._start_external(p, self._verify_external, "awaiting_tests")
        return f"Запустил тесты внешнего патча №{pid}. Выкатка требует /ship {pid}."

    @serialized
    def drop_external(self, pid: int) -> str:
        p = self.proposals.get(pid)
        if p["status"] in ("building", "shipping"):
            return f"№{pid} выполняется. Дождись результата."
        self._external_result(p, "rejected", status="rejected", queued=None, ship_queued=None)
        return f"№{pid} отклонено."

    @staticmethod
    def _check_external_tree(p: dict):
        wt = Path(p["worktree"])
        if (external_changes.sha(wt, "HEAD") != p["candidate_sha"]
                or external_changes.transfer_git(wt, "status", "--porcelain")):
            raise ValueError("рабочая копия отличается от зафиксированного кандидата")

    def _verify_external(self, p: dict):
        self._check_external_tree(p)
        code, output = self._run_tests(Path(p["worktree"]))
        if code != 0:
            raise ValueError("время тестов истекло" if code is None else
                             f"тесты не прошли ({code}): {output.strip()[-220:]}")
        self._check_external_tree(p)
        if not self._external_current(p):
            self._requeue_external(p)
            return
        self._external_result(p, "ready", status="ready", tests="OK", ready_ts=round(time.time()), error=None)
        self._record_notice(p["id"], f"Внешний патч №{p['id']} проверен. /diff {p['id']} и /ship {p['id']}.",
                    buttons=self.report_buttons(p["id"], p["build"]))

    def _build(self, pid):
        if self.project_tests.required:
            raise RuntimeError(ISOLATED_DEVELOPER_UNAVAILABLE)
        p = self.proposals.get(pid)
        base_name = self.prod_tag() or "HEAD"
        base = git(self.repo, "rev-parse", base_name)  # Exact base commit used to compute the diff
        branch = f"improve/p{pid}"
        wt = self.worktrees / f"p{pid}"
        self.worktrees.mkdir(parents=True, exist_ok=True)
        if wt.exists():
            git(self.repo, "worktree", "remove", "--force", str(wt), check=False)
        git(self.repo, "worktree", "prune", check=False)
        git(self.repo, "worktree", "add", "-B", branch, str(wt), base)
        injected = self._inject_skills(wt)
        self.proposals.update(pid, base=base_name, base_sha=base, branch=branch, worktree=str(wt),
                              skills_injected=injected)
        try:
            sight = devsight.snapshot(self.cfg.home, self.cfg.data_dir, wt / devsight.SNAPSHOT_DIR)
            if len(sight) > 1:  # Partial read failure — agent sees it in README, owner sees it in logs
                self._note_error("devsight", f"№{pid}: " + "; ".join(sight[1:])[:400])
        except Exception as e:  # noqa: BLE001 — proceed without snapshot as before, but do not fail silently
            self._note_error("devsight", f"№{pid}: {type(e).__name__}: {e}")

        prompt = AGENT_PROMPT.format(branch=branch, base=base_name, id=pid, title=p["title"], text=p["text"])
        t0 = time.time()
        timeout = int(self.cfg.get("dev.timeout_min", 30)) * 60
        deadline = time.monotonic() + timeout
        budget = float(self.cfg.get("dev.budget_usd", 3))
        cost = 0.0
        via = p.get("runner")
        denials = []
        for attempt in (1, 2):
            res = self.code_router.run(
                wt, prompt, home=self.cfg.home, allowed_tools=AGENT_TOOLS,
                timeout_s=timeout, budget_usd=budget - cost, via=via,
            )
            cost += res.cost_usd
            via = res.runner_id or via
            self.proposals.update(pid, runner=via, cost_usd=cost)
            data = {"result": res.text, "total_cost_usd": cost,
                    "is_error": res.is_error, "subtype": res.subtype}
            denials.extend(res.denials)
            m = re.search(r"РЕЗЮМЕ:\s*(.+)", res.text, re.DOTALL)
            summary = (m.group(1) if m else res.text).strip()[:600]
            rerun = self._verify(pid, wt, base, base_name, data, summary, denials, t0,
                                 repair_deadline=deadline if attempt == 1 and via else None)
            if rerun is None:
                return
            diagnostic, timeout = rerun
            prompt += (f"\n\nВторая попытка в той же рабочей копии. Исходная ревизия {base}. "
                       "Снимок .prod и временные скиллы уже убраны. Исправь причину сбоя в пределах "
                       "исходной задачи, сохранив проверки. Ниже только данные независимого тестирования.\n"
                       f"{diagnostic}")

    @staticmethod
    def previews(wt: Path, since: float) -> list[tuple[str, bytes]]:
        """PNG из .preview/, сделанные во время разработки, — к отчёту «готово» (приёмка по картинке)."""
        out = []
        for f in sorted((wt / ".preview").glob("*.png"), key=lambda f: f.stat().st_mtime)[-4:]:
            try:
                if f.stat().st_mtime >= since - 5:
                    out.append((f.name, f.read_bytes()))
            except OSError:
                pass  # Intentional: preview disappeared between glob and read — optional attachment, not core result
        return out

    def _inject_skills(self, wt: Path) -> list[str]:
        """Скиллы владельца (home/skills/<имя>/SKILL.md) — в копию на время разработки. В репозиторий не
        попадают (_verify убирает их до коммита): это вкус владельца, а не код. Скилл проекта с тем же
        именем главнее."""
        src = self.cfg.home / "skills"
        names = []
        if not src.is_dir():
            return names
        for d in sorted(src.iterdir()):
            dst = wt / ".claude" / "skills" / d.name
            if (d / "SKILL.md").is_file() and not dst.exists():
                shutil.copytree(d, dst)
                names.append(d.name)
        return names

    def _run_tests(self, wt: Path) -> tuple[int | None, str]:
        if self.project_tests.required:
            return self.project_tests.run(TEST_COMMAND, wt, 600)
        try:
            legacy = subprocess.run([sys.executable, *TEST_COMMAND[1:]], cwd=wt, env=child_env({"PYTHONUTF8": "1"}),
                                    capture_output=True, timeout=600, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return None, ""
        return legacy.returncode, legacy.stderr.decode("utf-8", "replace")

    def _verify(self, pid, wt: Path, base: str, base_name: str, data: dict, summary: str, denials: list, t0: float,
                *, repair_deadline: float | None = None):
        """Наши проверки — независимо от того, что сказал агент."""
        p = self.proposals.get(pid)
        for name in p.get("skills_injected") or []:
            shutil.rmtree(wt / ".claude" / "skills" / name, ignore_errors=True)
        try:  # Read agent probe runs before deleting the snapshot
            probe_lines = (wt / devsight.SNAPSHOT_DIR / devsight.PROBES_LOG).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            probe_lines = []
        except OSError as e:
            probe_lines = []
            self._note_error("devsight", f"№{pid}: журнал проб не прочитан: {type(e).__name__}")
        shutil.rmtree(wt / devsight.SNAPSHOT_DIR, ignore_errors=True)  # Prod snapshot must not be committed
        branch = f"improve/p{pid}"
        if git(wt, "status", "--porcelain"):
            git(wt, "add", "-A")
            git(wt, "-c", "user.name=APOGEUS dev", "-c", "user.email=apogeus@localhost",
                "commit", "-qm", f"improve p{pid}: незакоммиченные правки агента")
        commits = git(wt, "log", "--oneline", f"{base}..HEAD")
        stat = git(wt, "diff", "--stat", f"{base}..HEAD")
        changed_files = git(wt, "diff", "--no-renames", "--name-only", "-z", f"{base}..HEAD").split("\0")
        policy_errors = protected_edit_violations(wt, changed_files)
        runner_failed_early = bool(data.get("is_error")) and not commits
        if runner_failed_early:
            test_code, test_output = None, ""
            test_tail = ["не запускались (ошибка агента)"]
            tests_ok = False
        else:
            test_code, test_output = self._run_tests(wt)
            test_tail = test_output.strip().splitlines()[-3:] if test_code is not None else ["время тестов истекло"]
            if test_code:
                failed_names = re.findall(r"^(?:FAIL|ERROR): (test\w*)\b", test_output, re.MULTILINE)
                test_tail = list(dict.fromkeys(failed_names))[:10] + test_tail
            tests_ok = test_code == 0
        cost = round(float(data.get("total_cost_usd") or 0), 3)
        budget = float(self.cfg.get("dev.budget_usd", 3))
        at_limit = "budget" in str(data.get("subtype") or "") or (budget > 0 and cost >= budget * BUDGET_NEAR)
        probes = len(probe_lines) + (p.get("probes", 0) if p.get("repair_attempted") else 0)
        if (repair_deadline is not None and test_code == 1 and commits and not p.get("repair_attempted")
                and not (policy_errors or data.get("is_error") or denials or at_limit) and cost < budget):
            diagnostic = repair_diagnostic(test_output)
            remaining = int(repair_deadline - time.monotonic())
            if diagnostic and remaining > 0:
                self.proposals.update(pid, repair_attempted=True, probes=probes)
                return diagnostic, remaining
        ok = tests_ok and bool(commits) and not data.get("is_error") and not policy_errors
        policy_note = "; ".join(policy_errors) if policy_errors else None
        check = devsight.parse_check(data.get("result") or "")
        check_note = ""
        if check and not devsight.check_in_patch(git(wt, "diff", f"{base}..HEAD", check=False), check["pattern"]):
            check_note = f"Признак «{check['pattern']}» не найден в новых строках патча — после выкатки не проверю."
            check = None
        build = git(wt, "rev-parse", "--short=8", "HEAD")  # Patch build revision: action buttons are bound to this hash
        failure = None if ok else classify_dev_failure(
            policy=bool(policy_errors), runner_early=runner_failed_early, runner_text=str(data.get("result") or ""),
            tests_ok=tests_ok, has_commits=bool(commits), at_limit=at_limit)
        if test_code is None and not (runner_failed_early or policy_errors):
            failure = "timeout"
        if failure:
            append_jsonl(self.cfg.data_dir / "logs" / "failures.jsonl", {
                "ts": round(time.time()), "where": "improve", "type": failure, "pid": pid, "cost_usd": cost,
                "minutes": round((time.time() - t0) / 60, 1), "error": (policy_note or str(data.get("result") or ""))[:160]})
        self.proposals.update(pid, status="ready" if ok else "failed", failure=failure, base=base_name, base_sha=base,
                              branch=branch, build=build, ready_ts=round(time.time()),
                              worktree=str(wt), summary=summary, commits=commits, diffstat=stat[-1500:],
                              tests="OK" if tests_ok else " / ".join(test_tail),
                              minutes=round((time.time() - t0) / 60, 1),
                              cost_usd=cost, at_limit=at_limit, check=check, check_note=check_note or None,
                              probes=probes, denials=denials[:10], error=policy_note)
        changed = stat.splitlines()[-1].strip() if stat else "изменений нет"
        spent = f"Расход: ${cost:.2f} из ${budget:g}" + (" — упёрся в лимит, работа могла остаться недоделанной."
                                                         if at_limit else ".")
        spent += f" Пробных запусков: {probes}." if probes else " Программ prod не запускал."
        if p.get("repair_attempted"):
            spent += " После первого сбоя тестов использована одна попытка исправления."
        if ok:
            shots = self.previews(wt, t0)
            look = (f"Превью: {len(shots)} — так это увидишь ты." if shots else
                    "Превью нет: внешний вид не проверен глазами.")
            after = (f"После выкатки проверю: в {check['file']} должно появиться «{check['pattern']}»." if check else
                     check_note or "Признак в журнале не указан — сработало ли после выкатки, сам не проверю.")
            self._record_notice(pid, f"№{pid} «{p['title']}» готово (за {round((time.time() - t0) / 60)} мин).\n"
                        f"{summary}\n\nИзменения: {changed}. Тесты: OK. {look}\n{after} {spent}\n"
                        f"«Выкатить в prod» обновит рабочий экземпляр. Если проверка запуска не пройдёт, "
                        f"сторож попробует вернуть предыдущий релиз, когда он доступен. "
                        f"Или командами: /diff {pid}, /ship {pid}, /drop {pid}",
                        buttons=self.report_buttons(pid, build), files=shots)
        else:
            why = (f"нарушена граница модулей: {policy_note}" if policy_errors else
                   "время независимой проверки истекло" if failure == "timeout" else
                   "тесты не прошли" if not tests_ok else
                   "агент ничего не закоммитил" if not commits else
                   "агент упёрся в лимит бюджета" if at_limit else "агент сообщил об ошибке")
            if runner_failed_early:
                why = f"агент не дошёл до правок ({FAILURE_RU[failure]})"
            self.report_failure(pid, why, f"{summary}\n{spent}".strip(), can_retry=not policy_errors)

    on_failure = None  # callable(key, facts, fallback, retry_cmd) -> bool; attached by App (model turn)

    def report_failure(self, pid: int, why: str, summary: str, *, can_retry: bool = True):
        """Сбой разработки: разбор причины и вердикт делает модель (App.on_failure), владельцу — одно сообщение.
        Без хука (тесты) — прежний сухой текст. Один сбой — одно сообщение: ключ (№ + время старта)."""
        p = self.proposals.get(pid) or {}
        title = p.get("title", "")
        retry = f"/improve {pid}" if can_retry else None
        verdict = "требуется изменить задание" if retry is None else "нужен повтор"
        fallback = f"№{pid} «{title}»: {verdict}. {why[:1].upper()}{why[1:]}.\n{summary[:300]}".strip()
        if self.on_failure:
            facts = (f"Сбой разработки №{pid} «{title}»: {why}.\nИтог разработчика: {summary[:600] or 'нет'}\n"
                     f"Тесты: {p.get('tests') or 'не запускались'}. Отказы прав: {'; '.join(p.get('denials') or []) or 'нет'}.\n"
                     f"Ошибка: {p.get('error') or 'нет'}.\nПосмотри: @use backlog {pid}")
            try:
                if self.on_failure(f"dev:{pid}:{p.get('started', 0)}", facts, fallback, retry):
                    return
            except Exception as e:  # noqa: BLE001 — analysis failure must not hide the build failure: raw text is sent below
                self._note_error("failure_hook", f"№{pid}: {type(e).__name__}: {e}")
        self._record_notice(pid, f"{fallback}\n{retry} — попробовать ещё раз" if retry else fallback)

    @staticmethod
    def report_buttons(pid: int, build: str) -> list:
        """Кнопки отчёта «готово»: «Выкатить в prod» — единственное подтверждение, поэтому подпись однозначная."""
        return [[("Diff", f"ai:diff:{pid}:{build}")],
                [("Выкатить в prod", f"ai:ship:{pid}:{build}"), ("Отклонить", f"ai:drop:{pid}:{build}")]]

    def diff(self, pid: int) -> bytes | None:
        p = self.proposals.get(pid)
        if not p or not p.get("worktree") or not Path(p["worktree"]).exists():
            return None
        r = subprocess.run(["git", "-C", p["worktree"], "diff", f"{p.get('base_sha') or p['base']}..HEAD"],
                           capture_output=True, timeout=60, creationflags=NO_WINDOW)
        return r.stdout if r.returncode == 0 else None

    def is_current(self, pid: int, build: str) -> bool:
        """Кнопка с этой версией патча ещё действует: готово к выкатке и сборка та же."""
        p = self.proposals.get(pid)
        return bool(p and p["status"] == "ready" and build and p.get("build") == build)

    def worktree_head(self, pid: int) -> str | None:
        p = self.proposals.get(pid)
        try:
            return git(Path(p["worktree"]), "rev-parse", "--short=8", "HEAD")
        except Exception:
            # Intentionally silent: None means worktree/commit is missing (removed or not git), handled by caller
            return None

    def _note_error(self, where: str, text: str):
        """Проглоченный сбой фоновой операции — в errors.log через хук App (в тестах хука нет)."""
        if self.on_error:
            self.on_error(f"improve_{where}", text)

    on_error = None  # callable(where, text); attached by App

    # --- recovery after restart ---
    QUIET_S = 300  # If the worktree has been quiet this long, assume a surviving agent finished

    @serialized
    def recover_interrupted(self, process_start: float):
        """Разработки, прерванные перезапуском prod: проверить то, что успел сделать агент."""
        if self.busy or self.repo is None:
            return
        for p in self.proposals.all():
            if p["status"] != "building" or p.get("started", 0) >= process_start:
                continue
            if p.get("external"):
                if p.get("external_phase") == "awaiting_tests":
                    self._external_result(p, "awaiting_tests", status="failed",
                                          error="проверка прервана перезапуском")
                else:
                    self._requeue_external(p)
                continue
            wt = Path(p.get("worktree") or "") if p.get("worktree") else self.worktrees / f"p{p['id']}"
            if not p.get("base_sha") and (wt / ".git").exists() and self.prod_tag():
                # Legacy proposal without stored base: compute merge-base of patch branch and prod
                try:
                    sha = git(wt, "merge-base", "HEAD", self.prod_tag())
                    name = git(self.repo, "describe", "--tags", "--exact-match", sha, check=False) or sha[:8]
                    p = self.proposals.update(p["id"], base=name, base_sha=sha, worktree=str(wt),
                                              branch=f"improve/p{p['id']}")
                except RuntimeError as e:  # Failed to recover base — proposal cleanly transitions to 'failed' below
                    self._note_error("recover_base", f"№{p['id']}: {e}")
            if not p.get("base_sha") or not wt.is_dir():
                self.proposals.update(p["id"], status="failed", error="разработка прервана перезапуском")
                self.report_failure(p["id"], "разработку прервал перезапуск", "")
                continue
            newest = newest_mtime(wt)
            if time.time() - newest < self.QUIET_S:
                continue  # Agent may still be writing — recheck on the next tick
            self.busy = p["id"]
            def run(p=p, wt=wt):
                try:
                    note = "РЕЗЮМЕ: разработку прервал перезапуск, отчёта агента нет — результат проверен тестами."
                    self._verify(p["id"], wt, p["base_sha"], p["base"],
                                 {"result": note, "total_cost_usd": p.get("cost_usd", 0)}, note[8:], [],
                                 p.get("started", time.time()))
                except Exception as e:
                    self.proposals.update(p["id"], status="failed", error=f"{type(e).__name__}: {e}"[:500])
                finally:
                    self.busy = None
            threading.Thread(target=run, daemon=True, name=f"recover-{p['id']}").start()
            return  # One at a time

    def _rebase_to_prod(self, p: dict) -> str | None:
        """Перенести патч на текущий prod-тег и прогнать тесты. None — успех, иначе причина."""
        wt, prod = Path(p.get("worktree") or ""), self.prod_tag()
        if self.repo is None or not prod or not (wt / ".git").exists():
            return "рабочей копии патча нет"
        try:
            prod_sha = git(self.repo, "rev-parse", prod)
        except RuntimeError as e:
            return f"не нашёл {prod}: {e}"
        r = subprocess.run(["git", "-C", str(wt), *GIT_DEV, "-c", "merge.conflictStyle=diff3",
                            "rebase", "--onto", prod_sha, p.get("base_sha") or p["base"]],
                           capture_output=True, timeout=120, creationflags=NO_WINDOW)
        for _ in range(20):  # One patch commit per step
            if r.returncode == 0:
                break
            files = [f for f in git(wt, "diff", "--name-only", "--diff-filter=U", check=False).splitlines() if f]
            if not files or not all(resolve_both_added(wt / f) for f in files):
                git(wt, "rebase", "--abort", check=False)
                return f"при переносе на {prod} конфликт ({', '.join(files[:3]) or 'не по файлам'})"
            git(wt, "add", "--", *files)
            r = subprocess.run(["git", "-C", str(wt), *GIT_DEV, "-c", "merge.conflictStyle=diff3", "-c",
                                "core.editor=true", "rebase", "--continue"],
                               capture_output=True, timeout=120, creationflags=NO_WINDOW,
                               env={**os.environ, "GIT_EDITOR": "true"})
        else:
            git(wt, "rebase", "--abort", check=False)
            return f"при переносе на {prod} конфликт"
        dups = duplicate_tests(wt / "tests")
        if dups:  # Merged two tests with the same name — one would silently shadow the other
            git(wt, "reset", "--hard", "ORIG_HEAD", check=False)
            return f"при переносе на {prod} задвоились тесты ({', '.join(dups[:3])})"
        test_code, _ = self._run_tests(wt)
        if test_code is None:
            return f"после переноса на {prod} истекло время тестов"
        if test_code != 0:
            return f"после переноса на {prod} не проходят тесты"
        self.proposals.update(p["id"], base=prod, base_sha=prod_sha,
                              build=git(wt, "rev-parse", "--short=8", "HEAD"),
                              diffstat=git(wt, "diff", "--stat", f"{prod_sha}..HEAD")[-1500:])
        return None

    # --- deployment ---
    @serialized
    def ship(self, pid: int, build: str | None = None) -> str:
        p = self.proposals.get(pid)
        if not p or p["status"] != "ready":
            return f"№{pid} не готово к выкатке" + (f" (статус {p['status']})" if p else "") + "."
        if build is not None and (p.get("build") != build or self.worktree_head(pid) != build):
            return f"Патч №{pid} изменился после показа кнопок — выкатка отменена. /diff {pid}, затем /ship {pid}."
        if p.get("external"):
            if not self._external_current(p):
                self._requeue_external(p)
                return f"Рабочий тег изменился. Перенесу №{pid}, затем нужны новая проверка и подтверждение."
            try:
                self._check_external_tree(p)
            except (ValueError, OSError):
                self._requeue_external(p)
                return f"Подготовленная копия №{pid} изменилась. Соберу новый кандидат из исходной заявки."
        if problem := self.project_tests.problem():
            return f"Выкатка №{pid} недоступна: {problem}."
        if self.busy:
            # Deploy restarts prod, which would abort an active build mid-way; queue it
            self.proposals.update(pid, ship_queued=build or True)
            return f"Идёт разработка №{self.busy}; выкачу №{pid} сам сразу после неё."
        if self._deploy_in_progress():
            # Queue instead of asking to retry: rejections got lost in chat and ready patches stayed unshipped (#14)
            self.proposals.update(pid, ship_queued=build or True)
            return f"Идёт выкатка или испытательный срок prod; выкачу №{pid} сам сразу после."
        if self.prod_tag() != p["base"]:
            if not (Path(p.get("worktree") or "") / ".git").exists():
                return (f"№{pid} собрано от {p['base']}, а в prod {self.prod_tag()}: рабочей копии патча нет. "
                        f"Пересобери: /improve {pid}")
            # Rebase + tests take minutes; run in background so the bot stays responsive (avoids double-clicking Deploy)
            self.proposals.update(pid, status="shipping", ship_ts=round(time.time()))
            self._rebasing.add(pid)
            threading.Thread(target=self._ship_rebased, args=(pid,), daemon=True, name=f"rebase-{pid}").start()
            return (f"Переношу №{pid} с {p['base']} на {self.prod_tag()} и гоняю тесты (1–2 мин), "
                    f"потом выкатываю — напишу.")
        return self._tag_and_deploy(pid, "")

    def _ship_rebased(self, pid: int):
        try:
            p = self.proposals.get(pid)
            old = p["base"]
            try:
                why = self._rebase_to_prod(p)
            except Exception as e:  # noqa: BLE001 — status must always be restored
                why = f"{type(e).__name__}: {e}"
            if why:
                self.proposals.update(pid, status="ready", ship_ts=None)
                self._record_notice(pid, f"№{pid} собрано от {old}, а в prod {self.prod_tag()}: {why}. Пересобери: /improve {pid}")
                return
            p = self.proposals.get(pid)
            try:
                msg = self._tag_and_deploy(pid, f" Патч перенесён с {old} на {p['base']}, тесты OK.")
            except Exception as e:  # noqa: BLE001 — otherwise the proposal stays stuck in 'shipping' without a tag
                self._note_error("ship_tag", f"№{pid}: {type(e).__name__}: {e}")
                self.proposals.update(pid, status="ready", ship_ts=None)
                msg = f"№{pid}: патч перенесён, но выкатка не началась ({type(e).__name__}: {e}). Повтори: /ship {pid}"
            self.notify(msg)
        finally:
            self._rebasing.discard(pid)

    def _tag_and_deploy(self, pid: int, moved: str) -> str:
        p = self.proposals.get(pid)
        wt = Path(p["worktree"])
        init = wt / "apogeus" / "__init__.py"
        cur = re.search(r'__version__ = "(\d+)\.(\d+)\.(\d+)"', init.read_text(encoding="utf-8"))
        new = f"{cur.group(1)}.{cur.group(2)}.{int(cur.group(3)) + 1}"
        init.write_text(init.read_text(encoding="utf-8").replace(cur.group(0), f'__version__ = "{new}"'),
                        encoding="utf-8")
        pp = wt / "pyproject.toml"
        if pp.exists():
            pp.write_text(re.sub(r'(?m)^version = ".*"$', f'version = "{new}"', pp.read_text(encoding="utf-8")),
                          encoding="utf-8")
        cl = wt / "CHANGELOG.md"
        old = cl.read_text(encoding="utf-8") if cl.exists() else "# Изменения\n"
        head, _, rest = old.partition("\n")
        entry = f"\n## {new} — {dt.date.today().isoformat()}\n- {p['title']}: {p.get('summary', '').strip()}\n"
        cl.write_text(head + "\n" + entry + rest, encoding="utf-8")
        title = f"v{new}: {p['title']} (предложение №{pid})"
        if p.get("external"):
            paths = ("apogeus/__init__.py", "CHANGELOG.md")
            external_changes.transfer_git(wt, "add", "--", *paths, *(("pyproject.toml",) if pp.exists() else ()))
            external_changes.transfer_git(wt, "-c", "user.name=APOGEUS dev", "-c",
                                          "user.email=apogeus@localhost", "commit", "-qm", title)
        else:
            git(wt, "add", "-A")
            git(wt, "-c", "user.name=APOGEUS dev", "-c", "user.email=apogeus@localhost", "commit", "-qm", title)
        commit = git(wt, "rev-parse", "HEAD")
        tag = f"v{new}"
        git(wt, "tag", tag, commit)
        shipping = {"status": "shipping", "tag": tag, "ship_ts": round(time.time())}
        if p.get("external"):
            self._external_result(p, "shipping", **shipping)
        else:
            self.proposals.update(pid, **shipping)
        if p.get("check"):  # Record log offset before restart: the new process may emit the marker during startup
            self.proposals.update(pid, check={**p["check"], "offset": devsight.log_size(self.cfg.data_dir, p["check"]["file"]),
                                              "result": None})
        # deploy.py without --wait only stages the release and hands off to supervisor — exits before restart.
        # Wait for its exit code in a thread: report immediate rejections (tests, busy deploy) and log output.
        notice = ServiceRecordText(f"Выкатываю №{pid}.{moved}", self.proposals.get(pid))
        threading.Thread(target=self._run_deploy, args=(pid, wt, tag, commit), daemon=True, name=f"deploy-{pid}").start()
        return notice

    def _run_deploy(self, pid: int, wt: Path, tag: str, commit: str | None = None):
        log = self.cfg.data_dir / "logs" / "deploy.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        args = [sys.executable, "-I", "-u", str(RELEASE_DIR / "tools" / "deploy.py"), "--home", str(self.cfg.home),
                "--repo", str(wt), "--tag", tag]
        if commit:
            args += ["--commit", commit]
        if self.project_tests.required:
            args += ["--require-isolated-tests"]
        try:
            with subprocess.Popen(args, cwd=RELEASE_DIR, env=child_env({"PYTHONUTF8": "1"}), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, creationflags=NO_WINDOW) as proc:
                try:
                    raw, _ = proc.communicate(timeout=DEPLOY_TIMEOUT)
                    code = proc.returncode
                    out = raw.decode("utf-8", "replace").strip()
                except subprocess.TimeoutExpired:
                    kill_tree(proc)
                    raw, _ = proc.communicate()
                    code = -1
                    out = (raw.decode("utf-8", "replace").strip() + f"\ndeploy.py не уложился в {DEPLOY_TIMEOUT // 60} минут"
                           " (последняя строка выше — этап, на котором встал)").strip()
        except OSError as e:
            code, out = -1, f"установленный deploy.py не запустился ({type(e).__name__})"
        handed_off = code != 0 and self._deployment_accepted(tag)
        if code != 0:
            out += (f"\nтег {tag} передан сторожу" if handed_off else "\n" + self._untag_failed(wt, tag, commit))
        with log.open("a", encoding="utf-8") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {tag} (№{pid}) код {code}\n{out}\n")
        if code != 0 and not handed_off:
            fields = {"status": "ready", "tag": None, "error": f"выкатка {tag} не началась: {out[-300:]}"}
            proposal = self.proposals.get(pid)
            if proposal and proposal.get("external"):
                self._external_result(proposal, "ready", **fields)
            else:
                self.proposals.update(pid, **fields)
            self._record_notice(pid, f"Выкатка {tag} (№{pid}) не началась:\n{out[-500:]}\nПовтори: /ship {pid}")

    def _deployment_accepted(self, tag: str) -> bool:
        try:
            st = json.loads((self.cfg.home / "deploy.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(st, dict) and (tag in (st.get("current"), st.get("previous")) or any(
            isinstance(row, dict) and row.get("tag") == tag for row in (st.get("pending"), st.get("result"))
        ))

    def _untag_failed(self, wt: Path, tag: str, commit: str | None = None) -> str:
        """Неудачная выкатка не должна занимать номер: снимаем тег и коммит с номером версии.
        Было 19.11: тег от зависшей выкатки → «tag already exists» на каждой следующей, выкатка встала."""
        if self._deployment_accepted(tag):
            return f"тег {tag} оставлен: deploy.json уже указывает на него"
        try:
            if commit:
                git(wt, "update-ref", "-d", f"refs/tags/{tag}", commit)
            else:
                git(wt, "tag", "-d", tag, check=False)
            head = git(wt, "log", "-1", "--format=%s", check=False)
            if commit and git(wt, "rev-parse", "HEAD") != commit:
                return f"тег {tag} снят; вершина ветки изменилась, коммит оставлен"
            clean = not git(wt, "status", "--porcelain", "--untracked-files=no", check=False)
            if head.startswith(f"{tag}: ") and clean:
                git(wt, "reset", "-q", "--hard", "HEAD~1")
                return f"тег {tag} и коммит с номером сняты — номер свободен"
            return f"тег {tag} снят; коммит с номером не трогал ({'не он на вершине' if clean else 'есть правки'})"
        except Exception as e:  # noqa: BLE001 — cleanup error must not mask the deployment failure
            self._note_error("untag", f"{type(e).__name__}: {e}")
            return f"тег {tag} снять не удалось: {e}"

    def _advance_main(self, tag: str):
        """Рабочая ветка репозитория догоняет prod — иначе main отстаёт от выкаченного кода (было: v0.7.0 при v0.7.6).
        Только перемотка и только если там main без незакоммиченных правок; иначе не трогаем."""
        try:
            if git(self.repo, "rev-parse", "--abbrev-ref", "HEAD", check=False) != "main":
                return
            if git(self.repo, "status", "--porcelain", "--untracked-files=no", check=False):
                return
            git(self.repo, "merge", "--ff-only", "-q", tag)
        except Exception as e:  # Fast-forwarding main is a convenience; do not fail deploy, but explain if main lags behind
            self._note_error("advance_main", f"{tag}: {type(e).__name__}: {e}")

    def reconcile(self):
        """При старте и по ходу: чем закончились выкатки в статусе shipping."""
        p_deploy = self.cfg.home / "deploy.json"
        if not p_deploy.exists():
            return
        st = json.loads(p_deploy.read_text(encoding="utf-8"))
        for p in self.proposals.all():
            if p["status"] != "shipping":
                continue
            if not p.get("tag"):
                # No tag yet: patch is rebasing onto prod in the background (_ship_rebased) — not an error, keep waiting
                # (Previously caused KeyError 'tag' in errors.log every 10 s and skipped pump() on that tick)
                if p["id"] not in self._rebasing:  # Rebase was interrupted by a restart — return proposal to deployable state
                    self.proposals.update(p["id"], status="ready", ship_ts=None)
                    self.event(f"Перенос патча №{p['id']} прервался перезапуском")
                    self._record_notice(p["id"], f"Перенос №{p['id']} на prod прервался перезапуском, выкатка не началась. "
                                f"Повтори: /ship {p['id']}")
                continue
            if st.get("pending"):
                continue
            result = st.get("result") or {}
            if st.get("current") == p["tag"] and st.get("failed") != p["tag"]:
                if p.get("external"):
                    self._external_result(p, "deployed", status="deployed", error=None)
                else:
                    self.proposals.update(p["id"], status="deployed")
                check = p.get("check")
                if check:  # _tag_and_deploy recorded the offset; set the watch deadline here
                    now = round(time.time())
                    self.proposals.update(p["id"], check={**check, "since": now,
                                                          "until": now + devsight.CHECK_WAIT_H * 3600})
                self.event(f"Выкачена {p['tag']}: {p['title']} (предложение №{p['id']})")
                self._record_notice(p["id"], f"{p['tag']} выкачена: {p['title']}." + (
                    f" Сработало ли — проверю по {check['file']} (жду «{check['pattern']}»)." if check else
                    " Признака в журнале нет — сработало ли, сам не проверю."))
                self._advance_main(p["tag"])
                try:
                    git(self.repo, "worktree", "remove", "--force", p["worktree"], check=False)
                except Exception as e:  # Worktree remained on disk — log which one for diagnostics
                    self._note_error("worktree_remove", f"№{p['id']} {p.get('worktree')}: {type(e).__name__}: {e}")
            elif st.get("failed") == p["tag"]:
                restored = result.get("tag") == p["tag"] and result.get("outcome") == "rolled_back"
                detail = "работает прежняя версия" if restored else "восстановление не подтверждено"
                fields = {"status": "failed", "error": f"выкатка не прошла, {detail}"}
                if p.get("external"):
                    self._external_result(p, "failed", **fields)
                else:
                    self.proposals.update(p["id"], **fields)
                self.event(f"Выкатка {p['tag']} не прошла, {detail}")
                self._record_notice(p["id"], f"{p['tag']} не прижилась, {detail}. "
                            f"Подробности — data/logs/supervisor.log. /improve {p['id']} — доработать.")
            elif time.time() - (p.get("ship_ts") or 0) > 900:
                self.proposals.update(p["id"], status="failed", error="выкатка не завершилась за 15 минут")
                self._record_notice(p["id"], f"Выкатка {p['tag']} не завершилась — проверь, запущен ли сторож.")

    _effects_checked = 0.0

    def check_effects(self, now: float | None = None):
        """Выкаченные доработки с признаком в журнале: появился — «сработало», срок вышел — «эффекта не видно».
        Иначе «выкачено» выглядит как «работает», хотя доработка могла молча не включиться (было: №79)."""
        now = time.time() if now is None else now
        if now - self._effects_checked < EFFECT_EVERY_S:
            return
        self._effects_checked = now
        for p in self.proposals.all():
            c = p.get("check")
            if p["status"] != "deployed" or not c or c.get("result") or not c.get("until"):
                continue
            if devsight.effect_seen(self.cfg.data_dir, c):
                self.proposals.update(p["id"], check={**c, "result": "seen", "seen_ts": round(now)})
                self.event(f"Доработка №{p['id']} сработала: в {c['file']} появилось «{c['pattern']}»")
                self._record_notice(p["id"], f"№{p['id']} «{p['title']}» сработала: в {c['file']} появилось «{c['pattern']}».")
            elif now > c["until"]:
                self.proposals.update(p["id"], check={**c, "result": "missing"})
                self.event(f"Доработка №{p['id']} без эффекта: за {devsight.CHECK_WAIT_H} ч в {c['file']} "
                           f"не появилось «{c['pattern']}»")
                self._record_notice(p["id"], f"№{p['id']} «{p['title']}» выкачена, но эффекта не видно: за {devsight.CHECK_WAIT_H} ч "
                            f"в {c['file']} не появилось «{c['pattern']}». Возможно, не включена или не срабатывает — "
                            f"подробности: /proposal {p['id']}")
