"""Отправленные файлы: всё, что бот прислал владельцу документом, сохраняется в data/files/,
чтобы модель могла потом перечитать собственный результат (инструменты sent_files / sent_read).

Без этого файл существовал только в Telegram, а в истории оставалась пометка «[отправлен файл X]»:
ассистент «сохранял черновик» и через час не мог его найти.
Картинки и карточки не сохраняются — это отрисовка текста, который и так есть в истории.
Индекс: data/files/index.json — [{"ts", "name", "file", "size"}], новые в конце.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from .pdf_reader import legacy_pdf_text as pdf_text

MAX_FILES = 200
MAX_TOTAL = 200 * 1024 * 1024   # Max bytes on disk; oldest files are pruned first
MAX_ONE = 20 * 1024 * 1024      # Larger files are not stored (only a note is added to the index)
TEXT_EXT = {".md", ".txt", ".html", ".htm", ".csv", ".tsv", ".json", ".svg", ".xml", ".py", ".gd", ".toml",
            ".yaml", ".yml", ".ini", ".log", ".css", ".js", ".ts", ".sql"}
AUDIO_EXT = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".flac", ".mp4", ".webm"}
VOICE_DAYS = 30                 # Original owner voice notes: keep at most 30 days...
VOICE_TOTAL = 100 * 1024 * 1024  # ...and at most 100 MB total (oldest pruned first), without evicting documents
LIST_SHOW = 30
CHUNK = 5500                    # Chars per read call: run_tool truncates at 6000
SAFE_RE = re.compile(r"[^\w.\-]+", re.UNICODE)
_ARCHIVE_LOCK = threading.RLock()


class _Text(HTMLParser):
    """HTML → читаемый текст: без style/script, блоки — с новой строки."""
    SKIP = {"style", "script", "head", "title"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "table", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    p.close()
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r" ?\n ?", "\n", text)).strip()


class SentFiles:
    def __init__(self, data_dir: Path, permissions=None):
        self.dir = Path(data_dir) / "files"
        self.index_path = self.dir / "index.json"
        self.permissions = permissions

    # ------------------------------------------------------------------ write
    def _index(self, *, updating=False) -> list[dict]:
        try:
            with _ARCHIVE_LOCK:
                items = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:  # Corrupted index: file list appears empty and the next save() will overwrite it
            if updating and isinstance(e, OSError):
                raise
            logging.getLogger("apogeus.media.sentfiles").warning("index.json не прочитан: %s: %s", type(e).__name__, e)
            return []
        return [x for x in items if isinstance(x, dict) and x.get("name")] if isinstance(items, list) else []

    def _save_index(self, items: list[dict]):
        tmp = self.index_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.index_path)
        finally:
            tmp.unlink(missing_ok=True)

    @contextmanager
    def _writer(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with _ARCHIVE_LOCK, (self.dir / "index.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield  # Closing the file descriptor releases the cross-process lock.

    def save_received_path(self, name: str, data: bytes, now: float | None = None) -> Path | None:
        """Путь к конкретной архивной копии, добавленной этой операцией."""
        rows = self._archive([SimpleNamespace(name=name, data=data)], now, "owner")
        return (self.dir / rows[0]["file"]).absolute() if rows else None

    def save_received(self, name: str, data: bytes, now: float | None = None) -> int:
        """Файл, присланный владельцем в чат: хранится рядом с отправленными, помечен src=owner."""
        return int(self.save_received_path(name, data, now) is not None)

    def received_copy(self, name: str, data: bytes) -> Path | None:
        """Recover the exact copy when an older transport callback returned only a count."""
        hit = self._find(name)
        if hit and hit["name"] == name and hit.get("src") == "owner" and hit.get("size") == len(data):
            path = self.dir / hit["file"]
            if path.resolve().parent == self.dir.resolve():
                try:
                    with path.open("rb") as stream:
                        if stream.read(len(data) + 1) == data:
                            return path.absolute()
                except FileNotFoundError:
                    pass  # The archive may have been pruned since the index read.
        return self.save_received_path(name, data)

    def save_voice(self, name: str, data: bytes, duration: int = 0, now: float | None = None) -> dict | None:
        """Оригинал голосового/аудио/кружка владельца (src=voice) — образец голоса для CosyVoice и т.п.
        → запись индекса (с полем path — полный путь к файлу) или None, если не сохранён (больше 20 МБ)."""
        rows = self._archive([SimpleNamespace(name=name, data=data)], now, "voice", duration=duration)
        return dict(rows[0], path=str((self.dir / rows[0]["file"]).absolute())) if rows else None

    def save(self, files, now: float | None = None, src: str = "", sources: dict | None = None) -> int:
        """Сохранить документы из ответа (Attachment с kind == document). → сколько сохранено.
        sources: {имя PDF: исходный HTML (bytes)} — кладётся рядом, sent_read для PDF отдаёт его текст."""
        return len(self._archive(files, now, src, sources))

    def _archive(self, files, now, src, sources=None, duration=0) -> list[dict]:
        docs = [f for f in files if getattr(f, "kind", "document") == "document" and getattr(f, "name", "")]
        if not docs:
            return []
        now = time.time() if now is None else now
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"{int(now % 1 * 1000):03d}"
        with self._writer():
            items = self._index(updating=True)
            new = []
            written = []
            try:
                for doc in docs:
                    data = doc.data if isinstance(doc.data, bytes) else str(doc.data).encode("utf-8")
                    name = Path(doc.name).name
                    entry = {"ts": round(now), "name": name, "size": len(data), "file": ""}
                    if src:
                        entry["src"] = src
                    if duration:
                        entry["duration"] = int(duration)
                    new.append(entry)
                    if len(data) > MAX_ONE:
                        continue
                    suffix = "-" + SAFE_RE.sub("_", name)[:80]
                    with tempfile.NamedTemporaryFile(dir=self.dir, prefix=stamp + "-", suffix=suffix, delete=False) as out:
                        path = Path(out.name)
                        written.append(path)
                        out.write(data)
                    entry["file"] = path.name
                    html = (sources or {}).get(doc.name)
                    if html is not None and len(html) <= MAX_ONE:
                        source = self.dir / (path.name + ".html")
                        with source.open("xb") as out:
                            written.append(source)
                            out.write(html)
                        entry.update(source=source.name, size=len(data) + len(html))
                items.extend(new)
                kept = self._prune(items, now)
                self._save_index(kept)
            except BaseException:
                for path in written:
                    path.unlink(missing_ok=True)
                raise
            names = {x["file"] for x in kept if x.get("file")}
            for entry in items:
                if entry.get("file") and entry["file"] not in names:
                    self._drop(entry)
            return [x for x in new if x["file"] in names]

    def _drop(self, old: dict):
        for gone in (old.get("file"), old.get("source")):
            try:
                if gone:
                    (self.dir / gone).unlink()
            except OSError:
                pass  # Intentional: file already deleted or locked; remove from index anyway, space frees up later

    def _prune(self, items: list[dict], now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        # Voice notes have their own TTL and quota so audio never evicts documents or grows unbounded
        voice_total = sum(x.get("size", 0) for x in items if x.get("src") == "voice" and x.get("file"))
        kept = []
        for x in items:
            if x.get("src") == "voice" and (now - x.get("ts", 0) > VOICE_DAYS * 86400 or voice_total > VOICE_TOTAL):
                if x.get("file"):
                    voice_total -= x.get("size", 0)
                continue
            kept.append(x)
        items = kept
        total = sum(x.get("size", 0) for x in items if x.get("file"))
        while items and (len(items) > MAX_FILES or total > MAX_TOTAL):
            old = items.pop(0)
            if old.get("file"):
                total -= old.get("size", 0)
        return items

    # ------------------------------------------------------------------ read (model tools)
    def list_text(self, query: str = "") -> str:
        q = query.strip().lower()
        items = [x for x in self._index() if not q or q in x["name"].lower()]
        if not items:
            return "Отправленных файлов нет" + (f" с «{query.strip()}» в имени" if q else "") + "."
        lines = []
        for x in reversed(items[-LIST_SHOW:]):
            when = time.strftime("%d.%m %H:%M", time.localtime(x.get("ts", 0)))
            gone = "" if x.get("file") else " (не сохранён: больше 20 МБ)"
            who = {"owner": ", прислал владелец", "voice": ", голосовое владельца (оригинал, хранится "
                   f"{VOICE_DAYS} дней)"}.get(x.get("src"), "")
            lines.append(f"- {x['name']} — {when}, {x.get('size', 0)} байт{who}{gone}")
        more = f"\n…и ещё {len(items) - LIST_SHOW} старше" if len(items) > LIST_SHOW else ""
        return "Файлы: которые ты отправлял владельцу и которые он прислал в чат (новые сверху):\n" \
            + "\n".join(lines) + more

    def _find(self, name):
        items = [x for x in self._index() if x.get("file")]
        return (next((x for x in reversed(items) if x["name"].casefold() == name.casefold()), None)
                or next((x for x in reversed(items) if name.casefold() in x["name"].casefold()), None))

    def pdf(self, args: str, *, search=False) -> str:
        """Читает только сохранённое вложение. Имя может содержать пробелы."""
        parts = [s.strip() for s in args.split("|")]
        usage = ("pdf_find имя.pdf | фраза [| первая страница]" if search else
                 "pdf_read имя.pdf [| страница [| смещение в странице]]")
        try:
            if not parts[0] or len(parts) > 3 or (search and (len(parts) < 2 or not parts[1])):
                raise ValueError
            page = int(parts[2 if search else 1]) if len(parts) > (2 if search else 1) else 1
            offset = int(parts[2]) if not search and len(parts) == 3 else 0
            if page < 1 or offset < 0:
                raise ValueError
        except ValueError:
            return f"Формат: {usage}"
        hit = self._find(parts[0])
        if not hit or not hit["name"].lower().endswith(".pdf"):
            return "PDF не найден среди сохранённых вложений. Список — sent_files."
        return self._pdf_fragment(hit, page, parts[1] if search else "", offset)

    def _pdf_fragment(self, hit, page, query, offset):
        from .pdf_reader import PDFBackendRequired, find_pdftotext, read_pdf
        from ..modsystem.responses import ConfirmText
        from ..permissions import Action, Level, Risk

        path = self.dir / hit["file"]

        def fragment(external=False):
            if not path.is_file() or path.resolve().parent != self.dir.resolve():
                return "Сохранённый PDF недоступен."
            part = read_pdf(path, page=page, query=query, offset=offset, allow_external=external)
            return f"### {hit['name']}\n{part}"
        try:
            return fragment()
        except PDFBackendRequired as exc:
            helper = find_pdftotext()
            if not helper or self.permissions is None:
                return f"{hit['name']}: {exc}. Для расширенного чтения нужен локальный pdftotext."
            action = Action("pdf.read", Level.ASK, f"прочитать вложение «{hit['name']}» программой pdftotext",
                            lambda: fragment(True), risk=Risk.MEDIUM, fingerprint=str(helper) + "|" + hit["file"])
            result = self.permissions.submit(action)
            if result.pending_id is not None:
                return ConfirmText(result.text, result.pending_id, "Прочитать")
            return result.text
        except (OSError, ValueError) as exc:
            return f"{hit['name']}: {exc}"

    def read_text(self, args: str) -> str:
        """args: «имя [с N]» — последний файл с таким именем (или с подстрокой в имени), с символа N."""
        m = re.match(r"^(.*?)(?:\s+с\s+(\d+))?\s*$", args.strip())
        name, start = (m.group(1).strip(), int(m.group(2) or 0)) if m else (args.strip(), 0)
        if not name:
            return "Укажи имя файла: sent_read report.md (список — sent_files)."
        hit = self._find(name)
        if hit is None:
            return f"Среди файлов нет «{name}». Список — sent_files."
        ext = Path(hit["name"]).suffix.lower()
        try:
            if hit.get("source"):  # Generated PDF: read text from its original HTML source
                text = html_text((self.dir / hit["source"]).read_bytes().decode("utf-8", "replace"))
            elif ext == ".pdf":    # Owner-uploaded PDF: read extracted text
                if not start:
                    return self._pdf_fragment(hit, 1, "", 0)
                text = pdf_text((self.dir / hit["file"]).read_bytes())
                if not text:
                    return f"{hit['name']}: текст из PDF не извлёкся (скан или нестандартные шрифты)."
            elif hit.get("src") == "voice" or ext in AUDIO_EXT:
                when = time.strftime("%d.%m %H:%M", time.localtime(hit.get("ts", 0)))
                path = self.dir / hit["file"]
                if not path.is_file():
                    return f"{hit['name']}: файл пропал с диска."
                dur = f", {hit['duration']} с" if hit.get("duration") else ""
                return (f"{hit['name']} ({when}{dur}, {hit.get('size', 0)} байт) — аудио, текстом не читается; "
                        f"расшифровка — в истории разговора. Файл (образец голоса, например для CosyVoice): "
                        f"{path.resolve()}")
            elif ext not in TEXT_EXT:
                when = time.strftime("%d.%m %H:%M", time.localtime(hit.get("ts", 0)))
                return f"{hit['name']} ({when}) — не текстовый файл, прочитать его нельзя."
            else:
                text = (self.dir / hit["file"]).read_bytes().decode("utf-8", "replace")
        except OSError:
            return f"{hit['name']}: файл пропал с диска."
        part = text[start:start + CHUNK]
        tail = (f"\n…(показано {start}–{start + len(part)} из {len(text)} симв.; дальше: "
                f"sent_read {hit['name']} с {start + len(part)})") if start + len(part) < len(text) else ""
        return f"### {hit['name']}\n{part}{tail}"
