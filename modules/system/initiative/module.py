"""Модуль «Инициатива»: ассистент пишет первым, когда накопленное «что сказать» перевесило порог.

Источники (правила, без модели): готовая доработка без ответа, сухое окно для моноколеса, мало места на
диске, задачи бэклога без движения, подошедший срок хвоста (state/followups.json), прогресс сбора данных
(поставщики `progress:<имя>` любых модулей: сколько есть, сколько нужно → прогноз, когда хватит).
Текст сообщения пишет не шаблон, а сам ассистент: наблюдения уходят в обход (`api.reflect`), шаблон остаётся
запасным. Раз в день в «часы обхода» обход идёт и без накопленного — ассистент сам решает, есть ли что
сказать (может ответить «НЕТ»). Ключ источника — «категория:что-то»; новые источники (новости, сроки, проекты) просто отдают
свои ключи, вес категории берётся из конфига. Накопленное лежит в очереди state.json; раз в проверку
считается вес = Σ вес_категории и сравнивается с порогом, который растёт от тишины владельца
и зависит от времени суток. Жёсткие предохранители (в коде, модель до них не дотягивается): ночные часы,
явная тишина (`mute_until`), минимальный промежуток между сообщениями — они сильнее любого веса.

Все числа — в DEFAULTS и переопределяются в data/modules/initiative/config.json (в коде ничего про
конкретного владельца). Каждое инициативное сообщение пишется в log.jsonl без текста и личных данных:
время, счётчики по категориям, вес, порог, категория, исход (fast | late | none | asked_less), анонимный
id источника. /initiative — счётчики и порог; кнопка «Выгрузить данные» — CSV одним сообщением;
/initiative import склеивает CSV из папки import/ в общий набор dataset.csv (только через ASK).
Данные нужны для будущего подбора весов и порога малой моделью; правила остаются предохранителем.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import os
import re
import shutil
import string
import time
import uuid
from pathlib import Path

DEFAULT_NIGHT = "01:00-10:00"

DEFAULTS = {
    "weights": {"stale": 1.0, "ride": 1.0, "disk": 2.0, "news": 0.5, "deadline": 1.5, "project": 1.0,
                "idle": 1.0, "follow": 1.7, "progress": 1.0},
    "default_weight": 1.0,
    "labels": {"stale": "доработки", "ride": "погода", "disk": "диск", "news": "новости",
               "deadline": "сроки", "project": "проекты", "idle": "бэклог", "follow": "хвосты",
               "progress": "сбор данных"},
    "threshold": 0.8,                       # Base threshold in weight units
    "day_factor": {"10-12": 1.3, "12-22": 1.0, "22-24": 2.0},   # 'start-end' hour window -> threshold multiplier
    "silence_gain": 0.5,                    # Threshold grows up to (1 + gain) when owner silence >= silence_cap_h
    "silence_cap_h": 48,
    "night": "",                            # Empty = system quiet_hours; HH:MM-HH:MM = override; 00:00-00:00 = disabled
    "mute_until": "",                       # Hard mute until ISO timestamp (e.g. 2026-11-07T09:00)
    "min_gap_h": 2,                         # Hard cooldown: at most one message per N hours
    "max_items": 3,                         # Max items in one message
    "pending_ttl_h": 48,                    # Queued items older than this expire
    "repeat_days": 3,                       # Do not repeat the same key more often than every N days
    "stale_h": 24,                          # 'ready' proposal waiting for owner reply longer than this
    "low_gb": 25,
    "idle_h": 24,                           # Backlog item sitting in 'new' longer than this counts as stalled
    "think_hours": "18:00-21:00",           # Daily reflection window even when nothing crossed the threshold
    "dataset_need": 200,                    # Number of outcomes needed before tuning weights and threshold with a model
    "reflect_per_day": 3,                   # Model-driven reflections per day (~$0.1-0.3 each); beyond this, fall back to template
    "progress_first_days": 3,               # Wait at least this many days of observation before the first data-collection progress report
    "forecast_max_age_h": 12,
    "weather_from_hour": 17,                # Mention tomorrow's weather window in the evening
    "fast_min": 30,                         # Reply within this many minutes counts as 'fast'
    "late_h": 12,                           # Beyond this window counts as 'no reply'
    "less_words": ["реже", "не пиши", "хватит", "отстань", "меньше сообщ"],
    "import_max_files": 20,
    "import_max_bytes": 2_000_000,
    "import_time_s": 10,
}
OUTCOMES = ("fast", "late", "none", "asked_less")
BASE_COLS = ["ts", "hour", "score", "threshold", "category", "outcome", "source"]
CAT_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
SRC_RE = re.compile(r"^[0-9a-f]{6,32}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")

def drives():
    if os.name == "nt":
        return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
    return ["/"]


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_text(path: Path, text: str):
    """Атомарно; на Windows os.replace падает, пока файл читает другой процесс — повторяем."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    for i in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 4:
                raise
            time.sleep(0.2)


EDITABLE_KEYS = (
    "night",
    "mute_until",
    "min_gap_h",
    "threshold",
    "think_hours",
    "reflect_per_day",
    "max_items",
    "repeat_days",
    "pending_ttl_h",
    "weights",
)


def editable_config(raw, *, system_quiet: str = "") -> dict:
    """Настройки инициативы для UI и /initiative config (пустой night = наследовать системные quiet_hours)."""
    cfg = load_config(raw)
    out = {k: cfg[k] for k in EDITABLE_KEYS}
    raw_night = str(raw.get("night") or "").strip() if isinstance(raw, dict) else ""
    out["night"] = raw_night
    if system_quiet:
        out["system_quiet_hours"] = system_quiet
    return out


def format_config(cfg: dict, *, raw_night: str = "", system_quiet: str = "") -> str:
    mute = cfg["mute_until"] or "выкл"
    weights = ", ".join(f"{k}={v:g}" for k, v in sorted(cfg["weights"].items()))
    eff_night = cfg["night"] or system_quiet or DEFAULT_NIGHT
    if not raw_night:
        night_str = f"{eff_night} (системные)"
    elif raw_night == "00:00-00:00":
        night_str = "выкл (переопределено)"
    else:
        night_str = f"{raw_night} (переопределено)"
    return "\n".join([
        "Настройки инициативы:",
        f"• Тихие часы (night): {night_str}",
        f"• Пауза до (mute_until): {mute}",
        f"• Мин. интервал (min_gap_h): {cfg['min_gap_h']:g} ч",
        f"• Порог срабатывания (threshold): {cfg['threshold']:g}",
        f"• Окно обхода (think_hours): {cfg['think_hours']}",
        f"• Обходов с моделью в сутки (reflect_per_day): {int(cfg['reflect_per_day'])}",
        f"• Пунктов в сообщении (max_items): {int(cfg['max_items'])}",
        f"• Повтор ключа не чаще (repeat_days): {int(cfg['repeat_days'])} дн.",
        f"• Актуальность в очереди (pending_ttl_h): {cfg['pending_ttl_h']:g} ч",
        f"• Веса категорий (weight.<имя>): {weights}",
        "Изменить: /initiative set <ключ> <значение> (night: ЧЧ:ММ-ЧЧ:ММ | off | system) · пауза: /initiative mute <часы|off>",
    ])


def apply_setting(raw: dict, key: str, value: str, now: dt.datetime | None = None) -> tuple[dict | None, str]:
    """Проверить и применить одну настройку в raw-словарь config.json. Возвращает (updated | None, message)."""
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k == "night":
        low = v.lower()
        if low in ("system", "default", "системные", "по умолчанию", ""):
            data[k] = ""
            return data, "Тихие часы инициативы: используются системные (quiet_hours)."
        if low in ("off", "выкл", "нет", "none"):
            data[k] = "00:00-00:00"
            return data, "Тихие часы для инициативы отключены (переопределение)."
        if parse_range(v) is None:
            return None, "Для night нужен диапазон ЧЧ:ММ-ЧЧ:ММ (например 23:00-09:00), off или system."
        data[k] = v
        return data, f"Сохранил night = {v} (переопределение)."
    if k == "think_hours":
        if v.lower() in ("off", "выкл", "нет", "none"):
            v = "00:00-00:00"
        elif parse_range(v) is None:
            return None, f"Для {k} нужен диапазон ЧЧ:ММ-ЧЧ:ММ (например 18:00-21:00) или off."
        data[k] = v
        return data, f"Сохранил {k} = {v}."
    if k == "mute_until":
        if v.lower() in ("off", "выкл", "нет", "none", ""):
            data[k] = ""
            return data, "Пауза инициативы снята."
        try:
            dt.datetime.fromisoformat(v)
        except ValueError:
            return None, "Для mute_until нужна ISO-дата (например 2026-11-27T09:00) или off."
        data[k] = v
        return data, f"Пауза инициативы до {v}."
    if k in ("min_gap_h", "threshold", "pending_ttl_h"):
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, f"Для {k} нужно число."
        lo = {"min_gap_h": 0.0, "threshold": 0.1, "pending_ttl_h": 1.0}[k]
        if not math.isfinite(num) or num < lo:
            return None, f"Для {k} нужно число ≥ {lo:g}."
        data[k] = num
        return data, f"Сохранил {k} = {num:g}."
    if k in ("reflect_per_day", "max_items", "repeat_days"):
        try:
            num = int(v)
        except ValueError:
            return None, f"Для {k} нужно целое число."
        lo = {"reflect_per_day": 0, "max_items": 1, "repeat_days": 1}[k]
        if num < lo:
            return None, f"Для {k} нужно целое число ≥ {lo}."
        data[k] = num
        return data, f"Сохранил {k} = {num}."
    if k.startswith("weight."):
        cat = k.split(".", 1)[1].strip()
        if not CAT_RE.match(cat):
            return None, f"Неверное имя категории «{cat}»."
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, "Вес должен быть числом ≥ 0."
        if not math.isfinite(num) or num < 0:
            return None, "Вес должен быть числом ≥ 0."
        weights = dict(data.get("weights")) if isinstance(data.get("weights"), dict) else {}
        weights[cat] = num
        data["weights"] = weights
        return data, f"Сохранил вес категории «{cat}» = {num:g}."
    allowed = ", ".join(x for x in EDITABLE_KEYS if x != "weights") + ", weight.<категория>"
    return None, f"Неизвестный ключ «{key}». Доступно: {allowed}."


# --- config ---
def load_config(raw, *, system_quiet: str = "") -> dict:
    """DEFAULTS + переопределения; значение другого типа, чем в DEFAULTS, игнорируется."""
    cfg = json.loads(json.dumps(DEFAULTS))
    if isinstance(raw, dict):
        for k, v in raw.items():
            d = DEFAULTS.get(k)
            if d is None:
                continue
            if isinstance(d, dict):
                if isinstance(v, dict):
                    cfg[k] = {**d, **v}
            elif isinstance(d, bool) or isinstance(v, bool):
                continue
            elif isinstance(d, (int, float)):
                if isinstance(v, (int, float)) and math.isfinite(v):
                    cfg[k] = v
            elif type(v) is type(d):
                cfg[k] = v
    if not str(cfg.get("night") or "").strip():
        cfg["night"] = str(system_quiet or "").strip() or DEFAULT_NIGHT
    return cfg


# --- state: cooldowns and queue ---
def fresh_state(state: dict, today: str) -> dict:
    if state.get("day") != today:
        state = {**state, "day": today, "sent": 0}
    state.setdefault("seen", {})
    state.setdefault("pending", [])
    return state


def is_repeat(state: dict, key: str, today: dt.date, cfg: dict | None = None) -> bool:
    days = (cfg or DEFAULTS)["repeat_days"]
    last = state["seen"].get(key)
    return bool(last) and (today - dt.date.fromisoformat(last)).days < days


def prune_seen(state: dict, today: dt.date, cfg: dict | None = None):
    days = (cfg or DEFAULTS)["repeat_days"]
    state["seen"] = {k: v for k, v in state["seen"].items()
                     if (today - dt.date.fromisoformat(v)).days < days * 4}


def category_of(key: str) -> str:
    c = key.split(":", 1)[0].lower()
    return c if CAT_RE.match(c) else "other"


# --- triggers: each returns [(key, text)] ---
def ready_ts(p: dict) -> float:
    return p.get("ready_ts") or (p.get("started", 0) + (p.get("minutes") or 0) * 60)


def trigger_stale_proposals(proposals: list, now_ts: float, cfg: dict | None = None) -> list:
    stale_s = (cfg or DEFAULTS)["stale_h"] * 3600
    out = []
    for p in proposals:
        if p.get("status") != "ready":
            continue
        ts = ready_ts(p)
        if ts and now_ts - ts > stale_s:
            hours = int((now_ts - ts) // 3600)
            out.append((f"stale:{p['id']}:{p.get('build', '')}",
                        f"Доработка №{p['id']} «{p['title']}» готова уже {hours} ч и ждёт ответа. "
                        f"/diff {p['id']}, /ship {p['id']} или /drop {p['id']}."))
    return out


def trigger_weather(snapshot: dict | None, now: dt.datetime, cfg: dict | None = None) -> list:
    cfg = cfg or DEFAULTS
    if (not snapshot or now.hour < cfg["weather_from_hour"]
            or time.time() - snapshot.get("ts", 0) > cfg["forecast_max_age_h"] * 3600):
        return []
    tomorrow = (now.date() + dt.timedelta(days=1)).isoformat()
    wins = [w for w in (snapshot.get("windows") or []) if w[0] == tomorrow]
    if not wins:
        return []
    w = max(wins, key=lambda w: w[2] - w[1])
    return [(f"ride:{tomorrow}", f"Завтра {w[1]:02d}–{w[2]:02d} сухо и ~{w[3]:.0f}° — окно для моноколеса.")]


def trigger_disk(usage: list, cfg: dict | None = None) -> list:
    """usage: [(диск, свободно_ГБ)]."""
    low = (cfg or DEFAULTS)["low_gb"]
    return [(f"disk:{d[:1]}", f"На {d} осталось {free:.1f} ГБ (порог {low}).")
            for d, free in usage if free < low]


def trigger_idle_backlog(proposals: list, now_ts: float, cfg: dict | None = None) -> list:
    """Задачи, которые лежат в бэклоге «новыми» и никто их не запускает (было: три находки архитектора висели
    два дня, пока владелец не спросил). Один пункт на весь набор, чтобы не сыпать по сообщению на задачу."""
    idle_s = (cfg or DEFAULTS)["idle_h"] * 3600
    old = [p for p in proposals if isinstance(p, dict) and p.get("status") == "new"
           and p.get("ts") and now_ts - p["ts"] > idle_s]
    if not old:
        return []
    rows = "; ".join(f"№{p['id']} «{str(p.get('title', ''))[:60]}» ({int((now_ts - p['ts']) // 86400)} дн.)"
                     for p in old[:6])
    key = "idle:" + "-".join(str(p["id"]) for p in old[:6])
    return [(key, f"В бэклоге без движения: {rows}. Запустить — /improve N, отказаться — /drop N.")]


def trigger_followups(items: list, today: dt.date) -> list:
    out = []
    for i in items if isinstance(items, list) else []:
        if not isinstance(i, dict) or i.get("done") or str(i.get("due", "9999")) > today.isoformat():
            continue
        out.append((f"follow:{i.get('id')}:{i.get('due')}",
                    f"Подошёл срок хвоста №{i.get('id')} (поставлен {i.get('created', '?')}): {i.get('text', '')}"))
    return out


def human_days(days: float) -> str:
    if days < 1.5:
        return "около дня"
    if days < 60:
        return f"~{days:.0f} дн."
    if days < 730:
        return f"~{days / 30:.0f} мес."
    return f"~{days / 365:.0f} лет"


def progress_line(name: str, pr: dict, now_ts: float) -> tuple[str, bool, float] | None:
    """Строка о сборе данных и (набрано ли, сколько дней идёт сбор). pr: {have, need, since, what[, unit, why]}."""
    try:
        have, need, since = float(pr["have"]), float(pr["need"]), float(pr["since"])
    except (KeyError, TypeError, ValueError):
        return None
    if need <= 0 or not math.isfinite(have + need + since):
        return None
    what, unit = str(pr.get("what") or name)[:80], str(pr.get("unit") or "записей")[:20]
    days = max((now_ts - since) / 86400, 0.0)
    why = f" Нужно для: {str(pr['why'])[:120]}." if pr.get("why") else ""
    head = f"{what}: {have:.0f} из {need:.0f} {unit} за {days:.0f} дн."
    if have >= need:
        return head + " Набрано — можно использовать." + why, True, days
    if days < 1:
        return head + " Сбор только начался, темп ещё не виден." + why, False, days
    rate = have / days
    if rate <= 0:
        return head + " За это время не набралось ничего: при таком темпе данных не будет никогда." + why, False, days
    return (head + f" Темп {rate:.1f} в день, до нужного объёма ещё {human_days((need - have) / rate)}." + why,
            False, days)


def trigger_progress(collectors: dict, now: dt.datetime, cfg: dict | None = None) -> list:
    """Раз в неделю (и один раз при достижении объёма) — пункт про каждый сбор данных."""
    cfg = cfg or DEFAULTS
    out = []
    for name, pr in sorted(collectors.items()):
        res = progress_line(name, pr, now.timestamp()) if isinstance(pr, dict) else None
        if res is None:
            continue
        line, done, days = res
        short = re.sub(r"[^a-z0-9_]", "_", name.split(":", 1)[-1].lower())[:20]
        if done:
            out.append((f"progress:{short}:done", "Сбор данных. " + line))
        elif days >= float(cfg["progress_first_days"]):
            y, w, _ = now.isocalendar()
            out.append((f"progress:{short}:{y}w{w:02d}", "Сбор данных. " + line))
    return out


def build_digest(cfg: dict, now: dt.datetime, state: dict, items: list, followups: list, collectors: dict,
                 proposals: list) -> str:
    """Наблюдения для обхода: что накопилось по правилам + общая картина (хвосты, бэклог, сбор данных, тишина)."""
    parts = []
    if items:
        parts.append("Накопилось по правилам (об этом стоит сказать):\n" + "\n".join(f"- {p['text']}" for p in items))
    open_f = [f for f in followups if isinstance(f, dict) and not f.get("done")] if isinstance(followups, list) else []
    if open_f:
        today = now.date().isoformat()
        parts.append("Хвосты:\n" + "\n".join(
            f"- №{f.get('id')} до {f.get('due')}{' — СРОК ПОДОШЁЛ' if str(f.get('due')) <= today else ''}: {f.get('text')}"
            for f in sorted(open_f, key=lambda f: str(f.get("due")))))
    lines = [r[0] for r in (progress_line(n, pr, now.timestamp()) for n, pr in sorted(collectors.items())
                            if isinstance(pr, dict)) if r]
    if lines:
        parts.append("Сбор данных:\n" + "\n".join("- " + ln for ln in lines))
    opened = [p for p in proposals if isinstance(p, dict) and p.get("status") in ("new", "ready")]
    if opened:
        parts.append("Бэклог доработок:\n" + "\n".join(
            f"- №{p['id']} [{'готово, ждёт выкатки' if p['status'] == 'ready' else 'новое'}] "
            f"{str(p.get('title', ''))[:70]}" for p in opened[:12]))
    owner = state.get("owner_ts")
    quiet = f"Владелец писал {(now.timestamp() - owner) / 3600:.0f} ч назад." if owner else "Владелец ещё не писал."
    last = state.get("last_sent")
    parts.append(quiet + (f" Ты сам писал первым {(now.timestamp() - last) / 3600:.0f} ч назад." if last
                          else " Сам первым ты ещё не писал."))
    return "\n\n".join(parts)


def run_triggers(state: dict, candidates: list, now: dt.datetime, cfg: dict | None = None) -> list:
    """Отсекает повторы, кладёт новое в очередь state["pending"]. Возвращает тексты добавленного."""
    today = now.date()
    added = []
    queued = {p["key"] for p in state["pending"]}
    for key, text in candidates:
        if key in queued or is_repeat(state, key, today, cfg):
            continue
        state["seen"][key] = today.isoformat()
        state["sent"] = state.get("sent", 0) + 1
        state["pending"].append({"key": key, "text": text, "cat": category_of(key), "ts": now.timestamp()})
        queued.add(key)
        added.append(text)
    prune_seen(state, today, cfg)
    return added


# --- decision: weight vs threshold, guardrails ---
def parse_range(s: str):
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(s))
    if not m:
        return None
    a, b, c, d = map(int, m.groups())
    return a * 60 + b, c * 60 + d


def in_range(s: str, now: dt.datetime) -> bool:
    r = parse_range(s)
    if r is None or r[0] == r[1]:
        return False
    t = now.hour * 60 + now.minute
    return r[0] <= t < r[1] if r[0] < r[1] else (t >= r[0] or t < r[1])


def counters(pending: list) -> dict:
    out: dict = {}
    for p in pending:
        out[p["cat"]] = out.get(p["cat"], 0) + 1
    return out


def weight_of(cfg: dict, cat: str) -> float:
    w = cfg["weights"].get(cat, cfg["default_weight"])
    return float(w) if isinstance(w, (int, float)) and not isinstance(w, bool) else float(cfg["default_weight"])


def score(cfg: dict, cnt: dict) -> float:
    return sum(weight_of(cfg, c) * n for c, n in cnt.items())


def item_weight(cfg: dict, item: dict) -> float:
    w = item.get("weight")
    if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w) and w >= 0:
        return float(w)
    return weight_of(cfg, item.get("cat", "other"))


def score_pending(cfg: dict, pending: list) -> float:
    return sum(item_weight(cfg, p) for p in pending)


def ingest_signal(state: dict, payload: dict, now: dt.datetime, cfg: dict | None = None) -> bool:
    """Принять внешний сигнал модуля (топик 'initiative.signal') в очередь pending с дедупликацией по key."""
    if not isinstance(payload, dict):
        return False
    text = str(payload.get("text") or "").strip()
    if not text:
        return False
    raw_cat = str(payload.get("cat") or "").strip().lower()
    cat = raw_cat if CAT_RE.match(raw_cat) else "other"
    key = str(payload.get("key") or "").strip() or f"{cat}:{abs(hash(text)) & 0xFFFFFFFF:x}"
    today = now.date()
    queued = {p["key"] for p in state["pending"]}
    if key in queued or is_repeat(state, key, today, cfg):
        return False
    state["seen"][key] = today.isoformat()
    state["sent"] = state.get("sent", 0) + 1
    item: dict = {"key": key, "text": text, "cat": cat, "ts": now.timestamp()}
    if payload.get("source"):
        item["source"] = str(payload["source"])[:32]
    w = payload.get("weight")
    if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w) and w >= 0:
        item["weight"] = float(w)
    ttl = payload.get("ttl_h")
    if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and math.isfinite(ttl) and ttl > 0:
        item["ttl_h"] = float(ttl)
    state["pending"].append(item)
    prune_seen(state, today, cfg)
    return True


def day_factor(cfg: dict, hour: int) -> float:
    for k, f in cfg["day_factor"].items():
        m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(k))
        if m and int(m.group(1)) <= hour < int(m.group(2)) and isinstance(f, (int, float)):
            return float(f)
    return 1.0


def threshold(cfg: dict, now: dt.datetime, silence_h: float) -> float:
    """Базовый порог × время суток × (1 + gain·тишина/cap): долго молчит владелец — пишем реже."""
    cap = max(float(cfg["silence_cap_h"]), 1.0)
    quiet = 1 + float(cfg["silence_gain"]) * min(max(silence_h, 0.0), cap) / cap
    return max(0.1, float(cfg["threshold"]) * day_factor(cfg, now.hour) * quiet)


def hard_block(cfg: dict, state: dict, now: dt.datetime) -> str | None:
    """Предохранители. Не зависят ни от веса, ни от модели. Возвращает причину молчания."""
    if in_range(cfg["night"], now):
        return "night"
    mu = cfg["mute_until"]
    if mu:
        try:
            until = dt.datetime.fromisoformat(mu)
            if until.tzinfo is None:
                until = until.replace(tzinfo=now.tzinfo)
            if now < until:
                return "mute"
        except ValueError:
            return "mute"  # Unrecognized value — stay silent to be safe
    last = state.get("last_sent")
    if last and now.timestamp() - last < float(cfg["min_gap_h"]) * 3600:
        return "gap"
    return None


def budget_allows(budget) -> bool:
    """Ответ календаря (`api.provided("budget")`): можно ли писать. Календаря нет или ответ непонятный —
    можно (бюджет — не предохранитель от тишины, а от перерасхода)."""
    if not isinstance(budget, dict):
        return True
    av, est = budget.get("available"), budget.get("estimates", {}).get("initiative", 0.0)
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (av, est)):
        return True
    return av > 0.005 and av >= est


def decide(state: dict, cfg: dict, now: dt.datetime, budget_ok: bool = True) -> dict:
    cnt = counters(state["pending"])
    owner = state.get("owner_ts")
    silence_h = (now.timestamp() - owner) / 3600 if owner else 0.0
    sc, th = score_pending(cfg, state["pending"]), threshold(cfg, now, silence_h)
    block = hard_block(cfg, state, now) or (None if budget_ok else "budget")
    return {"counters": cnt, "score": sc, "threshold": th, "block": block,
            "send": bool(state["pending"]) and block is None and sc >= th}


def pick_items(cfg: dict, pending: list) -> tuple[list, list]:
    """Самые весомые (не больше max_items) уходят, остальное ждёт."""
    order = sorted(pending, key=lambda p: (-item_weight(cfg, p), p["ts"]))
    n = max(1, int(cfg["max_items"]))
    return order[:n], order[n:]


def compose(items: list) -> str:
    if len(items) == 1:
        return items[0]["text"]
    return "Накопилось:\n" + "\n".join(f"• {p['text']}" for p in items)


def top_category(cfg: dict, items: list) -> str:
    return max(items, key=lambda p: item_weight(cfg, p))["cat"]


def expire_pending(state: dict, cfg: dict, now: dt.datetime):
    default_ttl = float(cfg["pending_ttl_h"]) * 3600
    now_ts = now.timestamp()
    kept = []
    for p in state["pending"]:
        custom_ttl = p.get("ttl_h")
        ttl = float(custom_ttl) * 3600 if isinstance(custom_ttl, (int, float)) and custom_ttl > 0 else default_ttl
        if now_ts - p["ts"] <= ttl:
            kept.append(p)
    state["pending"] = kept


# --- outcome log (no message text or personal data) ---
def new_entry(source: str, now: dt.datetime, d: dict, category: str) -> dict:
    return {"ts": now.strftime("%Y-%m-%dT%H:%M"), "hour": now.hour,
            "counters": d["counters"], "score": round(d["score"], 2), "threshold": round(d["threshold"], 2),
            "category": category, "outcome": "pending", "source": source}


def read_log(path: Path) -> list:
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
    except OSError:
        pass
    return out


def write_log(path: Path, entries: list):
    save_text(path, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))


def entry_ts(e: dict) -> float:
    return dt.datetime.strptime(e["ts"], "%Y-%m-%dT%H:%M").timestamp()


def classify(cfg: dict, text: str, sent_ts: float, now_ts: float, latest: bool) -> str:
    gap = now_ts - sent_ts
    if gap > float(cfg["late_h"]) * 3600:
        return "none"
    low = text.casefold()
    if latest and any(str(w).casefold() in low for w in cfg["less_words"] if w):
        return "asked_less"
    return "fast" if gap <= float(cfg["fast_min"]) * 60 else "late"


def resolve_log(entries: list, cfg: dict, now: dt.datetime, text: str | None) -> bool:
    """Закрывает записи «pending»: по сообщению владельца (text) или по истечении late_h (text=None).
    Возвращает, менялся ли лог."""
    pend = [e for e in entries if e.get("outcome") == "pending"]
    changed = False
    for e in pend:
        try:
            sent = entry_ts(e)
        except (KeyError, ValueError):
            e["outcome"], changed = "none", True
            continue
        if text is None:
            if now.timestamp() - sent > float(cfg["late_h"]) * 3600:
                e["outcome"], changed = "none", True
        else:
            e["outcome"] = classify(cfg, text, sent, now.timestamp(), e is pend[-1])
            changed = True
    return changed


# --- CSV: export, parse, merge ---
def entries_to_csv(entries: list) -> str:
    cats = sorted({c for e in entries for c in e.get("counters", {})})
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(BASE_COLS + [f"n_{c}" for c in cats])
    for e in entries:
        w.writerow([e["ts"], e["hour"], e["score"], e["threshold"], e["category"], e["outcome"], e["source"]]
                   + [e.get("counters", {}).get(c, 0) for c in cats])
    return buf.getvalue()


def _num(v: str, lo: float, hi: float) -> float:
    x = float(v)
    if not math.isfinite(x) or not lo <= x <= hi:
        raise ValueError(v)
    return x


def parse_csv(text: str) -> tuple[list, int]:
    """Чужой файл — недоверенный ввод: каждое поле проверяется строго, плохие строки отбрасываются.
    Возвращает (записи, число отброшенных)."""
    out, bad = [], 0
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or any(c not in reader.fieldnames for c in BASE_COLS):
        return [], 1
    ncols = [c for c in reader.fieldnames if c and c.startswith("n_") and CAT_RE.match(c[2:])]
    for row in reader:
        try:
            ts, cat, outc, src = row["ts"], row["category"], row["outcome"], row["source"]
            if not (TS_RE.match(ts) and CAT_RE.match(cat) and outc in OUTCOMES and SRC_RE.match(src)):
                raise ValueError("поле")
            dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M")
            cnt = {}
            for c in ncols:
                n = int(_num(row[c] or "0", 0, 1000))
                if n:
                    cnt[c[2:]] = n
            out.append({"ts": ts, "hour": int(_num(row["hour"], 0, 23)), "counters": cnt,
                        "score": round(_num(row["score"], 0, 1e6), 2),
                        "threshold": round(_num(row["threshold"], 0, 1e6), 2),
                        "category": cat, "outcome": outc, "source": src})
        except (ValueError, TypeError, KeyError):
            bad += 1
    return out, bad


def merge_entries(*groups: list) -> list:
    """Склейка без дублей по (источник, время, категория), порядок по времени."""
    seen, out = set(), []
    for g in groups:
        for e in g:
            k = (e["source"], e["ts"], e["category"])
            if k not in seen:
                seen.add(k)
                out.append(e)
    return sorted(out, key=lambda e: (e["ts"], e["source"]))


def resolved(entries: list) -> list:
    return [e for e in entries if e.get("outcome") in OUTCOMES]


def import_dir_files(folder: Path, cfg: dict) -> list:
    try:
        files = sorted(p for p in folder.glob("*.csv") if p.is_file())
    except OSError:
        return []
    return files[: int(cfg["import_max_files"])]


def import_merge(folder: Path, dataset: Path, cfg: dict) -> tuple[int, int, int]:
    """CSV из папки → общий набор. Возвращает (файлов, новых записей, отброшено)."""
    deadline = time.time() + float(cfg["import_time_s"])
    have, _ = parse_csv(dataset.read_text(encoding="utf-8")) if dataset.exists() else ([], 0)
    groups, bad, used = [have], 0, 0
    for p in import_dir_files(folder, cfg):
        if time.time() > deadline:
            break
        try:
            if p.stat().st_size > cfg["import_max_bytes"]:
                bad += 1
                continue
            rows, b = parse_csv(p.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError):
            bad += 1
            continue
        groups.append(rows)
        bad += b
        used += 1
    merged = merge_entries(*groups)
    new = len(merged) - len(have)
    save_text(dataset, entries_to_csv(merged))
    return used, new, bad


# --- copy ---
def fmt(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


BLOCK_RU = {"night": "сейчас ночь, молчу", "mute": "включена тишина, молчу", "gap": "недавно уже писал, жду",
           "budget": "бюджет на сегодня исчерпан, жду"}


def status_text(cfg: dict, d: dict, n_log: int) -> str:
    labels = cfg["labels"]
    cnt = d["counters"]
    held = ", ".join(f"{labels.get(c, c)} {n}" for c, n in sorted(cnt.items())) or "ничего"
    if d["block"]:
        verdict = BLOCK_RU[d["block"]]
    elif d["send"]:
        verdict = "напишу при ближайшей проверке"
    else:
        verdict = "порог не достигнут"
    return (f"Копится: {held}.\nВес {fmt(d['score'])} при пороге {fmt(d['threshold'])} — {verdict}.\n"
            f"Записей в логе: {n_log}.")


def setup(api):
    state_path = api.data_dir / "state.json"
    log_path = api.data_dir / "log.jsonl"
    dataset_path = api.data_dir / "dataset.csv"
    import_path = api.data_dir / "import"
    journal_path = api.data_dir / "journal.log"

    cfg_path = api.data_dir / "config.json"

    def config() -> dict:
        sys_q = api.quiet_hours if hasattr(api, "quiet_hours") else DEFAULT_NIGHT
        return load_config(load_json(cfg_path, {}), system_quiet=sys_q)

    def save_config(raw: dict):
        save_text(cfg_path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")

    api.provide("config:initiative", lambda: editable_config(
        load_json(cfg_path, {}), system_quiet=api.quiet_hours if hasattr(api, "quiet_hours") else DEFAULT_NIGHT
    ))

    def source_id() -> str:
        p = api.data_dir / "source.json"
        sid = load_json(p, {}).get("id")
        if not (isinstance(sid, str) and SRC_RE.match(sid)):
            sid = uuid.uuid4().hex[:12]  # Random ID: not derived from username or machine
            save_text(p, json.dumps({"id": sid}))
        return sid

    def journal(line: str):
        try:
            with journal_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass

    def state_now(now: dt.datetime) -> dict:
        return fresh_state(load_json(state_path, {}), now.date().isoformat())

    def save_state(state: dict):
        save_text(state_path, json.dumps(state, ensure_ascii=False, indent=1))

    def budget_ok() -> bool:
        """Писать можно всегда: сообщение по правилам бесплатно. Раньше инициатива ждала «фоновый бюджет»
        календаря, а он считает в расход и диалог, и разработку — остаток был отрицательным каждый день,
        и модуль молчал неделями. Платная часть (обход через модель) ограничена своим счётчиком — paid_ok."""
        return True

    def paid_ok(state: dict, today: str) -> bool:
        if state.get("reflect_day") != today:
            state["reflect_day"], state["reflect_n"] = today, 0
        return state["reflect_n"] < int(config()["reflect_per_day"])

    def since_ts() -> float:
        """С какого момента идёт наблюдение: первая запись исходов или создание папки модуля."""
        entries = read_log(log_path)
        try:
            return min(entry_ts(e) for e in entries) if entries else api.data_dir.stat().st_ctime
        except (KeyError, ValueError, OSError):
            return time.time()

    def own_progress() -> dict:
        return {"what": "Исходы моих инициативных сообщений (ответил быстро / поздно / никак)",
                "have": len(resolved(read_log(log_path))), "need": config()["dataset_need"],
                "since": since_ts(), "unit": "исходов",
                "why": "подбор весов и порога инициативы малой моделью вместо ручных правил"}

    api.provide("progress:initiative", own_progress)

    @api.on_owner
    def owner_wrote(text: str):
        now = dt.datetime.now()
        cfg = config()
        state = state_now(now)
        state["owner_ts"] = now.timestamp()
        save_state(state)
        if text.lstrip().lower().startswith("/initiative"):
            return  # Viewing counters or exporting is not a reply to an initiative message
        entries = read_log(log_path)
        if resolve_log(entries, cfg, now, text):
            write_log(log_path, entries)

    @api.on("initiative.signal")
    def on_signal(evt: dict):
        now = api.now()
        cfg = config()
        state = state_now(now)
        if ingest_signal(state, evt.get("payload") or {}, now, cfg):
            save_state(state)

    @api.every(1800, "triggers")
    def triggers():
        mode = api.initiative_mode
        if mode == "quiet":
            return
        now = api.routine_now() if mode else dt.datetime.now()
        cfg = config()
        if mode == "balanced":
            cfg["min_gap_h"] = max(12, float(cfg["min_gap_h"]))
        state = state_now(now)
        usage = api.call("system.disk_usage", default=[]) or []
        proposals = api.core.read_proposals()
        followups = api.core.read_followups()
        collectors = api.provided_all("progress:")
        candidates = (trigger_stale_proposals(proposals, time.time(), cfg)
                      + trigger_weather(api.provided("ride_snapshot"), now, cfg)
                      + trigger_disk(usage, cfg)
                      + trigger_idle_backlog(proposals, time.time(), cfg)
                      + trigger_followups(followups, now.date())
                      + trigger_progress(collectors, now, cfg))
        run_triggers(state, candidates, now, cfg)
        expire_pending(state, cfg, now)
        if mode and api.is_quiet(now=now):
            save_state(state)
            return
        d = decide(state, cfg, now, budget_ok())
        today = now.date().isoformat()
        if d["send"]:
            items, rest = pick_items(cfg, state["pending"])
            entries = read_log(log_path)
            entries.append(new_entry(source_id(), now, d, top_category(cfg, items)))
            write_log(log_path, entries)
            state["pending"], state["last_sent"] = rest, now.timestamp()
            state["think_day"] = today
            save_state(state)
            paid = paid_ok(state, today)
            state["reflect_n"] += 1 if paid else 0
            save_state(state)
            journal(f"send score={d['score']:.2f} thr={d['threshold']:.2f} model={paid} "
                    f"items={[p['key'] for p in items]}")
            if paid:  # Assistant writes from observations; template is fallback when model is unavailable or silent
                api.reflect(build_digest(cfg, now, state, items, followups, collectors, proposals),
                            compose(items), include_seeds=True)
            else:
                api.notify(compose(items))
        elif (mode != "balanced" and d["block"] is None and state.get("think_day") != today and in_range(cfg["think_hours"], now)
              and paid_ok(state, today)):
            # Daily reflection: nothing crossed the threshold, but let the assistant decide if anything is worth saying
            state["think_day"] = today
            state["reflect_n"] += 1
            save_state(state)
            took = api.reflect(build_digest(cfg, now, state, [], followups, collectors, proposals),
                               "", include_seeds=True)
            journal(f"think {'started' if took else 'skipped'} pending={len(state['pending'])}")
        else:
            save_state(state)
        entries = read_log(log_path)
        if resolve_log(entries, cfg, now, None):
            write_log(log_path, entries)

    def own_resolved() -> list:
        return resolved(read_log(log_path))

    def shared_rows() -> list:
        have = parse_csv(dataset_path.read_text(encoding="utf-8"))[0] if dataset_path.exists() else []
        return merge_entries(own_resolved(), have)

    def status() -> str:
        now = dt.datetime.now()
        cfg = config()
        d = decide(state_now(now), cfg, now, budget_ok())
        text = status_text(cfg, d, len(read_log(log_path)))
        return api.buttons(text, [("/initiative export", "Выгрузить данные")])

    def export() -> str:
        rows = shared_rows()
        if not rows:
            return "Выгружать пока нечего: записей с исходом ещё нет."
        return api.file(f"Данные инициативы: {len(rows)} записей.", "initiative.csv",
                        entries_to_csv(rows).encode("utf-8"))

    def do_import() -> str:
        cfg = config()
        files = import_dir_files(import_path, cfg)
        if not files:
            return "Склеивать нечего: файлов для импорта нет."

        def run() -> str:
            used, new, bad = import_merge(import_path, dataset_path, cfg)
            journal(f"import files={used} new={new} bad={bad}")
            return f"Склеил: файлов {used}, новых записей {new}, отброшено {bad}."
        return api.submit("import", 2, f"склеить {len(files)} файл(ов) с данными инициативы в общий набор",
                          run, terse=True).text

    @api.command("initiative", "инициатива: статус, config, set <ключ> <знач>, mute <часы|off>, export, import")
    def initiative(args):
        raw_args = args.strip()
        parts = raw_args.split(None, 2)
        sub = parts[0].lower() if parts else ""
        if sub == "export":
            return export()
        if sub == "import":
            return do_import()
        if sub in ("config", "settings", "настройки"):
            raw = load_json(cfg_path, {})
            raw_night = str(raw.get("night") or "").strip() if isinstance(raw, dict) else ""
            sys_q = api.quiet_hours if hasattr(api, "quiet_hours") else DEFAULT_NIGHT
            return format_config(config(), raw_night=raw_night, system_quiet=sys_q)
        if sub == "mute":
            if len(parts) < 2:
                return "Пример: /initiative mute 4 (на 4 часа) или /initiative mute off."
            val = parts[1].strip().lower()
            raw = load_json(cfg_path, {})
            if val in ("off", "выкл", "нет", "0"):
                raw = dict(raw) if isinstance(raw, dict) else {}
                raw["mute_until"] = ""
                save_config(raw)
                return "Пауза инициативы снята."
            try:
                hours = float(val.replace(",", "."))
            except ValueError:
                return "Пример: /initiative mute 4 (часов) или /initiative mute off."
            if not math.isfinite(hours) or hours <= 0 or hours > 720:
                return "Укажи количество часов от 0.1 до 720 (или off)."
            until = (api.now() + dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M")
            raw = dict(raw) if isinstance(raw, dict) else {}
            raw["mute_until"] = until
            save_config(raw)
            return f"Поставил паузу инициативы на {hours:g} ч (до {until})."
        if sub == "set":
            if len(parts) < 3:
                return "Пример: /initiative set night 23:00-09:00 · /initiative set threshold 1.2 · /initiative set weight.disk 1.5"
            updated, msg = apply_setting(load_json(cfg_path, {}), parts[1], parts[2], api.now())
            if updated is not None:
                save_config(updated)
            return msg
        return status()
