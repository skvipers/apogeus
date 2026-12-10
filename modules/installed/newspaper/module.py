"""Модуль «Газета»: сборка новостей в газетную полосу («Apogeus Times» или своё название).

Ассистент собирает выпуск директивой `@newspaper Заголовок | Текст | Источник/URL | URL фото`
(до 6 материалов за выпуск; первый становится главной новостью).
Настройки в data/modules/newspaper/config.json:
  title            — название газеты (по умолчанию "Apogeus Times")
  subtitle         — подзаголовок выпуска
  grayscale_photos — ч/б фильтр для фотографий (true по умолчанию, можно выключить)
  max_articles     — максимум статей на полосе (по умолчанию 6)
"""
from __future__ import annotations

import datetime as dt
import json
import re
import textwrap
from pathlib import Path
from xml.sax.saxutils import escape

DEFAULT_SUBTITLE_KEY = "personal_digest"

DEFAULTS = {
    "title": "Apogeus Times",
    "subtitle": "Личный выпуск новостей",
    "grayscale_photos": True,
    "max_articles": 6,
}

DEMO_ARTICLES = (
    {
        "template_id": "demo_intro",
        "headline": "Apogeus научился верстать личную газету",
        "summary": (
            "Свежие новости и подборки теперь складываются в классическую полосу "
            "с заголовочной шапкой, колонками и чёрно-белым фильтром для фотографий."
        ),
        "source": "Редакция",
        "source_key": "editorial",
        "url": "",
        "image_url": "",
    },
    {
        "template_id": "demo_settings",
        "headline": "Название газеты и фильтр настраиваются",
        "summary": (
            "В Настройках → Модули → Газета или через /newspaper title и /newspaper bw "
            "можно сменить шапку и переключить ч/б режим."
        ),
        "source": "Справка",
        "source_key": "guide",
        "url": "",
        "image_url": "",
    },
    {
        "template_id": "demo_howto",
        "headline": "Как собрать настоящий выпуск",
        "summary": (
            "Просто попроси в чате: «Собери газету по главным новостям дня» — "
            "ассистент сам подготовит материалы и оформит номер."
        ),
        "source": "Совет",
        "source_key": "tip",
        "url": "",
        "image_url": "",
    },
)

WEEKDAYS_RU = [
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье",
]
MONTHS_RU = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
WEEKDAYS_EN = [
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
]
MONTHS_EN = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
DEMO_ARTICLES_EN = {
    "demo_intro": {
        "headline": "Apogeus can now lay out a personal newspaper",
        "summary": (
            "Fresh news and digests are now arranged into a classic broadsheet "
            "with a masthead, columns, and a black-and-white photo filter."
        ),
        "source": "Editorial",
    },
    "demo_settings": {
        "headline": "Newspaper title and filter are customizable",
        "summary": (
            "In Settings → Modules → Newspaper, or via /newspaper title and /newspaper bw, "
            "you can change the masthead and toggle B&W mode."
        ),
        "source": "Guide",
    },
    "demo_howto": {
        "headline": "How to build a real issue",
        "summary": (
            'Just ask in chat: “Put together a newspaper with today\'s top news” — '
            "the assistant will gather stories and typeset the edition."
        ),
        "source": "Tip",
    },
}
URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)


def format_ru_date(today: dt.date | None = None) -> str:
    d = today or dt.date.today()
    return f"{WEEKDAYS_RU[d.weekday()]}, {d.day} {MONTHS_RU[d.month]} {d.year}"


def format_date(today: dt.date | None = None, lang: str = "ru") -> str:
    d = today or dt.date.today()
    if lang == "en":
        return f"{WEEKDAYS_EN[d.weekday()]}, {MONTHS_EN[d.month]} {d.day}, {d.year}"
    return format_ru_date(d)


def _issue_date_label(issue: dict, lang: str = "ru") -> str:
    iso = issue.get("date_iso")
    if isinstance(iso, str) and iso.strip():
        try:
            d = dt.date.fromisoformat(iso.strip()[:10])
            return format_date(d, lang=lang)
        except ValueError:
            pass
    raw = str(issue.get("date_label") or "").strip()
    if raw:
        return raw
    return format_date(lang=lang)


def _issue_subtitle(issue: dict, lang: str = "ru") -> str:
    key = str(issue.get("subtitle_key") or "").strip()
    raw = str(issue.get("subtitle") or "").strip()
    if key == DEFAULT_SUBTITLE_KEY or raw == DEFAULTS["subtitle"] or not raw:
        return "Personal news digest" if lang == "en" else DEFAULTS["subtitle"]
    return raw


def _localize_article_for_render(art: dict, lang: str = "ru") -> dict:
    if lang != "en":
        return art
    tid = str(art.get("template_id") or "").strip()
    en = DEMO_ARTICLES_EN.get(tid)
    if en is None:
        h = str(art.get("headline") or "").strip()
        s = str(art.get("summary") or "").strip()
        for demo in DEMO_ARTICLES:
            if h == demo["headline"] and s == demo["summary"]:
                en = DEMO_ARTICLES_EN.get(demo["template_id"])
                break
    if en is None:
        return art
    return {
        **art,
        "headline": en["headline"],
        "summary": en["summary"],
        "source": en["source"],
    }


def _load_json(path: Path, default):
    if not path.is_file():
        return json.loads(json.dumps(default))
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if type(data) is type(default) else json.loads(json.dumps(default))
    except (OSError, ValueError):
        return json.loads(json.dumps(default))


def _save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_config(path: Path) -> dict:
    raw = _load_json(path, {})
    cfg = dict(DEFAULTS)
    if isinstance(raw.get("title"), str) and raw["title"].strip():
        cfg["title"] = raw["title"].strip()[:64]
    if isinstance(raw.get("subtitle"), str):
        cfg["subtitle"] = raw["subtitle"].strip()[:96]
    if isinstance(raw.get("grayscale_photos"), bool):
        cfg["grayscale_photos"] = raw["grayscale_photos"]
    if isinstance(raw.get("max_articles"), int) and 1 <= raw["max_articles"] <= 10:
        cfg["max_articles"] = raw["max_articles"]
    return cfg


def parse_article_line(raw: str) -> dict | None:
    """Разбор строки `Заголовок | Текст | Источник или URL | URL фото`."""
    parts = [p.strip() for p in raw.split("|")]
    if not parts or not parts[0]:
        return None
    headline = parts[0][:140]
    summary = parts[1][:600] if len(parts) > 1 else ""
    source = ""
    url = ""
    image_url = ""
    for extra in parts[2:]:
        if not extra:
            continue
        low = extra.lower()
        is_url = bool(URL_RE.match(extra))
        is_img = is_url and (
            any(low.split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"))
            or "image" in low
            or "img" in low
            or "photo" in low
            or "tmdb.org" in low
            or "unsplash.com" in low
        )
        if is_img and not image_url:
            image_url = extra
        elif is_url and not url:
            url = extra
        elif is_url and not image_url:
            image_url = extra
        elif not source:
            source = extra[:80]
    if not source and url:
        host = re.sub(r"^https?://(www\.)?", "", url, flags=re.IGNORECASE).split("/", 1)[0]
        source = host[:60]
    return {
        "headline": headline,
        "summary": summary,
        "source": source,
        "url": url,
        "image_url": image_url,
    }


def _svg_lines(text: str, width: int, max_lines: int) -> list[str]:
    lines = textwrap.wrap(" ".join((text or "").split()), width=width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,;: ") + "…"
    return lines


def render_newspaper_svg(issue: dict, lang: str = "ru") -> str:
    """Классическая газетная полоса SVG (для Telegram и превью)."""
    W = 1080
    is_en = lang == "en"
    title = str(issue.get("title") or DEFAULTS["title"])
    subtitle = _issue_subtitle(issue, lang=lang)
    date_label = _issue_date_label(issue, lang=lang)
    number = int(issue.get("issue_number") or 1)
    articles = [_localize_article_for_render(a, lang=lang) for a in (issue.get("articles") or [])]

    paper = "#F6F1E7"
    ink = "#1B1917"
    muted = "#57534E"
    rule = "#1F1C18"
    accent = "#8B2626"
    serif = "Georgia, 'Times New Roman', serif"
    sans = "Segoe UI, Inter, Arial, sans-serif"

    elems = []
    # Masthead with classic ears
    elems.append(f'<line x1="48" y1="38" x2="{W - 48}" y2="38" stroke="{rule}" stroke-width="4"/>')
    elems.append(f'<line x1="48" y1="45" x2="{W - 48}" y2="45" stroke="{muted}" stroke-width="1"/>')
    # Left ear
    elems.append(f'<rect x="48" y="64" width="180" height="62" fill="none" stroke="{muted}" stroke-width="1"/>')
    ear_l = _svg_lines(subtitle, 18, 2)
    for idx, ln in enumerate(ear_l):
        elems.append(
            f'<text x="138" y="{90 + idx * 20}" text-anchor="middle" font-family="{serif}" '
            f'font-style="italic" font-size="14" fill="{muted}">{escape(ln)}</text>'
        )
    # Center masthead
    elems.append(
        f'<text x="{W // 2}" y="116" text-anchor="middle" font-family="{serif}" '
        f'font-size="66" font-weight="700" letter-spacing="1.5" fill="{ink}">{escape(title)}</text>'
    )
    # Right ear
    elems.append(f'<rect x="{W - 228}" y="64" width="180" height="62" fill="none" stroke="{muted}" stroke-width="1"/>')
    issue_badge = f"ISSUE {number}" if is_en else f"ВЫП. №{number}"
    edition_label = "PERSONAL EDITION" if is_en else "ЛИЧНОЕ ИЗДАНИЕ"
    elems.append(
        f'<text x="{W - 138}" y="92" text-anchor="middle" font-family="{sans}" font-size="15" '
        f'font-weight="700" letter-spacing="1.2" fill="{accent}">{escape(issue_badge)}</text>'
    )
    elems.append(
        f'<text x="{W - 138}" y="114" text-anchor="middle" font-family="{sans}" font-size="11" '
        f'letter-spacing="1" fill="{muted}">{escape(edition_label)}</text>'
    )
    elems.append(f'<line x1="48" y1="144" x2="{W - 48}" y2="144" stroke="{muted}" stroke-width="1"/>')
    elems.append(
        f'<text x="{W // 2}" y="168" text-anchor="middle" font-family="{sans}" font-size="16" font-weight="700" '
        f'letter-spacing="1.6" fill="{muted}">{escape(date_label.upper())}</text>'
    )
    elems.append(f'<line x1="48" y1="182" x2="{W - 48}" y2="182" stroke="{rule}" stroke-width="3.5"/>')

    y = 220
    if articles:
        lead = articles[0]
        default_kicker = "TOP STORY" if is_en else "ГЛАВНАЯ ТЕМА"
        kicker = (lead.get("source") or default_kicker).upper()
        elems.append(
            f'<text x="52" y="{y}" font-family="{sans}" font-size="15" font-weight="700" '
            f'letter-spacing="1.6" fill="{accent}">{escape(kicker)}</text>'
        )
        y += 42
        for ln in _svg_lines(lead.get("headline", ""), 32, 2):
            elems.append(
                f'<text x="52" y="{y}" font-family="{serif}" font-size="44" '
                f'font-weight="700" fill="{ink}">{escape(ln)}</text>'
            )
            y += 50
        y += 6
        for ln in _svg_lines(lead.get("summary", ""), 66, 5):
            elems.append(
                f'<text x="52" y="{y}" font-family="{serif}" font-size="22" fill="{ink}">{escape(ln)}</text>'
            )
            y += 30
        y += 18
        elems.append(f'<line x1="48" y1="{y}" x2="{W - 48}" y2="{y}" stroke="{rule}" stroke-width="1.5"/>')
        y += 34

    rest = articles[1:]
    if rest:
        col_w = 472
        col_x = (52, 556)
        elems.append(
            f'<line x1="{W // 2}" y1="{y - 20}" x2="{W // 2}" y2="{y + max(1, (len(rest) + 1) // 2) * 210}" '
            f'stroke="{muted}" stroke-opacity="0.35" stroke-width="1"/>'
        )
        for row_idx in range(0, len(rest), 2):
            row_start_y = y
            max_y = y
            for c_idx in range(2):
                if row_idx + c_idx >= len(rest):
                    break
                art = rest[row_idx + c_idx]
                cx = col_x[c_idx]
                cy = row_start_y
                for ln in _svg_lines(art.get("headline", ""), 30, 3):
                    elems.append(
                        f'<text x="{cx}" y="{cy}" font-family="{serif}" font-size="24" '
                        f'font-weight="700" fill="{ink}">{escape(ln)}</text>'
                    )
                    cy += 30
                if art.get("source"):
                    elems.append(
                        f'<text x="{cx}" y="{cy}" font-family="{sans}" font-size="14" '
                        f'font-weight="600" fill="{muted}">{escape(art["source"].upper())}</text>'
                    )
                    cy += 22
                for ln in _svg_lines(art.get("summary", ""), 44, 5):
                    elems.append(
                        f'<text x="{cx}" y="{cy}" font-family="{serif}" font-size="18" fill="{ink}">{escape(ln)}</text>'
                    )
                    cy += 25
                max_y = max(max_y, cy + 16)
            y = max_y
            if row_idx + 2 < len(rest):
                elems.append(
                    f'<line x1="48" y1="{y - 8}" x2="{W - 48}" y2="{y - 8}" '
                    f'stroke="{muted}" stroke-opacity="0.35" stroke-width="1"/>'
                )
                y += 24

    H = max(460, y + 36)
    elems.append(f'<line x1="48" y1="{H - 28}" x2="{W - 48}" y2="{H - 28}" stroke="{rule}" stroke-width="2"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">'
        f'<rect width="{W}" height="{H}" fill="{paper}"/>'
        + "".join(elems)
        + "</svg>"
    )


def build_issue_payload(cfg: dict, articles: list[dict], issue_number: int,
                        today: dt.date | None = None, *, is_demo: bool = False) -> dict:
    d = today or dt.date.today()
    subtitle = cfg["subtitle"]
    payload = {
        "type": "newspaper",
        "title": cfg["title"],
        "subtitle": subtitle,
        "grayscale_photos": cfg["grayscale_photos"],
        "issue_number": issue_number,
        "date_iso": d.isoformat(),
        "date_label": format_ru_date(d),
        "articles": articles[: cfg["max_articles"]],
    }
    if subtitle == DEFAULTS["subtitle"]:
        payload["subtitle_key"] = DEFAULT_SUBTITLE_KEY
    if is_demo:
        payload["is_demo"] = True
    return payload


def plain_summary(issue: dict, lang: str = "ru") -> str:
    date_label = _issue_date_label(issue, lang=lang)
    issue_part = f"Issue {issue['issue_number']}" if lang == "en" else f"Выпуск №{issue['issue_number']}"
    lines = [f"{issue['title']} · {issue_part} ({date_label})"]
    for raw_a in issue.get("articles") or ():
        a = _localize_article_for_render(raw_a, lang=lang)
        src = f" [{a['source']}]" if a.get("source") else ""
        lines.append(f"• {a['headline']}{src}")
    return "\n".join(lines)


def setup(api):
    cfg_path = api.data_dir / "config.json"
    state_path = api.data_dir / "state.json"

    if not cfg_path.exists():
        _save_json(cfg_path, dict(DEFAULTS))

    api.provide("config:newspaper", lambda: load_config(cfg_path))

    def _lang() -> str:
        return "en" if getattr(api, "ui_language", "ru") == "en" else "ru"

    def publish_issue(articles: list[dict], *, is_demo: bool = False):
        cfg = load_config(cfg_path)
        st = _load_json(state_path, {"issue_number": 0, "last_issue": None})
        num = int(st.get("issue_number") or 0) + 1
        issue = build_issue_payload(cfg, articles, num, is_demo=is_demo)
        st["issue_number"] = num
        st["last_issue"] = issue
        _save_json(state_path, st)
        lang = _lang()
        card = api.card(
            plain_summary(issue, lang=lang),
            "newspaper.svg",
            render_newspaper_svg(issue, lang=lang),
        )
        card.rich_cards = [issue]
        return card

    if hasattr(api, "directive"):
        @api.directive(
            "newspaper",
            r"^@newspaper[ \t]+(\S[^\n]*?)[ \t]*$",
            """## Газетная полоса («Apogeus Times»)
Когда владелец просит собрать новости, дайджест или свежий выпуск газеты, оформи каждый материал отдельной
строкой в самом конце ответа:
@newspaper Заголовок | Краткий текст новости (1–3 предложения) | Источник или URL | URL фото
(Источник/URL и URL фото после второго «|» необязательны; не больше 6 строк за ответ; первая строка станет
главной статьёй номера). Код сам сверстает газетную страницу с настроенным названием газеты и ч/б фильтром
фотографий. Строки никто не увидит; текст ответа сделай коротким (1–2 фразы).""",
            card_only=True,
        )
        def newspaper_directive(matches):
            articles = []
            seen = set()
            for raw in matches:
                art = parse_article_line(raw)
                if not art:
                    continue
                key = art["headline"].casefold()
                if key in seen:
                    continue
                seen.add(key)
                articles.append(art)
            if not articles:
                return None
            return publish_issue(articles)

    @api.command(
        "newspaper",
        "газетная полоса: /newspaper · /newspaper title Название · /newspaper bw on|off · /newspaper demo",
    )
    def newspaper_cmd(args: str):
        parts = args.strip().split(None, 1)
        cmd = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        cfg = load_config(cfg_path)
        lang = _lang()
        is_en = lang == "en"

        if cmd == "title":
            if not rest:
                if is_en:
                    return f'Current newspaper title: "{cfg["title"]}". Change: /newspaper title New Title'
                return f"Текущее название газеты: «{cfg['title']}». Изменить: /newspaper title Новое название"
            cfg["title"] = rest[:64]
            _save_json(cfg_path, cfg)
            if is_en:
                return f'Newspaper title changed to "{cfg["title"]}".'
            return f"Название газеты изменено на «{cfg['title']}»."

        if cmd == "subtitle":
            cfg["subtitle"] = rest[:96]
            _save_json(cfg_path, cfg)
            if is_en:
                return f'Newspaper subtitle: "{cfg["subtitle"] or "hidden"}".'
            return f"Подзаголовок газеты: «{cfg['subtitle'] or 'скрыт'}»."

        if cmd in ("bw", "grayscale"):
            if rest.lower() in ("on", "1", "true", "да", "вкл"):
                cfg["grayscale_photos"] = True
            elif rest.lower() in ("off", "0", "false", "нет", "выкл"):
                cfg["grayscale_photos"] = False
            else:
                if is_en:
                    state = "on" if cfg["grayscale_photos"] else "off"
                    return f"B&W photo filter is currently {state}. Toggle: /newspaper bw on|off"
                state = "включён" if cfg["grayscale_photos"] else "выключен"
                return f"Ч/Б фильтр для фотографий сейчас {state}. Переключить: /newspaper bw on|off"
            _save_json(cfg_path, cfg)
            if is_en:
                return f"B&W photo filter turned {'on' if cfg['grayscale_photos'] else 'off'}."
            return f"Ч/Б фильтр для фотографий {'включён' if cfg['grayscale_photos'] else 'выключен'}."

        if cmd == "demo":
            demo_articles = [dict(a) for a in DEMO_ARTICLES]
            return publish_issue(demo_articles, is_demo=True)

        st = _load_json(state_path, {"issue_number": 0, "last_issue": None})
        last = st.get("last_issue")
        if isinstance(last, dict) and last.get("articles"):
            last = {
                **last,
                "title": cfg["title"],
                "subtitle": cfg["subtitle"],
                "grayscale_photos": cfg["grayscale_photos"],
            }
            if cfg["subtitle"] == DEFAULTS["subtitle"]:
                last["subtitle_key"] = DEFAULT_SUBTITLE_KEY
            else:
                last.pop("subtitle_key", None)
            card = api.card(
                plain_summary(last, lang=lang),
                "newspaper.svg",
                render_newspaper_svg(last, lang=lang),
            )
            card.rich_cards = [last]
            return card

        if is_en:
            bw_txt = "on" if cfg["grayscale_photos"] else "off"
            return (
                f'Newspaper "{cfg["title"]}" (B&W photos: {bw_txt}). No issues yet.\n'
                "Ask the assistant to gather news into a newspaper or run /newspaper demo for a sample."
            )
        bw_txt = "вкл" if cfg["grayscale_photos"] else "выкл"
        return (
            f"Газета «{cfg['title']}» (Ч/Б фото: {bw_txt}). Выпусков пока нет.\n"
            "Попроси ассистента собрать новости в газету или запусти /newspaper demo для примера."
        )
