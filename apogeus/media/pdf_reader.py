"""Bounded text-layer access to owner PDFs. Page numbers are physical, starting at one."""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path

from apogeus.runtime.childenv import child_env

MAX_INPUT = 20 * 1024 * 1024
MAX_STREAM = 1024 * 1024
MAX_DECODED = 4 * MAX_STREAM
MAX_SCAN = 32
CHUNK = 5500
CONTEXT_CHARS = 16000
MAX_HITS = 8
_REF = rb"(\d{1,8})\s+(\d{1,5})\s+R\b"
_TOKEN = re.compile(rb"%[^\r\n]*|\((?:\\(?:\r\n|[\s\S])|[^\\()])*+\)|/[^\s/()<>\[\]%]+|"
                    rb"[^\s/()<>\[\]%]+|[^\s]")


class PDFBackendRequired(ValueError):
    """The built-in reader cannot establish text or pagination for this PDF."""


def _require(condition):
    if not condition:
        raise PDFBackendRequired("Для этой структуры PDF нужен расширенный читатель pdftotext.")


def _ref(obj, name):
    match = re.search(rb"/" + name + rb"\s+" + _REF, obj)
    _require(match)
    return int(match[1]), int(match[2])


class _ClassicPDF:
    """Classic xref and flat page trees from ReportLab or the supported Qt PDF writer."""
    def __init__(self, data):
        self.qt = b"ReportLab" not in data[:256]
        self.data = data
        self.offsets = {}
        self.maps = {}
        self.remaining = MAX_DECODED
        end = re.search(rb"startxref\s+(\d{1,10})\s+%%EOF\s*\Z", data[-1024:])
        _require(end)
        position = int(end[1])
        visited = set()
        root = None
        while True:
            _require(0 <= position < len(data) and position not in visited and len(visited) < 16)
            visited.add(position)
            _require(data.startswith(b"xref", position))
            trailer = data.find(b"trailer", position, position + MAX_STREAM)
            _require(trailer != -1)
            lines = iter(data[position + 4:trailer].splitlines())
            for line in lines:
                if not line.strip():
                    continue
                header = re.fullmatch(rb"(\d{1,8})\s+(\d{1,5})", line.strip())
                _require(header and len(self.offsets) + int(header[2]) <= 20000)
                for number in range(int(header[1]), int(header[1]) + int(header[2])):
                    entry = re.fullmatch(rb"(\d{10}) (\d{5}) ([nf])\s*", next(lines, b""))
                    _require(entry)
                    # Incremental revisions of an object supersede the entire older entry.
                    self.offsets.setdefault(number, (int(entry[1]), int(entry[2]), entry[3]))
            trailer_end = data.find(b"startxref", trailer, trailer + 8192)
            _require(trailer_end != -1)
            attrs = data[trailer:trailer_end]
            _require(b"/Encrypt" not in attrs and b"/XRefStm" not in attrs)
            if self.qt and root is None:
                info = _ref(attrs, b"Info")
            root = root or _ref(attrs, b"Root")
            prev = re.search(rb"/Prev\s+(\d{1,10})\b", attrs)
            if not prev:
                break
            position = int(prev[1])
        if self.qt:
            metadata = self.object(info)
            for key, prefix in ((b"Creator", "wkhtmltopdf "), (b"Producer", "Qt ")):
                _require(b"/" + key + b" (\xfe\xff" + prefix.encode("utf-16-be") in metadata)
        pages = self.object(_ref(self.object(root), b"Pages"))
        kids = re.search(rb"/Kids\s*\[([^]]*)\]", pages)
        count = re.search(rb"/Count\s+(\d{1,6})\b", pages)
        _require(kids and count)
        self.pages = [(int(n), int(g)) for n, g in re.findall(_REF, kids[1])]
        _require(len(self.pages) == int(count[1]) and self.pages)

    def object(self, ref, stream=False):
        offset, generation, flag = self.offsets.get(ref[0], (-1, -1, b"f"))
        _require(flag == b"n" and generation == ref[1] and 0 <= offset < len(self.data))
        header = re.match(rb"%d\s+%d\s+obj\b\s*" % ref, self.data[offset:offset + 48])
        _require(header)
        pos = offset + header.end()
        if not stream:
            end = self.data.find(b"endobj", pos, pos + 65536)
            _require(end != -1)
            return self.data[pos:end]
        start = re.compile(rb"\bstream\r?\n").search(self.data, pos, pos + 8192)
        _require(start)
        attrs = self.data[pos:start.start()]
        length = re.search(rb"/Length\s+(\d{1,8})\b", attrs)
        _require(length)
        size = int(length[1])
        if re.match(rb"\s+\d{1,5}\s+R\b", attrs[length.end():]):
            direct = self.object(_ref(attrs, b"Length")).strip()
            _require(re.fullmatch(rb"\d{1,8}", direct))
            size = int(direct)
        _require(size <= MAX_STREAM)
        raw = self.data[start.end():start.end() + size]
        end = start.end() + len(raw)
        _require(self.data[end:end + 12].lstrip().startswith(b"endstream"))
        filters = re.search(rb"/Filter\s*(\[[^]]*\]|/\w+)", attrs)
        names = re.findall(rb"/(\w+)", filters[1]) if filters else []
        limit = min(MAX_STREAM, self.remaining)
        for name in names:
            if name == b"ASCII85Decode":
                _require(len(raw) < MAX_STREAM)
                # The 'z' abbreviation can encode four bytes in a single byte.
                _require(len(raw) + raw.count(b"z") * 3 <= MAX_STREAM)
                try:
                    raw = base64.a85decode(raw.strip(), adobe=True)
                except ValueError as exc:
                    raise PDFBackendRequired("Неподдерживаемый поток ASCII85.") from exc
            elif name == b"FlateDecode":
                decoder = zlib.decompressobj()
                try:
                    raw = decoder.decompress(raw, limit + 1)
                except zlib.error as exc:
                    raise PDFBackendRequired("Не удалось распаковать поток PDF.") from exc
                _require(decoder.eof and len(raw) <= limit)
            else:
                _require(False)
        _require(len(raw) <= limit)
        self.remaining -= len(raw)
        return raw

    def font(self, ref):
        if ref not in self.maps:
            obj = self.object(ref)
            mapping = {}
            if b"/ToUnicode" in obj:
                cmap = self.object(_ref(obj, b"ToUnicode"), stream=True)
                if self.qt:
                    _require(b"/Subtype /Type0" in obj and b"/Encoding /Identity-H" in obj)
                    self.maps[ref] = _qt_font(cmap)
                    return self.maps[ref]
                _require(b"beginbfchar" in cmap and b"beginbfrange" not in cmap)
                for block in cmap.split(b"beginbfchar")[1:]:
                    pairs, terminator, _ = block.partition(b"endbfchar")
                    _require(terminator)
                    for src, dst in re.findall(rb"<([A-Fa-f0-9]+)>\s*<([A-Fa-f0-9]+)>", pairs):
                        _require(len(src) == 2 and len(dst) in (4, 8))
                        try:
                            mapping[int(src, 16)] = bytes.fromhex(dst.decode("ascii")).decode("utf-16-be")
                        except UnicodeError as exc:
                            raise PDFBackendRequired("Неподдерживаемая карта шрифта.") from exc
                _require(mapping)
            else:
                _require(not self.qt and b"/WinAnsiEncoding" in obj and b"/Subtype /Type1" in obj)
            self.maps[ref] = mapping
        return self.maps[ref]

    def page(self, index):
        obj = self.object(self.pages[index])
        _require(re.search(rb"/Type\s*/Page\b", obj))
        raw = self.object(_ref(obj, b"Contents"), stream=True)
        if self.qt:
            resources = self.object(_ref(obj, b"Resources"))
            fonts_dict = re.search(rb"/Font\s*<<([^<>]*)>>", resources)
            _require(fonts_dict)
            fonts = {name: (int(n), int(g)) for name, n, g in re.findall(rb"/(F\d+)\s+" + _REF, fonts_dict[1])}
            return _qt_page(raw, fonts, self.font)
        resources = self.object(_ref(obj, b"Font"))
        fonts = {name: (int(n), int(g)) for name, n, g in
                 re.findall(rb"/([^\s/<>]+)\s+" + _REF, resources)}
        font = prev = last = b""
        lines = []
        for idx, match in enumerate(_TOKEN.finditer(raw)):
            _require(idx < 100000)
            t = match[0]
            if t.startswith(b"%"):
                continue
            # Form XObjects, inline images and other text-showing operators need a full parser.
            _require(t not in (b"Do", b"BI", b"TJ", b"'", b'"', b"(", b")"))
            if t == b"Tf":
                font = prev.lstrip(b"/")
            elif t == b"Tj":
                _require(last.startswith(b"(") and font in fonts)
                string = _ESCAPE.sub(_unescape, last[1:-1])
                mapping = self.font(fonts[font])
                if mapping:
                    _require(all(c in mapping for c in string))
                    lines.append("".join(mapping[c] for c in string))
                else:
                    lines.append(string.decode("cp1252", "replace"))
            prev, last = last, t
        return "\n".join(lines)


def _qt_font(cmap):
    """Qt maps two-byte glyph IDs to explicit UTF-16 values or contiguous BMP ranges."""
    _require(re.search(rb"1\s+begincodespacerange\s+<0000>\s+<[fF]{4}>\s+endcodespacerange", cmap)
             and b"beginbfchar" not in cmap and b"usecmap" not in cmap and len(cmap) <= 65536)
    mapping = {}
    source = rb"<([a-fA-F0-9]{4})>"
    entry = re.compile(source + rb"\s*" + source + rb"\s*(?:<([a-fA-F0-9]{4})>|\[([^][]*)\])\s*")
    for block in cmap.split(b"beginbfrange")[1:]:
        ranges, end, _ = block.partition(b"endbfrange")
        _require(end)
        ranges = ranges.strip()
        pos = 0
        while pos < len(ranges):
            part = entry.match(ranges, pos)
            _require(part)
            first, final = int(part[1], 16), int(part[2], 16)
            count = final - first + 1
            _require(0 < count <= 4096 - len(mapping))
            if part[3]:
                base = int(part[3], 16)
                _require(base + count <= 65536)
                values = [(base + i).to_bytes(2, "big") for i in range(count)]
            else:
                terms = re.findall(rb"<([A-Fa-f0-9]{4}(?:[A-Fa-f0-9]{4})?)>", part[4])
                _require(len(terms) == count and re.fullmatch(rb"(?:\s*<[A-Fa-f0-9]{4}(?:[A-Fa-f0-9]{4})?>)*\s*", part[4]))
                values = [bytes.fromhex(t.decode("ascii")) for t in terms]
            for key, value in enumerate(values, first):
                _require(key not in mapping)
                try:
                    mapping[key] = value.decode("utf-16-be")
                except UnicodeError as exc:
                    raise PDFBackendRequired("Неподдерживаемая карта шрифта Qt.") from exc
            pos = part.end()
    _require(mapping)
    return mapping


_NUMBER = rb"-?\d{1,8}(?:\.\d{1,12})?"
_QT_FONT = re.compile(rb"/(F\d+)\s+" + _NUMBER + rb" Tf 1 0 0 -1 0 0 Tm")
_QT_GLYPH = re.compile(rb"(" + _NUMBER + rb") (" + _NUMBER + rb") Td <([0-9A-Fa-f]{4})> Tj")
_QT_DRAW = {b"CS", b"J", b"S", b"SCN", b"W*", b"cs", b"d", b"gs", b"h", b"j", b"l", b"m", b"n", b"scn", b"w"}


def _qt_page(raw, fonts, font_lookup):
    """Handle the unrotated Qt glyph runs. A new baseline starts a new physical line."""
    # Qt uses diagonal graphics transforms around glyph runs, with translations for page offsets.
    matrix = (1., 1., 0., 0.)
    stack = []
    out = []
    previous_line = None
    active = first = False
    mapping = None
    _require(raw.count(b"\n") < 30000)
    for line in raw.split(b"\n"):
        _require(len(line) < 4096)
        line = line.strip()
        if not line:
            continue
        if line == b"BT":
            _require(not active)
            active = first = True
            mapping = None
        elif line == b"ET":
            _require(active and mapping)
            active = False
        elif active:
            if mapping is None:
                style = _QT_FONT.fullmatch(line)
                _require(style and style[1] in fonts)
                mapping = font_lookup(fonts[style[1]])
                continue
            glyph = _QT_GLYPH.fullmatch(line)
            _require(glyph and int(glyph[3], 16) in mapping)
            dx, dy = float(glyph[1]), float(glyph[2])
            if first:
                baseline = round(matrix[3] - dy * matrix[1], 4)
                if previous_line is not None and previous_line != baseline:
                    out.append("\n")
                previous_line = baseline
                first = False
            else:
                _require(dy == 0 and dx >= 0)
            out.append(mapping[int(glyph[3], 16)])
        else:
            args = []
            for token in line.split():
                if token == b"q":
                    _require(len(stack) < 64)
                    stack.append(matrix)
                elif token == b"Q":
                    _require(stack)
                    matrix = stack.pop()
                elif token == b"cm":
                    _require(len(args) == 6 and all(re.fullmatch(_NUMBER, x) for x in args))
                    a, b, c, d, x, y = map(float, args)
                    _require(a > 0 and b == c == 0 and d != 0)
                    sx, sy, tx, ty = matrix
                    matrix = sx * a, sy * d, tx + sx * x, ty + sy * y
                    _require(all(abs(value) <= 1e12 for value in matrix))
                elif token not in _QT_DRAW:
                    _require(token.startswith(b"/") or re.fullmatch(_NUMBER, token) or token in (b"[]", b"[", b"]"))
                    args.append(token)
                    continue
                args.clear()
            _require(not args)
    _require(not active and not stack)
    return "".join(out)


_ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n|[\s\S])")
_ESCAPED = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f",
            b"\r": b"", b"\n": b"", b"\r\n": b""}


def _unescape(match):
    value = match[1]
    if value[:1] in b"01234567":
        return bytes([int(value, 8) % 256])
    return _ESCAPED.get(value, value)


def legacy_pdf_text(data: bytes) -> str:
    """Best-effort literal strings from old simple PDFs without reliable page labels."""
    if len(data) > MAX_INPUT or b"/ToUnicode" in data or b"/Encrypt" in data:
        return ""
    output = []
    remaining = MAX_DECODED
    position = 0
    for _ in range(512):
        begin = re.compile(rb"\bstream\r?\n").search(data, position)
        if not begin:
            break
        end = data.find(b"endstream", begin.end())
        if end == -1:
            break
        position = end + len(b"endstream")
        if end - begin.end() > MAX_STREAM:
            continue
        raw = data[begin.end():end]
        limit = min(MAX_STREAM, remaining)
        try:
            decoder = zlib.decompressobj()
            unpacked = decoder.decompress(raw, limit + 1)
            if not decoder.eof:
                return ""
            raw = unpacked
        except zlib.error:
            pass
        if len(raw) > limit:
            return ""
        remaining -= len(raw)
        if b"BT" not in raw:
            continue
        active = False
        array = None
        last = b""
        line = []
        for i, match in enumerate(_TOKEN.finditer(raw)):
            if i >= 100000:
                return ""
            token = match[0]
            if token == b"BT":
                active, array, line, last = True, None, [], b""
            elif token == b"ET" and active:
                output.append("".join(line))
                active = False
            elif active:
                if token == b"[":
                    array = []
                elif token.startswith(b"("):
                    last = _ESCAPE.sub(_unescape, token[1:-1])
                    if array is not None:
                        array.append(last)
                elif token == b"Tj":
                    line.append(last.decode("latin-1"))
                    last = b""
                elif token == b"TJ" and array is not None:
                    line.append(b"".join(array).decode("latin-1"))
                    array = None
    return "\n".join(output).strip()


def find_pdftotext():
    """Find a system installation without starting an external process."""
    if os.name == "nt":
        for key in ("ProgramW6432", "ProgramFiles"):
            if os.environ.get(key):
                bundled = Path(os.environ[key]) / "Git/mingw64/bin/pdftotext.exe"
                if bundled.is_file():
                    return str(bundled)
    binary = "pdftotext.exe" if os.name == "nt" else "pdftotext"
    for folder in os.get_exec_path():
        if os.path.isabs(folder):
            found = shutil.which(os.path.join(folder, binary))
            if found:
                return found
    return None


def _external(data, exe, page, last):
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "document.pdf"
        pdf.write_bytes(data)
        argv = [exe, "-f", str(page), "-l", str(last), "-enc", "UTF-8", str(pdf), "-"]
        with subprocess.Popen(argv, cwd=tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=child_env(python=False),
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            expired = threading.Event()

            def terminate():
                expired.set()
                proc.kill()

            timer = threading.Timer(8, terminate)
            timer.start()
            try:
                raw = proc.stdout.read(MAX_DECODED + 1)
                if len(raw) > MAX_DECODED:
                    proc.kill()
                    raise ValueError("Текст PDF превышает лимит извлечения.")
                code = proc.wait()
                if expired.is_set():
                    raise ValueError("Превышено время чтения PDF.")
                if code:
                    raise ValueError("pdftotext не смог прочитать указанные страницы PDF.")
            finally:
                timer.cancel()
                timer.join()
        if not raw:
            return []
        pages = raw.decode("utf-8").replace("\r\n", "\n").split("\f")
        if not pages[-1].strip():
            pages.pop()
        return pages


def _read_data(path: Path) -> bytes:
    with Path(path).open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > MAX_INPUT:
            raise ValueError("PDF превышает лимит 20 МиБ.")
        data = stream.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise ValueError("PDF превышает лимит 20 МиБ.")
    if b"%PDF-" not in data[:1024]:
        raise ValueError("Текст не извлёкся: неверный формат PDF.")
    return data


@dataclass(frozen=True)
class PDFExcerpt:
    text: str
    limitation: str = ""


def document_context(path: Path, *, limit: int = CONTEXT_CHARS, helper: str | None = None) -> PDFExcerpt:
    """Text for the first model turn. Only an authorized caller may supply the helper executable."""
    data = _read_data(path)
    if helper:
        pages = _external(data, helper, 1, MAX_SCAN + 1)
        count = len(pages)  # includes one look-ahead page for longer documents
        contents = iter(pages)
    else:
        doc = _ClassicPDF(data)
        count = len(doc.pages)
        contents = (doc.page(i) for i in range(count))

    left = min(limit, CONTEXT_CHARS)
    parts = []
    empty = []
    continuation = ""
    for number in range(1, min(count, MAX_SCAN) + 1):
        page = next(contents).strip()
        if not page:
            empty.append(str(number))
            continue
        label = f"Страница {number}\n"
        size = max(0, left - len(label) - (2 if parts else 0))
        if size:
            part = page[:size]
            parts.append(label + part)
            left = size - len(part)
        if size < len(page):
            continuation = f"Продолжение на странице {number} со смещения {size}."
            break
    else:
        if count > MAX_SCAN:
            continuation = f"Продолжение со страницы {MAX_SCAN + 1}."
    notes = []
    if empty:
        notes.append(f"Без текстового слоя: стр. {', '.join(empty)}. OCR не выполнялся.")
    elif not count:
        notes.append("Текстовый слой не найден. OCR не выполнялся.")
    if continuation:
        notes.append("Прочитан фрагмент. " + continuation)
    return PDFExcerpt("\n\n".join(parts), " ".join(notes))


def read_pdf(path: Path, *, page: int = 1, query: str = "", offset: int = 0, allow_external: bool = False) -> str:
    """Read one page, or search a bounded window beginning at page. OCR is not performed.

    PDFBackendRequired signals that the caller can offer the owner's permission for pdftotext.
    """
    if type(page) is not int or not 1 <= page <= 100000 or type(offset) is not int or offset < 0:
        raise ValueError("Некорректная страница или смещение PDF.")
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("Поисковый запрос PDF должен содержать не более 200 символов.")
    query = " ".join(query.split())
    data = _read_data(path)
    # One look-ahead page identifies whether more results can exist.
    last = page + MAX_SCAN if query else page
    try:
        doc = _ClassicPDF(data)
        indices = range(page - 1, min(last, len(doc.pages)))
        more = bool(query and last <= len(doc.pages))
        pages = [doc.page(i) for i in indices if not more or i + 1 < last]
    except PDFBackendRequired:
        exe = find_pdftotext() if allow_external else None
        if not exe:
            # A legacy, non-paginated extract is useful only for the default first read.
            if page == 1 and not query and b"/ToUnicode" not in data and b"startxref" not in data:
                simple = legacy_pdf_text(data)
                if simple:
                    part = simple[offset:offset + CHUNK]
                    tail = f"\nПродолжение со смещения {offset + len(part)}." if offset + len(part) < len(simple) else ""
                    return "Текст PDF без подтверждённых номеров страниц.\n" + part + tail
            raise
        pages = _external(data, exe, page, last)
        more = len(pages) > MAX_SCAN
        pages = pages[:MAX_SCAN]
    if not pages:
        return f"Страница {page} за пределами документа."
    if not query:
        text = pages[0].strip()
        if not text:
            return f"Страница {page}: текстовый слой пуст. OCR не выполнялся."
        part = text[offset:offset + CHUNK]
        tail = f"\nПродолжение на странице {page} со смещения {offset + len(part)}." if offset + len(part) < len(text) else ""
        return f"Страница {page}\n{part}{tail}"
    hits = []
    seen_empty = False
    next_page = None
    pattern = re.compile(re.escape(query), re.I)
    for number, content in enumerate(pages, start=page):
        line = " ".join(content.split())
        seen_empty |= not line
        found = pattern.search(line)
        if found:
            hits.append(f"Страница {number} · {line[max(0, found.start()-80):found.end()+120]}")
            if len(hits) == MAX_HITS:
                if more or number < page + len(pages) - 1:
                    next_page = number + 1
                break
    if not hits:
        hits.append(f"Совпадений на страницах {page}–{page + len(pages) - 1} нет.")
    if seen_empty:
        hits.append("Есть страницы без текстового слоя. OCR не выполнялся.")
    if more or next_page:
        hits.append(f"Продолжение поиска со страницы {next_page or page + len(pages)}.")
    return "\n".join(hits)
