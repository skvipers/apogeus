"""Кино и сериалы: постеры и карточки (TMDB) + учёт просмотренного (watched.json).

Ключ TMDB — в `<дом>/secrets/*.env` строкой TMDB_API_KEY=...; в коде и логах его нет: в запросе
плейсхолдер {secret:TMDB_API_KEY}, подставляет шлюз. Нет ключа, сети или постера — пустой результат,
ядро шлёт ответ текстом. Скачанное лежит во временной папке модуля (data/modules/cinema/tmp) и
чистится; журнал — data/modules/cinema/cinema.log (без ключа).
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import re
import textwrap
import time
import urllib.parse
from pathlib import Path

SEARCH_URL = "https://api.themoviedb.org/3/search/multi?api_key={secret:TMDB_API_KEY}&language=ru-RU&query="
IMAGE_URL = "https://image.tmdb.org/t/p/w500"
PATH_RE = re.compile(r"^/[A-Za-z0-9_\-]{5,80}\.(jpg|png)$")
ARGS_RE = re.compile(r"^(.+?)(?:\s*,\s*((?:18|19|20)\d\d))?$")
CINEMA_CTX_RE = re.compile(
    r"(?:фильм|кино|сериал|посмотреть|посовету|подборк|вечером|movie|series|шоу|дорама|аниме|мульт)",
    re.IGNORECASE,
)
TIMEOUT_S = 10
MAX_BYTES = 2_000_000
TMP_TTL_S = 3600
MAX_PER_REPLY = 4
MAX_WATCHED = 500
CTX_WATCHED_LIMIT = 60


def _norm_key(title: str, year: str = "") -> tuple[str, str]:
    clean = " ".join(re.sub(r"[^\w\s]", " ", title.casefold()).split())
    return clean, str(year or "").strip()[:4]


def _load_watched_raw(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {"items": []}
    except (OSError, ValueError):
        return {"items": []}


def _save_watched_raw(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def add_watched(
    path: Path,
    title: str,
    year: str = "",
    *,
    tmdb_id: int | None = None,
    media_type: str = "movie",
    watched_at: str = "",
    status: str = "watched",
) -> dict:
    """Добавляет или обновляет запись о просмотренном фильме/сериале в watched.json."""
    title = " ".join(str(title or "").split())[:140]
    if not title:
        raise ValueError("пустое название")
    year = str(year or "").strip()[:4]
    date_str = str(watched_at or "").strip()[:10] or dt.date.today().isoformat()
    status = status if status in ("watched", "skip") else "watched"
    media_type = media_type if media_type in ("movie", "tv") else "movie"

    data = _load_watched_raw(path)
    items = list(data.get("items") or []) if isinstance(data, dict) else []
    target_key = _norm_key(title, year)

    updated = None
    for it in items:
        if not isinstance(it, dict):
            continue
        same_id = tmdb_id is not None and it.get("tmdb_id") == tmdb_id
        same_title = _norm_key(it.get("title", ""), it.get("year", "")) == target_key
        if same_id or same_title:
            it["title"] = title
            if year:
                it["year"] = year
            if tmdb_id is not None:
                it["tmdb_id"] = tmdb_id
            it["media_type"] = media_type
            it["watched_at"] = date_str
            it["status"] = status
            updated = it
            break

    if updated is None:
        updated = {
            "title": title,
            "year": year,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "watched_at": date_str,
            "status": status,
        }
        items.append(updated)
        if len(items) > MAX_WATCHED:
            items = items[-MAX_WATCHED:]

    _save_watched_raw(path, {"items": items})
    return updated


def list_watched(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    data = _load_watched_raw(path)
    items = data.get("items") if isinstance(data, dict) else []
    return [it for it in (items or []) if isinstance(it, dict)]


def parse_args(args: str) -> tuple[str, str]:
    """«Название, 1999» → ("Название", "1999"); год необязателен."""
    m = ARGS_RE.match(" ".join(args.split()))
    if not m:
        return "", ""
    return m.group(1).strip()[:100], m.group(2) or ""


def pick(results: list, year: str) -> dict | None:
    """Первый фильм/сериал с постером; при заданном годе — только этого года (±0: старые переиздания
    и однофамильцы с другим годом — это другое кино). Без года — самый популярный из выдачи."""
    for r in results:
        if not isinstance(r, dict) or r.get("media_type") not in ("movie", "tv"):
            continue
        if not PATH_RE.match(str(r.get("poster_path") or "")):
            continue
        date = str(r.get("release_date") or r.get("first_air_date") or "")
        if year and not date.startswith(year):
            continue
        return r
    return None


def is_image(data: bytes) -> bool:
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"


FONT = "Segoe UI Variable Display, Segoe UI, Inter, Arial, sans-serif"
W, PAD, POSTER_W, POSTER_H, GAP = 1080, 56, 168, 252, 24  # 4 items = 1080x1336, no taller than 4:5 aspect ratio
TEXT_X = PAD + POSTER_W + 32
LINE_CHARS = 40  # Text column ~740 px: 30 px ~= 15 px/char, with margin to prevent clipping


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def _wrap(text: str, width: int, lines: int) -> list[str]:
    out = textwrap.wrap(text, width) or [""]
    if len(out) > lines:
        out = out[:lines]
        out[-1] = out[-1].rstrip(" .,;—")[:max(1, width - 1)] + "…"
    return out


def collection_card(items: list[dict]) -> str:
    """Карточка-подборка (до 4 позиций): тёмный фон, огненный акцент, крупный постер, название, год,
    строка «почему тебе». Постеры вшиты data-URI (рендер без сети); нет постера — только текст."""
    rows, y = [], 200
    for n, it in enumerate(items):
        has = bool(it.get("image"))
        x = TEXT_X if has else PAD + 32
        title = _wrap(it["title"], LINE_CHARS - 10 if has else 34, 2)
        used = 52 + 48 * (len(title) - 1) + (48 if it.get("year") else 0)  # Baseline of the last line before the 'why' text
        fit = max(1, min(3, (POSTER_H - 28 - used) // 40)) if has else 3
        why = _wrap(it["why"], LINE_CHARS if has else 46, fit) if it.get("why") else []
        h = POSTER_H if has else max(150, 56 + 48 * len(title) + 44 * len(why) + 40)
        parts = [f'<rect x="{PAD}" y="{y}" width="{W - 2 * PAD}" height="{h}" rx="32" fill="#FFFFFF" fill-opacity="0.07"/>']
        if has:
            kind = "png" if it["image"][:4] == b"\x89PNG" else "jpeg"
            b64 = base64.b64encode(it["image"]).decode("ascii")
            px, py = PAD, y
            parts.append(f'<clipPath id="c{n}"><rect x="{px}" y="{py}" width="{POSTER_W}" height="{h}" rx="32"/></clipPath>')
            parts.append(f'<image x="{px}" y="{py}" width="{POSTER_W}" height="{h}" preserveAspectRatio="xMidYMid slice" '
                         f'clip-path="url(#c{n})" href="data:image/{kind};base64,{b64}"/>')
        ty = y + 52
        for line in title:
            parts.append(f'<text x="{x}" y="{ty}" font-size="40" font-weight="600" fill="#F1F5F9">{_esc(line)}</text>')
            ty += 48
        if it.get("year"):
            parts.append(f'<text x="{x}" y="{ty}" font-size="32" font-weight="600" fill="#FBBF24">{_esc(it["year"])}</text>')
            ty += 48
        for line in why:
            parts.append(f'<text x="{x}" y="{ty}" font-size="30" font-weight="400" fill="#94A3B8">{_esc(line)}</text>')
            ty += 40
        rows.append("".join(parts))
        y += h + GAP
    height = y - GAP + PAD
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" viewBox="0 0 {W} {height}" '
            f'font-family="{FONT}">'
            '<defs><linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0B1220"/>'
            '<stop offset="1" stop-color="#18233A"/></linearGradient>'
            '<linearGradient id="fire" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#F97316"/>'
            '<stop offset="1" stop-color="#FBBF24"/></linearGradient></defs>'
            f'<rect width="{W}" height="{height}" fill="url(#bg)"/>'
            f'<path d="M{PAD + 22} 76 C{PAD + 2} 100 {PAD + 4} 126 {PAD + 22} 140 C{PAD + 20} 124 {PAD + 32} 114 '
            f'{PAD + 36} 100 C{PAD + 52} 112 {PAD + 56} 128 {PAD + 44} 140 C{PAD + 60} 130 {PAD + 66} 108 '
            f'{PAD + 46} 88 C{PAD + 42} 96 {PAD + 36} 92 {PAD + 22} 76 Z" fill="url(#fire)"/>'
            f'<text x="{PAD + 92}" y="132" font-size="56" font-weight="700" fill="#F1F5F9">Подборка для тебя</text>'
            f'<rect x="{PAD}" y="162" width="{W - 2 * PAD}" height="6" rx="3" fill="url(#fire)"/>'
            + "".join(rows) + '</svg>')


def setup(api):
    tmp = api.data_dir / "tmp"
    log_path = api.data_dir / "cinema.log"
    watched_path = api.data_dir / "watched.json"

    def log(msg: str):
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
        except OSError:
            pass

    def cleanup():
        if not tmp.is_dir():
            return
        for f in tmp.iterdir():
            try:
                if f.is_file() and time.time() - f.stat().st_mtime > TMP_TTL_S:
                    f.unlink()
            except OSError:
                pass

    def fetch_meta(title: str, year: str):
        """→ (имя файла, байты, метаданные TMDB) или None."""
        try:
            status, body = api.http("GET", SEARCH_URL + urllib.parse.quote(title), timeout=TIMEOUT_S)
        except Exception as e:  # Missing API key, network, or host — fall back to text reply
            log(f"поиск «{title}» {year}: {type(e).__name__}: {e}")
            return None
        if status != 200:
            log(f"поиск «{title}» {year}: HTTP {status}")
            return None
        try:
            hit = pick(json.loads(body).get("results") or [], year)
        except (ValueError, AttributeError):
            log(f"поиск «{title}» {year}: ответ не JSON")
            return None
        if not hit:
            log(f"поиск «{title}» {year}: постера нет")
            return None
        try:
            status, data = api.http("GET", IMAGE_URL + hit["poster_path"], timeout=TIMEOUT_S)
        except Exception as e:
            log(f"картинка «{title}» {year}: {type(e).__name__}: {e}")
            return None
        if status != 200 or len(data) > MAX_BYTES or not is_image(data):
            log(f"картинка «{title}» {year}: HTTP {status}, {len(data)} байт — не подошла")
            return None
        cleanup()
        tmp.mkdir(parents=True, exist_ok=True)
        name = f"poster_{abs(hash((title, year))) % 10**8}{hit['poster_path'][-4:]}"
        (tmp / name).write_bytes(data)  # Temp copy in module dir; cleaned up by TTL
        log(f"«{title}» {year}: ок, {len(data)} байт")
        date = str(hit.get("release_date") or hit.get("first_air_date") or "")
        vote = hit.get("vote_average")
        meta = {
            "tmdb_id": hit.get("id"),
            "media_type": hit.get("media_type") or "movie",
            "title": str(hit.get("title") or hit.get("name") or title),
            "original_title": str(hit.get("original_title") or hit.get("original_name") or ""),
            "year": date[:4] if len(date) >= 4 else year,
            "rating": round(float(vote), 1) if isinstance(vote, (int, float)) and vote > 0 else None,
            "overview": " ".join(str(hit.get("overview") or "").split())[:420],
        }
        return name, data, meta

    def fetch(title: str, year: str):
        """→ (имя файла, байты) или None. Ошибки сети — в журнал без URL (в нём мог бы быть ключ)."""
        got = fetch_meta(title, year)
        return (got[0], got[1]) if got else None

    def collection(args: str):
        """Несколько строк «Название, год | почему тебе» → одна карточка-подборка. Ни одного постера —
        None (ядро шлёт обычный текст); позиция без постера остаётся в карточке строкой без картинки."""
        items = []
        rich_items = []
        for line in args.splitlines()[:MAX_PER_REPLY]:
            head, _, why = line.partition("|")
            title, year = parse_args(head)
            if not title:
                continue
            why_clean = " ".join(why.split())[:200]
            got = fetch_meta(title, year)
            items.append({"title": title, "year": year, "why": why_clean,
                          "image": got[1] if got else None})
            meta = got[2] if got else {}
            rich_items.append({
                "title": meta.get("title") or title,
                "original_title": meta.get("original_title") or "",
                "year": meta.get("year") or year,
                "rating": meta.get("rating"),
                "media_type": meta.get("media_type") or "movie",
                "overview": meta.get("overview") or "",
                "why": why_clean,
                "tmdb_id": meta.get("tmdb_id"),
                "_poster_name": got[0] if got else None,
                "_poster_bytes": got[1] if got else None,
            })
        if not any(i["image"] for i in items):
            return None
        card = api.card("Подборка", "poster_card.svg", collection_card(items))
        card.rich_cards = [{"type": "media_collection", "items": rich_items}]
        return card

    @api.command("poster", "обложка фильма или сериала: /poster Название, год")
    def poster(args: str):
        if args.endswith("\n") or "\n" in args.strip():  # From core: curated selection (even with a single item)
            return collection(args.strip()) or "Обложки не нашёл (или не задан ключ TMDB_API_KEY в secrets)."
        title, year = parse_args(args)
        if not title:
            return "Использование: /poster Название, год (год необязателен)"
        got = fetch(title, year)
        if not got:
            return f"Обложку «{title}» не нашёл (или не задан ключ TMDB_API_KEY в secrets)."
        return api.images(f"{title}{', ' + year if year else ''}", [got])

    if hasattr(api, "directive"):
        @api.directive(
            "poster",
            r"^@poster[ \t]+(\S[^\n]*?)[ \t]*$",
            """## Обложки
Когда рекомендуешь фильмы или сериалы, можно приложить постеры: в конец ответа отдельными строками
@poster Название, год | почему тебе
(год — выпуска, если знаешь; после «|» — одна короткая строка (до ~80 символов), почему это подходит
владельцу; не больше 4 строк за ответ, только самые важные позиции). Код сам найдёт постеры и соберёт из них
одну карточку-подборку, которая придёт одним сообщением с твоим текстом как подписью; нет постера или ключа —
владелец просто получит текст. Строк никто не увидит; текст ответа делай коротким (он станет подписью).""",
            card_only=True,
        )
        def poster_directive(matches):
            items, seen = [], set()
            for args in matches:
                key = args.split("|")[0].casefold().strip()
                if key in seen:
                    continue
                seen.add(key)
                if len(items) < 4:
                    items.append(" ".join(args.split()))
            if not items:
                return None
            return api.run_command("poster", "\n".join(items) + "\n")

        @api.directive(
            "watched",
            r"^@watched[ \t]+(\S[^\n]*?)[ \t]*$",
            """## Просмотренное кино
Когда владелец говорит, что уже видел или недавно посмотрел фильм/сериал, НЕ записывай это в профиль памяти
(в профиль — только общие вкусы и сильные оценки). Вместо этого в конец ответа добавь строку:
@watched Название, год | YYYY-MM-DD
(год и дата после «|» необязательны; если дата примерная — укажи YYYY-MM или опусти).
Строку никто не увидит — модуль сохранит тайтл в список просмотренного, чтобы не предлагать его снова.""",
        )
        def watched_directive(matches):
            notes = []
            for raw in matches[:8]:
                head, _, date_part = raw.partition("|")
                title, year = parse_args(head)
                if not title:
                    continue
                rec = add_watched(watched_path, title, year, watched_at=date_part.strip())
                label = f"{rec['title']} ({rec['year']})" if rec.get("year") else rec["title"]
                notes.append(f"отмечено просмотренным: {label}")
            return notes

    @api.command("watched", "список просмотренного кино или отметить: /watched [Название, год]")
    def watched_cmd(args: str):
        args = args.strip()
        if not args:
            items = list(reversed(list_watched(watched_path)))
            if not items:
                return "Список просмотренного пока пуст. Отметить: /watched Название, год"
            lines = [f"Просмотрено ({len(items)}):"]
            for it in items[:30]:
                yr = f" ({it['year']})" if it.get("year") else ""
                dt_s = f" — {it['watched_at']}" if it.get("watched_at") else ""
                lines.append(f"• {it['title']}{yr}{dt_s}")
            return "\n".join(lines)
        title, year = parse_args(args)
        if not title:
            return "Использование: /watched Название, год (год необязателен)"
        rec = add_watched(watched_path, title, year)
        yr = f" ({rec['year']})" if rec.get("year") else ""
        return f"Отметил как просмотренное: {rec['title']}{yr} ({rec['watched_at']})."

    if hasattr(api, "expose"):
        def _add_watched(
            title: str,
            year: str = "",
            *,
            tmdb_id: int | None = None,
            media_type: str = "movie",
            watched_at: str = "",
            status: str = "watched",
        ) -> dict:
            return add_watched(
                watched_path,
                title,
                year,
                tmdb_id=tmdb_id,
                media_type=media_type,
                watched_at=watched_at,
                status=status,
            )

        api.expose("cinema.add_watched", _add_watched)

    if hasattr(api, "context"):
        @api.context
        def watched_context(query: str) -> str | None:
            if not CINEMA_CTX_RE.search(query or ""):
                return None
            items = list_watched(watched_path)[-CTX_WATCHED_LIMIT:]
            if not items:
                return None
            formatted = [
                f"{it['title']} ({it['year']})" if it.get("year") else it["title"]
                for it in reversed(items)
            ]
            return "Уже просмотрено владельцем (НЕ предлагай повторно): " + "; ".join(formatted)
