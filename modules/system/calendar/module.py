"""Системный модуль «Календарь»: независимые именованные календари для владельца, системы и модулей.

Ключевой принцип: каждый календарь изолирован по своему id (`personal`, `system`, или собственный id модуля).
Записи разных календарей не пересекаются: модуль может использовать общий календарь или создать собственный
через `api.call("calendar.ensure", ...)`, добавлять/читать/удалять события в рамках своего календаря, не
затрагивая чужие.

Межмодульные сервисы (`api.expose`):
- `calendar.list_calendars()` → список календарей с метаданными и счётчиком событий
- `calendar.ensure(cal_id, *, name="", owner="", color="", description="", notify_default_min=0)` → создать/получить календарь
- `calendar.add(calendar_id, title, start, *, end="", all_day=False, notes="", recur="", remind_min=None, source="module", key="")`
- `calendar.events(*, calendar=None, date_from=None, date_to=None, limit=100, include_hidden=False)`
- `calendar.delete(event_id, *, calendar=None)` → удалить событие (с проверкой принадлежности календарю)
- `calendar.clear(calendar_id)` → очистить события одного календаря

Команды:
- `/calendar [today|week|<cal_id>]` — ближайшие события
- `/calendar list` — список всех календарей
- `/calendar new <id> <Название>` — создать календарь
- `/calendar add [cal_id] <дата> [время] <текст>` — добавить событие
- `/calendar del <№>` — удалить событие
- `/calendar config` · `/calendar set <ключ> <значение>` — настройки
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

CAL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
DATE_RE = re.compile(r"^(?:(\d{4})-(\d{1,2})-(\d{1,2})|(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?)$")
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?:-(\d{1,2}):(\d{2}))?$")
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
RECURRENCES = ("", "daily", "weekdays", "weekly")
MAX_EVENTS = 2000
MAX_CALENDARS = 50
DAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS_RU = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]

DEFAULT_CALENDARS = {
    "personal": {
        "id": "personal",
        "name": "Личный",
        "owner": "owner",
        "color": "#38BDF8",
        "description": "Личные события и планы",
        "notify_default_min": 30,
    },
    "system": {
        "id": "system",
        "name": "Система",
        "owner": "system",
        "color": "#A78BFA",
        "description": "Системные события и расписания",
        "notify_default_min": 0,
    },
}

DEFAULTS = {
    "default_calendar": "personal",
    "default_remind_min": 30,
    "lookahead_days": 7,
    "notify_on_upcoming": True,
    "hidden_calendars": [],
    "quiet_hours": "",
    "briefing_enabled": True,
    "briefing_time": "10:00",
    "briefing_days": ["пн", "вт", "ср", "чт", "пт", "сб", "вс"],
    "briefing_every_weeks": 1,
}

EDITABLE_KEYS = (
    "default_calendar",
    "default_remind_min",
    "lookahead_days",
    "notify_on_upcoming",
    "hidden_calendars",
    "quiet_hours",
    "briefing_enabled", "briefing_time", "briefing_days", "briefing_every_weeks",
)


def _clean(text: str, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def load_config(raw) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if not isinstance(raw, dict):
        return cfg
    dc = str(raw.get("default_calendar") or "").strip().lower()
    if CAL_ID_RE.match(dc):
        cfg["default_calendar"] = dc
    for k, lo, hi in (("default_remind_min", 0, 1440), ("lookahead_days", 1, 90)):
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            cfg[k] = v
    if isinstance(raw.get("notify_on_upcoming"), bool):
        cfg["notify_on_upcoming"] = raw["notify_on_upcoming"]
    if isinstance(raw.get("briefing_enabled"), bool):
        cfg["briefing_enabled"] = raw["briefing_enabled"]
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(raw.get("briefing_time"))):
        cfg["briefing_time"] = raw["briefing_time"]
    if isinstance(raw.get("briefing_days"), list):
        cfg["briefing_days"] = [d for d in DEFAULTS["briefing_days"] if d in raw["briefing_days"]]
    weeks = raw.get("briefing_every_weeks")
    if type(weeks) is int and 1 <= weeks <= 52:
        cfg["briefing_every_weeks"] = weeks
    if isinstance(raw.get("hidden_calendars"), list):
        cfg["hidden_calendars"] = [
            str(x).strip().lower() for x in raw["hidden_calendars"]
            if isinstance(x, str) and CAL_ID_RE.match(x.strip().lower())
        ]
    qh = str(raw.get("quiet_hours") or "").strip()
    if qh and re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", qh):
        cfg["quiet_hours"] = qh
    return cfg


def editable_config(raw, *, system_quiet: str = "") -> dict:
    cfg = load_config(raw)
    out = {k: cfg[k] for k in EDITABLE_KEYS}
    if system_quiet:
        out["system_quiet_hours"] = system_quiet
    return out


def format_config(cfg: dict, *, system_quiet: str = "") -> str:
    hidden = ", ".join(cfg["hidden_calendars"]) or "нет"
    raw_qh = cfg["quiet_hours"]
    if not raw_qh:
        qh = f"{system_quiet} (системные)" if system_quiet else "системные"
    elif raw_qh == "00:00-00:00":
        qh = "выкл (переопределено)"
    else:
        qh = f"{raw_qh} (переопределено)"
    return "\n".join([
        "Настройки календаря:",
        f"• Погодная сводка: {cfg['briefing_time']}, {', '.join(cfg['briefing_days'])}, "
        f"интервал в неделях: {cfg['briefing_every_weeks']} ({'вкл' if cfg['briefing_enabled'] else 'выкл'}).",
        f"• Календарь по умолчанию (default_calendar): {cfg['default_calendar']}",
        f"• Напоминание по умолчанию (default_remind_min): {cfg['default_remind_min']} мин",
        f"• Горизонт показа (lookahead_days): {cfg['lookahead_days']} дн.",
        f"• Сигналы о ближайших событиях (notify_on_upcoming): {'да' if cfg['notify_on_upcoming'] else 'нет'}",
        f"• Тихие часы (quiet_hours): {qh}",
        f"• Скрытые из общей сводки (hidden_calendars): {hidden}",
        "Изменить: /calendar set default_remind_min 15 · /calendar set quiet_hours 23:00-08:00|off|system",
    ])


def apply_setting(raw: dict, key: str, value: str) -> tuple[dict | None, str]:
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k.startswith("briefing_") and k in EDITABLE_KEYS:
        if k == "briefing_time" and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v):
            data[k] = v
        elif k == "briefing_enabled" and v.lower() in ("да", "нет", "on", "off"):
            data[k] = v.lower() in ("да", "on")
        elif k == "briefing_every_weeks" and re.fullmatch(r"\d{1,2}", v) and 1 <= int(v) <= 52:
            data[k] = int(v)
        elif k == "briefing_days" and all(day in DEFAULTS[k] for day in re.split(r"[,\s]+", v.lower())):
            data[k] = re.split(r"[,\s]+", v.lower())
        else:
            return None, f"Неверное значение для {k}."
        return data, f"Сохранил {k}."
    if k == "default_calendar":
        cid = v.lower()
        if not CAL_ID_RE.match(cid):
            return None, "Неверный id календаря (латиница, цифры, _ или -, от 2 до 32 символов)."
        data[k] = cid
        return data, f"Календарь по умолчанию: {cid}."
    if k in ("default_remind_min", "lookahead_days"):
        try:
            num = int(v)
        except ValueError:
            return None, f"Для {k} нужно целое число."
        lo, hi = (0, 1440) if k == "default_remind_min" else (1, 90)
        if not lo <= num <= hi:
            return None, f"Для {k} нужно число от {lo} до {hi}."
        data[k] = num
        return data, f"Сохранил {k} = {num}."
    if k == "notify_on_upcoming":
        low = v.lower()
        if low in ("true", "1", "yes", "да", "on", "вкл"):
            data[k] = True
            return data, "Уведомления о ближайших событиях включены."
        if low in ("false", "0", "no", "нет", "off", "выкл"):
            data[k] = False
            return data, "Уведомления о ближайших событиях выключены."
        return None, "Для notify_on_upcoming укажи да или нет."
    if k == "hidden_calendars":
        if v.lower() in ("", "none", "нет", "off", "clear"):
            data[k] = []
            return data, "Список скрытых календарей очищен."
        cals = [x.strip().lower() for x in re.split(r"[,\s]+", v) if x.strip()]
        bad = [c for c in cals if not CAL_ID_RE.match(c)]
        if bad:
            return None, f"Неверные id календарей: {', '.join(bad)}."
        data[k] = cals
        return data, f"Скрытые календари: {', '.join(cals)}."
    if k == "quiet_hours":
        low = v.lower()
        if low in ("system", "default", "системные", "по умолчанию", ""):
            data[k] = ""
            return data, "Тихие часы календаря: используются системные (quiet_hours)."
        if low in ("off", "выкл", "нет", "none"):
            data[k] = "00:00-00:00"
            return data, "Тихие часы для календаря выключены (переопределение)."
        if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", v):
            return None, "Нужен диапазон ЧЧ:ММ-ЧЧ:ММ (например 23:00-08:00), off или system."
        data[k] = v
        return data, f"Тихие часы календаря: {v} (переопределение)."
    return None, f"Неизвестный ключ «{key}». Доступно: {', '.join(EDITABLE_KEYS)}."


# ------------------------------------------------------------------ state and calendars
def empty_state() -> dict:
    return {
        "next_id": 1,
        "calendars": json.loads(json.dumps(DEFAULT_CALENDARS)),
        "events": [],
        "notified": [],
    }


def normalize_state(raw) -> dict:
    st = raw if isinstance(raw, dict) else {}
    out = {
        "next_id": int(st.get("next_id") or 1),
        "calendars": dict(st.get("calendars") or {}) if isinstance(st.get("calendars"), dict) else {},
        "events": list(st.get("events") or []) if isinstance(st.get("events"), list) else [],
        "notified": [str(x) for x in (st.get("notified") or []) if isinstance(x, str)][-500:],
    }
    for cid, meta in DEFAULT_CALENDARS.items():
        if cid not in out["calendars"] or not isinstance(out["calendars"][cid], dict):
            out["calendars"][cid] = dict(meta)
    return out


def ensure_calendar(
    st: dict,
    cal_id: str,
    *,
    name: str = "",
    owner: str = "system",
    color: str = "#60A5FA",
    description: str = "",
    notify_default_min: int = 0,
) -> dict:
    cid = str(cal_id or "").strip().lower()
    if not CAL_ID_RE.match(cid):
        raise ValueError(f"неверный id календаря «{cal_id}»")
    if cid in st["calendars"]:
        return dict(st["calendars"][cid])
    if len(st["calendars"]) >= MAX_CALENDARS:
        raise ValueError(f"достигнут лимит календарей ({MAX_CALENDARS})")
    col = color if isinstance(color, str) and COLOR_RE.match(color) else "#60A5FA"
    rec = {
        "id": cid,
        "name": _clean(name, 48) or cid,
        "owner": _clean(owner, 32) or "system",
        "color": col,
        "description": _clean(description, 160),
        "notify_default_min": max(0, min(1440, int(notify_default_min or 0))),
    }
    st["calendars"][cid] = rec
    return dict(rec)


def list_calendars(st: dict) -> list[dict]:
    counts: dict[str, int] = {}
    for ev in st["events"]:
        cid = ev.get("calendar")
        if cid:
            counts[cid] = counts.get(cid, 0) + 1
    out = []
    for cid in sorted(st["calendars"]):
        rec = dict(st["calendars"][cid])
        rec["events_count"] = counts.get(cid, 0)
        out.append(rec)
    return out


def _parse_iso_dt(value: str) -> tuple[dt.datetime, bool]:
    """'2026-11-27T15:00' → (dt, False); '2026-11-27' → (dt 00:00, True)."""
    s = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = dt.date.fromisoformat(s)
        return dt.datetime(d.year, d.month, d.day), True
    return dt.datetime.fromisoformat(s), False


def add_event(
    st: dict,
    calendar_id: str,
    title: str,
    start: str,
    *,
    end: str = "",
    all_day: bool | None = None,
    notes: str = "",
    recur: str = "",
    remind_min: int | None = None,
    source: str = "owner",
    key: str = "",
    now: dt.datetime | None = None,
) -> dict:
    cid = str(calendar_id or "").strip().lower()
    if cid not in st["calendars"]:
        raise ValueError(f"календарь «{calendar_id}» не найден")
    clean_title = _clean(title, 160)
    if not clean_title:
        raise ValueError("пустой заголовок события")
    start_dt, inferred_all_day = _parse_iso_dt(start)
    is_all_day = inferred_all_day if all_day is None else bool(all_day)
    start_iso = start_dt.date().isoformat() if is_all_day else start_dt.strftime("%Y-%m-%dT%H:%M")
    end_iso = ""
    if end:
        end_dt, _ = _parse_iso_dt(end)
        end_iso = end_dt.date().isoformat() if is_all_day else end_dt.strftime("%Y-%m-%dT%H:%M")
    rec_rule = str(recur or "").strip().lower()
    if rec_rule not in RECURRENCES:
        raise ValueError(f"повтор — одно из {RECURRENCES}")
    rem = st["calendars"][cid].get("notify_default_min", 0) if remind_min is None else max(0, min(1440, int(remind_min)))
    clean_key = _clean(key, 80)

    # Deduplicate by key strictly within a single calendar (entries across calendars never collide)
    if clean_key:
        for ev in st["events"]:
            if ev.get("calendar") == cid and ev.get("key") == clean_key:
                ev.update(
                    title=clean_title,
                    start=start_iso,
                    end=end_iso,
                    all_day=is_all_day,
                    notes=_clean(notes, 400),
                    recur=rec_rule,
                    remind_min=rem,
                )
                return dict(ev)

    if len(st["events"]) >= MAX_EVENTS:
        raise ValueError(f"достигнут лимит событий ({MAX_EVENTS})")
    eid = int(st["next_id"])
    st["next_id"] = eid + 1
    ev = {
        "id": eid,
        "calendar": cid,
        "title": clean_title,
        "start": start_iso,
        "end": end_iso,
        "all_day": is_all_day,
        "notes": _clean(notes, 400),
        "recur": rec_rule,
        "remind_min": rem,
        "source": _clean(source, 32) or "owner",
        "key": clean_key,
        "created_at": (now or dt.datetime.now()).strftime("%Y-%m-%dT%H:%M"),
    }
    st["events"].append(ev)
    return dict(ev)


def delete_event(st: dict, event_id: int, *, calendar: str | None = None) -> dict | None:
    cid = calendar.strip().lower() if isinstance(calendar, str) and calendar.strip() else None
    for idx, ev in enumerate(st["events"]):
        if ev.get("id") != event_id:
            continue
        if cid is not None and ev.get("calendar") != cid:
            return None
        return st["events"].pop(idx)
    return None


def clear_calendar(st: dict, calendar_id: str) -> int:
    cid = str(calendar_id or "").strip().lower()
    before = len(st["events"])
    st["events"] = [ev for ev in st["events"] if ev.get("calendar") != cid]
    return before - len(st["events"])


def _expand_event(ev: dict, d_from: dt.date, d_to: dt.date) -> list[dict]:
    try:
        start_dt, _ = _parse_iso_dt(ev["start"])
    except (KeyError, ValueError):
        return []
    recur = ev.get("recur") or ""
    if not recur:
        if d_from <= start_dt.date() <= d_to:
            return [{**ev, "occ_date": start_dt.date().isoformat(), "occ_start": ev["start"]}]
        return []
    out = []
    cur = max(d_from, start_dt.date())
    while cur <= d_to:
        match = (
            recur == "daily"
            or (recur == "weekdays" and cur.weekday() < 5)
            or (recur == "weekly" and cur.weekday() == start_dt.weekday())
        )
        if recur == "selected_weeks":
            monday = start_dt.date() - dt.timedelta(days=start_dt.weekday())
            match = (cur.weekday() in ev["weekdays"]
                     and ((cur - monday).days // 7) % ev["every_weeks"] == 0)
        if match:
            occ_start = cur.isoformat() if ev.get("all_day") else f"{cur.isoformat()}T{start_dt.strftime('%H:%M')}"
            out.append({**ev, "occ_date": cur.isoformat(), "occ_start": occ_start})
        cur += dt.timedelta(days=1)
    return out


def query_events(
    st: dict,
    *,
    calendar: str | None = None,
    date_from: dt.date | str | None = None,
    date_to: dt.date | str | None = None,
    limit: int = 100,
    hidden: set[str] | frozenset[str] = frozenset(),
) -> list[dict]:
    cid = calendar.strip().lower() if isinstance(calendar, str) and calendar.strip() else None
    d_from = dt.date.fromisoformat(date_from) if isinstance(date_from, str) else (date_from or dt.date.today())
    d_to = dt.date.fromisoformat(date_to) if isinstance(date_to, str) else (date_to or (d_from + dt.timedelta(days=7)))
    out: list[dict] = []
    for ev in st["events"]:
        ev_cal = ev.get("calendar")
        if cid is not None:
            if ev_cal != cid:
                continue
        elif ev_cal in hidden:
            continue
        out.extend(_expand_event(ev, d_from, d_to))
    out.sort(key=lambda e: (e["occ_start"], e.get("id", 0)))
    return out[:max(1, int(limit))]


def due_upcoming(st: dict, now: dt.datetime, cfg: dict) -> list[tuple[str, dict]]:
    """События, по которым пора напомнить (в пределах remind_min до начала). Возвращает [(occ_key, event)]."""
    if not cfg.get("notify_on_upcoming", True):
        return []
    today = now.date()
    cands = query_events(st, date_from=today, date_to=today + dt.timedelta(days=1), limit=200)
    notified = set(st.get("notified") or ())
    due: list[tuple[str, dict]] = []
    for ev in cands:
        if ev.get("all_day"):
            continue
        remind_min = int(ev.get("remind_min") or 0)
        if remind_min <= 0:
            continue
        try:
            ev_dt = dt.datetime.fromisoformat(ev["occ_start"])
        except ValueError:
            continue
        delta_min = (ev_dt - now).total_seconds() / 60.0
        if -5.0 <= delta_min <= remind_min:
            occ_key = f"cal:{ev['id']}:{ev['occ_date']}"
            if occ_key not in notified:
                due.append((occ_key, ev))
    return due


# ------------------------------------------------------------------ owner command parsing
def parse_date_token(token: str, today: dt.date) -> dt.date | None:
    low = token.strip().lower()
    if low in ("сегодня", "today"):
        return today
    if low in ("завтра", "tomorrow"):
        return today + dt.timedelta(days=1)
    if low == "послезавтра":
        return today + dt.timedelta(days=2)
    m = DATE_RE.match(low)
    if not m:
        return None
    try:
        if m.group(1):
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        day, month = int(m.group(4)), int(m.group(5))
        if m.group(6):
            return dt.date(int(m.group(6)), month, day)
        res = dt.date(today.year, month, day)
        return res if res >= today else dt.date(today.year + 1, month, day)
    except ValueError:
        return None


def parse_add_args(rest: str, calendars: dict, default_cal: str, today: dt.date):
    """'[cal_id] <дата> [время] <текст>' → (cal_id, start_iso, end_iso, all_day, title) | str(error)."""
    tokens = rest.strip().split()
    if len(tokens) < 2:
        return "Формат: /calendar add [календарь] <дата> [ЧЧ:ММ] <событие>\nПример: /calendar add 28.11 15:00 Встреча"
    cal_id = default_cal if default_cal in calendars else "personal"
    idx = 0
    if tokens[0].lower() in calendars and parse_date_token(tokens[0], today) is None:
        cal_id = tokens[0].lower()
        idx = 1
    if idx >= len(tokens):
        return "Укажи дату и название события."
    d = parse_date_token(tokens[idx], today)
    if d is None:
        return f"Не понял дату «{tokens[idx]}». Форматы: сегодня, завтра, 28.11, 28.11.2026, 2026-11-28."
    idx += 1
    all_day = True
    start_iso = d.isoformat()
    end_iso = ""
    if idx < len(tokens):
        tm = TIME_RE.match(tokens[idx])
        if tm:
            h1, m1 = int(tm.group(1)), int(tm.group(2))
            if not (0 <= h1 <= 23 and 0 <= m1 <= 59):
                return f"Неверное время «{tokens[idx]}»."
            all_day = False
            start_iso = f"{d.isoformat()}T{h1:02d}:{m1:02d}"
            if tm.group(3) is not None:
                h2, m2 = int(tm.group(3)), int(tm.group(4))
                if not (0 <= h2 <= 23 and 0 <= m2 <= 59):
                    return f"Неверное время окончания «{tokens[idx]}»."
                end_iso = f"{d.isoformat()}T{h2:02d}:{m2:02d}"
            idx += 1
    title = " ".join(tokens[idx:]).strip()
    if not title:
        return "Укажи название события."
    return cal_id, start_iso, end_iso, all_day, title


def _fmt_day(d: dt.date, today: dt.date) -> str:
    diff = (d - today).days
    if diff == 0:
        return f"Сегодня ({d.day} {MONTHS_RU[d.month - 1]})"
    if diff == 1:
        return f"Завтра ({d.day} {MONTHS_RU[d.month - 1]})"
    return f"{DAYS_RU[d.weekday()]}, {d.day} {MONTHS_RU[d.month - 1]}"


def format_events(events: list[dict], calendars: dict, today: dt.date, header: str) -> str:
    if not events:
        return f"{header}: событий нет."
    lines = [header + ":"]
    cur_day = None
    for ev in events:
        d = dt.date.fromisoformat(ev["occ_date"])
        if d != cur_day:
            cur_day = d
            lines.append(f"\n{_fmt_day(d, today)}:")
        when = "весь день" if ev.get("all_day") else ev["occ_start"][11:16]
        if ev.get("end") and not ev.get("all_day") and len(ev["end"]) >= 16:
            when += f"–{ev['end'][11:16]}"
        cal_name = (calendars.get(ev.get("calendar")) or {}).get("name") or ev.get("calendar")
        lines.append(f"• [{cal_name}] {when} — {ev['title']} (#{ev['id']})")
    return "\n".join(lines)


def format_calendars(cals: list[dict]) -> str:
    lines = ["Календари (записи каждого изолированы):"]
    for c in cals:
        desc = f" — {c['description']}" if c.get("description") else ""
        lines.append(f"• {c['name']} [{c['id']}] (владелец: {c['owner']}, событий: {c['events_count']}){desc}")
    lines.append("Создать: /calendar new <id> <Название> · добавить: /calendar add [id] <дата> [время] <текст>")
    return "\n".join(lines)


# ------------------------------------------------------------------ module
def setup(api):
    store = api.store("calendars.json", empty_state())
    cfg_store = api.store("config.json", {})
    schedule = api.store("briefing_schedule.json", {})

    def load_st() -> dict:
        st = normalize_state(store.load())
        cfg = config()
        if cfg["briefing_enabled"]:
            st["events"].append({
                "id": 0, "title": "Утренняя сводка", "calendar": "system",
                "start": schedule.load().get("start", api.now().date().isoformat()) + "T" + cfg["briefing_time"],
                "recur": "selected_weeks", "weekdays": [
                    n for n, day in enumerate(DEFAULTS["briefing_days"]) if day in cfg["briefing_days"]],
                "every_weeks": cfg["briefing_every_weeks"], "remind_min": 0, "action": "ride_briefing",
                "notes": "Погодные окна для поездок. Предпросмотр: /briefing. Расписание — в настройках календаря.",
            })
        return st

    def save_st(st: dict):
        store.save({**st, "events": [ev for ev in st["events"] if ev.get("id") != 0]})

    def config() -> dict:
        raw = cfg_store.load()
        return load_config({"briefing_enabled": schedule.load().get("enabled", True),
                            **(raw if isinstance(raw, dict) else {})})

    # --- inter-module services ---
    def svc_list_calendars() -> list[dict]:
        return list_calendars(load_st())

    def svc_ensure(cal_id: str, *, name: str = "", owner: str = "system", color: str = "#60A5FA",
                   description: str = "", notify_default_min: int = 0) -> dict:
        st = load_st()
        rec = ensure_calendar(st, cal_id, name=name, owner=owner, color=color,
                              description=description, notify_default_min=notify_default_min)
        save_st(st)
        return rec

    def svc_add(calendar_id: str, title: str, start: str, *, end: str = "", all_day: bool | None = None,
                notes: str = "", recur: str = "", remind_min: int | None = None,
                source: str = "module", key: str = "") -> dict:
        st = load_st()
        ev = add_event(st, calendar_id, title, start, end=end, all_day=all_day, notes=notes,
                       recur=recur, remind_min=remind_min, source=source, key=key, now=api.now())
        save_st(st)
        return ev

    def svc_events(*, calendar: str | None = None, date_from: str | dt.date | None = None,
                   date_to: str | dt.date | None = None, limit: int = 100,
                   include_hidden: bool = False) -> list[dict]:
        st = load_st()
        cfg = config()
        hidden = frozenset() if include_hidden else frozenset(cfg.get("hidden_calendars") or ())
        today = api.now().date()
        d_from = date_from if date_from is not None else today
        d_to = date_to if date_to is not None else (
            (dt.date.fromisoformat(d_from) if isinstance(d_from, str) else d_from)
            + dt.timedelta(days=int(cfg["lookahead_days"]))
        )
        return query_events(st, calendar=calendar, date_from=d_from, date_to=d_to, limit=limit, hidden=hidden)

    def svc_delete(event_id: int, *, calendar: str | None = None) -> bool:
        st = load_st()
        removed = delete_event(st, int(event_id), calendar=calendar)
        if removed is not None:
            if removed.get("action") == "ride_briefing":
                cfg_store.save({**cfg_store.load(), "briefing_enabled": False})
            save_st(st)
            return True
        return False

    def svc_clear(calendar_id: str) -> int:
        st = load_st()
        if calendar_id.strip().lower() == "system" and config()["briefing_enabled"]:
            cfg_store.save({**cfg_store.load(), "briefing_enabled": False})
        n = clear_calendar(st, calendar_id)
        if n:
            save_st(st)
        return n

    def calendar_view(date_from: dt.date, date_to: dt.date) -> dict:
        st = load_st()
        calendars = [
            {"id": "aethon:calendar:" + c["id"], "name": c["name"], "color": c["color"]}
            for c in list_calendars(st)
        ]
        events = []
        for event in st["events"]:
            try:
                start, _ = _parse_iso_dt(event["start"])
                end = _parse_iso_dt(event["end"])[0] if event.get("end") else start
                duration = max(end - start, dt.timedelta())
            except (KeyError, ValueError, TypeError):
                continue
            occurrences = _expand_event(event, date_from, date_to)
            if duration > dt.timedelta():
                # At most one earlier occurrence is needed to show a continuing
                # event when the visible range starts in its middle.
                lookback = min(7, (date_from - start.date()).days)
                if lookback > 0 and not event.get("recur"):
                    lookback = (date_from - start.date()).days
                if lookback > 0:
                    previous = _expand_event(
                        event, date_from - dt.timedelta(days=lookback),
                        date_from - dt.timedelta(days=1),
                    )
                    if previous:
                        occurrences.insert(0, previous[-1])
            for occurrence in occurrences:
                at, _ = _parse_iso_dt(occurrence["occ_start"])
                until = at + duration
                if until.date() < date_from:
                    continue
                events.append({
                    "id": f"{event['id']}:{occurrence['occ_date']}",
                    "calendar_id": "aethon:calendar:" + event["calendar"],
                    "title": event["title"],
                    "start": occurrence["occ_start"],
                    "end": (until.date().isoformat() if event.get("all_day")
                            else until.isoformat(timespec="minutes")) if duration else None,
                    "all_day": bool(event.get("all_day")),
                    "notes": event.get("notes", ""),
                })
        return {"calendars": calendars, "events": events}

    api.expose("calendar_view.aethon", calendar_view)
    api.expose("calendar.list_calendars", svc_list_calendars)
    api.expose("calendar.ensure", svc_ensure)
    api.expose("calendar.add", svc_add)
    api.expose("calendar.events", svc_events)
    api.expose("calendar.delete", svc_delete)
    api.expose("calendar.clear", svc_clear)
    api.provide("config:calendar", lambda: editable_config(
        config(), system_quiet=api.quiet_hours if hasattr(api, "quiet_hours") else ""
    ))

    # --- reminders via initiative bus ---
    @api.every(300, "upcoming")
    def upcoming_job():
        now = api.now()
        cfg = config()
        st = load_st()
        due = due_upcoming(st, now, cfg)
        if not due:
            return
        for occ_key, ev in due:
            cal_name = (st["calendars"].get(ev["calendar"]) or {}).get("name") or ev["calendar"]
            when = ev["occ_start"][11:16]
            msg = f"Скоро событие [{cal_name}] в {when}: {ev['title']}"
            sent = api.signal("deadline", msg, key=occ_key)
            if not sent and not (hasattr(api, "is_quiet") and api.is_quiet(cfg["quiet_hours"], now)):
                api.notify(msg)
            st["notified"].append(occ_key)
        st["notified"] = st["notified"][-500:]
        save_st(st)

    def collect_briefing(now, state):
        today = now.date()
        weather, notes = api.call("leisure.ride_briefing", now, default=(None, ["leisure: нет прогноза"]))
        sections = []
        statuses = {"ready": "Готово к проверке", "failed": "Сбой"}
        attention = [p for p in reversed(api.core.read_proposals()) if p.get("status") in statuses]
        if attention:
            lines = [f"• {statuses[p['status']]} · №{p['id']} {p['title']}" for p in attention[:3]]
            sections.append("**Система**\n" + "\n".join(lines) + "\n/proposals")
        decisions = [f"• {p['name']} — {d['text']}" for p in api.provided("workspace.projects") or []
                     for d in p.get("open_decisions", []) if d.get("text") and not d.get("resolved")]
        if decisions:
            sections.append("**Проекты**\n" + "\n".join(decisions[:3]) + "\n/pm")
        agenda = []
        for event in svc_events(date_from=today, date_to=today):
            if event.get("action") != "ride_briefing":
                when = "Весь день" if event.get("all_day") else event["occ_start"][11:16]
                agenda.append(f"• {when} · {event['title']}")
        day = agenda[:5] + (["/calendar"] if agenda else []) + ([weather] if weather else [])
        if day:
            sections.append("**На сегодня**\n" + "\n".join(day))
        issue = state.get("issue", 0) + int(state.get("issue_date") != today.isoformat())
        if not sections:
            return None, notes, issue
        months = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
                  "сентября", "октября", "ноября", "декабря")
        heading = f"**Утренняя сводка**\n{today.day} {months[today.month - 1]} · Выпуск {issue:03d}"
        return api.bulletin("\n\n".join([heading, "Доброе утро.", *sections])), notes, issue

    @api.command("briefing", "показать утреннюю сводку")
    def preview_briefing(_args):
        text, notes, _ = collect_briefing(api.now(), schedule.load())
        if not notes:
            return text or "Сказать нечего."
        body = (text or "Сказать нечего.") + "\n\nИсточники: " + "; ".join(notes)
        return api.bulletin(body) if text else body

    @api.every(300, "scheduled_briefing")
    def scheduled_briefing():
        now = api.now()
        state = schedule.load()
        if state.get("last_date") == now.date().isoformat():
            return
        for event in load_st()["events"]:
            if event.get("action") != "ride_briefing":
                continue
            for occ in _expand_event(event, now.date(), now.date()):
                start = dt.datetime.fromisoformat(occ["occ_start"])
                if now < start:
                    return
                text, notes, issue = collect_briefing(now, state)
                if notes and not text and now < start + dt.timedelta(hours=4):
                    return
                if text:
                    api.notify(text)
                    state.update(issue=issue, issue_date=now.date().isoformat())
                schedule.save({**state, "last_date": now.date().isoformat()})
                return

    # --- model tool and context ---
    @api.tool("calendar_list", "показать календари и ближайшие события: [cal_id] [дней]")
    def calendar_tool(args: str) -> str:
        parts = args.strip().split()
        st = load_st()
        cfg = config()
        cal_id = None
        days = int(cfg["lookahead_days"])
        for tok in parts:
            if tok.isdigit():
                days = min(90, max(1, int(tok)))
            elif tok.lower() in st["calendars"]:
                cal_id = tok.lower()
        today = api.now().date()
        evs = query_events(
            st, calendar=cal_id, date_from=today, date_to=today + dt.timedelta(days=days),
            limit=50, hidden=frozenset() if cal_id else frozenset(cfg["hidden_calendars"]),
        )
        head = f"Календарь «{st['calendars'][cal_id]['name']}» на {days} дн." if cal_id else f"События на {days} дн."
        return format_events(evs, st["calendars"], today, head)

    @api.context
    def calendar_context(question: str):
        q = question.casefold()
        if not any(w in q for w in ("календар", "распис", "событ", "встреч", "планы", "запланир")):
            return None
        st = load_st()
        cfg = config()
        today = api.now().date()
        evs = query_events(
            st, date_from=today, date_to=today + dt.timedelta(days=int(cfg["lookahead_days"])),
            limit=20, hidden=frozenset(cfg["hidden_calendars"]),
        )
        cals = ", ".join(f"{c['name']} [{c['id']}]" for c in list_calendars(st))
        body = format_events(evs, st["calendars"], today, f"Ближайшие события ({cfg['lookahead_days']} дн.)")
        return f"Календари: {cals}.\n{body}"

    # --- owner command ---
    @api.command("calendar", "календари и события: /calendar [today|list|new|add|del|config|set]")
    def calendar_cmd(args: str):
        raw_args = args.strip()
        parts = raw_args.split(None, 2)
        sub = parts[0].lower() if parts else ""
        st = load_st()
        cfg = config()
        today = api.now().date()

        if sub in ("list", "calendars", "список"):
            return format_calendars(list_calendars(st))
        if sub in ("config", "settings", "настройки"):
            return api.buttons(format_config(cfg, system_quiet=api.quiet_hours if hasattr(api, "quiet_hours") else ""),
                               [("/briefing", "Показать пример сейчас")])
        if sub == "set":
            if len(parts) < 3:
                return "Пример: /calendar set default_remind_min 15 · /calendar set lookahead_days 14"
            updated, msg = apply_setting(cfg_store.load(), parts[1], parts[2])
            if updated is not None:
                cfg_store.save(updated)
            return msg
        if sub == "new":
            if len(parts) < 2:
                return "Пример: /calendar new work Рабочий"
            cid = parts[1].lower()
            name = parts[2].strip() if len(parts) >= 3 else cid
            try:
                rec = ensure_calendar(st, cid, name=name, owner="owner", notify_default_min=cfg["default_remind_min"])
            except ValueError as exc:
                return f"Не создал календарь: {exc}."
            save_st(st)
            return f"Календарь «{rec['name']}» [{rec['id']}] готов."
        if sub == "add":
            rest = raw_args[len(parts[0]):].strip()
            parsed = parse_add_args(rest, st["calendars"], cfg["default_calendar"], today)
            if isinstance(parsed, str):
                return parsed
            cid, start_iso, end_iso, all_day, title = parsed
            try:
                ev = add_event(st, cid, title, start_iso, end=end_iso, all_day=all_day,
                               remind_min=None if all_day else cfg["default_remind_min"],
                               source="owner", now=api.now())
            except ValueError as exc:
                return f"Не добавил событие: {exc}."
            save_st(st)
            cal_name = st["calendars"][cid]["name"]
            return f"Добавил #{ev['id']} в «{cal_name}»: {ev['start']} — {ev['title']}."
        if sub in ("del", "delete", "rm"):
            if len(parts) < 2 or not parts[1].isdigit():
                return "Пример: /calendar del 1"
            removed = next((ev for ev in st["events"] if ev["id"] == int(parts[1])), None)
            if removed is None or not svc_delete(int(parts[1])):
                return f"События #{parts[1]} нет."
            return f"Удалил #{removed['id']} ({removed['title']})."
        if sub in ("today", "сегодня"):
            evs = query_events(st, date_from=today, date_to=today, hidden=frozenset(cfg["hidden_calendars"]))
            return format_events(evs, st["calendars"], today, "Сегодня")
        if sub and sub in st["calendars"]:
            days = int(cfg["lookahead_days"])
            evs = query_events(st, calendar=sub, date_from=today, date_to=today + dt.timedelta(days=days))
            return format_events(evs, st["calendars"], today, f"Календарь «{st['calendars'][sub]['name']}» ({days} дн.)")
        days = int(cfg["lookahead_days"])
        evs = query_events(
            st, date_from=today, date_to=today + dt.timedelta(days=days),
            hidden=frozenset(cfg["hidden_calendars"]),
        )
        return format_events(evs, st["calendars"], today, f"Ближайшие {days} дн.")
