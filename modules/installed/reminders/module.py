"""Модуль «Напоминания»: контрольные даты и сроки. Пишет владельцу в день X и за N дней до него.

/remind 15.01.2027 Решение об уходе за 30,7,1 · /reminders · /unremind N
Даты: ГГГГ-ММ-ДД, ДД.ММ.ГГГГ или ДД.ММ (ближайшая будущая). По умолчанию — за 7 и 1 день и в сам день.
Со временем (пояс владельца из [instance] timezone или config.json: tz, utc_offset_hours): /remind завтра 18:00 текст,
/remind 18:00 текст, /remind каждый день 9:00 текст, по будням, каждый вторник. Срабатывание — одно сообщение
с кнопкой «Отложить» (/remind snooze N). Первый проход после старта сверяет пояс ПК с поясом владельца.
Журнал: data/modules/reminders/reminders.log (create/fire/snooze/cancel/start).
Сторож (job guard, раз в 2 мин): отправка записывается в watch.json до api.report и снимается после; не снялась за
GUARD_GRACE_MIN или проход due не завершался — владельцу одно короткое сообщение (без кнопок), повторно не шлётся.
Состояние: data/modules/reminders/reminders.json {"next": N, "items": [...]}. Только правила, без модели;
уведомления — только в чат владельца (api.notify / api.report), сети нет.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

DEFAULT_BEFORE = (7, 1)
MAX_BEFORE = 365
KEEP_DONE_DAYS = 30
MAX_TITLE = 200
MAX_ITEMS = 200

_BEFORE_RE = re.compile(r"\s+за\s+(\d+(?:\s*[,; ]\s*\d+)*)\s*(?:д|дн|дня|дней|день)?\.?\s*$", re.I)
_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$|^(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?$")


def load_state(path) -> dict:
    p = Path(path)
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(st, dict) or not isinstance(st.get("items"), list):
            raise ValueError("wrong shape")
    except FileNotFoundError:
        return {"next": 1, "items": []}
    except (OSError, ValueError) as e:
        try:
            bad = p.with_name(p.name + ".bad")
            if not bad.exists() and p.exists():
                bad.write_bytes(p.read_bytes())
            with p.with_name("load_errors.log").open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {p.name}: {type(e).__name__}; начато с пустого\n")
        except OSError:
            pass
        return {"next": 1, "items": []}
    st.setdefault("next", max((i.get("id", 0) for i in st["items"] if isinstance(i, dict)), default=0) + 1)
    return st


def save_state(path, st: dict):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def parse_date(s: str, today: dt.date) -> dt.date | None:
    m = _DATE_RE.match(s.strip())
    if not m:
        return None
    try:
        if m.group(1):
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        d, mo = int(m.group(4)), int(m.group(5))
        if m.group(6):
            return dt.date(int(m.group(6)), mo, d)
        res = dt.date(today.year, mo, d)
        return res if res >= today else dt.date(today.year + 1, mo, d)
    except ValueError:
        return None


def parse_add(args: str, today: dt.date):
    """«<дата> <текст> [за N,M]» → (дата, текст, [N...]) или строка с ошибкой."""
    parts = args.strip().split(None, 1)
    if len(parts) < 2:
        return "Формат: /remind 15.01.2027 Решение об уходе за 30,7,1"
    date = parse_date(parts[0], today)
    if date is None:
        return f"Не понял дату «{parts[0]}». Форматы: 2027-01-15, 15.01.2027, 15.01."
    rest, before = parts[1].strip(), list(DEFAULT_BEFORE)
    m = _BEFORE_RE.search(rest)
    if m:
        before = [int(x) for x in re.findall(r"\d+", m.group(1))]
        rest = rest[:m.start()].strip()
        if any(b < 1 or b > MAX_BEFORE for b in before):
            return f"«За N дней»: N от 1 до {MAX_BEFORE}."
    if not rest:
        return "Нужен текст напоминания."
    return date, rest[:MAX_TITLE], sorted(set(before), reverse=True)


DEFAULT_TZ = ""               # Empty — OS system timezone (set via [instance] timezone or config.json)
DEFAULT_OFFSET_H = None       # Fallback UTC offset in hours if the system lacks tzdata
OWNER_PLACE = ""
SNOOZE_MIN = 15
LATE_NOTE_MIN = 10            # Delays longer than this add a 'missed at HH:MM' note to the message
LOG_MAX = 200_000

WD_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WD_STEMS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресен")
WD_EACH = ("каждый понедельник", "каждый вторник", "каждую среду", "каждый четверг",
           "каждую пятницу", "каждую субботу", "каждое воскресенье")
_REPEAT_RE = re.compile(
    r"^\s*(каждый\s+день|ежедневно|по\s+будням|кажд(?:ый|ую|ое)\s+(\w+))(?=\s|$)", re.I)
_DATEWORD_RE = re.compile(r"^\s*(сегодня|завтра|послезавтра)(?=\s|$)", re.I)
_TIME_RE = re.compile(r"^\s*(?:в\s+)?(\d{1,2}):(\d{2})(?=\s|$)", re.I)
_DATETOK_RE = re.compile(r"^\s*(\S+)")


_UTC_OFFSET_RE = re.compile(r"^(?:UTC)?([+-])(\d{1,2})(?::(\d{2}))?$", re.I)
_ETC_GMT_RE = re.compile(r"^Etc/GMT([+-])(\d{1,2})$", re.I)


def _parse_fixed_tz(name: str) -> dt.tzinfo | None:
    """Разобрать переносимый часовой пояс без базы IANA: UTC, UTC±HH:MM, ±HH:MM, Etc/GMT±H."""
    s = name.strip()
    if s.upper() in ("UTC", "GMT", "Z", "ETC/UTC", "ETC/GMT"):
        return dt.timezone.utc
    m = _UTC_OFFSET_RE.fullmatch(s)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours, minutes = int(m.group(2)), int(m.group(3) or 0)
        if minutes >= 60 or hours * 60 + minutes > 14 * 60:
            raise ValueError(f"Некорректное смещение часового пояса «{name}».")
        return dt.timezone(dt.timedelta(hours=hours, minutes=minutes) * sign)
    m = _ETC_GMT_RE.fullmatch(s)
    if m:
        # In IANA/POSIX, Etc/GMT-3 means UTC+3, and Etc/GMT+5 means UTC-5.
        sign = -1 if m.group(1) == "+" else 1
        hours = int(m.group(2))
        if hours > 14:
            raise ValueError(f"Некорректное смещение часового пояса «{name}».")
        return dt.timezone(dt.timedelta(hours=hours) * sign)
    return None


def _is_offset_label(name: str) -> bool:
    s = name.strip()
    if not s or s.lower() == "local":
        return True
    try:
        return _parse_fixed_tz(s) is not None
    except ValueError:
        return False


def owner_tz(name: str = DEFAULT_TZ, offset_h: float | None = DEFAULT_OFFSET_H):
    """Пояс владельца: IANA-имя, переносимое смещение UTC±HH:MM / Etc/GMT±H, явный сдвиг или пояс ОС."""
    name = str(name or "").strip()
    if not name or name.lower() == "local":
        if offset_h is not None:
            return dt.timezone(dt.timedelta(hours=float(offset_h)))
        return dt.datetime.now().astimezone().tzinfo
    fixed = _parse_fixed_tz(name)
    if fixed is not None:
        return fixed
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as exc:
        if offset_h is not None:
            return dt.timezone(dt.timedelta(hours=float(offset_h)), name)
        import zoneinfo
        if not zoneinfo.available_timezones():
            raise ValueError(
                f"Часовой пояс «{name}» недоступен без базы IANA (tzdata). "
                f"Задайте смещение вида UTC+03:00 в [instance] timezone, "
                f"добавьте utc_offset_hours в data/modules/reminders/config.json "
                f"или установите пакет tzdata."
            ) from exc
        raise ValueError(
            f"Неизвестный часовой пояс «{name}». "
            f"Задайте корректное IANA-имя, смещение вида UTC+03:00 "
            f"или оставьте пустым для пояса ОС."
        ) from exc


def utc_label(moment: dt.datetime) -> str:
    off = moment.utcoffset() or dt.timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    h, m = divmod(abs(mins), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


def zone_label(moment: dt.datetime, place: str = "") -> str:
    base = utc_label(moment)
    return f"{base}, {place}" if place else base


def tz_check(now: dt.datetime, place: str = "") -> str | None:
    """Пояс системы против пояса владельца (now — с поясом владельца). Расхождение → текст предупреждения."""
    sys_off = dt.datetime.now().astimezone().utcoffset()
    own_off = now.utcoffset()
    if sys_off == own_off:
        return None
    return (f"Пояс ПК ({utc_label(dt.datetime.now().astimezone())}) не совпадает с твоим "
            f"({zone_label(now, place)}). Напоминания считаю по твоему поясу. "
            f"Если время на ПК не такое, как на твоих часах, поправь часы и пояс в Windows.")


def load_ack(path) -> str | None:
    """Пояс ПК, при котором владелец уже видел предупреждение о расхождении. Нет файла — норма."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("pc_tz") or None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        return None  # Corrupted file -> warn again; safer than silence


def save_ack(path, pc_label: str) -> bool:
    try:
        path.write_text(json.dumps({"pc_tz": pc_label}, ensure_ascii=False), encoding="utf-8")
        return True
    except OSError:
        return False  # Write failed — warn again next time


def parse_timed(args: str, now: dt.datetime):
    """Напоминание со временем: «[каждый день|по будням|каждый пн] [сегодня|завтра|дата] ЧЧ:ММ текст».
    None — это не форма со временем (разбирает parse_add); строка — ошибка; иначе словарь
    {date, time, title, repeat (список дней недели 0–6 или None)}."""
    rest = args.strip()
    repeat = None
    m = _REPEAT_RE.match(rest)
    if m:
        word = m.group(1).lower()
        if "день" in word or word == "ежедневно":
            repeat = list(range(7))
        elif "будн" in word:
            repeat = list(range(5))
        else:
            w = (m.group(2) or "").lower()
            idx = [i for i in range(7) if w == WD_SHORT[i] or w.startswith(WD_STEMS[i])]
            if not idx:
                return f"Не понял день недели «{m.group(2)}». Например: каждый вторник 18:00 текст"
            repeat = idx[:1]
        rest = rest[m.end():]
    date = None
    m = _DATEWORD_RE.match(rest)
    if m:
        date = now.date() + dt.timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[m.group(1).lower()])
        rest = rest[m.end():]
    else:
        m = _DATETOK_RE.match(rest)
        if m:
            d = parse_date(m.group(1), now.date())
            if d is not None:
                date, rest = d, rest[m.end():]
    m = _TIME_RE.match(rest)
    if not m:
        if repeat is not None:
            return "Нужно время: /remind каждый день 18:00 Отправить отчёт"
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return f"Не понял время «{m.group(1)}:{m.group(2)}». Формат ЧЧ:ММ, например 18:00."
    title = rest[m.end():].strip()
    if not title:
        return "Нужен текст напоминания."
    at = dt.time(h, mi)
    title = title[:MAX_TITLE]
    if repeat is not None:
        start = date or now.date()
        for k in range(15):
            d = start + dt.timedelta(days=k)
            if d.weekday() in repeat and dt.datetime.combine(d, at, now.tzinfo) > now:
                return {"date": d, "time": at, "title": title, "repeat": repeat}
        return "Не получилось найти ближайшую дату."
    if date is None:
        date = now.date() if dt.datetime.combine(now.date(), at, now.tzinfo) > now else now.date() + dt.timedelta(days=1)
    elif dt.datetime.combine(date, at, now.tzinfo) <= now:
        return f"Это время уже прошло ({date.strftime('%d.%m.%Y')} {at.strftime('%H:%M')}, сейчас {now.strftime('%H:%M')})."
    return {"date": date, "time": at, "title": title, "repeat": None}


def repeat_label(repeat) -> str:
    if not repeat:
        return ""
    if len(repeat) == 7:
        return "каждый день"
    if repeat == list(range(5)):
        return "по будням"
    if len(repeat) == 1:
        return WD_EACH[repeat[0]]
    return "по дням: " + ", ".join(WD_SHORT[i] for i in repeat)


def fire_at(item: dict, tz) -> dt.datetime:
    return dt.datetime.combine(dt.date.fromisoformat(item["date"]), dt.time.fromisoformat(item["time"]), tz)


def next_occurrence(item: dict, now: dt.datetime) -> dt.date | None:
    """Следующая дата повторяющегося напоминания строго после текущей и позже now."""
    cur = dt.date.fromisoformat(item["date"])
    at = dt.time.fromisoformat(item["time"])
    for k in range(1, 16):
        d = cur + dt.timedelta(days=k)
        if d.weekday() in item["repeat"] and dt.datetime.combine(d, at, now.tzinfo) > now:
            return d
    return None


def due_timed(st: dict, now: dt.datetime) -> list:
    """Сработавшие напоминания со временем: [(id, текст, лог)]. Меняет st. Одно сообщение на напоминание
    за проход; повторяющееся после простоя шлётся один раз и переходит на ближайшую будущую дату."""
    out = []
    for it in st["items"]:
        if not it.get("time"):
            continue
        sn = it.get("snooze_until")
        if sn and now >= dt.datetime.fromisoformat(sn):
            it.pop("snooze_until", None)
            out.append((it["id"], f"⏰ {it['title']}", f"snooze #{it['id']} отложенное, сейчас {now.isoformat(timespec='seconds')}"))
        if it.get("done"):
            continue
        due = fire_at(it, now.tzinfo)
        if now < due:
            continue
        late = int((now - due).total_seconds() // 60)
        note = f" (пропущено в {it['time']})" if late >= LATE_NOTE_MIN else ""
        out.append((it["id"], f"⏰ {it['title']}{note}",
                    f"fire #{it['id']} срок {due.isoformat(timespec='minutes')} сейчас {now.isoformat(timespec='seconds')} опоздание {late} мин"))
        nxt = next_occurrence(it, now) if it.get("repeat") else None
        if nxt:
            it["date"] = nxt.isoformat()
        else:
            it["done"] = now.date().isoformat()
    return out


GUARD_GRACE_MIN = 5           # Watchdog grace period in minutes before flagging a reminder as missed
WATCH_KEEP = 50


def load_watch(path) -> dict:
    """Сторож: pending — отправки, начатые и не подтверждённые; alerted — о чём уже сказали; sent — недавние факты."""
    blank = {"pending": {}, "alerted": [], "sent": []}
    try:
        w = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return blank  # Missing file is normal
    except (OSError, ValueError) as e:
        _quarantine(path, f"не прочитался ({type(e).__name__})")
        return blank
    if not isinstance(w, dict) or not isinstance(w.get("pending"), dict):
        _quarantine(path, "неожиданный формат")
        return blank
    w.setdefault("alerted", [])
    w.setdefault("sent", [])
    return w


def save_watch(path, w: dict):
    w["alerted"] = w["alerted"][-WATCH_KEEP * 4:]
    w["sent"] = w["sent"][-WATCH_KEEP:]
    save_state(path, w)


def guard_check(w: dict, st: dict, now: dt.datetime, pass_age_s: float) -> list:
    """Сверка плана с фактом. Меняет w. Возвращает тексты для владельца (каждое пропущенное — один раз):
    1) отправка начата, но не подтверждена за GUARD_GRACE_MIN (сбой или перезапуск между отметкой и отправкой);
    2) проход «due» не завершался дольше запаса, а напоминания со временем уже просрочены."""
    out = []
    grace = dt.timedelta(minutes=GUARD_GRACE_MIN)
    for pkey, p in list(w["pending"].items()):
        if now - dt.datetime.fromisoformat(p["at"]) >= grace:
            del w["pending"][pkey]
            out.append(f"Напоминание №{p['id']} «{p['title']}» должно было прийти в {p['due']}, "
                       f"но отправка не подтверждена. Проверь, что не пропустил.")
    if pass_age_s > GUARD_GRACE_MIN * 60:
        late = []
        for it in st["items"]:
            if not it.get("time") or it.get("done"):
                continue
            key = f"{it['id']}:{it['date']}:{it['time']}"
            if now - fire_at(it, now.tzinfo) >= grace and key not in w["alerted"]:
                w["alerted"].append(key)
                late.append(f"№{it['id']} «{it['title']}» ({it['time']})")
        if late:
            out.append(f"Проверка напоминаний не выполнялась {int(pass_age_s // 60)} мин. "
                       f"Просрочено: {'; '.join(late[:3])}" + (f" и ещё {len(late) - 3}" if len(late) > 3 else "") + ".")
    return out


def why_due(why: str, now: dt.datetime) -> str:
    """ЧЧ:ММ, когда должно было прийти (из строки журнала fire: «срок 2026-11-11T18:00»); отложенное — сейчас."""
    m = re.search(r"срок \d{4}-\d\d-\d\dT(\d\d:\d\d)", why)
    return m.group(1) if m else now.strftime("%H:%M")


def timed_when(item: dict) -> str:
    return f"{fmt(item['date'])} {item['time']}"


def days_left(item: dict, today: dt.date) -> int:
    return (dt.date.fromisoformat(item["date"]) - today).days


def due_messages(st: dict, today: dt.date) -> list:
    """Что слать сегодня: [(текст, срочно)]. Меняет st (отметки sent/done). Ключевое: не больше одного
    сообщения на напоминание за проход, пропущенные «за N» гасятся (после простоя не будет лавины)."""
    out = []
    for it in st["items"]:
        if it.get("done") or it.get("time"):  # Timed reminders are handled by due_timed
            continue
        left = days_left(it, today)
        offs = [b for b in it.get("before", []) if b >= left and b not in it.setdefault("sent", [])]
        if left < 0:
            it["done"] = today.isoformat()
            if 0 not in it["sent"]:
                out.append((f"Срок прошёл {-left} дн. назад ({fmt(it['date'])}): {it['title']}", False))
            continue
        if left == 0:
            it["sent"] = sorted(set(it["sent"] + offs + [0]))
            it["done"] = today.isoformat()
            out.append((f"Сегодня: {it['title']}", True))
        elif offs:
            it["sent"] = sorted(set(it["sent"] + offs))
            out.append((f"Через {left} дн. ({fmt(it['date'])}): {it['title']}", False))
    return out


def prune(st: dict, today: dt.date):
    def keep(it):
        d = it.get("done")
        return not d or (today - dt.date.fromisoformat(d)).days < KEEP_DONE_DAYS
    st["items"] = [i for i in st["items"] if keep(i)]


def fmt(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return d.strftime("%d.%m.%Y")


def plural_days(n: int) -> str:
    if 11 <= n % 100 <= 14:
        return f"{n} дней"
    return f"{n} " + {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(n % 10, "дней")


def active(st: dict) -> list:
    return sorted((i for i in st["items"] if not i.get("done")), key=lambda i: (i["date"], i.get("time", ""), i["id"]))


def render(st: dict, today: dt.date, now: dt.datetime | None = None, place: str = "") -> str:
    items = active(st)
    foot = f"\nСейчас {now.strftime('%H:%M')}, пояс {zone_label(now, place)}." if now else ""
    if not items:
        return "Напоминаний нет. Добавить: /remind завтра 18:00 Отправить отчёт" + foot
    lines = []
    for i in items:
        left = days_left(i, today)
        when = "сегодня" if left == 0 else f"через {plural_days(left)}" if left > 0 else f"просрочено на {plural_days(-left)}"
        if i.get("time"):
            rep = f", {repeat_label(i.get('repeat'))}" if i.get("repeat") else ""
            lines.append(f"№{i['id']} · {timed_when(i)} ({when}{rep}) — {i['title']}")
            continue
        lines.append(f"№{i['id']} · {fmt(i['date'])} ({when}) — {i['title']}"
                     f" [за {', '.join(map(str, i.get('before', []))) or '—'}]")
    return "\n".join(lines) + "\nОтменить: /unremind N" + foot


def setup(api):
    path = api.data_dir / "reminders.json"

    log_path = api.data_dir / "reminders.log"
    try:
        cfg = json.loads((api.data_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    tz_name = str(cfg.get("tz") or getattr(api, "timezone", "") or DEFAULT_TZ).strip()
    offset_h = cfg.get("utc_offset_hours", DEFAULT_OFFSET_H)
    tz = owner_tz(tz_name, offset_h)
    default_place = "" if _is_offset_label(tz_name) else tz_name
    place = str(cfg.get("place") or default_place or OWNER_PLACE).strip()
    state = {"checked": False, "pass_ts": time.time()}  # pass_ts is the last completed due-check timestamp (for the watchdog)
    watch_path = api.data_dir / "watch.json"
    ack_path = api.data_dir / "tz_ack.json"

    def calendar_view(date_from: dt.date, date_to: dt.date) -> dict:
        events = []
        calendar_id = "aethon:reminders"
        for item in load_state(path)["items"]:
            try:
                first = dt.date.fromisoformat(item["date"])
                at = dt.time.fromisoformat(item["time"]) if item.get("time") else None
            except (KeyError, TypeError, ValueError):
                continue
            repeat = item.get("repeat") if not item.get("done") else None
            day = max(date_from, first)
            last = date_to if repeat else min(date_to, first)
            while day <= last:
                if not repeat or day.weekday() in repeat:
                    events.append({
                        "id": f"{item['id']}:{day.isoformat()}",
                        "calendar_id": calendar_id,
                        "title": item["title"],
                        "start": (dt.datetime.combine(day, at).isoformat(timespec="minutes")
                                  if at is not None else day.isoformat()),
                        "all_day": at is None,
                    })
                day += dt.timedelta(days=1)
            if item.get("snooze_until"):
                try:
                    until = dt.datetime.fromisoformat(item["snooze_until"]).astimezone(tz)
                except (TypeError, ValueError):
                    continue
                if date_from <= until.date() <= date_to:
                    events.append({
                        "id": f"{item['id']}:snooze",
                        "calendar_id": calendar_id,
                        "title": item["title"],
                        "start": until.replace(tzinfo=None).isoformat(timespec="minutes"),
                        "all_day": False,
                        "notes": "Отложенное напоминание",
                    })
        return {
            "calendars": [{"id": calendar_id, "name": "Напоминания", "color": "#C08426"}],
            "events": events,
        }

    api.expose("calendar_view.reminders", calendar_view)

    def now_dt():
        return dt.datetime.now(tz)

    def today():
        return now_dt().date()

    def log(line: str):
        """Журнал создания и срабатывания: по нему видно, почему напоминание пришло не вовремя или не пришло."""
        try:
            if log_path.exists() and log_path.stat().st_size > LOG_MAX:
                keep = log_path.read_text(encoding="utf-8")[-LOG_MAX // 2:]
                log_path.write_text(keep[keep.find("\n") + 1:], encoding="utf-8")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{now_dt().strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass  # Logging must not break reminders

    def add_timed(spec: dict) -> str:
        st = load_state(path)
        if len(active(st)) >= MAX_ITEMS:
            return f"Слишком много активных напоминаний (>{MAX_ITEMS}). Отмени лишние: /unremind N"
        it = {"id": st["next"], "date": spec["date"].isoformat(), "time": spec["time"].strftime("%H:%M"),
              "title": spec["title"], "repeat": spec["repeat"]}
        st["next"] += 1
        st["items"].append(it)
        save_state(path, st)
        at = fire_at(it, tz)
        log(f"create #{it['id']} на {at.isoformat(timespec='minutes')} повтор={repeat_label(it['repeat']) or 'нет'} «{it['title'][:60]}»")
        zone = zone_label(at, place)
        if it["repeat"]:
            return f"Записал №{it['id']}: {repeat_label(it['repeat'])} в {it['time']} ({zone}). Ближайшее — {fmt(it['date'])}. {it['title']}"
        return f"Записал №{it['id']}: {fmt(it['date'])} в {it['time']} ({zone}). {it['title']}"

    def snooze(arg: str) -> str:
        a = arg.strip().lstrip("№#")
        if not a.isdigit():
            return "Номер из /reminders: /remind snooze 3"
        st = load_state(path)
        for it in st["items"]:
            if it["id"] == int(a) and it.get("time"):
                until = now_dt() + dt.timedelta(minutes=SNOOZE_MIN)
                it["snooze_until"] = until.isoformat(timespec="seconds")
                save_state(path, st)
                log(f"snooze #{it['id']} до {until.isoformat(timespec='minutes')}")
                return f"Отложил на {SNOOZE_MIN} минут: напомню в {until.strftime('%H:%M')}."
        return f"Нет напоминания №{a} со временем."

    @api.command("remind", "напоминание: /remind завтра 18:00 текст · /remind каждый день 9:00 текст · /remind 15.01.2027 текст за 30,7,1")
    def remind(args):
        word, _, tail = args.strip().partition(" ")
        if word.lower() == "snooze":
            return snooze(tail)
        now = now_dt()
        timed = parse_timed(args, now)
        if isinstance(timed, str):
            return timed
        if timed:
            return add_timed(timed)
        res = parse_add(args, today())
        if isinstance(res, str):
            return res
        date, title, before = res
        st = load_state(path)
        if len(active(st)) >= MAX_ITEMS:
            return f"Слишком много активных напоминаний (>{MAX_ITEMS}). Отмени лишние: /unremind N"
        # Do not fire reminders for dates that have already passed, or they would trigger immediately.
        left = (date - today()).days
        it = {"id": st["next"], "date": date.isoformat(), "title": title, "before": before,
              "sent": [b for b in before if b > left]}
        if left < 0:
            return "Эта дата уже в прошлом."
        st["next"] += 1
        st["items"].append(it)
        save_state(path, st)
        return f"Записал №{it['id']}: {fmt(it['date'])} — {title}. Напомню за {', '.join(map(str, before))} и в сам день."

    @api.command("reminders", "список контрольных дат и напоминаний")
    def reminders(_args):
        return render(load_state(path), today(), now_dt(), place)

    @api.command("unremind", "отменить напоминание: /unremind N")
    def unremind(args):
        a = args.strip().lstrip("№#")
        if not a.isdigit():
            return "Номер из /reminders: /unremind 3"
        st = load_state(path)
        for it in st["items"]:
            if it["id"] == int(a) and not it.get("done"):
                st["items"].remove(it)
                save_state(path, st)
                log(f"cancel #{it['id']}")
                return f"Отменил №{it['id']}: {it['title']}"
        return f"Нет активного напоминания №{a}. Список: /reminders"

    @api.every(60, "due")
    def due():
        now = now_dt()
        if not state["checked"]:  # First pass after startup: compare host timezone against owner timezone
            state["checked"] = True
            warn = tz_check(now, place)
            pc = utc_label(dt.datetime.now().astimezone())
            acked = load_ack(ack_path)
            log(f"start пояс владельца {utc_label(now)}, пояс ПК {pc}"
                + (" — РАСХОЖДЕНИЕ" if warn else ""))
            if warn and acked == pc:
                log(f"tz_ack известно: пояс ПК {pc} уже подтверждён, молчу")
            elif warn:
                api.notify(warn, True)
                if save_ack(ack_path, pc):
                    log(f"tz_ack записано: расхождение при поясе ПК {pc} показано, повторять не буду")
        st = load_state(path)
        before = json.dumps(st, sort_keys=True)
        msgs = due_messages(st, now.date())
        timed = due_timed(st, now)
        prune(st, now.date())
        if json.dumps(st, sort_keys=True) != before:
            save_state(path, st)  # Persist markers before sending so a failure will not cause duplicates
        for text, urgent in msgs:
            log(f"notify {text[:80]}")
            api.notify(text, urgent)
        wt = load_watch(watch_path)
        for rid, text, why in timed:
            log(why)
            pkey = f"{rid}:{now.isoformat(timespec='seconds')}"
            wt["pending"][pkey] = {"id": rid, "title": text.removeprefix("⏰ ")[:120], "due": why_due(why, now),
                                   "at": now.isoformat(timespec="seconds")}
            save_watch(watch_path, wt)  # Record schedule before sending so the watchdog catches lost deliveries
            try:
                api.report(text, "", "", [(f"/remind snooze {rid}", f"Отложить на {SNOOZE_MIN} минут")])
            except Exception as e:  # noqa: BLE001 — stays pending for the watchdog to report; do not crash the loop
                log(f"send_failed #{rid}: {type(e).__name__}: {e}")
                continue
            wt["pending"].pop(pkey, None)
            wt["sent"].append({"id": rid, "at": now.isoformat(timespec="seconds")})
            save_watch(watch_path, wt)
        state["pass_ts"] = time.time()

    @api.every(120, "guard")
    def guard():
        """Сторож: план против факта. Сообщает только о пропусках, коротким текстом без кнопок."""
        now = now_dt()
        wt = load_watch(watch_path)
        before = json.dumps(wt, sort_keys=True)
        alerts = guard_check(wt, load_state(path), now, time.time() - state["pass_ts"])
        if json.dumps(wt, sort_keys=True) != before:
            save_watch(watch_path, wt)  # Persist 'notified' markers before sending the message
        for text in alerts:
            log(f"guard {text[:100]}")
            api.notify(text, True)

    @api.tool("reminders", "напоминания владельца: что стоит сейчас и журнал (когда создано, когда сработало) — "
                           "reminders [слово для фильтра журнала]")
    def reminders_tool(args):
        """Модель видит то же, что код: список и журнал. Без этого на «ты проспал напоминание» ответ был
        «логов у меня нет»."""
        st = load_state(path)
        flt = args.strip().lower()
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        except OSError as e:
            lines = [f"(журнал не читается: {type(e).__name__}: {e})"]
        if flt:
            lines = [ln for ln in lines if flt in ln.lower()]
        return (render(st, today(), now_dt(), place) + "\n\nЖурнал (последние записи):\n"
                + ("\n".join(lines[-25:]) or "пусто: с появления журнала ничего не создавалось и не срабатывало"))

    @api.context
    def ctx(question):
        st = load_state(path)
        if not active(st) or not re.search(r"напомн|срок|дат[ауыеой]|дедлайн|когда|отработ|уход|уйти|контрол", question, re.I):
            return None
        return "Контрольные даты владельца (сегодня " + fmt(today().isoformat()) + "):\n" + render(st, today()) + \
            "\nДобавляет и отменяет сам владелец командами /remind и /unremind."
