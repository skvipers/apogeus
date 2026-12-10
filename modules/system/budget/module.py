"""Модуль «Бюджет»: реестр оценок фоновых задач, учёт расхода в долларах, дневной бюджет с переносом.

Реестр (`DEFAULTS["tasks"]`, переопределяется в data/modules/budget/config.json): у каждой задачи подпись
для владельца, оценка стоимости, а у недельных — день недели и час. Фактический расход — из журналов
(logs/model.jsonl, state/agent_runs.json, state/proposals.json), по дням; снимок дней копится в ledger.json,
чтобы чистка журналов не меняла перенос. Бюджет на день = дневной + перенос; перенос — остаток вчерашнего
(не больше `carry_max_days` дневных бюджетов, долг — не больше одного дня). Другие модули спрашивают бюджет
через `api.provided("budget")`; модуль ничего не блокирует сам.
`/budget` — одна карточка недели (7 дней: задачи, расход на фоне бюджета) с короткой подписью;
`/budget config` и `/budget set <ключ> <значение>` — настройки бюджета.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import math
import time
from pathlib import Path

from apogeus.llm.modelusage import UsageLedger, merge_spend, spend_by_day

DEFAULTS = {
    "daily_budget": 2.0,        # Daily USD budget for background tasks
    "carry_max_days": 1.0,      # Rollover cap in multiples of daily_budget
    "history_days": 14,         # Lookback window in days for rollover calculation
    "tasks": {
        # weekday: 0 = Monday; hour = typical run hour; est = estimated USD cost
        "summary": {"label": "Итоги недели", "est": 0.05, "weekday": 6, "hour": 10},
        "selfreview": {"label": "Самоанализ", "est": 0.0, "weekday": 6, "hour": 10},
        "initiative": {"label": "Сообщения от меня", "est": 0.0},
        "dev": {"label": "Разработка", "est": 1.5},
        "ab": {"label": "Проверка заметок", "est": 3.0},
    },
}

EDITABLE_KEYS = ("daily_budget", "carry_max_days", "history_days", "tasks")

W, PAD, GAP = 1080, 56, 16
TILE_H, TOP = 136, 252
FONT = "Segoe UI Variable Display, Segoe UI, Inter, Arial, sans-serif"
DAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DAYS_LONG = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_RU = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
GREEN, AMBER, RED = "#34D399", "#FBBF24", "#F87171"


# ------------------------------------------------------------------ config and reading
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _num(v, default: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return default
    return float(v)


def load_config(raw) -> dict:
    """DEFAULTS + переопределения; значение другого типа игнорируется, отрицательные суммы тоже."""
    cfg = json.loads(json.dumps(DEFAULTS))
    if not isinstance(raw, dict):
        return cfg
    for k in ("daily_budget", "carry_max_days", "history_days"):
        v = _num(raw.get(k), -1.0)
        if v >= 0:
            cfg[k] = v
    cfg["history_days"] = min(60, max(1, int(cfg["history_days"])))
    tasks = raw.get("tasks")
    if isinstance(tasks, dict):
        for tid, t in tasks.items():
            if tid == "architect" or not (isinstance(tid, str) and isinstance(t, dict)):
                continue
            cur = cfg["tasks"].setdefault(tid, {"label": tid, "est": 0.0})
            if isinstance(t.get("label"), str) and t["label"].strip():
                cur["label"] = t["label"].strip()[:40]
            est = _num(t.get("est"), -1.0)
            if est >= 0:
                cur["est"] = est
            for key, hi in (("weekday", 6), ("hour", 23)):
                v = t.get(key)
                if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= hi:
                    cur[key] = v
    return cfg


def editable_config(raw) -> dict:
    cfg = load_config(raw)
    return {k: cfg[k] for k in EDITABLE_KEYS}


def format_config(cfg: dict) -> str:
    tasks = ", ".join(f"{k}={usd(v['est'])}" for k, v in sorted(cfg["tasks"].items()))
    return "\n".join([
        "Настройки бюджета:",
        f"• Дневной бюджет (daily_budget): {usd(cfg['daily_budget'])}",
        f"• Потолок переноса (carry_max_days): {cfg['carry_max_days']:g} дн.",
        f"• Глубина расчёта переноса (history_days): {int(cfg['history_days'])} дн.",
        f"• Оценки задач (task.<имя>): {tasks}",
        "Изменить: /budget set daily_budget 3.0 · /budget set carry_max_days 2 · /budget set task.dev 1.5",
    ])


def apply_setting(raw: dict, key: str, value: str) -> tuple[dict | None, str]:
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k in ("daily_budget", "carry_max_days"):
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, f"Для {k} нужно число ≥ 0."
        if not math.isfinite(num) or num < 0:
            return None, f"Для {k} нужно число ≥ 0."
        data[k] = num
        return data, f"Сохранил {k} = {num:g}."
    if k == "history_days":
        try:
            num = int(v)
        except ValueError:
            return None, "Для history_days нужно целое число от 1 до 60."
        if not 1 <= num <= 60:
            return None, "Для history_days нужно целое число от 1 до 60."
        data[k] = num
        return data, f"Сохранил history_days = {num}."
    if k.startswith("task."):
        tid = k.split(".", 1)[1].strip()
        if tid == "architect":
            return None, "Недельный разбор архитектуры снят с расписания."
        if not tid or len(tid) > 32:
            return None, f"Неверное имя задачи «{tid}»."
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, "Оценка стоимости задачи должна быть числом ≥ 0."
        if not math.isfinite(num) or num < 0:
            return None, "Оценка стоимости задачи должна быть числом ≥ 0."
        tasks = dict(data.get("tasks")) if isinstance(data.get("tasks"), dict) else {}
        cur = dict(tasks.get(tid)) if isinstance(tasks.get(tid), dict) else {}
        cur["est"] = num
        tasks[tid] = cur
        data["tasks"] = tasks
        return data, f"Сохранил оценку задачи «{tid}» = {usd(num)}."
    return None, "Доступные ключи: daily_budget, carry_max_days, history_days, task.<имя>."


# ------------------------------------------------------------------ spend
# spend_by_day and merge_spend live in apogeus.modelusage (single source of truth for budget and value).


def building_ids(proposals) -> list:
    return [p["id"] for p in proposals if isinstance(p, dict) and p.get("status") == "building" and "id" in p]


# ------------------------------------------------------------------ schedule and budget
def scheduled(cfg: dict, date: dt.date, now: dt.datetime | None, building: list) -> list:
    """[(подпись, оценка $)] задач этого дня, которые ещё впереди. now — только для сегодняшнего дня."""
    out = []
    for tid, t in cfg["tasks"].items():
        if "weekday" not in t or t["weekday"] != date.weekday():
            continue
        if now is not None and now.hour >= t.get("hour", 0):
            continue  # Already ran: its spend is included in actuals
        out.append((t["label"], t["est"]))
    if now is not None:  # Build is currently running; its spend will be logged once it finishes
        dev = cfg["tasks"].get("dev", {})
        for pid in building:
            out.append((f"{dev.get('label', 'Разработка')} №{pid}", dev.get("est", 0.0)))
    return out


def carry_into(cfg: dict, spent: dict, today: dt.date) -> float:
    daily = cfg["daily_budget"]
    cap = daily * cfg["carry_max_days"]
    bal = 0.0
    for i in range(int(cfg["history_days"]), 0, -1):
        bal = min(cap, max(-daily, bal + daily - spent.get(today - dt.timedelta(days=i), 0.0)))
    return bal


def plan_week(cfg: dict, spent: dict, now: dt.datetime, building: list, days: int = 7) -> list:
    """Семь дней вперёд: задачи, ожидаемый расход, бюджет дня (с переносом). Сегодня = факт + то, что ещё впереди."""
    daily = cfg["daily_budget"]
    cap = daily * cfg["carry_max_days"]
    today = now.date()
    carry = carry_into(cfg, spent, today)
    out = []
    for i in range(days):
        d = today + dt.timedelta(days=i)
        items = scheduled(cfg, d, now if i == 0 else None, building if i == 0 else [])
        planned = sum(e for _, e in items)
        actual = spent.get(d, 0.0) if i == 0 else 0.0
        allow = daily + carry
        out.append({"date": d, "labels": [l for l, _ in items], "planned": planned, "actual": actual,
                    "total": actual + planned, "allow": allow, "carry": carry})
        carry = min(cap, max(-daily, allow - actual - planned))
    return out


def snapshot(cfg: dict, spent: dict, now: dt.datetime, building: list) -> dict:
    week = plan_week(cfg, spent, now, building)
    t = week[0]
    return {"days": week, "daily": cfg["daily_budget"], "cap": cfg["daily_budget"] * cfg["carry_max_days"],
            "available": t["allow"] - t["actual"], "free": t["allow"] - t["total"],
            "spent": t["actual"], "carry": t["carry"],
            "estimates": {k: v["est"] for k, v in cfg["tasks"].items()}}


# ------------------------------------------------------------------ copy
def usd(x: float) -> str:
    s = f"{abs(x):.2f}".replace(".", ",")
    return f"{'−' if x < -0.005 else ''}${s}"


def day_name(d: dt.date, today: dt.date) -> str:
    n = (d - today).days
    return "Сегодня" if n == 0 else "Завтра" if n == 1 else f"{DAYS_RU[d.weekday()]}, {d.day} {MONTHS_RU[d.month - 1]}"


def headline(snap: dict) -> tuple[str, str]:
    av, free, allow = snap["available"], snap["free"], snap["days"][0]["allow"]
    if av <= 0.005:
        return "Бюджет на сегодня исчерпан", RED
    if free <= 0.005:
        return "Задачи съедят весь бюджет дня", AMBER
    color = AMBER if allow > 0 and free / allow < 0.25 else GREEN
    return f"Сегодня свободно {usd(free)}", color


def caption(snap: dict) -> str:
    today = snap["days"][0]["date"]
    lines = [f"Бюджет {usd(snap['daily'])} в день, остаток переносится (до {usd(snap['cap'])})."]
    tail = f"Сегодня потрачено {usd(snap['spent'])}, свободно {usd(max(snap['free'], 0))} с учётом задач"
    lines.append(tail + ".")
    if snap.get("unknown_cost"):
        lines.append(f"В расчёт вошли суммы из журналов. Без оценки стоимости сегодня: {snap['unknown_cost']} вызовов.")
    if snap["carry"] > 0.005:
        lines.append(f"Перенесено со вчера: {usd(snap['carry'])}.")
    elif snap["carry"] < -0.005:
        lines.append(f"Перерасход со вчера: {usd(-snap['carry'])}.")
    nxt = [f"{DAYS_LONG[d['date'].weekday()] if (d['date'] - today).days > 1 else day_name(d['date'], today).lower()}"
           f" — {', '.join(d['labels'])}" for d in snap["days"] if d["labels"]][:2]
    if nxt:
        lines.append("Впереди: " + "; ".join(nxt) + ".")
    return "\n".join(lines)


def range_text(a: dt.date, b: dt.date) -> str:
    if a.month == b.month:
        return f"{a.day}–{b.day} {MONTHS_RU[b.month - 1]}"
    return f"{a.day} {MONTHS_RU[a.month - 1]} – {b.day} {MONTHS_RU[b.month - 1]}"


# ------------------------------------------------------------------ card
def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip(", ") + "…"


def week_card(snap: dict) -> str:
    """SVG 1080 в стиле карточки погоды: вывод сверху словами, 7 плиток-дней (задачи слева, расход на фоне бюджета справа)."""
    days = snap["days"]
    today = days[0]["date"]
    head, head_color = headline(snap)
    head_size = int(min(92, 960 / (len(head) * 0.56)))
    height = TOP + len(days) * (TILE_H + GAP) - GAP + 48
    g = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" viewBox="0 0 {W} {height}" '
         f'font-family="{FONT}">',
         '<defs><linearGradient id="bg" x1="0" y1="0" x2="0.4" y2="1"><stop offset="0" stop-color="#0B1220"/>'
         '<stop offset="1" stop-color="#18233A"/></linearGradient></defs>',
         f'<rect width="{W}" height="{height}" fill="url(#bg)"/>',
         f'<text x="{PAD + 8}" y="104" font-size="32" font-weight="500" fill="#94A3B8">'
         f'Бюджет · {_esc(range_text(today, days[-1]["date"]))}</text>',
         f'<text x="{PAD + 8}" y="{128 + head_size}" font-size="{head_size}" font-weight="700" '
         f'fill="{head_color}">{_esc(head)}</text>']
    for i, d in enumerate(days):
        x, y = PAD, TOP + i * (TILE_H + GAP)
        ratio = d["total"] / d["allow"] if d["allow"] > 0 else (1.0 if d["total"] > 0 else 0.0)
        over = d["total"] > d["allow"] + 0.005
        color = RED if over else AMBER if ratio >= 0.8 else GREEN
        g.append(f'<rect x="{x}" y="{y}" width="{W - 2 * PAD}" height="{TILE_H}" rx="32" fill="#FFFFFF" '
                 f'fill-opacity="{0.12 if i == 0 else 0.07}"/>')
        g.append(f'<text x="{x + 36}" y="{y + 62}" font-size="44" font-weight="600" fill="#F1F5F9">'
                 f'{_esc(day_name(d["date"], today))}</text>')
        sub = clip(", ".join(d["labels"]), 30) if d["labels"] else "без задач"
        g.append(f'<text x="{x + 36}" y="{y + 112}" font-size="28" fill="{"#F1F5F9" if d["labels"] else "#94A3B8"}">'
                 f'{_esc(sub)}</text>')
        mark = "~" if d["planned"] > 0.005 else ""
        if d["total"] > 0.005:  # No spend — omit label
            g.append(f'<text x="{x + 932}" y="{y + 62}" font-size="52" font-weight="700" '
                     f'fill="{RED if over else "#F1F5F9"}" text-anchor="end">{_esc(mark + usd(d["total"]))}</text>')
        bx, bw = x + 580, 352
        g.append(f'<rect x="{bx}" y="{y + 82}" width="{bw}" height="14" rx="7" fill="#FFFFFF" fill-opacity="0.12"/>')
        fill_w = round(bw * min(ratio, 1.0))
        if fill_w >= 14:
            g.append(f'<rect x="{bx}" y="{y + 82}" width="{fill_w}" height="14" rx="7" fill="{color}"/>')
        elif d["total"] > 0.005:
            g.append(f'<rect x="{bx}" y="{y + 82}" width="14" height="14" rx="7" fill="{color}"/>')
        g.append(f'<text x="{x + 932}" y="{y + 124}" font-size="28" fill="#94A3B8" text-anchor="end">'
                 f'из {_esc(usd(d["allow"]))}</text>')
    g.append("</svg>")
    return "".join(g)


# ------------------------------------------------------------------ module
def setup(api):
    d = api.data_dir
    ledger_store = UsageLedger(d / "ledger.json")
    cfg_path, log_path = d / "config.json", d / "budget.log"
    root = d.parent.parent  # data/modules/budget → data/

    def log(msg: str):
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
        except OSError:
            pass

    def config() -> dict:
        return load_config(load_json(cfg_path, {}))

    def spent(unknown=None) -> dict:
        provided = api.provided("extra_spend")
        extra = list(provided) if isinstance(provided, (list, tuple)) else []
        old = load_json(root / "modules" / "architect" / "state.json", {})
        if isinstance(old, dict) and isinstance(old.get("runs"), list):
            extra.extend(old["runs"])
        return ledger_store.merged(root, extra=extra, unknown=unknown)

    def build(now: dt.datetime | None = None) -> dict:
        proposals = api.core.read_proposals() if hasattr(api, "core") else load_json(root / "state" / "proposals.json", [])
        now = now or dt.datetime.now()
        unknown = {}
        report = snapshot(config(), spent(unknown), now, building_ids(proposals))
        report["unknown_cost"] = unknown.get(now.date(), 0)
        return report

    def budget() -> dict:
        """Для других модулей (только чтение): сколько свободно сегодня и оценки задач."""
        s = build()
        cfg = config()
        sched = {k: {w: v[w] for w in ("weekday", "hour") if w in v} for k, v in cfg["tasks"].items()}
        return {"available": round(s["available"], 4), "daily": s["daily"], "estimates": s["estimates"], "tasks": sched}

    api.provide("budget", budget)
    api.provide("config:budget", lambda: editable_config(load_json(cfg_path, {})))

    @api.every(3600, "ledger")
    def ledger():
        """Снимок расхода по дням: журналы можно чистить, перенос не изменится."""
        try:
            ledger_store.snapshot(spent())
        except OSError as e:
            log(f"журнал расхода не записан: {e}")

    @api.context
    def context(question: str):
        q = question.casefold()
        if not any(w in q for w in ("бюджет", "расход", "потратил", "лимит")):
            return None
        s = build()
        report = (f"Фоновый бюджет: {usd(s['daily'])} в день, учтено сегодня {usd(s['spent'])}, "
                  f"свободно по расчёту {usd(max(s['available'], 0))}.")
        if s["unknown_cost"]:
            report += f" Вызовов модели без оценки стоимости: {s['unknown_cost']}."
        return report + " Карточка недели — команда /budget."

    @api.command("budget", "бюджет: расходы на неделю карточкой, config, set <ключ> <знач>")
    def budget_cmd(args: str):
        parts = args.strip().split(None, 2)
        sub = parts[0].lower() if parts else ""
        if sub in ("config", "settings", "настройки"):
            return format_config(config())
        if sub == "set":
            if len(parts) < 3:
                return "Пример: /budget set daily_budget 3.0 · /budget set task.dev 1.5"
            updated, msg = apply_setting(load_json(cfg_path, {}), parts[1], parts[2])
            if updated is not None:
                _save_json(cfg_path, updated)
            return msg
        snap = build()
        return api.card(caption(snap), "budget.svg", week_card(snap))
