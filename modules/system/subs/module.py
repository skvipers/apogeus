"""Модуль «Подписки»: события ядра и модулей → короткое сообщение владельцу.

/subs — что включено · /subs on <вид> [слово] — включить (слово: только события, где оно есть в тексте) ·
/subs off <вид> · /subs config · /subs set <ключ> <значение>.
События приходят через api.emit (очередь ядра), раздаёт основной цикл после плановых задач.
Модули могут регистрировать собственные виды событий через `api.call("subs.register_kind", kind, desc)`.
Состояние: data/modules/subs/subs.json {"on": {вид: слово}, "seen": [ключи]}; настройки: config.json; журнал: subs.log.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

KINDS = {
    "agent_done": "агент закончил задачу",
    "folder_changed": "файлы в подключённой папке изменились",
    "ride_window": "открылось подходящее погодное окно",
}
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
RANGE_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
SEEN_MAX = 300
LINES_MAX = 5
LOG_MAX = 100_000

DEFAULTS = {
    "max_lines": LINES_MAX,
    "quiet_hours": "",          # HH:MM-HH:MM (e.g. '00:00-09:00'), empty = no quiet hours
    "dedupe_window": SEEN_MAX,
    "subscriptions": {},        # {event_kind: filter_word} — synced with UI
}
EDITABLE_KEYS = ("max_lines", "quiet_hours", "dedupe_window", "subscriptions")


def _parse_range(s: str):
    m = RANGE_RE.match(str(s or ""))
    if not m:
        return None
    a, b, c, d = map(int, m.groups())
    if not (0 <= a <= 23 and 0 <= b <= 59 and 0 <= c <= 23 and 0 <= d <= 59):
        return None
    return a * 60 + b, c * 60 + d


def in_quiet_hours(quiet: str, now: dt.datetime) -> bool:
    r = _parse_range(quiet)
    if r is None or r[0] == r[1]:
        return False
    t = now.hour * 60 + now.minute
    return r[0] <= t < r[1] if r[0] < r[1] else (t >= r[0] or t < r[1])


def load_config(raw) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if not isinstance(raw, dict):
        return cfg
    for k, lo, hi in (("max_lines", 1, 20), ("dedupe_window", 50, 2000)):
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            cfg[k] = v
    qh = str(raw.get("quiet_hours") or "").strip()
    if qh and _parse_range(qh) is not None:
        cfg["quiet_hours"] = qh
    if isinstance(raw.get("subscriptions"), dict):
        cfg["subscriptions"] = {
            str(k).strip().lower(): str(v or "")[:60]
            for k, v in raw["subscriptions"].items()
            if isinstance(k, str) and KIND_RE.match(k.strip().lower())
        }
    return cfg


def format_config(cfg: dict, active_on: dict, *, system_quiet: str = "") -> str:
    raw_qh = cfg["quiet_hours"]
    if not raw_qh:
        qh = f"{system_quiet} (системные)" if system_quiet else "системные"
    elif raw_qh == "00:00-00:00":
        qh = "выкл (переопределено)"
    else:
        qh = f"{raw_qh} (переопределено)"
    subs = ", ".join(
        f"{k} ({v})" if v else k for k, v in sorted(active_on.items())
    ) or "нет"
    return "\n".join([
        "Настройки подписок:",
        f"• Активные подписки: {subs}",
        f"• Строк в одном сообщении (max_lines): {cfg['max_lines']}",
        f"• Тихие часы (quiet_hours): {qh}",
        f"• Память анти-дублей (dedupe_window): {cfg['dedupe_window']}",
        "Изменить: /subs set max_lines 8 · /subs set quiet_hours 00:00-09:00|off|system · /subs on <вид> [слово]",
    ])


def apply_setting(raw: dict, key: str, value: str) -> tuple[dict | None, str]:
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k in ("max_lines", "dedupe_window"):
        try:
            num = int(v)
        except ValueError:
            return None, f"Для {k} нужно целое число."
        lo, hi = (1, 20) if k == "max_lines" else (50, 2000)
        if not lo <= num <= hi:
            return None, f"Для {k} нужно число от {lo} до {hi}."
        data[k] = num
        return data, f"Сохранил {k} = {num}."
    if k == "quiet_hours":
        low = v.lower()
        if low in ("system", "default", "системные", "по умолчанию", ""):
            data[k] = ""
            return data, "Тихие часы подписок: используются системные (quiet_hours)."
        if low in ("off", "выкл", "нет", "none"):
            data[k] = "00:00-00:00"
            return data, "Тихие часы для подписок выключены (переопределение)."
        if _parse_range(v) is None:
            return None, "Нужен диапазон ЧЧ:ММ-ЧЧ:ММ (например 00:00-09:00), off или system."
        data[k] = v
        return data, f"Тихие часы подписок: {v} (переопределение)."
    return None, "Доступные ключи: max_lines, quiet_hours, dedupe_window."


def load_state(path) -> dict:
    p = Path(path)
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"on": {}, "seen": []}  # Missing file is normal
    except (OSError, ValueError) as e:
        try:  # Do not overwrite corrupted state silently: back it up and log on load
            bad = p.with_name(p.name + ".bad")
            if not bad.exists() and p.exists():
                bad.write_bytes(p.read_bytes())
            with p.with_name("load_errors.log").open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {p.name}: {type(e).__name__}; начато с пустого\n")
        except OSError:
            pass  # Intentional: disk unavailable, nowhere left to write
        return {"on": {}, "seen": []}
    if not isinstance(st, dict) or not isinstance(st.get("on"), dict):
        return {"on": {}, "seen": []}
    st["seen"] = [k for k in st.get("seen", []) if isinstance(k, str)]
    return st


def save_state(path, st: dict, *, seen_max: int = SEEN_MAX):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    st["seen"] = st["seen"][-max(50, int(seen_max)):]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def select(batch: list, st: dict) -> list:
    """Из пачки событий — те, что подходят подпискам и ещё не показывались. Меняет st["seen"].
    Возвращает [(вид, текст)]; повтор по ключу внутри пачки и между пачками отсекается."""
    out = []
    for kind, text, key, _src in batch:
        if kind not in st["on"]:
            continue
        word = (st["on"][kind] or "").lower()
        if word and word not in text.lower():
            continue
        ident = f"{kind}:{key or text}"
        if ident in st["seen"]:
            continue
        st["seen"].append(ident)
        out.append((kind, text))
    return out


def render(items: list, *, max_lines: int = LINES_MAX) -> str | None:
    """Одно короткое сообщение на проход: строки событий, лишнее — «…и ещё N»."""
    if not items:
        return None
    lim = max(1, int(max_lines))
    lines = [t for _, t in items[:lim]]
    if len(items) > lim:
        lines.append(f"…и ещё {len(items) - lim}")
    return "\n".join(lines)


def listing(st: dict, kinds: dict[str, str] | None = None) -> str:
    catalog = kinds or KINDS
    lines = ["Подписки (сообщение в чат, без кнопок):"]
    for kind, what in catalog.items():
        if kind in st["on"]:
            word = st["on"][kind]
            lines.append(f"• {kind} — включена: {what}" + (f" (только со словом «{word}»)" if word else ""))
        else:
            lines.append(f"• {kind} — выключена: {what}")
    lines.append("Включить: /subs on <вид> [слово] · выключить: /subs off <вид> · настройки: /subs config")
    return "\n".join(lines)


def setup(api):
    path = api.data_dir / "subs.json"
    cfg_path = api.data_dir / "config.json"
    log_path = api.data_dir / "subs.log"
    kinds = dict(KINDS)

    def load_cfg_raw() -> dict:
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_cfg_raw(data: dict):
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)

    def config() -> dict:
        return load_config(load_cfg_raw())

    def active_state() -> tuple[dict, dict]:
        cfg_raw = load_cfg_raw()
        cfg = load_config(cfg_raw)
        st = load_state(path)
        # If config.json defines a newer 'subscriptions' dict (from UI) than subs.json, sync it
        if "subscriptions" in cfg_raw and isinstance(cfg_raw["subscriptions"], dict):
            ui_subs = {k: v for k, v in cfg["subscriptions"].items() if k in kinds}
            if cfg_path.exists() and (not path.exists() or cfg_path.stat().st_mtime > path.stat().st_mtime):
                st["on"] = ui_subs
        return st, cfg

    def log(line: str):
        try:
            if log_path.exists() and log_path.stat().st_size > LOG_MAX:
                keep = log_path.read_text(encoding="utf-8")[-LOG_MAX // 2:]
                log_path.write_text(keep[keep.find("\n") + 1:], encoding="utf-8")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass  # Logging must not break delivery

    def register_kind(kind: str, description: str) -> bool:
        k = str(kind or "").strip().lower()
        if not KIND_RE.match(k):
            return False
        kinds[k] = " ".join(str(description or k).split())[:100]
        return True

    def editable_cfg() -> dict:
        st, cfg = active_state()
        return {
            "max_lines": cfg["max_lines"],
            "quiet_hours": cfg["quiet_hours"],
            "system_quiet_hours": api.quiet_hours if hasattr(api, "quiet_hours") else "01:00-10:00",
            "dedupe_window": cfg["dedupe_window"],
            "subscriptions": dict(st["on"]),
        }

    @api.command("subs", "подписки на события: /subs · on <вид> [слово] · off <вид> · config · set <ключ> <знач>")
    def subs(args):
        raw_args = args.strip()
        parts = raw_args.split()
        st, cfg = active_state()
        if not parts:
            return listing(st, kinds)
        act = parts[0].lower()
        if act in ("config", "settings", "настройки"):
            return format_config(cfg, st["on"], system_quiet=api.quiet_hours if hasattr(api, "quiet_hours") else "")
        if act == "set":
            sp = raw_args.split(None, 2)
            if len(sp) < 3:
                return "Пример: /subs set max_lines 8 · /subs set quiet_hours 00:00-09:00"
            updated, msg = apply_setting(load_cfg_raw(), sp[1], sp[2])
            if updated is not None:
                save_cfg_raw(updated)
            return msg
        if act not in ("on", "off") or len(parts) < 2:
            return listing(st, kinds)
        kind = parts[1].lower()
        if kind not in kinds:
            return f"Нет такого вида «{kind}». Есть: {', '.join(kinds)}"
        if act == "on":
            st["on"][kind] = " ".join(parts[2:])[:60]
            save_state(path, st, seen_max=cfg["dedupe_window"])
            log(f"on {kind} слово={st['on'][kind]!r}")
            return f"Включил {kind}: {kinds[kind]}."
        st["on"].pop(kind, None)
        save_state(path, st, seen_max=cfg["dedupe_window"])
        log(f"off {kind}")
        return f"Выключил {kind}."

    api.provide("events_wanted", lambda: sorted(active_state()[0]["on"]))
    api.provide("config:subs", editable_cfg)
    if hasattr(api, "expose"):
        api.expose("subs.register_kind", register_kind)

    @api.on_event
    def handle(batch):
        st, cfg = active_state()
        if not st["on"]:
            return
        if hasattr(api, "is_quiet"):
            if api.is_quiet(cfg["quiet_hours"], api.now()):
                return
        elif cfg["quiet_hours"] and in_quiet_hours(cfg["quiet_hours"], api.now()):
            return
        items = select(batch, st)
        text = render(items, max_lines=cfg["max_lines"])
        if not text:
            return
        save_state(path, st, seen_max=cfg["dedupe_window"])  # Persist markers before sending so a failure will not cause duplicates
        log(f"notify {len(items)} соб.: {text[:80]!r}")
        api.notify(text)
