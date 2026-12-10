"""Модуль «Эксперименты»: разовые скрипты и харнессы в рабочей папке вне версий и выкатки.

Код живёт в data/modules/experiments/sandbox/<имя>/ — не в релизе, не в git проекта, выкатка его не касается.
  /exp                 список экспериментов и состояние
  /exp new Имя | Заголовок   создать заготовку (main.py + experiment.json) — после «да»
  /exp run Имя         запуск — только после «да» (платный — с суммой в вопросе); фон, таймаут, журнал
  /exp Имя             последний отчёт; /exp stop; /exp drop Имя (после «да»)
  /exp promote Имя     предложить оформить в модуль: попадает в бэклог, дальше обычный /improve и /ship
Контракт скрипта: запускается как `python <entry> <args>` в своей папке; итог пишет в result.json
{"headline": "...", "facts": [["подпись", "значение"], ...], "cost": 0.0} или в result.txt (первая строка — главное).
Окружение дочерних процессов — без секретов; EXP_MAX_USD — потолок расходов, который скрипт обязан соблюдать.
Итог приходит одним сообщением: карточка и короткая подпись (api.report).
"""
from __future__ import annotations

import hashlib
import html
import math
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

_SECRET_WORDS = ("token", "secret", "password", "passwd", "credential", "auth", "cookie", "key", "private", "apogeus")
_SECRET_PREFIXES = ("anthropic", "openai", "claude_code", "aws_", "azure_", "gcp_", "google_application",
                    "github_", "gh_", "telegram", "tmdb")

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
ENTRY_RE = re.compile(r"^[\w-]+\.py$")
DEFAULTS = {"title": "", "entry": "main.py", "args": [], "timeout_s": 600, "paid": False, "max_usd": 0.0}
MAX_TIMEOUT_S, MAX_USD = 3600, 20.0
CONFIG_DEFAULTS = {"timeout_s": 600, "max_timeout_s": MAX_TIMEOUT_S, "allow_paid": True, "max_usd": MAX_USD}


def validate_config(raw):
    cfg = {**CONFIG_DEFAULTS, **raw}
    for key in ("timeout_s", "max_timeout_s"):
        if type(cfg[key]) is not int or not 5 <= cfg[key] <= MAX_TIMEOUT_S:
            return f"{key}: укажите от 5 до {MAX_TIMEOUT_S} секунд"
    if cfg["timeout_s"] > cfg["max_timeout_s"]:
        return "Таймаут по умолчанию превышает максимальный"
    if type(cfg["allow_paid"]) is not bool:
        return "allow_paid: укажите да или нет"
    if type(cfg["max_usd"]) not in (int, float) or not 0 < cfg["max_usd"] <= MAX_USD:
        return f"max_usd: укажите сумму больше нуля и не больше {MAX_USD:g}"
    return None
MAX_FACTS = 4
STATUS_RU = {"ok": "Готово", "fail": "Ошибка", "timeout": "Не уложился", "stopped": "Остановлен"}
STATUS_COLOR = {"ok": "#34D399", "fail": "#F87171", "timeout": "#FBBF24", "stopped": "#94A3B8"}
SKELETON = '''"""Заготовка эксперимента. Итог — в result.json (headline, facts, cost). Платные вызовы — не выше EXP_MAX_USD."""
import json
import os

limit = float(os.environ.get("EXP_MAX_USD", "0"))
with open("result.json", "w", encoding="utf-8") as f:
    json.dump({"headline": "Заготовка запущена", "facts": [["потолок расходов", f"${limit:g}"]], "cost": 0.0}, f,
              ensure_ascii=False)
'''


class ExpError(Exception):
    pass


def clean_env(max_usd: float, env_fn=None) -> dict:
    extra = {"EXP_MAX_USD": f"{max_usd:g}"}
    if env_fn is not None:
        return env_fn(extra)
    env = {
        k: v for k, v in os.environ.items()
        if not (any(w in k.lower() for w in _SECRET_WORDS) or k.lower().startswith(_SECRET_PREFIXES))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _fallback_run_process(cmd, cwd, *, env, timeout, stop):
    t0 = time.monotonic()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
    chunks = []
    status = "ok"
    try:
        while p.poll() is None:
            if stop is not None and stop.is_set():
                p.kill()
                status = "stopped"
                break
            if timeout and time.monotonic() - t0 > timeout:
                p.kill()
                status = "timeout"
                break
            time.sleep(0.05)
        out = (p.stdout.read() if p.stdout else b"").decode("utf-8", "replace")
        chunks.append(out)
        code = p.wait(timeout=5)
    finally:
        if p.stdout is not None:
            p.stdout.close()
    if status == "ok" and code != 0:
        status = "fail"
    return SimpleNamespace(returncode=code, output="".join(chunks), elapsed=time.monotonic() - t0, status=status)


def jload(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def jsave(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def load_spec(folder: Path, cfg=None) -> dict:
    """Проверенные настройки эксперимента из experiment.json; ошибка — ExpError с понятным текстом."""
    raw = jload(folder / "experiment.json", None)
    if not isinstance(raw, dict):
        raise ExpError("нет experiment.json или он не читается")
    cfg = CONFIG_DEFAULTS if cfg is None else cfg
    spec = {**DEFAULTS, "timeout_s": cfg["timeout_s"]}
    for k, v in raw.items():
        if k in DEFAULTS:
            spec[k] = v
    if not isinstance(spec["entry"], str) or not ENTRY_RE.match(spec["entry"]):
        raise ExpError("entry — имя .py-файла в папке эксперимента, без путей")
    if not (folder / spec["entry"]).is_file():
        raise ExpError("файла запуска нет в папке эксперимента")
    if not isinstance(spec["args"], list) or not all(isinstance(a, str) for a in spec["args"]):
        raise ExpError("args — список строк")
    if type(spec["timeout_s"]) not in (int, float) or (
            isinstance(spec["timeout_s"], float) and not math.isfinite(spec["timeout_s"])):
        raise ExpError("timeout_s должен быть числом секунд")
    spec["timeout_s"] = max(5, min(cfg["max_timeout_s"], int(spec["timeout_s"])))
    if type(spec["paid"]) is not bool or not isinstance(spec["title"], str):
        raise ExpError("проверьте типы paid и title в experiment.json")
    if spec["paid"] and not cfg["allow_paid"]:
        raise ExpError("платные запуски отключены в настройках")
    usd = spec["max_usd"]
    if spec["paid"] and (type(usd) not in (int, float) or not 0 < usd <= cfg["max_usd"]):
        raise ExpError(f"платный эксперимент: max_usd должен быть больше 0 и не больше {cfg['max_usd']:g}")
    spec["max_usd"] = float(usd) if spec["paid"] else 0.0
    return spec


def read_result(folder: Path) -> dict:
    """{headline, facts:[(подпись, значение)], cost} из result.json или result.txt; пусто, если скрипт ничего не написал."""
    raw = jload(folder / "result.json", None)
    if isinstance(raw, dict):
        rows = raw.get("facts")
        facts = [(str(f[0])[:40], str(f[1])[:60]) for f in rows if isinstance(f, (list, tuple)) and len(f) == 2] if isinstance(rows, list) else []
        cost = raw.get("cost", 0.0)
        return {"headline": str(raw.get("headline", ""))[:120], "facts": facts[:MAX_FACTS],
                "cost": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else 0.0}
    try:
        lines = [ln.strip() for ln in (folder / "result.txt").read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return {"headline": "", "facts": [], "cost": 0.0}
    facts = []
    for ln in lines[1:1 + MAX_FACTS]:
        k, sep, v = ln.partition(":")
        facts.append((k.strip()[:40], v.strip()[:60]) if sep else ("", ln[:100]))
    return {"headline": lines[0][:120] if lines else "", "facts": facts, "cost": 0.0}


def run_experiment(folder: Path, spec: dict, stop: threading.Event, log, *, run_fn=None, env_fn=None) -> dict:
    """Запуск в папке эксперимента: таймаут, остановка, журнал. Возвращает запись о прогоне (без секретов и без путей)."""
    for n in ("result.json", "result.txt"):
        (folder / n).unlink(missing_ok=True)
    cmd = [sys.executable, spec["entry"], *spec["args"]]
    runner = run_fn or _fallback_run_process
    try:
        r = runner(cmd, folder, env=clean_env(spec["max_usd"], env_fn), timeout=spec["timeout_s"], stop=stop)
    except OSError as e:
        raise ExpError(f"не удалось запустить ({type(e).__name__})") from None
    tail = r.output[-1500:]
    log(f"запуск: {r.status}, код {r.returncode}, {round(r.elapsed)} с\n{tail}".rstrip())
    res = read_result(folder)
    return {"ts": int(time.time()), "status": r.status, "code": r.returncode, "seconds": round(r.elapsed),
            "paid": spec["paid"], "max_usd": spec["max_usd"], "timeout_s": spec["timeout_s"], **res}


# ------------------------------------------------------------------ report
W, PAD, GAP = 1080, 56, 24
FONT = "Segoe UI Variable Display, Segoe UI, Inter, Arial, sans-serif"


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def duration_text(sec: int) -> str:
    if sec < 60:
        return f"{sec} с"
    m, s = divmod(sec, 60)
    return f"{m} мин {s:02d} с" if m < 60 else f"{m // 60} ч {m % 60:02d} мин"


def money_text(x: float) -> str:
    return f"${x:.2f}".replace(".", ",")


def report_caption(title: str, rec: dict) -> str:
    head = f"{title}: {STATUS_RU[rec['status']].lower()}, {duration_text(rec['seconds'])}"
    if rec["paid"]:
        head += f", потрачено {money_text(rec['cost'])}"
    parts = [head + "."]
    if rec["headline"]:
        parts.append(rec["headline"])
    if rec["paid"] and rec["cost"] > rec["max_usd"] > 0:
        parts.append(f"Потолок ${rec['max_usd']:g} превышен.")
    if rec["status"] == "fail":
        parts.append("Подробности — в журнале эксперимента.")
    return " ".join(parts)[:500]


def report_card(title: str, rec: dict) -> str:
    """Тёмная карточка 1080: заголовок, крупный итог, плитки «время» и «расход», факты. Как карточка погоды по форме."""
    color = STATUS_COLOR[rec["status"]]
    head = rec["headline"] or ("Скрипт ничего не вернул" if rec["status"] == "ok" else "Итога нет")
    hsize = 64 if len(head) <= 24 else 46 if len(head) <= 40 else 36
    tw = (W - 2 * PAD - GAP) // 2
    y0 = 330
    parts = []

    def tile(x, label, big, sub):
        return (f'<rect x="{x}" y="{y0}" width="{tw}" height="230" rx="32" fill="#FFFFFF" fill-opacity="0.07"/>'
                f'<text x="{x + 32}" y="{y0 + 58}" font-size="30" font-weight="500" fill="#94A3B8">{_esc(label)}</text>'
                f'<text x="{x + 32}" y="{y0 + 150}" font-size="{72 if len(big) <= 9 else 56}" font-weight="700" fill="#38BDF8">{_esc(big)}</text>'
                f'<text x="{x + 32}" y="{y0 + 200}" font-size="28" fill="#94A3B8">{_esc(sub)}</text>')
    parts.append(tile(PAD, "Время", duration_text(rec["seconds"]), f"таймаут {duration_text(rec['timeout_s'])}" if rec.get("timeout_s") else "от запуска до итога"))
    if rec["paid"]:
        over = rec["cost"] > rec["max_usd"]
        parts.append(tile(PAD + tw + GAP, "Расход", money_text(rec["cost"]), f"потолок ${rec['max_usd']:g}" + (" — превышен" if over else "")))
    else:
        parts.append(tile(PAD + tw + GAP, "Расход", "$0", "бесплатный запуск"))
    y = y0 + 230 + GAP
    facts = rec["facts"]
    if facts:
        h = 40 + 62 * len(facts) + 20
        rows = []
        for i, (k, v) in enumerate(facts):
            ry = y + 40 + 62 * i + 40
            rows.append(f'<text x="{PAD + 32}" y="{ry}" font-size="32" fill="#94A3B8">{_esc(k)}</text>'
                        f'<text x="{W - PAD - 32}" y="{ry}" font-size="34" font-weight="600" fill="#F1F5F9" text-anchor="end">{_esc(v)}</text>')
        parts.append(f'<rect x="{PAD}" y="{y}" width="{W - 2 * PAD}" height="{h}" rx="32" fill="#FFFFFF" fill-opacity="0.07"/>' + "".join(rows))
        y += h + GAP
    foot = "вне версий и выкатки · запуск по твоему «да»"
    parts.append(f'<text x="{PAD}" y="{y + 34}" font-size="28" fill="#94A3B8">{_esc(foot)}</text>')
    height = y + 34 + PAD
    icon = (f'<g fill="none" stroke="#38BDF8" stroke-width="7" stroke-linecap="round" stroke-linejoin="round">'
            f'<path d="M{PAD + 24} 78 h32 M{PAD + 30} 78 v28 l-22 40 a8 8 0 0 0 7 12 h42 a8 8 0 0 0 7 -12 l-22 -40 v-28"/></g>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" viewBox="0 0 {W} {height}" font-family="{FONT}">'
            '<defs><linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0B1220"/>'
            '<stop offset="1" stop-color="#18233A"/></linearGradient></defs>'
            f'<rect width="{W}" height="{height}" fill="url(#bg)"/>{icon}'
            f'<text x="{PAD + 92}" y="132" font-size="44" font-weight="600" fill="#F1F5F9">{_esc(title[:32])}</text>'
            f'<text x="{PAD}" y="236" font-size="{hsize}" font-weight="700" fill="{color}">{_esc(head)}</text>'
            f'<text x="{PAD}" y="290" font-size="32" font-weight="500" fill="{color}">{_esc(STATUS_RU[rec["status"]])}</text>'
            + "".join(parts) + '</svg>')


# ------------------------------------------------------------------ module
def setup(api):
    d = api.data_dir
    root, runs_path, log_path = d / "sandbox", d / "runs.json", d / "experiments.log"
    bg = api.background()
    def config():
        raw = jload(d / "config.json", {})
        if not isinstance(raw, dict) or validate_config(raw):
            raise ExpError("некорректные настройки модуля «Эксперименты»")
        return {key: raw.get(key, value) for key, value in CONFIG_DEFAULTS.items()}

    api.provide("config:experiments", config)
    if hasattr(api, "expose"):
        api.expose("experiments.validate_config", validate_config)

    def log(msg: str, name: str = ""):
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {name} {msg}\n")
        except OSError:
            pass

    def folder_of(name: str) -> Path:
        if not NAME_RE.match(name):
            raise ExpError("имя — латиницей, строчными: буквы, цифры, _ и -")
        p = (root / name).resolve()
        if root.resolve() not in p.parents:
            raise ExpError("папка вне папки экспериментов")
        if not p.is_dir():
            raise ExpError(f"эксперимента «{name}» нет")
        return p

    def names() -> list[str]:
        return sorted(p.name for p in root.iterdir() if p.is_dir() and NAME_RE.match(p.name)) if root.is_dir() else []

    def title_of(name: str, spec: dict | None = None) -> str:
        return (spec or {}).get("title") or name

    def do_run(name, approved, digest):
        folder = folder_of(name)
        spec = load_spec(folder, config())
        if spec != approved or hashlib.sha256((folder / spec["entry"]).read_bytes()).digest() != digest:
            raise ExpError("условия или файл запуска изменились. Запросите запуск заново")
        title = title_of(name, spec)
        try:
            rec = run_experiment(
                folder, spec, bg.stop_event, lambda m: log(api.mask_secrets(m), name),
                run_fn=getattr(api, "run_process", None),
                env_fn=getattr(api, "child_env", None),
            )
        except ExpError as e:
            log(f"не запустился: {e}", name)
            api.report(f"{title}: не запустился — {e}.", "experiments.svg", report_card(title, {
                "status": "fail", "seconds": 0, "paid": False, "max_usd": 0.0, "cost": 0.0, "facts": [],
                "headline": "Не запустился"}), [])
            return
        runs = jload(runs_path, {})
        runs[name] = rec
        jsave(runs_path, runs)
        api.report(report_caption(title, rec), "experiments.svg", report_card(title, rec),
                   [(f"/exp promote {name}", "Оформить в модуль")] if rec["status"] == "ok"
                   else [(f"/exp run {name}", "Повторить")])

    def background(name, approved, digest):
        try:
            if load_spec(folder_of(name), config()) != approved:
                return "Условия запуска изменились. Запросите запуск заново."
        except ExpError as e:
            return f"Запуск отменён: {e}."
        def work():
            try:
                do_run(name, approved, digest)
            except ExpError as e:
                api.notify(f"Эксперимент «{name}»: {e}.", True)
            except Exception as e:  # Log and report failure to the owner instead of failing silently
                log(f"сбой {type(e).__name__}: {str(e)[:200]}", name)
                api.notify(f"Эксперимент «{name}» упал ({type(e).__name__}). Подробности в журнале модуля.", True)

        if not bg.start(name, work):
            return f"Уже идёт: {bg.current}. Остановить: /exp stop"
        return f"Запустил «{name}». Пришлю итог одним сообщением."

    def ask(name: str, what: str, fn, terse: bool = True) -> str:
        return api.submit(name, 2, what, fn, external=True, terse=terse).text

    def create(name: str, title: str) -> str:
        timeout = config()["timeout_s"]
        folder = root / name
        if folder.exists():
            return f"Эксперимент «{name}» уже есть."
        folder.mkdir(parents=True)
        (folder / "main.py").write_text(SKELETON, encoding="utf-8", newline="\n")
        jsave(folder / "experiment.json", {**DEFAULTS, "title": title or name, "timeout_s": timeout})
        log("создан", name)
        return f"Создал «{name}»: заготовка готова."

    def drop(name: str) -> str:
        if bg.current == name:
            return "Эксперимент выполняется. Сначала остановите его."
        shutil.rmtree(folder_of(name))
        runs = jload(runs_path, {})
        if runs.pop(name, None) is not None:
            jsave(runs_path, runs)
        log("удалён", name)
        return f"Удалил «{name}»."

    def listing() -> str:
        runs = jload(runs_path, {})
        lines = ["Эксперименты — вне версий и выкатки, запуск только по «да»."]
        ns = names()
        if not ns:
            lines.append("Пока пусто. Создать заготовку: /exp new имя | заголовок")
        for n in ns:
            try:
                spec = load_spec(folder_of(n), config())
                t = title_of(n, spec) + (f" · платный, до ${spec['max_usd']:g}" if spec["paid"] else "")
            except ExpError as e:
                t = f"{n} · не готов: {e}"
            r = runs.get(n)
            lines.append(f"• {n}: {t}" + (f" — {STATUS_RU[r['status']].lower()}" if r else " — не запускался"))
        if bg.current:
            lines.append(f"Сейчас идёт: {bg.current}.")
        return "\n".join(lines)

    @api.command("exp", "Эксперименты: /exp — список; new | run | stop | drop | promote; /exp Имя — отчёт")
    def exp(args):
        verb, _, rest = args.strip().partition(" ")
        verb, rest = verb.lower(), rest.strip()
        try:
            if verb == "":
                ns = names()
                return api.buttons(listing(), [(f"/exp {n}", f"Отчёт: {n}") for n in ns[:3] if n in jload(runs_path, {})])
            if verb == "new":
                name, _, title = rest.partition("|")
                name = name.strip().lower()
                if not NAME_RE.match(name):
                    return "Формат: /exp new имя | заголовок (имя латиницей, строчными)."
                return ask("new", f"создать эксперимент «{name}» (папка с заготовкой скрипта, в версии не попадает)",
                           lambda: create(name, title.strip()[:60]))
            if verb == "run":
                folder = folder_of(rest.lower())
                spec = load_spec(folder, config())
                name = folder.name
                digest = hashlib.sha256((folder / spec["entry"]).read_bytes()).digest()
                cost = (f"ПЛАТНЫЙ запуск, потолок расходов ${spec['max_usd']:g}" if spec["paid"] else "бесплатный запуск")
                return ask("run", f"запустить эксперимент «{title_of(name, spec)}»: {cost}, таймаут {duration_text(spec['timeout_s'])}, "
                                  f"итог — одним сообщением", lambda: background(name, spec, digest))
            if verb == "stop":
                return "Остановлю." if bg.request_stop() else "Ничего не идёт."
            if verb == "drop":
                folder = folder_of(rest.lower())
                return ask("drop", f"удалить эксперимент «{folder.name}» вместе с кодом", lambda: drop(folder.name))
            if verb == "promote":
                folder = folder_of(rest.lower())
                runs = jload(runs_path, {})
                r = runs.get(folder.name)
                if not r or r["status"] != "ok":
                    return "Предлагать в модуль можно только удачно отработавший эксперимент."
                spec = load_spec(folder)
                p = api.propose(f"Оформить эксперимент «{title_of(folder.name, spec)}» в модуль",
                                f"Эксперимент дал полезный результат: {r['headline'] or 'без пояснений'}. "
                                f"Код остаётся в папке эксперимента (вне версий); модуль нужно написать заново по правилам модулей, "
                                f"с тестами, а выкатить обычным /ship.")
                return "Положил в бэклог — решай: /proposals." if p else "Бэклог недоступен."
            # /exp <name> — latest report
            folder = folder_of(args.strip().lower())
            r = jload(runs_path, {}).get(folder.name)
            if not r:
                return f"«{folder.name}» ещё не запускался. Запуск: /exp run {folder.name}"
            spec = load_spec(folder)
            t = title_of(folder.name, spec)
            return api.card(report_caption(t, r), "experiments.svg", report_card(t, r))
        except ExpError as e:
            return str(e).capitalize() + "."
