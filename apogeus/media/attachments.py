"""Файлы от ассистента владельцу.

Модель кладёт содержимое в блок кода и сразу после него пишет строку `@attach имя.расширение`.
Ядро вырезает блок из текста и отправляет файл; SVG дополнительно рендерится в PNG
(headless Edge/Chrome, без сети: внешние ссылки в SVG запрещены, DNS отключён).
"""
from __future__ import annotations

import html as html_lib
import os
import re
import subprocess
import struct
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

ALLOWED = {"svg", "txt", "md", "json", "csv", "py", "gd", "toml", "yaml", "ini", "html", "pdf"}
# `@attach name.pdf`: block contains HTML/CSS source, not a finished PDF. Not built immediately:
# owner first receives page 1 as an image, and the PDF is built on confirmation (see Assistant.pdf_offer).
PDF_SRC = "pdfsrc"
A4_PX = (794, 1123)  # A4 at 96 dpi
ACTIVE_RE = re.compile(r"<\s*(?:script|iframe|object|embed|link|meta\s+http-equiv|base)\b", re.IGNORECASE)
# Default margins and colors; a document's own @page rule overrides these (comes later)
PDF_BASE_CSS = ("@page{size:A4;margin:0}html,body{margin:0}"
                "*{-webkit-print-color-adjust:exact;print-color-adjust:exact}"
                "h1,h2,h3,h4,tr,li,figure,blockquote,.card,.keep{break-inside:avoid;page-break-inside:avoid}"
                "h1,h2,h3,h4{break-after:avoid;page-break-after:avoid}p{orphans:3;widows:3}"
                ".page{display:flow-root;box-sizing:border-box;break-after:page;page-break-after:always}.page:last-child{break-after:auto;page-break-after:auto}")
MAX_BYTES = 1_000_000
BLOCK_RE = re.compile(r"```[^\n`]*\n(.*?)\n?```\s*\n@attach[ \t]+([^\s/\\]+)[ \t]*(?:\n|$)", re.DOTALL)
NAME_RE = re.compile(r"^[\w\-. ()а-яА-ЯёЁ]{1,80}\.([A-Za-z0-9]{1,5})$")
# href/src pointing to http(s), //host, or file: is a data-exfiltration channel during rendering
EXTERNAL_RE = re.compile(r"""(?:href|src)\s*=\s*["']\s*(?:https?:|//|file:|ftp:)|url\(\s*["']?\s*(?:https?:|//|file:)|@import""",
                         re.IGNORECASE)


@dataclass
class Attachment:
    name: str
    data: bytes
    kind: str = "document"   # document | photo | card (card is sent to Telegram as an image)


class AttachmentError(ValueError):
    pass


def extract(text: str) -> tuple[str, list[Attachment], list[str]]:
    """→ (текст без блоков-вложений, вложения, проблемы)."""
    files, problems = [], []

    def repl(m):
        body, name = m.group(1), m.group(2)
        nm = NAME_RE.match(name)
        if not nm or nm.group(1).lower() not in ALLOWED:
            problems.append(f"файл «{name}»: такой тип не отправляю")
            return m.group(0)
        data = body.encode("utf-8")
        if len(data) > MAX_BYTES:
            problems.append(f"файл «{name}»: больше 1 МБ")
            return m.group(0)
        if nm.group(1).lower() == "pdf":
            files.append(Attachment(name, data, PDF_SRC))
            return ""
        files.append(Attachment(name, data))
        return f"[файл {name}]\n"

    clean = BLOCK_RE.sub(repl, text).strip()
    return clean, files, problems


def find_browser() -> str | None:
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        "/usr/bin/chromium", "/usr/bin/google-chrome",
    ]
    return next((c for c in candidates if os.path.exists(c)), None)


def svg_size(svg: bytes, default: int = 512) -> tuple[int, int]:
    """(ширина, высота) из атрибутов корневого <svg>; нет или странные — квадрат default."""
    m = re.search(rb"<svg\b[^>]*>", svg)
    head = m.group(0) if m else b""
    w = re.search(rb'\swidth="(\d{2,4})"', head)
    h = re.search(rb'\sheight="(\d{2,4})"', head)
    if w and h and 50 <= int(w.group(1)) <= 2000 and 50 <= int(h.group(1)) <= 2000:
        return int(w.group(1)), int(h.group(1))
    return default, default


def render_svg(svg: bytes, size: int = 512, browser: str | None = None, timeout: int = 40,
               background: str = "#ffffff", height: int | None = None) -> bytes:
    """SVG → PNG size×height (по умолчанию квадрат) на фоне `background`. Без сети.
    AttachmentError — если рендер невозможен или SVG небезопасен."""
    height = height or size
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", background):
        raise AttachmentError("фон должен быть вида #rrggbb")
    text = svg.decode("utf-8", "replace")
    if EXTERNAL_RE.search(text):
        raise AttachmentError("в SVG внешние ссылки — не рендерю")
    browser = browser or find_browser()
    if not browser:
        raise AttachmentError("нет Edge/Chrome для рендера")
    with tempfile.TemporaryDirectory(prefix="apogeus-render-") as d:
        d = Path(d)
        (d / "a.svg").write_bytes(svg)
        (d / "a.html").write_text(
            f'<!doctype html><html><body style="margin:0;overflow:hidden;background:{background}">'
            f'<img src="a.svg" width="{size}" height="{height}" style="display:block"></body></html>',
            encoding="utf-8")
        out = d / "a.png"
        args = [browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                "--disable-extensions", "--host-resolver-rules=MAP * ~NOTFOUND",
                f"--user-data-dir={d / 'profile'}", f"--screenshot={out}", f"--window-size={size},{height}",
                (d / "a.html").as_uri()]
        try:
            subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise AttachmentError("рендер не уложился во время") from None
        if not out.exists() or out.stat().st_size == 0:
            raise AttachmentError("браузер не сделал снимок")
        return out.read_bytes()


def pdf_title(html: str, name: str = "") -> str:
    """Название для владельца: <title>, иначе имя без расширения. Без тегов и путей."""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip() if m else ""
    return (t or re.sub(r"\.(pdf|html?)$", "", name, flags=re.IGNORECASE).replace("_", " ").strip() or "Документ")[:80]


def prepare_html(html: str) -> str:
    """Проверка и базовые стили. AttachmentError — внешние ссылки или активное содержимое (скрипты, iframe…)."""
    if EXTERNAL_RE.search(html):
        raise AttachmentError("в документе внешние ссылки — не собираю (картинки и шрифты только data:)")
    if ACTIVE_RE.search(html):
        raise AttachmentError("в документе скрипты или вложенные страницы — не собираю")
    if "<html" not in html.lower():
        html = f'<!doctype html><html><head><meta charset="utf-8"></head><body>{html}</body></html>'
    style = f"<style>{PDF_BASE_CSS}</style>"
    if re.search(r"<head[^>]*>", html, re.IGNORECASE):
        # Inject base styles at the very start of <head> so document styles come later and override them
        return re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + style, html, count=1, flags=re.IGNORECASE)
    return re.sub(r"(<html[^>]*>)", lambda m: m.group(1) + "<head><meta charset=\"utf-8\"></head>" + style, html,
                  count=1, flags=re.IGNORECASE)


def safe_pdf_name(title: str) -> str:
    """Имя документа в Telegram — название, а не служебное имя."""
    base = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title).strip(" .")[:60] or "Документ"
    return base + ".pdf"


def _run_browser(args_tail: list[str], html: str, out_name: str, browser: str | None, timeout: int,
                 size: tuple[int, int] | None = None) -> bytes:
    browser = browser or find_browser()
    if not browser:
        raise AttachmentError("нет Edge/Chrome для рендера")
    with tempfile.TemporaryDirectory(prefix="apogeus-render-") as d:
        d = Path(d)
        (d / "a.html").write_text(html, encoding="utf-8")
        out = d / out_name
        args = [browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                "--disable-extensions", "--host-resolver-rules=MAP * ~NOTFOUND", f"--user-data-dir={d / 'profile'}",
                *[a.format(out=out) for a in args_tail]]
        if size:
            args.append(f"--window-size={size[0]},{size[1]}")
        args.append((d / "a.html").as_uri())
        try:
            subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise AttachmentError("рендер не уложился во время") from None
        if not out.exists() or out.stat().st_size == 0:
            raise AttachmentError("браузер не сделал результат")
        return out.read_bytes()


def render_pdf(html: str, browser: str | None = None, timeout: int = 60) -> bytes:
    """HTML/CSS → многостраничный PDF A4, с фонами и цветами, без колонтитулов браузера и без сети."""
    return _run_browser(["--no-pdf-header-footer", "--print-to-pdf={out}"], prepare_html(html), "a.pdf",
                        browser, timeout)


def render_first_page(html: str, browser: str | None = None, timeout: int = 40) -> bytes:
    """Первая страница A4 картинкой 794×1123 — то, что владелец согласует до сборки PDF."""
    page = prepare_html(html)
    # Screenshot ignores @page: lock the first 'page' to an A4 viewport and clip the rest
    return _run_browser(["--screenshot={out}"], page, "a.png", browser, timeout, size=A4_PX)


def pdf_pages(data: bytes) -> int:
    """Число страниц: объекты /Type /Page (не /Pages). 0 — не удалось прочитать."""
    return len(re.findall(rb"/Type\s*/Page(?![s\w])", data))


def pdf_layout_problems(html: str, data: bytes) -> list[str]:
    """Вёрстка на границах страниц: каждый `.page` обязан уместиться ровно на одну страницу. Если страниц
    в PDF больше, чем блоков `.page`, содержимое одного из них вылезло за край и перетекло дальше."""
    pages = pdf_pages(data)
    blocks = len(re.findall(r'class\s*=\s*["\'][^"\']*\bpage\b', html))
    problems = []
    if not pages:
        problems.append("не смог посчитать страницы")
    elif blocks and pages > blocks:
        problems.append(f"текст не помещается: блоков-страниц {blocks}, а страниц получилось {pages}")
    elif blocks and pages < blocks:
        problems.append(f"страниц {pages} вместо {blocks}: часть склеилась")
    return problems


def decode_png(data: bytes) -> tuple[int, int, list[bytearray], int]:
    """PNG (8 бит, без чересстрочности, серый/RGB/RGBA/серый+альфа) → (w, h, строки, каналов)."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AttachmentError("это не PNG")
    pos, idat, hdr = 8, [], None
    while pos + 8 <= len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if typ == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
    if not hdr or not idat:
        raise AttachmentError("PNG повреждён")
    w, h, depth, ctype, _, _, interlace = hdr
    ch = {0: 1, 2: 3, 4: 2, 6: 4}.get(ctype)
    if depth != 8 or ch is None or interlace:
        raise AttachmentError("такой вариант PNG не разбираю")
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        raise AttachmentError("PNG повреждён") from None
    stride = w * ch
    if len(raw) < h * (stride + 1):
        raise AttachmentError("PNG обрезан")
    rows: list[bytearray] = []
    prev = bytearray(stride)
    for y in range(h):
        ft = raw[y * (stride + 1)]
        cur = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if ft == 1:
            for i in range(ch, stride):
                cur[i] = (cur[i] + cur[i - ch]) & 255
        elif ft == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                left = cur[i - ch] if i >= ch else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = cur[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                cur[i] = (cur[i] + pred) & 255
        elif ft != 0:
            raise AttachmentError("PNG повреждён (фильтр)")
        rows.append(cur)
        prev = cur
    return w, h, rows, ch


def _rgb(rows, ch, x, y) -> tuple[int, int, int]:
    r = rows[y]
    i = x * ch
    if ch in (1, 2):
        return r[i], r[i], r[i]
    return r[i], r[i + 1], r[i + 2]


DEFAULT_PROBES = [(fx, fy) for fy in (0.25, 0.5, 0.75) for fx in (0.25, 0.5, 0.75)]


def analyze_renders(on_white: bytes, on_black: bytes, points=None, grid: int = 8) -> dict:
    """Метрики по двум рендерам одного SVG (на белом и на чёрном фоне).

    Прозрачность восстанавливается из разницы: α = 1 − (белый − чёрный)/255 — так не нужна
    поддержка прозрачного фона в браузере. Точки — доли (x, y) от 0 до 1.
    → {size, opaque (доля α>0.5), covered (доля α>0.02), points: [{x, y, alpha, color}], empty: [ячейки]}
    """
    w, h, wr, wc = decode_png(on_white)
    w2, h2, br, bc = decode_png(on_black)
    if (w, h) != (w2, h2):
        raise AttachmentError("рендеры разного размера")

    def alpha_at(x, y):
        a = 1 - sum(p - q for p, q in zip(_rgb(wr, wc, x, y), _rgb(br, bc, x, y))) / 765
        return min(1.0, max(0.0, a))

    alphas = [[alpha_at(x, y) for x in range(w)] for y in range(h)]
    total = w * h
    opaque = sum(a > 0.5 for row in alphas for a in row) / total
    covered = sum(a > 0.02 for row in alphas for a in row) / total

    pts = []
    for fx, fy in (points if points is not None else DEFAULT_PROBES):
        x = min(w - 1, max(0, int(fx * w)))
        y = min(h - 1, max(0, int(fy * h)))
        a = alphas[y][x]
        if a > 0.02:   # Color over black = color * alpha (premultiplied)
            color = "#%02x%02x%02x" % tuple(min(255, round(c / a)) for c in _rgb(br, bc, x, y))
        else:
            color = None
        pts.append({"x": fx, "y": fy, "alpha": round(a, 2), "color": color})

    empty = []
    for gy in range(grid):
        for gx in range(grid):
            y0, y1 = gy * h // grid, (gy + 1) * h // grid
            x0, x1 = gx * w // grid, (gx + 1) * w // grid
            if all(a <= 0.02 for row in alphas[y0:y1] for a in row[x0:x1]):
                empty.append((gx, gy))
    return {"size": (w, h), "opaque": round(opaque, 3), "covered": round(covered, 3),
            "points": pts, "empty": empty, "grid": grid}


def format_report(name: str, m: dict) -> str:
    g = m["grid"]
    lines = [f"проверка рендера {name}: непрозрачных пикселей {m['opaque']:.0%}, закрашено хоть чем-то {m['covered']:.0%}"]
    cols = []
    for p in m["points"]:
        c = p["color"] or "пусто"
        cols.append(f"({p['x']:g};{p['y']:g}) {c}" + (f" α{p['alpha']:g}" if p["color"] and p["alpha"] < 0.98 else ""))
    lines.append("цвета в точках (доли ширины;высоты): " + ", ".join(cols))
    if not m["empty"]:
        lines.append(f"пустых областей нет (сетка {g}×{g})")
    elif len(m["empty"]) == g * g:
        lines.append("рендер полностью пустой")
    else:
        lines.append(f"пустые ячейки сетки {g}×{g} (колонка,строка с 1): " +
                     " ".join(f"{x + 1},{y + 1}" for x, y in m["empty"]))
    return "\n".join(lines)


def render_card(name: str, svg: bytes, render: bool = True) -> list[Attachment]:
    """Карточка от модуля: SVG → PNG, который уходит картинкой. Нет браузера или рендер не вышел —
    вместо картинки уходит сам SVG документом, текст ответа от этого не страдает."""
    if render:
        try:
            w, h = svg_size(svg)
            return [Attachment(name.rsplit(".", 1)[0] + ".png", render_svg(svg, w, height=h), "card")]
        except AttachmentError:
            pass
    return [Attachment(name, svg)]


def prepare(files: list[Attachment], render: bool = True,
            reports: list[str] | None = None) -> tuple[list[Attachment], list[str]]:
    """Добавляет PNG к каждому SVG. → (что отправить, проблемы). Метрики рендера — в `reports`, если передан."""
    out, problems = [], []
    for f in files:
        if render and f.name.lower().endswith(".svg"):
            try:
                white = render_svg(f.data)
                out.append(Attachment(f.name[:-4] + ".png", white, "photo"))
                if reports is not None:
                    reports.append(format_report(f.name, analyze_renders(white, render_svg(f.data, background="#000000"))))
            except AttachmentError as e:
                problems.append(f"{f.name}: {e}")
        out.append(f)
    return out, problems


REPORT_LIMIT = 1500   # Agent reports longer than this are sent as an HTML file
SUMMARY_MAX = 600


REPORT_CSS = (
    "*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}"
    "body{margin:0;padding:20px 16px 40px;background:linear-gradient(160deg,#0B1220,#18233A) fixed;"
    "color:#F1F5F9;font:17px/1.55 'Segoe UI Variable Display','Segoe UI',Inter,Arial,sans-serif}"
    "main{max-width:720px;margin:0 auto}"
    "h1{font-size:26px;line-height:1.25;margin:0 0 16px;font-weight:700}"
    "h2{font-size:21px;margin:28px 0 10px;font-weight:600;color:#5EEAD4}"
    "h3,h4{font-size:18px;margin:20px 0 8px;font-weight:600}"
    "p{margin:0 0 12px}ul,ol{margin:0 0 14px;padding-left:22px}li{margin:0 0 6px}"
    ".lead{background:rgba(255,255,255,.07);border-radius:16px;padding:14px 16px;margin:0 0 20px;"
    "border-left:5px solid #FBBF24}.lead p{margin:0}"
    "code{background:rgba(255,255,255,.1);border-radius:6px;padding:1px 6px;font:15px Consolas,monospace;"
    "word-break:break-word}"
    "pre{background:rgba(255,255,255,.07);border-radius:12px;padding:12px;overflow-x:auto;margin:0 0 14px}"
    "pre code{background:none;padding:0;white-space:pre}"
    ".tw{overflow-x:auto;margin:0 0 14px}table{border-collapse:collapse;min-width:100%}"
    "th,td{padding:8px 10px;text-align:left;vertical-align:top;border-bottom:1px solid rgba(255,255,255,.12)}"
    "th{color:#94A3B8;font-weight:600}"
)
_LIST_RE = re.compile(r"([-*•–—]|\d+[.)])\s+")


def _inline(t: str) -> str:
    """Экранирование + **жирный**, *курсив*, `код`. Ссылки остаются текстом: внешних ресурсов в файле нет."""
    t = html_lib.escape(t, quote=False)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    return re.sub(r"(?<![\w*])\*([^*\s][^*]*)\*(?![\w*])", r"<i>\1</i>", t)


def _is_row(t: str) -> bool:
    return t.startswith("|") and t.endswith("|") and t.count("|") >= 2


def _blocks(text: str) -> tuple[str, list[str]]:
    """Простой MD → (заголовок, HTML-блоки)."""
    lines = text.strip().splitlines()
    out: list[str] = []
    para: list[str] = []
    title, i = "", 0

    def flush():
        if para:
            out.append("<p>" + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    while i < len(lines):
        t = lines[i].strip()
        m = re.match(r"(#{1,4})\s+(.*)", t)
        if t.startswith("```"):
            flush()
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            out.append("<pre><code>" + html_lib.escape("\n".join(lines[i + 1:j]), quote=False) + "</code></pre>")
            i = j + 1
        elif m:
            flush()
            lvl = len(m.group(1))
            if lvl == 1 and not title:
                title = m.group(2).strip()
            else:
                out.append(f"<h{max(lvl, 2)}>{_inline(m.group(2))}</h{max(lvl, 2)}>")
            i += 1
        elif _is_row(t):
            flush()
            rows = []
            while i < len(lines) and _is_row(lines[i].strip()):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(set(c) <= set("-: ") for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                head = "".join(f"<th>{_inline(c)}</th>" for c in rows[0])
                body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows[1:])
                out.append(f'<div class="tw"><table><tr>{head}</tr>{body}</table></div>')
        elif _LIST_RE.match(t):
            flush()
            tag = "ol" if t[0].isdigit() else "ul"
            items = []
            while i < len(lines) and _LIST_RE.match(lines[i].strip()):
                items.append(_LIST_RE.sub("", lines[i].strip(), count=1))
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in items) + f"</{tag}>")
        elif not t:
            flush()
            i += 1
        else:
            para.append(t)
            i += 1
    flush()
    return title, out


def report_html(text: str) -> str:
    """Итог агента → автономный HTML: тёмная тема, читается с телефона, без внешних ресурсов.
    Главное сверху: первый абзац — врезкой под заголовком."""
    title, blocks = _blocks(text)
    title = title or "Отчёт агента"
    for k, b in enumerate(blocks):
        if b.startswith("<p>"):
            blocks[k] = f'<div class="lead">{b}</div>'
            break
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{html_lib.escape(title)}</title><style>{REPORT_CSS}</style></head>'
            f'<body><main><h1>{html_lib.escape(title)}</h1>\n' + "\n".join(blocks) + "\n</main></body></html>\n")


def report_summary(text: str) -> str:
    """Короткая выжимка до SUMMARY_MAX символов: целые абзацы/предложения + пометка про файл."""
    plain = [x.strip() for x in text.splitlines() if x.strip() and not x.strip().startswith(("#", "|"))]
    out = ""
    for p in plain:
        p = re.sub(r"^([-*•–—]|\d+[.)])\s+", "", p)
        p = p.replace("**", "").replace("`", "")  # Telegram caption without Markdown formatting
        cand = (out + "\n" + p).strip()
        if len(cand) <= SUMMARY_MAX:
            out = cand
            continue
        room = SUMMARY_MAX - len(out) - 1
        if not out:  # First paragraph itself exceeds the limit — trim at a sentence or word boundary
            cut = p[:SUMMARY_MAX]
            for sep in (". ", "! ", "? "):
                i = cut.rfind(sep)
                if i > 200:
                    cut = cut[:i + 1]
                    break
            else:
                cut = cut.rsplit(" ", 1)[0] + "…"
            out = cut
        elif room > 120:
            out += "\n" + p[:room].rsplit(" ", 1)[0] + "…"
        break
    return (out + "\n\nПолный отчёт — в файле.").strip()


def long_report(text: str) -> tuple[str, Attachment] | None:
    """Длинный итог → (выжимка для чата, HTML-вложение); короткий — None."""
    if len(text) <= REPORT_LIMIT:
        return None
    return report_summary(text), Attachment("Отчёт.html", report_html(text).encode("utf-8"))
