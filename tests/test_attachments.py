"""Вложения: разбор ответа модели, безопасность рендера, сам рендер (если есть браузер)."""
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from apogeus.media import attachments as att
from apogeus.app import App
from apogeus.llm.providers import EchoProvider

SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
       '<rect width="64" height="64" fill="#ff0000"/></svg>')


def quiet_home(path):
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


class ExtractTests(unittest.TestCase):
    def test_block_becomes_file(self):
        text = f"Держи аватар.\n\n```svg\n{SVG}\n```\n@attach apogeus.svg\n\nЕсли не понравится — поправлю."
        clean, files, problems = att.extract(text)
        self.assertEqual([f.name for f in files], ["apogeus.svg"])
        self.assertEqual(files[0].data.decode(), SVG)
        self.assertNotIn("<svg", clean)
        self.assertIn("[файл apogeus.svg]", clean)
        self.assertIn("поправлю", clean)
        self.assertEqual(problems, [])

    def test_disallowed_type_and_path(self):
        for name in ("evil.exe", "a.bat", "x"):
            _, files, problems = att.extract(f"```\nhi\n```\n@attach {name}")
            self.assertEqual(files, [], name)
        # A path in the filename fails the regex entirely — block stays as plain text
        clean, files, _ = att.extract("```\nhi\n```\n@attach ../../a.txt")
        self.assertEqual(files, [])

    def test_code_block_without_attach_untouched(self):
        text = "```python\nprint(1)\n```"
        self.assertEqual(att.extract(text)[0], text)

    def test_external_refs_rejected(self):
        for bad in ('<image href="https://x.y/a.png"/>', '<use xlink:href="//evil/s.svg#a"/>',
                    '<style>@import url(http://x)</style>', 'fill="url(https://x/y)"'):
            with self.assertRaises(att.AttachmentError, msg=bad):
                att.render_svg(f'<svg xmlns="http://www.w3.org/2000/svg">{bad}</svg>'.encode(), browser="none")


def make_png(w, h, pixel, ctype=2, ftype=0):
    """Минимальный PNG; pixel(x, y) → кортеж каналов. ftype — фильтр строк (0 или 1=Sub)."""
    ch = {2: 3, 6: 4}[ctype]
    raw = b""
    for y in range(h):
        row = bytes(v for x in range(w) for v in pixel(x, y))
        if ftype == 1:
            row = bytes((row[i] - (row[i - ch] if i >= ch else 0)) & 255 for i in range(len(row)))
        raw += bytes([ftype]) + row

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def composite(bg, w=16, h=16):
    """Левая половина — красный полупрозрачный (α=0.5), правая — пусто, на фоне bg."""
    def px(x, y):
        if x < w // 2:
            return tuple(round(255 * c * 0.5 + b * 0.5) for c, b in zip((1, 0, 0), (bg,) * 3))
        return (bg, bg, bg)
    return make_png(w, h, px)


class AnalyzeTests(unittest.TestCase):
    def test_metrics_from_two_backgrounds(self):
        m = att.analyze_renders(composite(255), composite(0), points=[(0.25, 0.5), (0.75, 0.5)], grid=4)
        self.assertEqual(m["opaque"], 0.0)       # alpha=0.5 is not opaque (threshold > 0.5)
        self.assertEqual(m["covered"], 0.5)
        left, right = m["points"]
        self.assertAlmostEqual(left["alpha"], 0.5, places=1)
        self.assertEqual(left["color"], "#ff0000")
        self.assertIsNone(right["color"])
        self.assertEqual(sorted({x for x, _ in m["empty"]}), [2, 3])
        self.assertEqual(len(m["empty"]), 8)

    def test_fully_opaque_and_empty(self):
        full = lambda bg: make_png(8, 8, lambda x, y: (0, 128, 255), ctype=2)
        m = att.analyze_renders(full(255), full(0), grid=2)
        self.assertEqual(m["opaque"], 1.0)
        self.assertEqual(m["empty"], [])
        self.assertEqual(m["points"][4]["color"], "#0080ff")
        blank = lambda bg: make_png(8, 8, lambda x, y: (bg, bg, bg))
        m = att.analyze_renders(blank(255), blank(0), grid=2)
        self.assertEqual(m["covered"], 0.0)
        self.assertIn("полностью пустой", att.format_report("a.svg", m))

    def test_png_filters_and_rgba(self):
        px = lambda x, y: (x * 10, y * 10, 5, 255)
        for f in (0, 1):
            w, h, rows, ch = att.decode_png(make_png(6, 4, px, ctype=6, ftype=f))
            self.assertEqual((w, h, ch), (6, 4, 4))
            self.assertEqual(tuple(rows[3][5 * 4:5 * 4 + 4]), (50, 30, 5, 255))

    def test_bad_png(self):
        for bad in (b"", b"not a png", make_png(2, 2, lambda x, y: (0, 0, 0))[:-30]):
            with self.assertRaises(att.AttachmentError):
                att.decode_png(bad)

    def test_bad_background_rejected(self):
        with self.assertRaises(att.AttachmentError):
            att.render_svg(SVG.encode(), background="red;}</style>", browser="none")

    def test_report_text(self):
        m = att.analyze_renders(composite(255), composite(0), points=[(0.25, 0.5), (0.75, 0.5)], grid=4)
        text = att.format_report("a.svg", m)
        self.assertIn("a.svg", text)
        self.assertIn("#ff0000", text)
        self.assertIn("пусто", text)
        self.assertIn("3,1", text)


@unittest.skipUnless(att.find_browser(), "нет Edge/Chrome")
class RenderTests(unittest.TestCase):
    def test_render_png(self):
        png = att.render_svg(SVG.encode(), size=64)
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_real_render_metrics(self):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
               '<rect width="32" height="64" fill="#ff0000"/></svg>').encode()
        reports = []
        files, problems = att.prepare([att.Attachment("a.svg", svg)], reports=reports)
        self.assertEqual(problems, [])
        self.assertEqual(len(reports), 1)
        self.assertIn("#ff0000", reports[0])
        self.assertIn("пусто", reports[0])


PAGES = ('<html><head><title>Памятка Helion</title><style>.page{height:297mm;background:#0B1220;color:#eee}'
         '</style></head><body><div class="page"><h1>A</h1></div><div class="page"><h1>B</h1></div></body></html>')
PAGES_BAD = PAGES.replace("<h1>B</h1>", "<h1>B</h1>" + "<p>строка</p>" * 150)


class PdfSourceTests(unittest.TestCase):
    def test_extract_pdf_is_source_not_file_message(self):
        clean, files, problems = att.extract(f"Вот.\n```html\n{PAGES}\n```\n@attach helion.pdf\nГотово.")
        self.assertEqual(problems, [])
        self.assertEqual([(f.name, f.kind) for f in files], [("helion.pdf", att.PDF_SRC)])
        self.assertNotIn("helion", clean)  # Do not expose the filename to the owner
        self.assertNotIn("<html", clean)

    def test_unsafe_html_rejected(self):
        for bad in ('<img src="https://x.y/a.png">', "<script>1</script>", "<iframe src=a></iframe>",
                    '<style>@font-face{src:url(http://x/f.woff)}</style>', '<link rel="stylesheet" href="a.css">'):
            with self.assertRaises(att.AttachmentError, msg=bad):
                att.prepare_html(f"<html><head></head><body>{bad}</body></html>")
        att.prepare_html('<body><img src="data:image/png;base64,AAAA"></body>')  # data: URIs are allowed

    def test_prepare_html_base_css_first(self):
        out = att.prepare_html("<html><head><style>@page{margin:5mm}</style></head><body>x</body></html>")
        self.assertLess(out.index("size:A4"), out.index("margin:5mm"))  # Document's own styles come later
        self.assertIn("print-color-adjust", att.prepare_html("<p>без html-обёртки</p>"))

    def test_title_and_names(self):
        self.assertEqual(att.pdf_title(PAGES, "x.pdf"), "Памятка Helion")
        self.assertEqual(att.pdf_title("<p>a</p>", "helion_lore.pdf"), "helion lore")
        self.assertEqual(att.safe_pdf_name('a/b:c?'), "a b c.pdf")

    def test_pages_and_layout_logic(self):
        fake = b"%PDF-1.4 /Type /Pages /Count 2 /Type /Page /Type /Page"
        self.assertEqual(att.pdf_pages(fake), 2)
        self.assertEqual(att.pdf_layout_problems(PAGES, fake), [])
        self.assertTrue(att.pdf_layout_problems(PAGES, fake + b" /Type /Page"))   # More rendered pages than blocks
        self.assertTrue(att.pdf_layout_problems(PAGES, b"junk"))


@unittest.skipUnless(att.find_browser(), "нет Edge/Chrome")
class PdfRenderTests(unittest.TestCase):
    def test_render_pdf_pages_and_overflow(self):
        pdf = att.render_pdf(PAGES)
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(att.pdf_pages(pdf), 2)
        self.assertEqual(att.pdf_layout_problems(PAGES, pdf), [])
        bad = att.render_pdf(PAGES_BAD)   # Text overflowed the page onto an extra page
        self.assertGreater(att.pdf_pages(bad), 2)
        self.assertTrue(att.pdf_layout_problems(PAGES_BAD, bad))

    def test_first_page_png(self):
        self.assertTrue(att.render_first_page(PAGES).startswith(b"\x89PNG"))


class PdfDialogTests(unittest.TestCase):
    def test_dialog_offers_first_page_then_builds(self):
        with tempfile.TemporaryDirectory() as t:
            reply = f"Сделал памятку.\n```html\n{PAGES}\n```\n@attach helion.pdf"
            app = App(quiet_home(t), provider=EchoProvider(reply), send=lambda x: None)
            app.assistant.render = bool(att.find_browser())
            r = app.assistant.handle_full("собери памятку")
            self.assertNotIn("<html", r.text)
            self.assertIn("Памятка Helion", r.text)
            self.assertFalse([f for f in r.files if f.name.endswith(".pdf")])  # PDF is not built yet
            data = [b[1] for row in r.buttons for b in row]
            self.assertEqual(len([d for d in data if d.startswith("pdf:")]), 2)
            if att.find_browser():
                self.assertEqual([f.kind for f in r.files], ["card"])  # Single image — first page preview
                out, toast = app.assistant.handle_callback(next(d for d in data if d.startswith("pdf:yes")))
                self.assertEqual([f.name for f in out.files], ["Памятка Helion.pdf"])
                self.assertTrue(out.files[0].data.startswith(b"%PDF"))
                self.assertEqual(out.text, "Памятка Helion, 2 стр.")  # Title and page count only, no paths
                self.assertTrue(out.file_caption)
                again, _ = app.assistant.handle_callback(next(d for d in data if d.startswith("pdf:yes")))
                self.assertIn("устарела", again.text)  # Button is one-shot

    def test_cancel_and_bad_html(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("x"), send=lambda x: None)
            app.assistant.render = False
            files, buttons, problem = app.assistant.pdf_offer("a.pdf", PAGES.encode())
            self.assertEqual((files, problem), ([], ""))
            out, _ = app.assistant.handle_callback(buttons[0][1][1])
            self.assertIn("не собираю", out.text)
            _, buttons2, problem = app.assistant.pdf_offer("a.pdf", b"<script>x</script>")
            self.assertEqual(buttons2, [])
            self.assertIn("скрипты", problem)

    def test_prompt_and_agent_protocol_mention_pdf(self):
        from apogeus.selfdev import agents
        self.assertIn(".pdf", agents.OUT_EXT)
        self.assertIn("pdf", agents.AGENT_TASK)
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("x"), send=lambda x: None)
            app.assistant.handle_full("привет")
            self.assertIn("html, pdf", app.provider.calls[-1][0])


class DialogFilesTests(unittest.TestCase):
    def test_dialog_returns_files(self):
        with tempfile.TemporaryDirectory() as t:
            reply_text = f"Готово.\n```svg\n{SVG}\n```\n@attach a.svg"
            app = App(quiet_home(t), provider=EchoProvider(reply_text), send=lambda x: None)
            app.assistant.render = False
            r = app.assistant.handle_full("нарисуй аватар")
            self.assertEqual([f.name for f in r.files], ["a.svg"])
            self.assertNotIn("<svg", r.text)
            system = app.provider.calls[-1][0]
            self.assertIn("@attach", system)       # Attachment protocol is included in the prompt
            self.assertIn("Пока не умеешь", system)  # Honest capability boundaries are included

    def test_backslash_command(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("x"), send=lambda x: None)
            self.assertIn("Команды", app.assistant.handle("\\help"))


if __name__ == "__main__":
    unittest.main()


class LongReportTest(unittest.TestCase):
    def test_short_stays_text(self):
        self.assertIsNone(att.long_report("Коротко."))

    def test_long_becomes_html_with_summary(self):
        text = "Итог работы.\n" + "\n".join(f"| a{i} | b{i} |" for i in range(200))
        summary, f = att.long_report(text)
        self.assertLessEqual(len(summary), att.SUMMARY_MAX + 40)
        self.assertIn("в файле", summary)
        self.assertTrue(f.name.endswith(".html"))
        page = f.data.decode("utf-8")
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIn("<table>", page)
        self.assertNotIn("|", page.split("</style>")[1])
        self.assertNotIn(".html", summary)

    def test_html_structure_and_safety(self):
        page = att.report_html("# Заголовок\nГлавное тут.\n\n## Раздел\n- **жирно** и `код`\n- <script>x</script>\n\n1. раз\n2. два")
        self.assertIn("<title>Заголовок</title>", page)
        self.assertLess(page.index('class="lead"'), page.index("<h2>"))
        self.assertIn("<ul>", page)
        self.assertIn("<ol>", page)
        self.assertIn("<b>жирно</b>", page)
        self.assertNotIn("<script", page)
        self.assertIn("viewport", page)
        self.assertNotRegex(page, r"(src|href)\s*=|https?://|@import|url\(")

    def test_summary_has_no_markdown(self):
        s = att.report_summary("# Т\n- **Важно**: `x` сломан\n1. второе")
        self.assertNotIn("**", s)
        self.assertNotIn("`", s)
        self.assertIn("Важно: x сломан", s)

    def test_html_without_title(self):
        self.assertIn("<h1>Отчёт агента</h1>", att.report_html("просто текст"))

    def test_agent_file_not_duplicated(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("x"), send=lambda x: None)
            app._agent_result("текст " * 600, [("своё.txt", b"x")])
            reply = app.outbox.get_nowait()
            self.assertEqual([f.name for f in reply.files], ["своё.txt"])
            app._agent_result("текст " * 600, [])
            reply = app.outbox.get_nowait()
            self.assertEqual([f.name for f in reply.files], ["Отчёт.html"])
            self.assertTrue(reply.file_caption)

    def test_summary_cuts_long_paragraph(self):
        text = "Слово " * 400
        summary, _ = att.long_report(text)
        self.assertLessEqual(len(summary), att.SUMMARY_MAX + 40)
