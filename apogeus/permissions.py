"""Диспетчер действий: права по обратимости + уровни риска (ARCHITECTURE §4).

Порядок проверок у каждого действия фиксирован: лимит частоты → права → подтверждение.

Права (Level):
0 FREE    — молча
1 REPORT  — сделать и сообщить
2 ASK     — нужно подтверждение владельца (или постоянное разрешение из data/state/grants.json)

Риск (Risk) решает, как спрашивать, когда Level = ASK:
TRIVIAL — делается сразу
LOW     — спросить один раз, выбор запоминается
MEDIUM  — спрашивать каждый раз, пока владелец не нажал «Всегда»
HIGH    — обычное действие не запоминается. Для PublicRead приложение может отдельно
          разрешить GET к конкретному пути с заданным набором имён параметров.

Выбор хранится по ключу «имя действия + отпечаток» в data/state/choices.json. «Всегда» ставит только
нажатие владельца (`confirm(pid, always=True)` вызывает кнопка), сам ассистент права не расширяет.
Действие, вызванное внешним контентом, всегда HIGH. Нужно подтверждение, а канала нет — отказ.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit


class Level(IntEnum):
    FREE = 0
    REPORT = 1
    ASK = 2


class Risk(IntEnum):
    TRIVIAL = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3


RISK_WORDS = {Risk.TRIVIAL: "обычное действие", Risk.LOW: "низкий риск",
              Risk.MEDIUM: "средний риск", Risk.HIGH: "высокий риск"}


@dataclass
class Action:
    name: str                 # Stable permission identifier, e.g. 'disk.cleanup_temp'
    level: Level
    description: str          # Human-readable description of what will happen
    run: Callable[[], str]    # Executes the action and returns a summary
    external: bool = False    # Triggered by external/untrusted content
    terse: bool = False       # After confirmation, show only run() output without a 'Done: ...' prefix
    risk: Risk | None = None  # Default when omitted: MEDIUM (external is always HIGH)
    fingerprint: str | None = None  # Scope of what is being approved; defaults to a fingerprint of description
    created: float = field(default_factory=time.time)


@dataclass
class PublicRead(Action):
    """A gateway-validated GET. Only the owner API may save its explicit scope."""
    url: str = ""
    title: str = ""
    refresh_for: tuple[str, str, int] | None = None

    @property
    def scope(self):
        parsed = urlsplit(self.url)
        endpoint = "GET https://" + parsed.hostname + (parsed.path or "/")
        if not parsed.query:
            return endpoint
        # Never normalize an ambiguous query into a broader permission.
        names = []
        for field in parsed.query.split("&"):
            key, eq, value = field.partition("=")
            if (not eq or not re.fullmatch(r"[a-zA-Z0-9_.~-]+", key) or key in names
                    or ";" in value or re.search(r"%(?:26|3b)", value, re.I)):
                return None
            names.append(key)
        return endpoint + "?" + "&".join(key + "=…" for key in sorted(names))

    @property
    def read_key(self):
        return "public_data.get|https:" + hashlib.sha256(self.scope.encode()).hexdigest()


@dataclass
class Outcome:
    status: str               # done | reported | pending | failed
    text: str
    pending_id: int | None = None


class Permissions:
    PENDING_TTL_S = 24 * 3600
    RATE_MAX = 120            # Max actions of the same name per window
    RATE_WINDOW_S = 3600

    def __init__(self, data_dir: Path, on_problem: Callable[[str, str], None] | None = None):
        self.grants_path = data_dir / "state" / "grants.json"
        self.choices_path = data_dir / "state" / "choices.json"
        self._lock = threading.RLock()
        self.pending: dict[int, Action] = {}
        self._calls: dict[str, deque] = {}
        self.on_problem = on_problem
        # Whether a channel exists to ask the owner; if not, actions needing confirmation are denied
        self.channel: Callable[[], bool] = lambda: True

    # --- storage ---
    def grants(self) -> set[str]:
        if not self.grants_path.exists():
            return set()
        return set(json.loads(self.grants_path.read_text(encoding="utf-8")))

    def _choices(self) -> dict:
        try:
            data = json.loads(self.choices_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:  # Do not fail silently on corrupt file; clear saved approvals and ask again
            if self.on_problem:
                self.on_problem("choices", f"{type(e).__name__}: {e}")
            return {}

    def _save_choices(self, data: dict) -> None:
        self._save(self.choices_path, data)

    @staticmethod
    def _save(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        for i in range(5):  # Windows: another process may be reading the file concurrently
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05 * (i + 1))
        os.replace(tmp, path)

    def _entries(self):
        for key, rec in self._choices().items():
            if not isinstance(rec, dict):
                continue
            name = key.partition("|")[0]
            token = hashlib.sha256(json.dumps([key, rec], sort_keys=True).encode()).hexdigest()
            yield key, dict(id=token, name=name, kind="choice", description=rec.get("description", name),
                            ts=rec.get("ts"), scope=rec.get("scope"))
        for name in sorted(self.grants()):
            token = hashlib.sha256(("grant:" + name).encode()).hexdigest()
            yield name, dict(id=token, name=name, kind="grant", description=name)

    def saved(self):
        with self._lock:
            return sorted((entry for _, entry in self._entries()), key=lambda e: e.get("ts") or 0, reverse=True)

    def revoke(self, token):
        """Only remove an existing grant. Never accept a permission name or prefix from a client."""
        with self._lock:
            for key, entry in self._entries():
                if entry["id"] != token:
                    continue
                if entry["kind"] == "grant":
                    self._save(self.grants_path, sorted(self.grants() - {key}))
                else:
                    records = self._choices()
                    del records[key]
                    self._save_choices(records)
                return entry
        return None

    # --- evaluation ---
    def effective_level(self, action: Action) -> Level:
        if self.effective_risk(action) == Risk.HIGH:
            return Level.ASK
        if action.level == Level.ASK and action.name in self.grants():
            return Level.REPORT
        return action.level

    @staticmethod
    def effective_risk(action: Action) -> Risk:
        if action.external:
            return Risk.HIGH  # External content is never remembered
        return Risk(action.risk) if action.risk is not None else Risk.MEDIUM

    @staticmethod
    def key(action: Action) -> str:
        fp = action.fingerprint
        if fp is None:
            fp = hashlib.sha1(action.description.encode("utf-8")).hexdigest()[:12]
        return f"{action.name}|{fp}"

    def remembered(self, action: Action) -> bool:
        if isinstance(action, PublicRead):
            if not action.scope:
                return False
            rec = self._choices().get(action.read_key)
            return isinstance(rec, dict) and rec.get("scope") == action.scope
        rec = self._choices().get(self.key(action))
        return bool(rec) and rec.get("risk") == int(self.effective_risk(action)) \
            and self.effective_risk(action) in (Risk.LOW, Risk.MEDIUM)

    def forget(self, name_prefix: str = "") -> int:
        with self._lock:
            data = self._choices()
            gone = [k for k in data if k.startswith(name_prefix)]
            for k in gone:
                del data[k]
            if gone:
                self._save_choices(data)
            return len(gone)

    def _rate_ok(self, action: Action) -> bool:
        now = time.time()
        q = self._calls.setdefault(action.name, deque())
        while q and now - q[0] > self.RATE_WINDOW_S:
            q.popleft()
        if len(q) >= self.RATE_MAX:
            return False
        q.append(now)
        return True

    # --- submission ---
    def submit(self, action: Action) -> Outcome:
        # 1. Rate limit
        if not self._rate_ok(action):
            return Outcome("failed", f"Слишком часто: {action.description}\nПодожди немного, это защита от зацикливания.")
        # 2. Policy level
        level = self.effective_level(action)
        if level != Level.ASK:
            return self._execute(action, report=level == Level.REPORT)
        # 3. Confirmation based on risk level
        risk = self.effective_risk(action)
        if risk == Risk.TRIVIAL or self.remembered(action):
            return self._execute(action, report=True)
        if not self.channel():
            return Outcome("failed", f"Отклонено: {action.description}\nНужно твоё подтверждение, а спросить сейчас негде.")
        self._purge()
        # Pending confirmations live in memory, while buttons and commands outlive restarts.
        # A 6-digit random code is easy to read and type (/yes 482917), and prevents
        # an old code from matching a newly created action after a restart.
        pid = 100_000 + secrets.randbelow(900_000)
        while pid in self.pending:
            pid = 100_000 + secrets.randbelow(900_000)
        self.pending[pid] = action
        return Outcome("pending", f"Нужно подтверждение [{pid}]: {action.description}\n"
                                  f"{self.caption(pid)}\n"
                                  f"/yes {pid} — выполнить, /no {pid} — отменить", pid)

    def _purge(self) -> None:
        now = time.time()
        for pid in [p for p, a in self.pending.items() if now - a.created > self.PENDING_TTL_S]:
            del self.pending[pid]

    def can_always(self, pid: int) -> bool:
        """Кнопка «Всегда» — только для низкого и среднего риска не из внешнего контента."""
        a = self.pending.get(pid)
        return a is not None and self.effective_risk(a) in (Risk.LOW, Risk.MEDIUM)

    def caption(self, pid: int) -> str:
        a = self.pending.get(pid)
        if a is None:
            return ""
        return f"Риск: {RISK_WORDS[self.effective_risk(a)].replace(' риск', '')}."

    def _execute(self, action: Action, report: bool) -> Outcome:
        try:
            result = action.run()
        except Exception as e:  # Module action failed — report the error instead of failing silently
            return Outcome("failed", f"Не получилось: {action.description}\n{type(e).__name__}: {e}")
        if report and action.terse and result:
            return Outcome("reported", result)
        if report:
            return Outcome("reported", f"Сделано: {action.description}" + (f"\n{result}" if result else ""))
        return Outcome("done", result or "")

    def _take(self, pid: int) -> Action | None:
        action = self.pending.pop(pid, None)
        if action and time.time() - action.created > self.PENDING_TTL_S:
            return None
        return action

    def confirm(self, pid: int, always: bool = False, *, save_read=False, once=False) -> Outcome:
        """always=True приходит только от кнопки владельца «Всегда» (/yes N его не ставит)."""
        action = self._take(pid)
        if action is None:
            return Outcome("failed", f"Запроса [{pid}] нет или он устарел.")
        risk = self.effective_risk(action)
        # An explicit "once" never persists. A public GET has a separate owner-only scope.
        persist_read = save_read and isinstance(action, PublicRead) and bool(action.scope)
        outcome = self._execute(action, report=True)
        if outcome.status != "failed" and (persist_read or (risk == Risk.LOW and not once)
                                           or (risk == Risk.MEDIUM and always)):
            rec = dict(risk=int(risk), ts=int(time.time()), description=action.description,
                       generation=secrets.token_hex(12))
            key = self.key(action)
            if persist_read:
                rec.update(scope=action.scope, description=action.title)
                key = action.read_key
            with self._lock:
                data = self._choices()
                data[key] = rec
                self._save_choices(data)
        return outcome

    def reject(self, pid: int) -> Outcome:
        action = self._take(pid)
        if action is None:
            return Outcome("failed", f"Запроса [{pid}] нет или он устарел.")
        return Outcome("done", f"Отменено: {action.description}")

    def list_pending(self) -> list[tuple[int, str]]:
        self._purge()
        return [(pid, a.description) for pid, a in self.pending.items()]
