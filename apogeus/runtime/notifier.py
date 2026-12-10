"""Сообщения по своей инициативе (ARCHITECTURE §10): лимит в день и тихие часы.

Срочное (urgent) уходит сразу. Остальное — если не тихие часы и лимит не выбран,
иначе копится в дайджест, который отправляется одним сообщением при первой возможности.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..personality import in_quiet_hours


_message_source = ContextVar("message_source", default=None)


class BulletinText(str):
    """Редакционная сводка. Текст пригоден и для каналов без графических шапок."""


def current_message_source() -> dict:
    """Source of the notification being dispatched through a text-only callback."""
    return dict(_message_source.get() or {"kind": "system"})


@contextmanager
def message_source(source):
    token = _message_source.set(source)
    try:
        yield
    finally:
        _message_source.reset(token)


def owner_timezone(value: str):
    """Local time, installed IANA rules, or a portable offset (also on Windows)."""
    if value == "local":
        return None
    if value == "UTC":
        return dt.timezone.utc
    if match := re.fullmatch(r"UTC([+-])([0-9]{2}):([0-9]{2})", value):
        hours, minutes = int(match[2]), int(match[3])
        if minutes < 60 and hours * 60 + minutes <= 14 * 60:
            offset = dt.timedelta(hours=hours, minutes=minutes)
            return dt.timezone(offset if match[1] == "+" else -offset)
        raise ValueError("invalid UTC offset")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("unknown time zone") from None


def owner_time(now, style):
    zone = style.get("routine_timezone")
    return now.astimezone(owner_timezone(zone)) if zone else now


class Notifier:
    def __init__(self, data_dir: Path, style: Callable[[], dict], send: Callable[[str], None] | None = None,
                 now: Callable[[], dt.datetime] = dt.datetime.now):
        self.path = data_dir / "state" / "notify.json"
        self.style = style
        self.send = send
        self.send_digest = None
        self.now = now
        self._lock = threading.RLock()

    def _state(self) -> dict:
        st = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        today = owner_time(self.now(), self.style()).date().isoformat()
        if st.get("date") != today:
            st = {"date": today, "sent": 0, "queue": st.get("queue", []), "queue_id": st.get("queue_id"),
                  "single_bulletin": st.get("single_bulletin", False),
                  "queue_source": st.get("queue_source"), "deferred": st.get("deferred", [])}
        return st

    def _save(self, st: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def _can_send(self, st: dict) -> bool:
        s = self.style()
        n = owner_time(self.now(), s)
        quiet = in_quiet_hours(s.get("quiet_hours", "01:00-10:00"), n.hour * 60 + n.minute)
        return self.send is not None and not quiet and st["sent"] < int(s.get("initiative_per_day", 3))

    def hold_reflection(self, reply, encode) -> bool:
        """A routine applies to unsolicited reports only, before directives or history are written."""
        with self._lock:
            style = self.style()
            mode = style.get("initiative_mode")
            if not mode:
                return False
            if mode == "quiet":
                return True
            now = owner_time(self.now(), style)
            st = self._state()
            if in_quiet_hours(style["quiet_hours"], now.hour * 60 + now.minute):
                payload = encode(reply)
                pending = st.setdefault("deferred", [])
                if payload not in pending:
                    pending.append(payload)
                    self._save(st)
                return True
            return False

    def release_reflections(self, enqueue):
        with self._lock:
            st = self._state()
            pending = st.get("deferred", [])
            if not pending:
                return
            style = self.style()
            if style.get("initiative_mode") == "quiet":
                st["deferred"] = []
                self._save(st)
                return
            now = owner_time(self.now(), style)
            if in_quiet_hours(style["quiet_hours"], now.hour * 60 + now.minute):
                return
            while pending:
                enqueue(pending[0])
                pending.pop(0)
                self._save(st)

    def _deliver(self, text: str, buttons):
        if buttons:
            self.send(text, buttons)
        else:
            self.send(text)

    def notify(self, text: str, urgent: bool = False, buttons: list | None = None) -> str:
        """Возвращает: sent | queued. Кнопки (inline) уходят только с немедленной отправкой."""
        with self._lock:
            st = self._state()
            if urgent and self.send is not None:
                self._deliver(text, buttons)
                return "sent"
            if self._can_send(st):
                self._deliver(text, buttons)
                st["sent"] += 1
                self._save(st)
                return "sent"
            source = current_message_source()
            if not st["queue"]:
                st["queue_source"] = source
            elif st.get("queue_source") != source:
                # This is now a digest from multiple (or legacy unknown) sources.
                st["queue_source"] = {"kind": "system"}
            st["single_bulletin"] = not st["queue"] and isinstance(text, BulletinText)
            st["queue"].append(text)
            st["queue_id"] = uuid4().hex
            self._save(st)
            return "queued"

    def flush(self) -> bool:
        """Отправить накопленное одним дайджестом, если можно."""
        with self._lock:
            st = self._state()
            if not st["queue"] or not self._can_send(st):
                return False
            items = st["queue"]
            body = items[0] if len(items) == 1 else "Накопилось:\n\n" + "\n\n".join(f"• {t}" for t in items)
            if len(items) == 1 and st.get("single_bulletin"):
                body = BulletinText(body)
            with message_source(st.get("queue_source")):
                if self.send_digest is not None:
                    queue_id = st.get("queue_id") or hashlib.sha256(body.encode("utf-8")).hexdigest()
                    self.send_digest(f"notify:digest:{queue_id}", body)
                else:
                    self.send(body)
            st["queue"] = []
            st["queue_id"] = None
            st.pop("queue_source", None)
            st.pop("single_bulletin", None)
            st["sent"] += 1
            self._save(st)
            return True
