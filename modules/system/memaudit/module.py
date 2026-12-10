"""Модуль «Аудит памяти»: проверка слоёв памяти на дубликаты, противоречия и устаревшие записи.

Правила — `apogeus/runtime/memaudit.py` (без модели). Ничего не меняется без явного подтверждения владельца:
кнопка «Применить»/«Слить» удаляет лишнюю запись после перепроверки, «Оставить» запоминает отказ.
Настройки живут в `data/modules/memaudit/config.json` (доступны в UI через `config:memaudit` и командами
`/memaudit config`, `/memaudit set <ключ> <значение>`).
"""
from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path

try:
    from apogeus import __version__
except ImportError:  # Module may be loaded outside the package (preview, tests), where version is unknown
    __version__ = "0.0.0"
from apogeus.runtime import memaudit as rules

ALL_LAYERS = ("profile", "world", "journal")
LAYER_RU = {"profile": "профиль", "world": "мир", "journal": "журнал"}
KIND_RU = {"conflict": "Противоречие", "stale": "Устарело", "dup": "Повтор"}
SHORT = 110
MAX_ITEMS = 40   # Max findings remembered for callback buttons

DEFAULTS = {
    "layers": ["profile", "world", "journal"],
    "max_findings": rules.MAX_FINDINGS,
    "dup_threshold": rules.DUP,
    "clash_threshold": rules.CLASH,
    "check_conflicts": True,
    "check_stale": True,
    "check_duplicates": True,
    "auto_weekly": True,
    "auto_weekday": 6,   # 0=Mon..6=Sun
    "auto_hour": 12,
}

EDITABLE_KEYS = tuple(DEFAULTS)


def short(t: str) -> str:
    return t if len(t) <= SHORT else t[:SHORT - 1] + "…"


def version_tuple(s: str) -> tuple:
    try:
        return tuple(int(x) for x in s.split(".")[:3])
    except ValueError:
        return (0, 0, 0)


def load_config(raw) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("layers"), list):
        layers = [str(x).strip().lower() for x in raw["layers"] if str(x).strip().lower() in ALL_LAYERS]
        if layers:
            cfg["layers"] = list(dict.fromkeys(layers))
    for k, lo, hi in (("max_findings", 1, 20), ("auto_weekday", 0, 6), ("auto_hour", 0, 23)):
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            cfg[k] = v
    for k, lo, hi in (("dup_threshold", 0.5, 0.95), ("clash_threshold", 0.3, 0.9)):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= float(v) <= hi:
            cfg[k] = round(float(v), 2)
    for k in ("check_conflicts", "check_stale", "check_duplicates", "auto_weekly"):
        if isinstance(raw.get(k), bool):
            cfg[k] = raw[k]
    return cfg


def editable_config(raw) -> dict:
    cfg = load_config(raw)
    return {k: cfg[k] for k in EDITABLE_KEYS}


def format_config(cfg: dict) -> str:
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    layers = ", ".join(cfg["layers"])
    checks = [
        name for flag, name in (
            ("check_conflicts", "противоречия"),
            ("check_stale", "устаревшее"),
            ("check_duplicates", "повторы"),
        ) if cfg[flag]
    ]
    return "\n".join([
        "Настройки аудита памяти:",
        f"• Слои (layers): {layers}",
        f"• Максимум находок за раз (max_findings): {cfg['max_findings']}",
        f"• Порог повтора (dup_threshold): {cfg['dup_threshold']:.2f}",
        f"• Порог противоречия (clash_threshold): {cfg['clash_threshold']:.2f}",
        f"• Проверки: {', '.join(checks) or 'все выключены'}",
        f"• Еженедельная фоновая проверка (auto_weekly): {'да' if cfg['auto_weekly'] else 'нет'} "
        f"({days[cfg['auto_weekday']]} в {cfg['auto_hour']:02d}:00)",
        "Изменить: /memaudit set max_findings 8 · /memaudit set layers profile,world · /memaudit set auto_weekly нет",
    ])


def apply_setting(raw: dict, key: str, value: str) -> tuple[dict | None, str]:
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k == "layers":
        items = [x.strip().lower() for x in re.split(r"[,\s]+", v) if x.strip()]
        bad = [x for x in items if x not in ALL_LAYERS]
        if not items or bad:
            return None, f"Допустимые слои: {', '.join(ALL_LAYERS)}."
        data[k] = list(dict.fromkeys(items))
        return data, f"Слои аудита: {', '.join(data[k])}."
    if k in ("max_findings", "auto_weekday", "auto_hour"):
        try:
            num = int(v)
        except ValueError:
            return None, f"Для {k} нужно целое число."
        lo, hi = {"max_findings": (1, 20), "auto_weekday": (0, 6), "auto_hour": (0, 23)}[k]
        if not lo <= num <= hi:
            return None, f"Для {k} нужно число от {lo} до {hi}."
        data[k] = num
        return data, f"Сохранил {k} = {num}."
    if k in ("dup_threshold", "clash_threshold"):
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, f"Для {k} нужно число."
        lo, hi = (0.5, 0.95) if k == "dup_threshold" else (0.3, 0.9)
        if not math.isfinite(num) or not lo <= num <= hi:
            return None, f"Для {k} нужно число от {lo} до {hi}."
        data[k] = round(num, 2)
        return data, f"Сохранил {k} = {data[k]:.2f}."
    if k in ("check_conflicts", "check_stale", "check_duplicates", "auto_weekly"):
        low = v.lower()
        if low in ("true", "1", "yes", "да", "on", "вкл"):
            data[k] = True
            return data, f"Включил {k}."
        if low in ("false", "0", "no", "нет", "off", "выкл"):
            data[k] = False
            return data, f"Выключил {k}."
        return None, f"Для {k} укажи да или нет."
    return None, f"Неизвестный ключ «{key}». Доступно: {', '.join(EDITABLE_KEYS)}."


def render(items: list[tuple[int, dict]]) -> tuple[str, list]:
    """Находки [(номер, находка)] → (текст сообщения, кнопки [(команда, подпись)])."""
    if not items:
        return "Память в порядке: повторов, противоречий и устаревшего не нашёл.", []
    lines = [f"Аудит памяти: нашёл {len(items)}. Без кнопки ничего не меняю."]
    buttons = []
    for n, f in items:
        head = f"\n№{n} · {KIND_RU[f['kind']]} ({LAYER_RU[f['layer']]})"
        if f["kind"] == "dup":
            head += "\nСлить: убрать «%s»" % short(f["drop"])
        else:
            head += "\nУбрать: «%s»" % short(f["drop"])
        if f.get("keep"):
            head += "\nОставить: «%s»" % short(f["keep"])
        lines.append(head + "\nПочему: " + f["why"])
        buttons.append((f"/memaudit apply {n}", ("Слить" if f["kind"] == "dup" else "Убрать") + f" №{n}"))
        buttons.append((f"/memaudit keep {n}", f"Оставить №{n}"))
    return "\n".join(lines), buttons


def setup(api):
    state_path = Path(api.data_dir) / "state.json"
    cfg_path = Path(api.data_dir) / "config.json"
    log_path = Path(api.data_dir) / "log.jsonl"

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

    def load() -> dict:
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        st.setdefault("next", 1)
        st.setdefault("items", {})
        st.setdefault("ignored", [])
        return st

    def save(st: dict):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(state_path)

    def scan_memory(cfg: dict, st: dict) -> list[dict]:
        mem = api.memory
        data = {layer: mem.entries(layer) for layer in cfg["layers"]}
        return rules.audit(
            data,
            version_tuple(__version__),
            set(st["ignored"]),
            dup_threshold=cfg["dup_threshold"],
            clash_threshold=cfg["clash_threshold"],
            max_findings=cfg["max_findings"],
            check_conflicts=cfg["check_conflicts"],
            check_stale=cfg["check_stale"],
            check_duplicates=cfg["check_duplicates"],
        )

    def run_audit():
        cfg = config()
        st = load()
        found = scan_memory(cfg, st)
        items = []
        for f in found:
            n = st["next"]
            st["next"] += 1
            f["key"] = rules.finding_key(f)
            st["items"][str(n)] = f
            items.append((n, f))
        for k in sorted(st["items"], key=int)[:-MAX_ITEMS]:
            del st["items"][k]
        st["last_audit_ts"] = round(time.time())
        save(st)
        text, buttons = render(items)
        return api.buttons(text, buttons) if buttons else text

    def stats_report() -> str:
        mem = api.memory
        st = load()
        counts = ", ".join(f"{LAYER_RU[l]}: {len(mem.entries(l))}" for l in ALL_LAYERS)
        applied = 0
        if log_path.is_file():
            try:
                applied = sum(1 for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip())
            except OSError:
                applied = 0
        last = st.get("last_audit_ts")
        last_str = time.strftime("%d.%m %H:%M", time.localtime(last)) if last else "ещё не запускался"
        return "\n".join([
            f"Память: {counts}.",
            f"Последний аудит: {last_str}. Очищено записей: {applied}. В исключениях: {len(st['ignored'])}.",
        ])

    def apply(n: str) -> str:
        st = load()
        f = st["items"].get(n)
        if not f:
            return "Эта находка уже обработана или устарела. /memaudit — проверить заново."
        mem = api.memory
        have = {t for _, t in mem.entries(f["layer"])}
        if f["drop"] not in have:
            del st["items"][n]
            save(st)
            return "Этой записи уже нет — ничего не менял."
        if f.get("keep") and f["keep"] not in have:
            del st["items"][n]
            save(st)
            return "Запись, которую надо было оставить, уже изменена — ничего не удаляю. /memaudit — проверить заново."
        mem.remove(f["layer"], f["drop"])
        del st["items"][n]
        save(st)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time()), "kind": f["kind"], "layer": f["layer"],
                                 "drop": f["drop"], "keep": f.get("keep")}, ensure_ascii=False) + "\n")
        return "Готово: убрал «%s»." % short(f["drop"])

    def keep(n: str) -> str:
        st = load()
        f = st["items"].pop(n, None)
        if not f:
            return "Эта находка уже обработана или устарела."
        if f["key"] not in st["ignored"]:
            st["ignored"].append(f["key"])
        save(st)
        return "Оставил как есть, больше не предлагаю."

    if hasattr(api, "provide"):
        api.provide("config:memaudit", lambda: editable_config(load_cfg_raw()))

    if hasattr(api, "every"):
        @api.every(3600, "weekly_audit")
        def weekly_audit():
            cfg = config()
            if not cfg.get("auto_weekly"):
                return
            now = api.now()
            if now.weekday() != cfg["auto_weekday"] or now.hour < cfg["auto_hour"]:
                return
            iso = now.isocalendar()
            week = f"{iso.year}-W{iso.week:02d}"
            st = load()
            if st.get("auto_week") == week:
                return
            st["auto_week"] = week
            found = scan_memory(cfg, st)
            st["last_audit_ts"] = round(time.time())
            save(st)
            if found and hasattr(api, "signal"):
                api.signal(
                    "news",
                    f"Аудит памяти нашёл замечаний: {len(found)}. Посмотреть и решить — /memaudit.",
                    key=f"memaudit:{week}",
                )

    @api.command("memaudit", "аудит памяти: проверить, stats, config, set <ключ> <знач>, reset-ignored")
    def cmd(args: str):
        raw_args = args.strip()
        parts = raw_args.split(None, 2)
        if not parts:
            return run_audit()
        sub = parts[0].lower()
        if len(parts) == 2 and sub in ("apply", "keep") and parts[1].isdigit():
            return apply(parts[1]) if sub == "apply" else keep(parts[1])
        if sub in ("stats", "status", "сводка"):
            return stats_report()
        if sub in ("config", "settings", "настройки"):
            return format_config(config())
        if sub == "set":
            if len(parts) < 3:
                return "Пример: /memaudit set max_findings 8 · /memaudit set layers profile,world"
            updated, msg = apply_setting(load_cfg_raw(), parts[1], parts[2])
            if updated is not None:
                save_cfg_raw(updated)
            return msg
        if sub in ("reset-ignored", "reset"):
            st = load()
            n = len(st["ignored"])
            st["ignored"] = []
            save(st)
            return f"Сбросил исключения аудита ({n})."
        return "Пример: /memaudit — проверить; stats — сводка; config — настройки; кнопки под находками применяют или оставляют."
