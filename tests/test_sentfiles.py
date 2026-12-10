"""Модель видит свои результаты: отправленные файлы (sent_files/sent_read)."""
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.media import attachments as att
from apogeus.app import App
from apogeus.assistant import Reply
from apogeus.llm.providers import EchoProvider
from apogeus.media.sentfiles import CHUNK, MAX_FILES, SentFiles
from tests.test_modules import quiet_home


class SentFilesTests(unittest.TestCase):
    def test_save_documents_only_and_read_back(self):
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            n = s.save([att.Attachment("helion_lore.md", "# Лор\nтон: сухой".encode("utf-8")),
                        att.Attachment("card.png", b"\x89PNG", "card"),
                        att.Attachment("photo.jpg", b"\xff\xd8", "photo")], now=1_800_000_000)
            self.assertEqual(n, 1)
            self.assertIn("helion_lore.md", s.list_text())
            self.assertNotIn("card.png", s.list_text())
            self.assertIn("тон: сухой", s.read_text("helion_lore.md"))
            self.assertIn("тон: сухой", s.read_text("HELION"))  # Case-insensitive substring match
            self.assertIn("нет «nope.md»", s.read_text("nope.md"))
            self.assertIn("Укажи имя", s.read_text(""))

    def test_voice_limited_by_age_and_size_documents_untouched(self):
        from apogeus.media import sentfiles as sfm
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            day = 86400
            s.save([att.Attachment("plan.md", b"x")], now=1_800_000_000)
            old = s.save_voice("голосовое-1.ogg", b"A" * 10, 5, now=1_800_000_000)
            self.assertTrue(Path(old["path"]).is_file())
            s.save_voice("голосовое-2.ogg", b"B" * 10, 5, now=1_800_000_000 + (sfm.VOICE_DAYS + 1) * day)
            names = [x["name"] for x in s._index()]
            self.assertEqual(names, ["plan.md", "голосовое-2.ogg"])  # Old voice note pruned, document kept
            self.assertFalse(Path(old["path"]).exists())
            limit, sfm.VOICE_TOTAL = sfm.VOICE_TOTAL, 25
            try:
                now = 1_800_000_000 + (sfm.VOICE_DAYS + 2) * day
                s.save_voice("голосовое-3.ogg", b"C" * 10, 5, now=now)
                s.save_voice("голосовое-4.ogg", b"D" * 10, 5, now=now + 1)
            finally:
                sfm.VOICE_TOTAL = limit
            self.assertEqual([x["name"] for x in s._index()], ["plan.md", "голосовое-3.ogg", "голосовое-4.ogg"])

    def test_latest_version_wins_and_binary_not_read(self):
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            s.save([att.Attachment("a.md", b"v1")], now=1_800_000_000)
            s.save([att.Attachment("a.md", b"v2"), att.Attachment("memo.pdf", b"%PDF")], now=1_800_000_100)
            self.assertTrue(s.read_text("a.md").endswith("v2"))
            self.assertIn("не извлёкся", s.read_text("memo.pdf"))
            s.save([att.Attachment("pic.bin", b"\x00")], now=1_800_000_200)
            self.assertIn("не текстовый", s.read_text("pic.bin"))

    def test_pdf_reads_source_html(self):
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            html = ("<html><head><title>Т</title><style>.a{color:red}</style></head><body>"
                    "<div class='page'><h1>Руководство Helion</h1><p>Первый абзац &amp; тон.</p></div></body></html>")
            s.save([att.Attachment("Руководство.pdf", b"%PDF-1.4 binary")], now=1_800_000_000,
                   sources={"Руководство.pdf": html.encode("utf-8")})
            out = s.read_text("Руководство.pdf")
            self.assertIn("Руководство Helion", out)
            self.assertIn("Первый абзац & тон.", out)
            self.assertNotIn("color:red", out)
            self.assertNotIn("<p>", out)
            self.assertEqual(s.list_text().count("Руководство.pdf"), 1)  # Source HTML is not listed as a separate line
            for i in range(MAX_FILES + 1):
                s.save([att.Attachment(f"f{i}.md", b"x")], now=1_800_000_001 + i)
            self.assertEqual(list((Path(t) / "files").glob("*.pdf.html")), [])  # Prune also removed the source HTML

    def test_owner_pdf_text_extracted(self):
        import zlib
        content = b"BT /F1 12 Tf (Hello \\(world\\)) Tj [(Ab) -20 (cd)] TJ ET"
        pdf = b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n" + zlib.compress(content) + b"\nendstream\nendobj\n"
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            s.save_received("doc.pdf", pdf, now=1_800_000_000)
            out = s.read_text("doc.pdf")
            self.assertIn("Hello (world)", out)
            self.assertIn("Abcd", out)

    def test_registered_pdf_tools_use_archive_and_prompt_for_optional_program(self):
        from unittest.mock import patch
        from apogeus.app import App
        from apogeus.llm.providers import Completion, EchoProvider
        from apogeus.media import pdf_reader
        from tests.test_attachments import quiet_home
        from tests.test_pdf_reader import _document

        with tempfile.TemporaryDirectory() as tmp:
            app = App(quiet_home(tmp), provider=EchoProvider("test"), send=lambda _: None)
            data = _document([b"BT /F1 12 Tf (first) Tj ET", b"BT /F1 12 Tf (second) Tj ET"])
            app.sent_files.save_received("manual.pdf", data)
            for name, args in (("pdf_read", "manual.pdf | 2"), ("pdf_find", "manual.pdf | second")):
                fragment = app.registry.run_tool(name, args)
                self.assertIn("Страница 2", fragment)
                self.assertIn("second", fragment)
            self.assertIn("не найден", app.registry.run_tool("pdf_read", "../manual.pdf"))
            app.sent_files.save_received("other.pdf", _document([b"BT /F1 12 Tf (x) Tj ET"], reportlab=False))
            with (patch.object(pdf_reader, "find_pdftotext", return_value="test-helper"),
                  patch.object(pdf_reader, "_external", return_value=["other page"]) as external,
                  patch.object(app.assistant, "complete_model",
                               return_value=Completion("@use pdf_read other.pdf", "fixture")) as model):
                reply = app.assistant.handle_full("Прочти other.pdf")
                external.assert_not_called()
                model.assert_called_once()
                callback = next(target for row in reply.buttons for _, target in row if target.startswith("perm:yes:"))
                confirmed, _ = app.assistant.handle_callback(callback)
                self.assertIn("other page", confirmed.text)
                external.assert_called_once()

    def test_chunks_and_prune(self):
        with tempfile.TemporaryDirectory() as t:
            s = SentFiles(Path(t))
            s.save([att.Attachment("big.txt", ("я" * (CHUNK + 10)).encode("utf-8"))], now=1)
            first = s.read_text("big.txt")
            self.assertIn(f"sent_read big.txt с {CHUNK}", first)
            self.assertTrue(s.read_text(f"big.txt с {CHUNK}").endswith("я" * 10))
            for i in range(MAX_FILES + 5):
                s.save([att.Attachment(f"f{i}.md", b"x")], now=2 + i)
            items = json.loads((Path(t) / "files" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(len(items), MAX_FILES)
            self.assertEqual(len(list((Path(t) / "files").glob("*-f*.md"))), MAX_FILES)
            self.assertFalse(any(x["name"] == "big.txt" for x in items))

    def test_garbage_index_is_empty(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "files").mkdir()
            (Path(t) / "files" / "index.json").write_text("{мусор", encoding="utf-8")
            self.assertIn("нет", SentFiles(Path(t)).list_text())


class AppTests(unittest.TestCase):
    def app(self, t):
        return App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)

    def test_deliver_saves_and_model_tools_read(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            self.assertEqual(app.registry.errors, [])

            class TG:
                def send(self, *a, **k): pass
                def send_file(self, *a, **k): pass
                def send_photo(self, *a, **k): pass
            app.deliver(TG(), Reply("Черновик лора.", [att.Attachment("helion_lore.md", "принципы".encode("utf-8"))]))
            self.assertIn("helion_lore.md", app.registry.run_tool("sent_files", ""))
            self.assertIn("принципы", app.registry.run_tool("sent_read", "helion_lore.md"))
            self.assertIn("sent_read", app.assistant.tools_prompt())
            r = Reply("PDF", [att.Attachment("Гайд.pdf", b"%PDF")])
            r.source_html = ("Гайд.pdf", "<p>Текст гайда</p>".encode("utf-8"))
            app.deliver(TG(), r)
            self.assertIn("Текст гайда", app.registry.run_tool("sent_read", "Гайд.pdf"))
            app.keep_voice("голосовое-x.ogg", b"OGGS", 4)
            self.assertIn("4 с", app.registry.run_tool("sent_read", "голосовое-x"))
            log = (app.error_log.parent / "service.log").read_text(encoding="utf-8")
            self.assertIn("голосовое сохранено: ", log)

if __name__ == "__main__":
    unittest.main()
