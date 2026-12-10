"""Превью карточек: SVG → PNG в .preview/, чтобы посмотреть результат глазами (Read на PNG).

Для агента-разработчика и для человека; сети не нужно, рендер — тот же headless Edge, что в prod.
  python tools/preview.py weather       карточка погоды на тестовых данных: 4 разных дня
  python tools/preview.py posters       карточка-подборка постеров (4 позиции, одна без постера)
  python tools/preview.py experiment    итог эксперимента из песочницы (платный, удачный)
  python tools/preview.py value         итог недели «Польза бота» (плюс); value-minus — «бот съел больше, чем дал»
  python tools/preview.py calendar      карточка недели (бюджет и задачи); calendar-over — бюджет исчерпан
  python tools/preview.py skill         скилл из диалога: сообщение с кнопкой «Создать» (текст)
  python tools/preview.py newagent      агент из диалога: карточка с «Права:» и кнопки «Создать/Отмена» (текст)
  python tools/preview.py memaudit      аудит памяти: сообщение с находками и кнопками «Убрать/Оставить» (текст)
  python tools/preview.py textgrade     грейдер текста: отчёт по черновику до вычитки (текст)
  python tools/preview.py ttsetup       установка озвучки: шаги Piper и Silero, итог замера (текст)
  python tools/preview.py cosyvoice     разведка CosyVoice 3: железо, итог замера рядом с Silero (текст)
  python tools/preview.py failure      сбой разработки/агента: вердикт (текст)
  python tools/preview.py media         стикер/видео/кружок: пометка для модели и ответ (текст)
  python tools/preview.py voice       голосовое: «Расшифровка: …» + ответ, и сообщение о сбое (текст)
  python tools/preview.py pause       пауза /stop и /start (текст)
  python tools/preview.py pull          /pull с исключениями: итог до копирования и отказ по лимиту с кнопкой (текст)
  python tools/preview.py guests       гость: карточка назначения, запрос на /tell, сводка замечаний (текст)
  python tools/preview.py contacts      чужой чат и контакты: уведомление, ответ контакта, подтверждение отправки (текст)
  python tools/preview.py pdf           PDF из HTML: первая страница A4 (тестовая памятка) и проверка границ страниц
  python tools/preview.py <файл.html>   то же для своего HTML-документа (страницы — <div class="page">)
  python tools/preview.py <файл.svg>   любой SVG
Печатает пути к PNG. Данные тестовые и обезличенные — без настоящего города и координат.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apogeus.media.attachments import render_svg, svg_size  # noqa: E402
from apogeus.modsystem import find_module_dir  # noqa: E402

OUT = Path.cwd() / ".preview"  # Inside the caller's cwd: developer worktree or agent directory


def preview_module_dir(mid: str) -> Path:
    directory = find_module_dir(ROOT / "modules", mid)
    if (directory / "module.py").is_file():
        return directory
    configured = os.environ.get("APOGEUS_MODULES_ROOT")
    if configured:
        directory = Path(configured) / mid
        if (directory / "module.py").is_file():
            return directory
    raise SystemExit(f"Preview needs {mid}. Set APOGEUS_MODULES_ROOT to the trusted directory containing the module folders.")


def load_module(mid: str):
    spec = importlib.util.spec_from_file_location(f"preview_{mid}", preview_module_dir(mid) / "module.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sample_forecast(today: dt.date) -> tuple[dict, dict]:
    """4 дня с разным характером: окно для катания / дождь / сильный ветер / мороз."""
    days = [  # (day temp, night temp; precip probability; wind; gusts)
        (9.0, 2.0, 5, 3.0, 6.0),
        (6.0, 3.0, 80, 4.0, 9.0),
        (7.0, 1.0, 10, 10.0, 17.0),
        (1.0, -6.0, 0, 2.0, 4.0),
    ]
    hourly = {k: [] for k in ("time", "temperature_2m", "precipitation_probability", "precipitation",
                              "wind_speed_10m", "wind_gusts_10m")}
    daily = {k: [] for k in ("time", "temperature_2m_max", "temperature_2m_min", "precipitation_sum",
                             "precipitation_probability_max", "wind_speed_10m_max", "wind_gusts_10m_max")}
    for n, (tmax, tmin, prob, wind, gust) in enumerate(days):
        d = (today + dt.timedelta(days=n)).isoformat()
        for h in range(24):
            warm = max(0.0, 1 - abs(h - 14) / 8)  # Afternoon temperature peak
            hourly["time"].append(f"{d}T{h:02d}:00")
            hourly["temperature_2m"].append(round(tmin + (tmax - tmin) * warm, 1))
            hourly["precipitation_probability"].append(prob)
            hourly["precipitation"].append(0.6 if prob >= 50 and 9 <= h <= 18 else 0.0)
            hourly["wind_speed_10m"].append(wind)
            hourly["wind_gusts_10m"].append(gust)
        for k, v in (("time", d), ("temperature_2m_max", tmax), ("temperature_2m_min", tmin),
                     ("precipitation_sum", 4.2 if prob >= 50 else 0.0), ("precipitation_probability_max", prob),
                     ("wind_speed_10m_max", wind), ("wind_gusts_10m_max", gust)):
            daily[k].append(v)
    return hourly, daily


def weather_svg() -> str:
    m = load_module("leisure")
    today = dt.date.today()
    hourly, daily = sample_forecast(today)
    return m.weather_card("Город", daily, m.ride_windows(hourly), today)


def fake_poster(c1: str, c2: str, glyph: str) -> bytes:
    """Условный постер 500×750 (PNG через тот же рендер): настоящих картинок без сети нет."""
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="500" height="750" viewBox="0 0 500 750">'
           f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{c1}"/>'
           f'<stop offset="1" stop-color="{c2}"/></linearGradient></defs><rect width="500" height="750" fill="url(#g)"/>'
           f'<circle cx="250" cy="330" r="130" fill="#FFFFFF" fill-opacity="0.18"/>'
           f'<text x="250" y="400" font-size="220" text-anchor="middle" fill="#FFFFFF" fill-opacity="0.7" '
           f'font-family="Segoe UI, Arial">{glyph}</text></svg>').encode()
    return render_svg(svg, 500, height=750)


def posters_svg() -> str:
    m = load_module("cinema")
    items = [  # 4 cases: regular, long title and note, missing year, missing poster
        {"title": "Матрица", "year": "1999", "why": "Киберпанк и философия — твоя любимая смесь",
         "image": fake_poster("#14532D", "#052E16", "M")},
        {"title": "Властелин колец: Возвращение короля", "year": "2003",
         "why": "Эпос на длинный вечер, как ты любишь: большой мир, плохо спать после, но стоит того",
         "image": fake_poster("#7C2D12", "#431407", "В")},
        {"title": "Тёмный рыцарь", "year": "", "why": "Серьёзное кино без розовых очков",
         "image": fake_poster("#1E3A8A", "#172554", "Т")},
        {"title": "Чужие рекомендации", "year": "2021", "why": "Постер не нашёлся — остаётся только текст",
         "image": None},
    ]
    return m.collection_card(items)


def experiment_svg(variant: str = "ok") -> str:
    """Итог эксперимента из песочницы на тестовых данных: платный, удачный, с фактами."""
    m = load_module("experiments")
    rec = {"ts": 0, "status": variant, "code": 0, "seconds": 754, "paid": True, "max_usd": 3.0, "cost": 1.84,
           "headline": "Заметки ускорили поиск на 31%",
           "facts": [("Решено с заметками", "21 из 24"), ("Решено без заметок", "14 из 24"), ("Шагов на баг", "7 против 11")]}
    return m.report_card("Проверка заметок", rec)


def value_sample(variant: str = "plus"):
    """Неделя на тестовых данных: 7 дней, разный характер (пусто, поправки, дорогой день). Возвращает (эпизоды, now)."""
    import time
    m = load_module("value")
    now = time.time()
    # Per day (0 = a week ago): [(spent_s, saved_min, corrections)]
    plan = {0: [(240, 30, 0), (95, 12, 0)], 1: [(150, 45, 1), (310, 25, 2), (60, 10, 0)], 2: [],
            3: [(420, 60, 0), (130, 20, 0)], 4: [(380, 15, 3), (90, 8, 1)], 5: [(70, 25, 0)],
            6: [(180, 90, 0), (220, 40, 1), (100, 15, 0)]}
    scale = 0.05 if variant == "minus" else 1.0
    eps, n = {}, 1
    for back, rows in plan.items():
        day = dt.date.today() - dt.timedelta(days=6 - back)
        for i, (spent, est, corr) in enumerate(rows):
            ts = dt.datetime.combine(day, dt.time(9 + 2 * i)).timestamp()
            eps[str(n)] = {"ts": round(ts), "end": round(ts) + 120, "typed_s": spent // 3, "read_s": spent // 2,
                           "tap_s": 3, "spent_s": spent, "corr": corr, "clar": 0, "first_try": corr == 0, "turns": 1 + corr,
                           "req": "Найди фильм на вечер", "reply": "…", "est": round(est * scale, 1),
                           "cat": ("поиск", "разработка", "ответ", "досуг", "напоминание")[n % 5], "conf": 0.7}
            n += 1
    return m, eps, now


def value_svg(variant: str = "plus") -> str:
    m, eps, now = value_sample(variant)
    return m.report_card(m.week_stats(eps, now), {"total": 1.84})


def calendar_snapshot(variant: str = "ok") -> dict:
    """Неделя бюджета на тестовых данных: вчера недобрали (перенос), сегодня идёт разработка, в воскресенье итоги."""
    m = load_module("budget")
    cfg = m.load_config({})
    now = dt.datetime.combine(dt.date.today(), dt.time(14, 0))
    today = now.date()
    spent = {today - dt.timedelta(days=1): 0.9, today: 0.35}
    if variant == "over":
        spent = {today - dt.timedelta(days=1): 2.6, today: 3.6}
    return m.snapshot(cfg, spent, now, [33])


def calendar_svg(variant: str = "ok") -> str:
    return load_module("budget").week_card(calendar_snapshot(variant))


def initiative_preview() -> int:
    """/initiative и выгрузка на тестовых данных: текст сообщения, кнопка, подпись и начало CSV."""
    import datetime as dt
    m = load_module("initiative")
    cfg = m.load_config({})
    now = dt.datetime(2026, 11, 4, 15, 0)
    state = m.fresh_state({}, "2026-11-04")
    state["pending"] = [{"key": f"{c}:{i}", "text": "", "cat": c, "ts": now.timestamp()}
                        for i, c in enumerate(["stale", "stale", "disk"])]
    text = m.status_text(cfg, m.decide(state, cfg, now), 12)
    rows = [{"ts": f"2026-11-0{i}T15:00", "hour": 15, "counters": {"disk": 1, "stale": i}, "score": 2.0 + i,
             "threshold": 0.8, "category": "disk", "outcome": o, "source": "a1b2c3d4e5f6"}
            for i, o in ((1, "fast"), (2, "late"), (3, "none"))]
    csv_text = m.entries_to_csv(rows)
    out = f"{text}\n[кнопка: Выгрузить данные]\n\nФайл с подписью «Данные инициативы: {len(rows)} записей.»\n{csv_text}"
    OUT.mkdir(exist_ok=True)
    (OUT / "initiative.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def skill_preview() -> int:
    """Скилл из диалога: сообщение с названием, описанием и кнопками, затем ответ после нажатия."""
    desc = "Оценка мира по 5 вопросам: реальность, устройство, этика, эстетика, справедливость."
    out = ("Сделаю скилл: пять вопросов и три слоя — установлено / спорно / позиция.\n\n"
           f"(скилл «apogeus-world» — {desc})\n[кнопки: Создать | Отмена]\n\n"
           "После «Создать»:\nСкилл создан.")
    OUT.mkdir(exist_ok=True)
    (OUT / "skill.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def newagent_preview() -> int:
    """Агент из диалога: настоящая карточка (Assistant._agent_card) на тестовых данных и ответ после нажатия."""
    from apogeus.assistant import Assistant
    d = {"name": "ux-critic", "role": "Критик интерфейсов: находит у карточек и сообщений слабые места и "
         "приносит короткий список правок со ссылкой на источник.",
         "skills": ["apogeus-visual", "apogeus-output"], "tools": ["web"], "model": "haiku"}
    out = ("Завёл черновик критика: смотрит карточки по вашим скиллам, ищет примеры в интернете.\n\n"
           + Assistant._agent_card(d, False) + "\n[кнопки: Создать | Отмена]\n\nПосле «Создать»:\nАгент создан.")
    OUT.mkdir(exist_ok=True)
    (OUT / "newagent.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def memaudit_preview() -> int:
    """/memaudit на тестовой памяти: настоящий разбор правилами, сообщение с кнопками (картинки нет)."""
    from apogeus.runtime import memaudit as rules
    m = load_module("memaudit")
    data = {
        "profile": [("2026-10-01", "Любит кататься на моноколесе по вечерам"),
                    ("2026-10-20", "Не любит кататься на моноколесе по вечерам, только днём")],
        "world": [("2026-10-05", "Предложение про аудит памяти ожидает выкатки в версии 0.8.30"),
                  ("2026-10-06", "Проект APOGEUS лежит в папке work на диске D"),
                  ("2026-10-09", "Проект APOGEUS лежит на диске D в папке work рядом")],
        "journal": [],
    }
    found = rules.audit(data, (0, 8, 36))
    text, buttons = m.render(list(enumerate(found, 1)))
    out = text + "\n\n" + "\n".join(f"[кнопка: {label}]" for _, label in buttons)
    out += "\n\nПосле «Убрать №1»:\nГотово: убрал «Любит кататься на моноколесе по вечерам»."
    OUT.mkdir(exist_ok=True)
    (OUT / "memaudit.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def textgrade_preview() -> int:
    """Отчёт грейдера на тестовом черновике: что увидит читающий отчёт перед вычиткой (текст)."""
    from modules.installed.textgrade import rules as textgrade
    draft = ("В современном мире заметки — это не просто список, а целая система — мощная и гибкая.\n"
             "Дело не в скорости, а в привычке. Стоит отметить, что всё работает — почти всегда.\n"
             "Откройте настройки. Нажмите «Сохранить».\n"
             "```\nnotes --all — не трогать\n```\n"
             "Таким образом, мы получаем бесшовный опыт — шаг за шагом.\n")
    out = textgrade.report(textgrade.grade(draft, max_words=40))
    n = len(draft.split())
    out = (f"/grade <текст> → \nПроверить текст грейдером? {n} {textgrade.plural(n, 'слово', 'слова', 'слов')}: тире, антитезы, штампы, объём.\n"
           "[кнопка: Запустить] [кнопка: Отмена]\n\nПосле «Запустить»:\n" + out)
    OUT.mkdir(exist_ok=True)
    (OUT / "textgrade.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def ttsetup_preview() -> int:
    """Шаги установки озвучки и итог замера на тестовых данных (текст и кнопки)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ttsetup_mod", Path(__file__).resolve().parent.parent / "modules" / "system" / "ttsetup" / "module.py")
    tt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tt)
    fast_log = "прогрев: ok 0.5 с\n" + "".join(   # Current tts_bench output format (modeled on prod service.log numbers)
        f"фраза {i}/3: старт, {n} симв\nфраза {i}/3: piper {pi:.1f} с — ok\nфраза {i}/3: ffmpeg {ff:.1f} с — ok\n"
        f"{n:4d} симв -> {kb} КБ за {pi + ff:.1f} с\n"
        for i, (n, pi, ff, kb) in enumerate(((59, 0.7, 0.4, 17), (79, 0.9, 0.4, 23), (104, 1.1, 0.5, 30)), 1)) + \
        "итог: удачно 3 из 3 фраз\n"
    fast = tt.verdict(fast_log)
    slow = tt.verdict("прогрев: ok 9.0 с\n  62 симв → 20 КБ за 6.0 с\n  80 симв → 26 КБ за 8.5 с\n 105 симв → 33 КБ за 11.0 с\n")
    broken = tt.verdict("прогрев: ok 2.0 с\nфраза 1/3: старт, 62 симв\n  62 симв → 20 КБ за 1.2 с\nфраза 2/3: старт, 80 симв\n"
                        "фраза 2/3: сбой за 0.3 с — синтез: код 1\nфраза 3/3: старт, 105 симв\n 105 симв → 33 КБ за 2.1 с\n")
    from apogeus.runtime import procout
    why = "синтез: код 1 — Не удается найти указанный файл."
    raw = [b"\xd0\xbf\xd1\x80\xd0\xbe\xd0\xb3\xd1\x80\xd0\xb5\xd0\xb2: ok 0.5 \xd1\x81"] + [
        ln for i, n in enumerate((62, 80, 105), 1) for ln in (
            f"фраза {i}/3: старт, {n} симв".encode("utf-8"),
            f"фраза {i}/3: сбой за 0.{i + 2} с — {why}".encode("cp1251" if i == 2 else "utf-8"))]
    dead = tt.verdict("\n".join(procout.decode(b) for b in raw))
    out = ("/ttsetup:\nОзвучка ответов, локально:\n· движок Piper\n· русский голос Irina\n· ffmpeg\n· секция [tts] в конфиге\n"
           "Дальше: /ttsetup get piper.\n[кнопка: Скачать]\n\n"
           "Шаг (то же для голоса и ffmpeg):\nСкачать движок Piper (около 25 МБ) в рабочую папку озвучки? Только эта папка, секреты не нужны.\n"
           "[Скачать] [Отмена]\n\nПосле «да»:\nГотово: движок Piper (24 МБ). Дальше: /ttsetup get voice.\n\n"
           "Запись конфига:\nДописать секцию [tts] в config/apogeus.toml? Прежний файл сохраню рядом (.bak), потом перезапуск сервиса — /restart.\n"
           "[Прописать] [Отмена]\n\nЗамер:\nЗамерить озвучку? Запущу Piper и ffmpeg на трёх коротких фразах, до 3 минут, без сети.\n"
           "[Замерить] [Отмена]\n\nПосле «да» (сразу):\nЗамеряю, это до 3 минут. Итог пришлю отдельным сообщением.\n\n"
           "Итог замера отдельным сообщением (быстрый ПК):\n" + tt.bench_message(fast) +
           "\n\nИтог замера (медленный ПК):\n" + tt.bench_message(slow) +
           "\n\nИтог замера (одна фраза не озвучилась):\n" + tt.bench_message(broken) +
           "\n\nИтог замера (все фразы упали, вывод в кодировке консоли):\n" + tt.bench_message(dead) +
           "\n\nЖурнал logs/service.log (быстрый ПК):\n" + "\n".join(
               f"2026-11-18 12:00:{i:02d} ttsetup bench: {ln}" for i, ln in enumerate(
                   ["старт, таймаут 180 с", *(s.strip() for s in fast_log.splitlines()),
                    f"итог за 4.6 с: на 600 знаков {fast['est']:.1f} с, годится={fast['ok']}, "
                    "фраз удачно 3, сбоев 0", "итог передан на отправку"])) +
           "\n\nСтрока голосового, когда ответ ушёл текстом:\n2026-11-18 12:05:00 голосовое: запись 4с; скачивание 0.8с, "
           "распознавание 3.6с, модель 14.1с, отправка 0.4с; всего 18.9с; ответ текстом (не голосом: в ответе кнопки)")
    sil_log = "прогрев: ok 3.1 с\n" + "".join(
        f"фраза {i}/3: старт, {n} симв\nфраза {i}/3: silero {si:.1f} с — ok\nфраза {i}/3: ffmpeg {ff:.1f} с — ok\n"
        f"{n:4d} симв -> {kb} КБ за {si + ff:.1f} с\n"
        for i, (n, si, ff, kb) in enumerate(((59, 1.2, 0.3, 19), (79, 1.5, 0.3, 25), (104, 1.9, 0.4, 32)), 1)) + \
        "итог: удачно 3 из 3 фраз\n"
    sil = tt.verdict(sil_log)

    def phrases_log(warm: str, eng: str, rows) -> str:
        return f"прогрев: {warm}\n" + "".join(
            f"фраза {i}/3: старт, {n} симв\nфраза {i}/3: {eng} {si:.1f} с — ok\nфраза {i}/3: ffmpeg {ff:.1f} с — ok\n"
            f"{n:4d} симв -> {kb} КБ за {si + ff:.1f} с\n" for i, (n, si, ff, kb) in enumerate(rows, 1)) + \
            "итог: удачно 3 из 3 фраз\n"
    sil_srv_log = phrases_log("ok 11.9 с", "silero", ((59, 0.7, 0.8, 16), (79, 0.9, 0.8, 22), (104, 1.2, 0.8, 33)))
    sil_srv = tt.verdict(sil_srv_log)
    sil_dead = tt.verdict(phrases_log("сбой 1.4 с", "piper", ((59, 0.9, 0.3, 17), (79, 0.6, 0.3, 25), (104, 0.9, 0.3, 40))))
    btn = "  ".join(f"[{label}]" for _, label in tt.SILERO_BUTTONS)
    out += ("\n\n===== Silero =====\n/ttsetup silero:\nSilero, локально (окружение в одной папке, откат — сносом её):\n"
            + "".join(f"· {tt.SILERO_TITLE[s]}\n" for s in tt.SILERO_STEPS) + "Дальше: окружение Python.\n[Создать окружение]\n\n"
            "Шаг 1: Создать окружение Python для Silero в рабочей папке озвучки? Удаляется сносом одной папки, сеть не нужна, до 5 минут.\n"
            "[Создать] [Отмена]\nПосле «да»: Создаю окружение, итог пришлю отдельным сообщением.\n"
            "Итог: Готово: окружение Python. Дальше: пакеты torch и numpy.\n[Поставить пакеты]\n\n"
            "Шаг 2: Поставить в окружение Silero пакеты torch (CPU) и numpy, около 250 МБ? Ставит pip, он сам ходит в "
            "download.pytorch.org и pypi.org мимо шлюза. До 30 минут.\n[Поставить] [Отмена]\n"
            "Итог (сбой): Не вышло: пакеты torch и numpy, код 1 — ERROR: No matching distribution found for torch. "
            "Подробности в ttsetup.log.\n[Повторить]\n\n"
            "Шаг 3: " + tt.SILERO_ASK_MODEL.format(host="models.silero.ai") + "\n[Скачать] [Отмена]\n"
            "После «да»: Скачиваю модель, итог пришлю отдельным сообщением.\n"
            "Итог: Готово: модель Silero v4. Дальше: [tts] переключён на Silero.\n[Включить Silero]\n"
            "Итог (сбой): Не вышло: модель Silero v4, код 2 — сбой: HTTPError: HTTP Error 403: Forbidden. "
            "Подробности в logs/service.log.\n[Повторить]\n"
            "Журнал logs/service.log (сбой, затем повтор):\n"
            "2026-11-18 12:10:00 ttsetup silero model: старт: https://models.silero.ai/models/tts/ru/v4_ru.pt, мимо шлюза "
            "(python окружения Silero), таймаут 900 с\n"
            "2026-11-18 12:10:02 ttsetup silero model: сбой за 2 с: код 2 — сбой: HTTPError: HTTP Error 403: Forbidden; "
            "адрес https://models.silero.ai/models/tts/ru/v4_ru.pt\n"
            "2026-11-18 12:11:00 ttsetup silero model: старт: https://models.silero.ai/models/tts/ru/v4_ru.pt, мимо шлюза "
            "(python окружения Silero), таймаут 900 с\n"
            "2026-11-18 12:11:09 ttsetup silero model: скачано 38 МБ за 9 с\n\n"
            "Шаг 4: Переключить озвучку на Silero, голос Baya? В [tts] появятся строки engine, voice и silero_command, "
            "Piper останется запасным, прежний файл сохраню рядом (.bak).\n[Включить] [Отмена]\n"
            "Итог: Готово: [tts] переключён на Silero. Дальше: замер на трёх фразах.\n[Замерить]\n\n"
            "Замер: Замерить озвучку? Запущу Silero и ffmpeg на трёх коротких фразах, до 3 минут, без сети.\n[Замерить] [Отмена]\n\n"
            "Итог замера Silero (одно сообщение):\n" + tt.bench_message(sil, voice="baya") + f"\n{btn}\n\n"
            "Итог замера Silero (медленный ПК):\n" + tt.bench_message(slow, voice="aidar") + f"\n{btn}\n\n"
            "Итог замера Silero постоянным процессом (модель грузится один раз в прогреве):\n"
            + tt.bench_message(sil_srv, voice="baya") + f"\n{btn}\n"
            "Журнал logs/service.log:\n" + "\n".join(f"2026-11-18 12:20:{i:02d} ttsetup bench: {ln}" for i, ln in enumerate(
                ["скрипт Silero обновлён: постоянный процесс, модель грузится один раз", "старт, таймаут 180 с"]
                + sil_srv_log.splitlines())) + "\n"
            "logs/tts.log:\n2026-11-18 12:20:13 worker loaded sec=11.2 load_s=11.0\n"
            "2026-11-18 12:20:14 warm ok sec=11.9 worker load_s=11.0\n\n"
            "Итог замера Silero, процесс не поднялся (фразы озвучил запасной Piper):\n"
            + tt.bench_message(sil_dead, voice="baya") + f"\n{btn}\n"
            "logs/tts.log: worker fail работник не поднялся: ModuleNotFoundError: No module named 'torch'\n\n"
            "[Оставить Silero] → Оставил Silero, голос Baya. После перезапуска сервиса ответы "
            "пойдут этим голосом, Piper остаётся запасным.\n[Перезапустить сервис]  [Голос Aidar]\n\n"
            "[Вернуть Piper] → Вернуть Piper? Удалю окружение Silero с моделью (одна папка), в [tts] поставлю "
            "engine = \"piper\", прежний конфиг сохраню рядом (.bak).\n[Вернуть] [Отмена]\n"
            "После «да»: Вернул Piper: окружение Silero удалено, в [tts] engine = \"piper\". Перезапусти сервис, чтобы голос сменился: /restart.\n\n"
            "[tts] после шага 4:\n" + tt.set_tts_keys(
                '[tts]\ncommand = ["…/piper.exe", "-m", "…/irina.onnx", "--output_file", "{out}"]\nffmpeg = "…/ffmpeg.exe"\n',
                {"engine": '"silero"', "voice": '"baya"', "silero_command": tt.silero_command(
                    *(Path("D:/apogeus-home/data/modules/ttsetup/engine/silero") / p
                      for p in ("venv/Scripts/python.exe", "silero_tts.py", "model/v4_ru.pt")))}))
    OUT.mkdir(exist_ok=True)
    (OUT / "ttsetup.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def cosyvoice_preview() -> int:
    """Разведка CosyVoice 3 на тестовых данных: вердикт железа (тянет / нет GPU / мало памяти) и итог замера."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("cosy_mod", Path(__file__).resolve().parent.parent / "modules" / "installed" / "cosyvoice" / "module.py")
    cv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cv)
    btn = lambda bs: "[" + "] [".join(b[1] for b in bs) + "]"  # noqa: E731
    ok = cv.hw_verdict(cv.parse_gpus("NVIDIA GeForce RTX 3060, 12288, 10957\n"), 118.4)
    none = cv.hw_verdict([], 118.4)
    small = cv.hw_verdict(cv.parse_gpus("NVIDIA GeForce RTX 4050 Laptop GPU, 6141, 5420\n"), 104.1)
    disk = cv.hw_verdict(cv.parse_gpus("NVIDIA GeForce RTX 3060, 12288, 10957\n"), 12.3)
    cosy = [{"load_s": 26.4, "cuda": True}, {"i": 1, "first": 1.4, "total": 3.9, "audio": 3.6},
            {"i": 2, "first": 1.3, "total": 4.6, "audio": 4.4}, {"i": 3, "first": 1.5, "total": 5.2, "audio": 5.0}]
    sil = [{"load_s": 3.5}, {"i": 1, "sec": 0.6}, {"i": 2, "sec": 0.7}, {"i": 3, "sec": 0.8}]
    out = ("/cosyvoice hw → вопрос:\n" + cv.ASKS["hw"][0] + f"\n[{cv.ASKS['hw'][1]}] [Отмена]\n\n"
           "Итог (тянет):\n" + cv.hw_message(ok) + "\n" + btn(cv.hw_buttons(ok)) + "\n\n"
           "Итог (RTX 4050 Laptop 6 ГБ — меньше рекомендуемых 8 ГБ):\n" + cv.hw_message(small) + "\n" +
           btn(cv.hw_buttons(small)) + "\n\n"
           "Итог (мало места на диске):\n" + cv.hw_message(disk) + "\n" + btn(cv.hw_buttons(disk)) + "\n\n"
           "Итог (nvidia-smi не нашёлся/не ответил, причина в service.log):\n" + cv.hw_message(none) + "\n" +
           btn(cv.hw_buttons(none)) + "\n\n"
           "===== итог замера (одно сообщение) =====\n" + cv.bench_message(ok, cosy, sil) + "\n" + btn(cv.NEXT_BUTTONS) +
           "\n\n===== замер, CosyVoice не поднялся =====\n" +
           cv.bench_message(ok, [{"fatal": "ModuleNotFoundError: No module named 'cosyvoice'"}], sil) + "\n" +
           btn([("", "Повторить")] + cv.STOP_BUTTONS))
    pip_out = ("Collecting torch==2.3.1\n  Using cached torch-2.3.1-cp310-cp310-win_amd64.whl\nCollecting pyworld==0.3.4\n"
               "  Downloading pyworld-0.3.4.tar.gz (251 kB)\n  Installing build dependencies: finished with status 'done'\n"
               "Building wheels for collected packages: pyworld\n  Building wheel for pyworld (pyproject.toml) ... error\n"
               "  error: subprocess-exited-with-error\n\n  × Building wheel for pyworld (pyproject.toml) did not run successfully.\n"
               "  │ exit code: 1\n  ╰─> [6 lines of output]\n      running build_ext\n"
               "      building 'pyworld.pyworld' extension\n"
               "      error: Microsoft Visual C++ 14.0 or greater is required. Get it with \"Microsoft C++ Build Tools\"\n"
               "      File \"D:\\apogeus-home\\data\\modules\\cosyvoice\\work\\venv\\Lib\\site-packages\\setuptools\\_distutils\\"
               "_msvccompiler.py\", line 253\n      [end of output]\n\n"
               "  note: This error originates from a subprocess, and is likely not a problem with pip.\n"
               "  ERROR: Failed building wheel for pyworld\nFailed to build pyworld\n"
               "ERROR: Could not build wheels for pyworld, which is required to install pyproject.toml-based projects\n"
               "[notice] A new release of pip is available: 23.0.1 -> 24.2\n")
    retry = btn([("", "Повторить")] + cv.STOP_BUTTONS)
    out += ("\n\n===== /cosyvoice setup venv → вопрос =====\n" + cv.ASKS["venv"][0] + f"\n[{cv.ASKS['venv'][1]}] [Отмена]"
            "\n\n===== setup venv, Python 3.10 не нашёлся (одно сообщение) =====\n"
            f"Не вышло: {cv.TITLE['venv']}, {cv.NO_PY}.\n" + retry +
            "\n\n===== setup pkgs, pip упал (одно сообщение; ``` — моноширинный блок в Telegram) =====\n" +
            cv.pip_message("код 1 — error: subprocess-exited-with-error", pip_out) + "\n" + retry +
            "\n\n===== setup pkgs, пакет не определился =====\n" +
            cv.pip_message("код 1 — ...", "Traceback (most recent call last):\nKeyError: 'x'\n") + "\n" + retry)
    whisper_out = ("Collecting openai-whisper==20231117\n  Downloading openai-whisper-20231117.tar.gz (798 kB)\n"
                   "  Preparing metadata (setup.py) ... error\n  error: subprocess-exited-with-error\n\n"
                   "  × python setup.py egg_info did not run successfully.\n  │ exit code: 1\n  ╰─> [6 lines of output]\n"
                   "      Traceback (most recent call last):\n        File \"C:\\Users\\x\\AppData\\Local\\Temp\\pip-install-1\\"
                   "openai-whisper_1\\setup.py\", line 5, in <module>\n          import pkg_resources\n"
                   "      ModuleNotFoundError: No module named 'pkg_resources'\n      [end of output]\n\n"
                   "  note: This error originates from a subprocess, and is likely not a problem with pip.\n"
                   "error: metadata-generation-failed\n")
    stages = cv.pkgs_stages(cv.WHISPER, "requirements.txt")
    out += ("\n\n===== /cosyvoice setup pkgs → вопрос (как было) =====\n" + cv.ASKS["pkgs"][0] +
            f"\n[{cv.ASKS['pkgs'][1]}] [Отмена]"
            "\n\n===== после «да»: этапы pip (владелец их не видит) =====\n" +
            "\n".join(f"{s}: pip install {' '.join(map(str, a))}" for s, a, _ in stages) +
            "\n\n===== setup pkgs, упал whisper (одно сообщение) =====\n" +
            cv.pip_message("код 1 — ...", whisper_out, stages[1][2]) + "\n" + retry +
            "\n\n===== service.log при этом сбое =====\n"
            "cosyvoice pkgs: pip упал на пакете openai-whisper (whisper): код 1\n" +
            "\n".join("cosyvoice pkgs pip: " + ln for ln in cv.pip_error_head(whisper_out)))
    OUT.mkdir(exist_ok=True)
    (OUT / "cosyvoice.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def ship_preview() -> int:
    """Отчёт «готово» с кнопками выкатки и следующие сообщения (картинки нет)."""
    from apogeus.selfdev.improve import Improver
    rows = Improver.report_buttons(48, "abc12345")
    out = ("№48 «Одно подтверждение для выкатки» готово (за 6 мин).\nВыкатка в один шаг.\n\n"
           "Изменения: 4 файла. Тесты: OK. Превью нет: внешний вид не проверен глазами.\n"
           "«Выкатить в prod» сразу запускает выкатку (второго вопроса не будет). "
           "Или командами: /diff 48, /ship 48, /drop 48\n\n"
           + "\n".join("  ".join(f"[{label}]" for label, _ in row) for row in rows)
           + "\n\nПосле нажатия «Выкатить в prod»:\nВыкатываю №48.\n\n"
           "Потом одним сообщением итог выкатки (после испытательного срока).")
    OUT.mkdir(exist_ok=True)
    (OUT / "ship.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def contacts_preview() -> int:
    """Три сообщения владельцу и фиксированный ответ чужому: настоящий код Contacts на тестовых данных."""
    import tempfile
    from apogeus.channels.contacts import Contacts
    from apogeus.permissions import Permissions
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        c = Contacts(d, Permissions(d))
        c.sender = lambda cid, text: None
        new = c.intake({"chat_id": 1001, "name": "Иван", "username": "ivan_t", "text": "/start"})
        c.decide("add", "1001")
        reply = c.intake({"chat_id": 1001, "name": "Иван", "username": "ivan_t", "text": "Привет! Когда созвонимся?"})
        from apogeus.assistant import Assistant
        ask_text = "Иван | Дима будет свободен после шести."
        # What `@offer /tell` produces from a model reply: comment + exact text + two buttons
        a = Assistant.__new__(Assistant)
        a.contacts, a.permissions = c, c.permissions
        clean, confirm, _ = a._extract_tell("Напишу ему, что ты занят до шести.\n@offer /tell " + ask_text)
        ask = clean + "\n\n" + str(confirm)
        out = ("1) Человек нажал «Старт» — ему уходит фиксированный ответ:\n" + new.stranger +
               "\n\n2) Владельцу одно сообщение:\n" + new.owner[0] + "\n[кнопки: Добавить как контакт | Игнорировать]"
               "\n\n3) Ответ контакта — владельцу одним сообщением:\n" + reply.owner[0] +
               "\n\n4) @offer /tell — одно сообщение, одно нажатие:\n" + ask +
               "\n[кнопки: Отправить | Отмена]\n\nПосле «Отправить»: Отправил Иван.")
        # Prefix disabled for a trusted contact: toggle with confirmation, then preview without prefix
        c.permissions.confirm(c.set_prefix("Иван off").confirm_pid)
        c2, confirm2, _ = a._extract_tell("Напишу ему.\n@offer /tell " + ask_text)
        toggle = c.set_prefix("Иван on")
        out += ("\n\n5) Приставка выключена (/contacts prefix Иван off, после «Выключить»); превью /tell:\n" +
                c2 + "\n\n" + str(confirm2) + "\n[кнопки: Отправить | Отмена]"
                "\n\n6) Запрос на смену (подтверждение владельца):\n" + str(toggle) + "\n[кнопки: Включить | Отмена]")
    OUT.mkdir(exist_ok=True)
    (OUT / "contacts.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def failure_preview() -> int:
    """Что увидит владелец при сбое разработки/агента: вердикт первой фразой, кнопка только для повтора."""
    import queue
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    cases = [
        ("Нужен повтор. Тесты упали на таймауте, задача актуальна.\n@retry", "тесты не прошли"),
        ("Устарело, закрой: то же уже выкачено в v0.8.50.", "агент ничего не закоммитил"),
        ("Упёрлось в права: агент не смог запустить git. Разреши git в dev.allowed_tools.", "агент сообщил об ошибке"),
    ]
    out = ""
    with tempfile.TemporaryDirectory() as tmp:
        for i, (model, why) in enumerate(cases, 1):
            a = App(Path(quiet_home(Path(tmp) / f"h{i}")), provider=EchoProvider(model), send=lambda t: None)
            a.assistant.render = False
            a.assistant.handle("/propose Икс: игрек")
            a.proposals.update(1, status="failed", started=i)
            a.improver.report_failure(1, why, "")
            a.improver.report_failure(1, why, "")  # Same failure — no duplicate message
            r = a.assistant.finish_triage(*a.outbox.get(timeout=10).triage)
            btn = " | ".join(b[0] for row in r.buttons for b in row)
            out += f"{i}) {why}:\n{r.text}" + (f"\n[кнопки: {btn}]" if btn else "") + \
                   f"\n(сообщений в очереди после дубля: {a.outbox.qsize()})\n\n"
    OUT.mkdir(exist_ok=True)
    (OUT / "failure.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def reply_preview() -> int:
    """Реплай владельца на тестовых сообщениях: блок цитаты, который модель получает после реплики,
    и пометка в ленте разговора. Владелец в чате нового не видит — картинки нет."""
    from apogeus.channels.telegram import reply_context, reply_short
    cases = [
        ("напомни потыкать", {"reply_to_message": {"from": {"id": 9, "is_bot": True}, "date": 1763740800,
                                                    "text": "Завтра в 18:00 вебинар по ANT токену"}}),
        ("что думаешь?", {"reply_to_message": {"from": {"id": 1}, "text": "Скидка 30% на абонемент до пятницы",
                                               "forward_origin": {"type": "channel", "chat": {"title": "Спортзал"}}}}),
        ("это в архив", {"reply_to_message": {"from": {"id": 9, "is_bot": True},
                                              "document": {"file_id": "d", "file_name": "report.md"}}}),
        ("вот это сохрани", {"reply_to_message": {"from": {"id": 9, "is_bot": True}, "photo": [{"file_id": "p"}]},
                             "quote": {"text": "солнечно"}}),
    ]
    for text, msg in cases:
        ctx = reply_context(msg, 1)
        print("Новое сообщение владельца:\n" + text + "\n\n" + ctx)
        print("лента: " + text + " " + reply_short(ctx))
        print("-" * 60)
    return 0


def pause_preview() -> int:
    """Что увидит владелец: /stop, обычный текст в паузе (один раз), /start. Только текст и кнопки."""
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False

        def show(r):
            btn = " | ".join(b[0] for row in r.buttons for b in row)
            return (r.text or "(тишина)") + (f"\n[кнопки: {btn}]" if btn else "")
        r = a.assistant.handle_full("/stop")
        out = "1) /stop:\n" + show(r)
        out += "\n\n2) Обычный текст в паузе (первый раз):\n" + show(a.assistant.handle_full("как дела?"))
        out += "\n\n3) Он же второй раз:\n" + show(a.assistant.handle_full("эй"))
        out += "\n\n4) Кнопка «Запустить»:\n" + show(a.assistant.handle_callback(r.buttons[0][0][1])[0])
    OUT.mkdir(exist_ok=True)
    (OUT / "pause.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def nanobrain_preview() -> int:
    """Мост с Nano Brain: владелец видит обычный ответ, мысль и события уходят тихо в файлы. Только текст."""
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    raw = ("Понял, в субботу напомню про масло для колеса.\n"
           "@thought observation | Обслуживание колеса он откладывает до поездки | моноколесо, ритм | 0.6")
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider(raw), send=lambda t: None)
        a.assistant.render = False
        r = a.assistant.handle_full("напомни в субботу про масло")
        b = a.assistant.nanobrain
        out = ("1) Ответ в Telegram:\n" + (r.text or "(тишина)")
               + "\n\n2) data/nanobrain/thoughts.jsonl:\n" + b.thoughts_path.read_text(encoding="utf-8")
               + "\n3) data/nanobrain/initiative.events.jsonl:\n" + b.events_path.read_text(encoding="utf-8"))
    OUT.mkdir(exist_ok=True)
    (OUT / "nanobrain.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def nanobrain_export_preview() -> int:
    """/nanobrain: одно сообщение — документ nanobrain-bridge.md с подписью. Только текст (картинки нет)."""
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    raw = ("Понял, в субботу напомню про масло для колеса.\n"
           "@thought observation | Обслуживание колеса он откладывает до поездки | моноколесо, ритм | 0.6\n"
           "@thought open_question | Ключ sk-AbCdEfGhIjKlMnOpQrSt1234 стоит ли хранить в заметках | ключи | 0.3")
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider(raw), send=lambda t: None)
        a.assistant.render = False
        a.assistant.handle_full("напомни в субботу про масло")
        b = a.assistant.nanobrain
        sid = b.reflection_started("initiative")
        b.reflection_finished(sid, spoke=True, fallback=False, sent_text="Как колесо после дождя?")
        # Second reflection on a Nano Brain seed: message_sent gets seed_id, @seed line is hidden from owner
        b.dir.mkdir(parents=True, exist_ok=True)
        b.seeds_path.write_text('{"seed_id":"seed-wheel-01","content":"Спросить, как прошла поездка",'
                                '"thought_ids":["t-1"]}\n', encoding="utf-8")
        b.take_seeds()
        b.seeds_for_reflect()
        sid = b.reflection_started("initiative")
        text, seed_id = b.take_seed_mark("Как прошла поездка в субботу?\n@seed 1")
        b.reflection_finished(sid, spoke=True, fallback=False, sent_text=text, seed_id=seed_id)
        r = a.assistant.handle_full("/nanobrain")
        f = r.files[0]
        out = (f"Сообщений: 1 (документ с подписью: {getattr(r, 'file_caption', False)}), кнопок: {len(r.buttons or [])}\n"
               f"Подпись: {r.text}\nФайл: {f.name}, {len(f.data)} байт\n\n--- содержимое файла ---\n"
               + f.data.decode("utf-8"))
    OUT.mkdir(exist_ok=True)
    (OUT / "nanobrain-export.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def restart_preview() -> int:
    """Что увидит владелец: /restart → вопрос с кнопкой, «да» → выход цикла, новый процесс → «Сервис поднят».
    Плюс отказы: нет сторожа, идёт проверка выкатки. Только текст и кнопки."""
    import json
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home

    class Tg:
        def __init__(self):
            self.sent = []

        def send(self, text, buttons=None):
            self.sent.append(text)

    def show(r):
        btn = " | ".join(b[0] for row in r.buttons for b in row)
        return (r.text or "(тишина, только всплывашка)") + (f"\n[кнопки: {btn}]" if btn else "")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(quiet_home(tmp))
        a = App(home, provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False
        out = "0) Без сторожа (чат, тесты):\n" + show(a.assistant.handle_full("/restart"))
        (home / "deploy.json").write_text(json.dumps({"current": "v0.8.83", "previous": "v0.8.82",
                                                      "pending": {"tag": "v0.8.83", "since": 0}}), encoding="utf-8")
        out += "\n\n1) Во время проверки выкатки:\n" + show(a.assistant.handle_full("/restart"))
        (home / "deploy.json").write_text(json.dumps({"current": "v0.8.83", "previous": "v0.8.82", "pending": None}),
                                          encoding="utf-8")
        a.proposals.add("Голос", "…", "assistant")
        a.proposals.update(1, status="building")
        r = a.assistant.handle_full("/restart")
        out += "\n\n2) /restart (идёт разработка):\n" + show(r)
        back, toast = a.assistant.handle_callback(r.buttons[0][0][1])
        out += f"\n\n3) Кнопка «Перезапустить» (всплывашка «{toast}»):\n" + show(back)
        b = App(home, provider=EchoProvider("Понял."), send=lambda t: None)  # New process restarted by supervisor
        tg = Tg()
        b.announce_restart(tg)
        b.announce_restart(tg)  # Second startup without a restart button stays silent
        out += "\n\n4) Новый процесс поднялся (одно сообщение):\n" + "\n---\n".join(tg.sent)
        log = (home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        out += "\n\nlogs/service.log:\n" + log
    OUT.mkdir(exist_ok=True)
    (OUT / "restart.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def fcopy_preview() -> int:
    """Что увидит владелец: /fcopy → одно сообщение «откуда → куда» + «Копировать»/«Отмена», после кнопки —
    одна строка итога; занятый файл → кнопка «Перезаписать»; строки service.log. Только текст и кнопки."""
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home

    def show(r):
        btn = " | ".join(b[0] for row in r.buttons for b in row)
        return (r.text or "(тишина)") + (f"\n[кнопки: {btn}]" if btn else "")
    with tempfile.TemporaryDirectory() as tmp:
        home, share = Path(quiet_home(Path(tmp) / "home")), Path(tmp) / "share"
        (share / "Brain").mkdir(parents=True)
        for n, t in (("seeds.jsonl", "{}\n"), ("темы.md", "# темы\n"), ("token.txt", "x")):
            (share / "Brain" / n).write_text(t, encoding="utf-8")
        a = App(home, provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False
        r = a.assistant.handle_full(f"/folder add work {share}")
        a.assistant.handle_callback(r.buttons[0][0][1])
        r = a.assistant.handle_full("/fcopy work:Brain -> nanobrain/inbox")
        out = "1) /fcopy work:Brain -> nanobrain/inbox:\n" + show(r)
        back, toast = a.assistant.handle_callback(r.buttons[0][0][1])
        out += f"\n\n2) Кнопка «Копировать» (всплывашка «{toast}»):\n" + show(back)
        r = a.assistant.handle_full("/fcopy work:Brain/темы.md -> nanobrain/inbox/Brain")
        out += "\n\n3) Файл уже есть:\n" + show(r)
        back, _ = a.assistant.handle_callback(r.buttons[0][0][1])
        out += "\n\n4) Кнопка «Перезаписать»:\n" + show(back)
        out += "\n\n5) Запись вне разрешённых папок:\n" + show(a.assistant.handle_full("/fcopy work:Brain -> ../Windows"))
        log = (home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        out += "\n\nlogs/service.log:\n" + "\n".join(l for l in log.splitlines() if "folders copy" in l)
    OUT.mkdir(exist_ok=True)
    (OUT / "fcopy.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def confirm_preview() -> int:
    """Что увидит владелец: запрос подтверждения среднего и высокого риска, после «Всегда», после отмены."""
    import tempfile
    from apogeus.app import App
    from apogeus.permissions import Action, Level, Risk
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False
        perm = a.assistant.permissions

        def show(text, buttons):
            btn = " | ".join(b[0] for row in buttons for b in row)
            return text + (f"\n[кнопки: {btn}]" if btn else "")

        def ask(risk, desc):
            return perm.submit(Action("demo.x", Level.ASK, desc, lambda: "Готово.", risk=risk, terse=True))
        m = ask(Risk.MEDIUM, "сохранить плейлист «Вечер»")
        out = "1) Средний риск:\n" + show(m.text.split("\n/yes")[0], a.assistant.confirm_buttons(m.pending_id))
        h = ask(Risk.HIGH, "отправить Ивану: «буду через 20 минут»")
        out += "\n\n2) Высокий риск (без «Всегда»):\n" + show(h.text.split("\n/yes")[0],
                                                              a.assistant.confirm_buttons(h.pending_id, "Отправить"))
        r, _ = a.assistant.handle_callback(f"perm:alw:{m.pending_id}")
        out += "\n\n3) Нажали «Всегда»:\n" + r.text
        out += "\n\n4) Это же действие снова (спрашивать не нужно):\n" + ask(Risk.MEDIUM, "сохранить плейлист «Вечер»").text
        r, _ = a.assistant.handle_callback(f"perm:no:{h.pending_id}")
        out += "\n\n5) Нажали «Отмена»:\n" + r.text
    OUT.mkdir(exist_ok=True)
    (OUT / "confirm.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def reminders_preview() -> int:
    """Что увидит владелец: подтверждения /remind, срабатывание с кнопкой, предупреждение о поясе. Текст и кнопки."""
    import tempfile
    sys.stdout.reconfigure(encoding="utf-8")  # Windows console is not UTF-8 and output contains emoji
    sys.path.insert(0, str(ROOT))
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    from tests.test_improve import quiet_home
    m = load_module("reminders")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(quiet_home(tmp))
        shutil.copytree(preview_module_dir("reminders"), home / "plugins" / "reminders",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        a = App(home, provider=EchoProvider("Понял."), send=lambda t: None)
        cmds = a.registry.commands
        sent, notes = [], []
        a.registry.report = lambda text, name, svg, buttons: sent.append((text, buttons))
        a.registry.notify = lambda text, urgent=False: notes.append(text)
        out = "1) Создание:\n" + cmds["remind"].handler("завтра 18:00 Отправить Тёме трекер привычек")
        out += "\n\n2) Повторяющееся:\n" + cmds["remind"].handler("по будням 9:00 Зарядка")
        out += "\n\n3) /reminders:\n" + cmds["reminders"].handler("")
        out += "\n\n4) Время уже прошло:\n" + cmds["remind"].handler("сегодня 00:00 что-то")
        st = m.load_state(a.cfg.data_dir / "modules" / "reminders" / "reminders.json")
        now = dt.datetime.now(m.owner_tz())
        st["items"][0]["date"], st["items"][0]["time"] = now.date().isoformat(), "00:00"
        m.save_state(a.cfg.data_dir / "modules" / "reminders" / "reminders.json", st)
        [j for j in a.registry.jobs if j.module_id == "reminders"][0].fn()
        for text, buttons in sent:
            out += f"\n\n5) Срабатывание:\n{text}\n[кнопки: {' | '.join(b[1] for b in buttons)}]"
        out += "\n\n6) Кнопка «Отложить»:\n" + cmds["remind"].handler(sent[0][1][0][0].split(" ", 1)[1]) if sent else ""
        off = dt.datetime.now().astimezone().utcoffset() + dt.timedelta(hours=1)  # Owner timezone is one hour ahead of host
        out += "\n\n7) Пояс ПК отличается (при старте):\n" + m.tz_check(now.astimezone(dt.timezone(off)))
    OUT.mkdir(exist_ok=True)
    (OUT / "reminders.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def subs_preview() -> int:
    """Что увидит владелец: /subs, сообщения о событиях (одна строка или короткая пачка, без кнопок), сторож напоминаний."""
    import tempfile
    sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(ROOT))
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    from tests.test_improve import quiet_home
    rem = load_module("reminders")
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider("Понял."), send=lambda t: None)
        cmds = a.registry.commands
        notes = []
        a.registry.notify = lambda text, urgent=False: notes.append(text)
        out = "1) /subs:\n" + cmds["subs"].handler("")
        out += "\n\n2) Включение:\n" + cmds["subs"].handler("on agent_done")
        out += "\n" + cmds["subs"].handler("on folder_changed work")
        out += "\n" + cmds["subs"].handler("on ride_window")
        a.registry.emit("agent_done", "Агент закончил: разбор репозитория готов", "a1")
        a.registry.emit("folder_changed", "В папке «work» изменились файлы", "w1")
        a.registry.emit("folder_changed", "В папке «music» изменились файлы", "m1")  # Does not match filter word — stay silent
        a.registry.dispatch_events()
        a.registry.emit("ride_window", "Окно для моноколеса: завтра 14–16, ~8°", "2026-11-12:14-16")
        a.registry.dispatch_events()
        for i, t in enumerate(notes, 1):
            out += f"\n\n3.{i}) Сообщение (кнопок нет):\n{t}"
        tz = rem.owner_tz()
        now = dt.datetime(2026, 11, 11, 18, 10, tzinfo=tz)
        w = {"pending": {"7:x": {"id": 7, "title": "Отправить Тёме трекер", "due": "18:00", "at": "2026-11-11T18:00:05+03:00"}},
             "alerted": [], "sent": []}
        for i, t in enumerate(rem.guard_check(w, {"items": []}, now, 60), 1):
            out += f"\n\n4.{i}) Сторож напоминаний (кнопок нет):\n[Напоминания] {t}"
        st = {"items": [{"id": 3, "date": "2026-11-11", "time": "18:00", "title": "Зарядка", "repeat": None}]}
        for i, t in enumerate(rem.guard_check({"pending": {}, "alerted": [], "sent": []}, st, now, 900), 1):
            out += f"\n\n5.{i}) Сторож: проход не выполнялся:\n[Напоминания] {t}"
    OUT.mkdir(exist_ok=True)
    (OUT / "subs.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def pull_preview() -> int:
    """Что увидит владелец: /pull с исключениями (итог до копирования), отказ по лимиту, «Поднять лимит». Текст и кнопки."""
    import json
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        share = root / "share" / "Game"
        for rel, kb in (("project.godot", 4), ("scripts/player.gd", 300), (".godot/imported/a.bin", 9000),
                        ("android/build/app.apk", 40000), ("android/src/Main.kt", 20),
                        ("assets/graphics/hero.png", 700), ("assets/music/theme.ogg", 520),
                        ("assets/sound/hit.wav", 210), ("assets/data/levels.json", 12)):
            p = share / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * (kb * 1024))
        home = Path(quiet_home(root / "home"))
        cfg = home / "data" / "modules" / "folders"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.json").write_text(json.dumps({"copy_max_mb": 1}), encoding="utf-8")  # 1 MB limit instead of 500 MB
        a = App(home, provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False
        a.assistant.handle(f"/yes {a.assistant.handle('/folder add work ' + str(root / 'share')).split('[')[1].split(']')[0]}")

        def show(r):
            btn = " | ".join(b[0] for row in r.buttons for b in row)
            return r.text + (f"\n[кнопки: {btn}]" if btn else "")
        out = "1) /pull work:Game --light (лимит 1 МБ, после исключений влезает):\n" + show(a.assistant.handle_full("/pull work:Game --light"))
        out += "\n\n2) /pull work:Game (ассеты не исключены → выше лимита):\n" + show(a.assistant.handle_full("/pull work:Game"))
    OUT.mkdir(exist_ok=True)
    (OUT / "pull.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def guests_preview() -> int:
    """Что увидит владелец: карточка назначения, «Гость назначен.», запрос гостя на /tell, сводка замечаний."""
    import tempfile
    from apogeus.app import App
    from apogeus.llm.providers import EchoProvider
    sys.path.insert(0, str(ROOT))
    from tests.test_improve import quiet_home
    with tempfile.TemporaryDirectory() as tmp:
        a = App(Path(quiet_home(tmp)), provider=EchoProvider("Понял."), send=lambda t: None)
        a.assistant.render = False
        a.contacts.sender = lambda cid, text: None
        for cid, name in ((222, "Иван"), (333, "Мария")):
            a.contacts.intake({"chat_id": cid, "name": name, "username": "", "text": "/start"})
            a.assistant.handle_callback(f"ct:add:{cid}")

        def show(r):
            return r.text + "\n[кнопки: " + " | ".join(b[0] for b in r.buttons[0]) + "]"
        card = a.assistant.handle_full("/guest add Иван tell")
        out = "1) Назначение — одна карточка:\n" + show(card)
        done = a.assistant.handle_callback(card.buttons[0][0][1])[0]
        out += "\n\n2) После «Назначить»:\n" + done.text

        class Tg:
            to, owner = [], []
            def send_to(self, c, t): self.to.append(t)
            def send(self, t, b=None): self.owner.append((t, b))
        tg = Tg()
        a.on_stranger(tg, {"chat_id": 222, "name": "Иван", "username": "", "text": "/tell Мария | Иван будет в семь"})
        text, buttons = tg.owner[-1]
        out += ("\n\n3) Гость просит написать контакту (гостю уходит: «" + tg.to[-1] + "»); владельцу:\n" + text +
                "\n[кнопки: " + " | ".join(b[0] for b in buttons[0]) + "]")
        a.on_stranger(tg, {"chat_id": 222, "name": "Иван", "username": "",
                           "text": "/remark ответы слишком длинные, а напоминание пришло дважды"})
        a.on_stranger(tg, {"chat_id": 222, "name": "Иван", "username": "", "text": "/remark не понял, что значит «приставка»"})
        out += "\n\n4) /guest remarks — сводка одним сообщением:\n" + a.assistant.handle_full("/guest remarks").text
    OUT.mkdir(exist_ok=True)
    (OUT / "guests.txt").write_text(out, encoding="utf-8")
    print(out)
    return 0


def sample_pdf_html() -> str:
    """Тестовая памятка из 3 страниц A4 по apogeus-visual: тёмный фон, крупно, главное сверху. Данные условные."""
    css = ("body{font-family:'Segoe UI Variable Display','Segoe UI',Arial,sans-serif;color:#F1F5F9}"
           ".page{height:297mm;box-sizing:border-box;padding:18mm 16mm;background:linear-gradient(160deg,#0B1220,#18233A)}"
           "h1{font-size:44pt;margin:0 0 6mm;font-weight:700}h2{font-size:24pt;margin:0 0 5mm;font-weight:600}"
           ".lead{font-size:20pt;color:#34D399;margin:0 0 10mm}.tile{background:rgba(255,255,255,.07);border-radius:8mm;"
           "padding:7mm;margin-bottom:6mm}.tile b{font-size:18pt;color:#FBBF24}.tile p{font-size:15pt;margin:2mm 0 0;color:#F1F5F9}"
           ".dim{color:#94A3B8;font-size:14pt}")
    tiles = "".join(f'<div class="tile"><b>{t}</b><p>{d}</p></div>' for t, d in [
        ("Сначала главное", "Одна мысль страницы — словами, крупно, сверху."),
        ("Потом плитки", "Без обводок, мягкий фон, акцент по смыслу."),
        ("Детали в конец", "Только то, что влияет на решение."),
        ("Цвет несёт смысл", "Жёлтый — тепло, зелёный — можно, красный — нельзя."),
        ("Читается с телефона", "Мельче 14 pt в печатной вёрстке не опускаемся.")])
    pages = [
        f'<div class="page"><h1>Памятка</h1><p class="lead">Тестовый документ из трёх страниц</p>{tiles}</div>',
        f'<div class="page"><h2>Страница 2</h2><p class="lead">Плитки не рвутся на границе</p>{tiles}'
        '<p class="dim">Фон и цвета сохраняются при печати.</p></div>',
        '<div class="page"><h2>Страница 3</h2><p class="lead">Последняя страница без пустого хвоста</p>'
        '<p class="dim">Данные условные, не настоящий текст памятки.</p></div>']
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Тестовая памятка</title>'
            f'<style>{css}</style></head><body>{"".join(pages)}</body></html>')


def pdf_preview(html: str, name: str = "pdf") -> int:
    """Первая страница → .preview/<имя>.png, плюс сборка всего PDF и проверка границ страниц."""
    from apogeus.media import attachments as att
    OUT.mkdir(exist_ok=True)
    png = att.render_first_page(html)
    (OUT / f"{name}.png").write_bytes(png)
    pdf = att.render_pdf(html)
    problems = att.pdf_layout_problems(html, pdf)
    print(f"PREVIEW {OUT / (name + '.png')} {att.A4_PX[0]}x{att.A4_PX[1]}")
    print(f"PDF: {att.pdf_title(html)}, {att.pdf_pages(pdf)} стр., {len(pdf) // 1024} КБ; "
          f"вёрстка: {'; '.join(problems) if problems else 'границы страниц в порядке'}")
    return 1 if problems else 0


def agentreport_preview() -> int:
    """Длинный итог агента: подпись в чате + MD-файл (только текст)."""
    from apogeus.media import attachments as att
    text = ("# Разбор репозитория\nЗавершён: 24 находки, 3 важные — дубли в обработке файлов, "
            "молчащий except в sync и жёсткий путь к дому владельца.\n\n## Важное\n" + "\n".join(
        f"- **Находка {i}**: повтор логики в модуле `m{i}`, стоит свести к одной функции." for i in range(1, 15))
        + "\n\n## Таблица\n| Модуль | Проблема | Метка |\n|---|---|---|\n"
        + "\n".join(f"| m{i} | дубль функции разбора | проверено |" for i in range(1, 6))
        + "\n\n## Остальное\n" + "\n".join(f"{i}. Мелкая находка номер {i}." for i in range(1, 12)))
    summary, f = att.long_report(text)
    print(f"В ЧАТЕ ({len(summary)} симв., одним сообщением с файлом):\n{summary}\n")
    OUT.mkdir(exist_ok=True)
    html = f.data.decode("utf-8")
    (OUT / "agentreport.html").write_text(html, encoding="utf-8")
    png = att._run_browser(["--screenshot={out}"], html, "a.png", None, 40, size=(500, 1100))  # Headless browser will not open a narrower viewport
    (OUT / "agentreport.png").write_bytes(png)
    print(f"ФАЙЛ {f.name}, {len(f.data) // 1024 + 1} КБ\nPREVIEW {OUT / 'agentreport.png'} 500x1100")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    target = argv[0]
    if target == "pdf":  # First page preview + build verification
        return pdf_preview(sample_pdf_html())
    if target.lower().endswith(".html"):
        return pdf_preview(Path(target).read_text(encoding="utf-8"), Path(target).stem)
    if target == "initiative":  # Text and CSV output only, no image
        return initiative_preview()
    if target == "voice":  # Text only
        from apogeus.media.voice import FAIL_TEXT, with_transcript
        print("УСПЕХ (одно сообщение):\n" + with_transcript(
            "напомни завтра в шесть вечера позвонить маме", "Поставил на завтра, 18:00: позвонить маме."))
        print("\nСБОЙ (одно сообщение):\n" + FAIL_TEXT)
        from apogeus.media.voice import Timing
        t = Timing(6)  # Sample timings: one tool round
        for s, v in (("скачивание", 0.4), ("распознавание", 2.1), ("модель", 17.3), ("отправка", 0.3)):
            t.add(s, v)
        t.build_s, t.calls, t.tool_rounds, t.tools_s, t.tool_chars = 0.2, [9.8, 7.1], 1, 0.2, 1840
        t.prompt = {"система": 21400, "память": 5200, "модули": 1900, "инструменты": 1300, "лента": 9600,
                    "сообщение": 140}
        print("\nЛОГ logs/service.log (в чат не уходит):\n" + t.line())
        return 0
    if target == "tts":  # Text only: what gets spoken and what goes in captions (actual audio runs on owner's PC)
        from apogeus.media.tts import clean_for_speech, speakable, split_sentences
        ok = "Поставил на завтра, **18:00**: позвонить маме. Напомню за час."
        print("ГОЛОСОВОЕ (одно сообщение, без кнопок и имён файлов)\nподпись:\n" + ok)
        print("\nчитается вслух:\n" + clean_for_speech(ok))
        print("\nкуски синтеза:", split_sentences(clean_for_speech(ok), 40))
        for why, t in (("код", "Вот так:\n```\nx = 1\n```"), ("список", "Варианты:\n- первый\n- второй"),
                       ("длинный", "Слово. " * 120)):
            print(f"\nответ с признаком «{why}» озвучен не будет: {not speakable(t)}, уйдёт обычный текст / файл как раньше")
        return 0
    if target == "media":  # Text only: what the model receives and what the owner sees
        from apogeus.media.voice import visual_note, with_transcript
        print("СТИКЕР → модели (+ сам стикер картинкой):\n" + visual_note("стикер", True, "😂", sound=False))
        print("\nВИДЕО → модели (+ кадр-миниатюра):\n" + visual_note("видео", True, caption="глянь"))
        print("\nКРУЖОК, звук не распознался → модели (+ кадр):\n" + visual_note("видеокружок", True, heard_failed=True))
        print("\nОТВЕТ ВЛАДЕЛЬЦУ НА КРУЖОК (одно сообщение):\n" + with_transcript(
            "я уже выехал, буду через двадцать минут",
            "На кадре ты в машине. Передать, что будешь через 20 минут?"))
        return 0
    if target == "voicefiles":  # Text only: nothing new in owner chat; shows what the model sees
        import tempfile
        from types import SimpleNamespace
        from apogeus.media.sentfiles import SentFiles
        with tempfile.TemporaryDirectory() as t:
            sf = SentFiles(Path(t))
            sf.save([SimpleNamespace(kind="document", name="план.md", data=b"x" * 120)], now=1_800_000_000)
            sf.save_voice("голосовое-20270115-093000.ogg", b"O" * 41230, 12, now=1_800_000_100)
            sf.save_voice("речь.mp3", b"M" * 88000, 31, now=1_800_000_200)
            print("ЧАТ ВЛАДЕЛЬЦА: без изменений — ответ на голосовое как раньше, новых сообщений и кнопок нет.\n")
            print("sent_files → модели:\n" + sf.list_text())
            print("\nsent_read голосовое → модели:\n" + sf.read_text("голосовое"))
        return 0
    if target == "newagent":  # Text and buttons only
        return newagent_preview()
    if target == "memaudit":  # Text and buttons only
        return memaudit_preview()
    if target == "textgrade":  # Text only
        return textgrade_preview()
    if target == "ttsetup":  # Text and buttons only
        return ttsetup_preview()
    if target == "cosyvoice":  # Text and buttons only
        return cosyvoice_preview()
    if target == "contacts":  # Text and buttons only
        return contacts_preview()
    if target == "failure":  # Text and buttons only
        return failure_preview()
    if target == "pause":  # Text and buttons only
        return pause_preview()
    if target == "reply":  # Nothing new in chat: shows what the model sees on reply
        return reply_preview()
    if target == "restart":  # Text and buttons only
        return restart_preview()
    if target == "fcopy":  # Text and buttons only
        return fcopy_preview()
    if target == "nanobrain-export":  # Text only: document with caption
        return nanobrain_export_preview()
    if target == "nanobrain":  # Text only: nothing new in Telegram
        return nanobrain_preview()
    if target == "confirm":  # Text and buttons only
        return confirm_preview()
    if target == "reminders":  # Text and buttons only
        return reminders_preview()
    if target == "subs":  # Text only
        return subs_preview()
    if target == "pull":  # Text and buttons only
        return pull_preview()
    if target == "guests":  # Text and buttons only
        return guests_preview()
    if target == "skill":  # Text and buttons only
        return skill_preview()
    if target == "ship":  # Text and buttons
        return ship_preview()
    if target == "agentreport":  # Text and file only
        return agentreport_preview()
    if target == "weather":
        name, svg = "weather", weather_svg().encode("utf-8")
    elif target == "posters":
        name, svg = "posters", posters_svg().encode("utf-8")
    elif target == "experiment":
        name, svg = "experiment", experiment_svg().encode("utf-8")
    elif target in ("calendar", "calendar-over"):
        name, svg = target.replace("-", "_"), calendar_svg("over" if target.endswith("over") else "ok").encode("utf-8")
        print(load_module("calendar").caption(calendar_snapshot("over" if target.endswith("over") else "ok")))
    elif target in ("value", "value-minus"):
        name, svg = target.replace("-", "_"), value_svg("minus" if target.endswith("minus") else "plus").encode("utf-8")
    else:
        p = Path(target)
        name, svg = p.stem, p.read_bytes()
    OUT.mkdir(exist_ok=True)
    (OUT / f"{name}.svg").write_bytes(svg)
    w, h = svg_size(svg)
    png = render_svg(svg, w, height=h)
    (OUT / f"{name}.png").write_bytes(png)
    print(f"PREVIEW {OUT / (name + '.png')} {w}x{h}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
