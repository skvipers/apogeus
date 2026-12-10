import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.assistant import Reply
from apogeus.channels.terminal import DATA, Terminal
from apogeus.llm.providers import EchoProvider
from apogeus.media.attachments import Attachment
from tests.test_core import quiet_home


class TerminalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = App(quiet_home(temp.name), provider=EchoProvider())
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.console = Terminal(self.app, "midnight")
        # Scheduler is independent of this scenario; test does not run background jobs.
        self.tick = self.enterContext(patch.object(self.app, "tick"))

    def run_session(self, script):
        with patch("sys.stdin", io.StringIO(script)):
            self.console.run()
        return self.output.getvalue()

    def test_unscripted_echo_does_not_send_internal_reflection_instructions(self):
        self.assertEqual(self.app.assistant.reflect_raw("Routine observation", must=True), "")
        self.assertEqual(len(self.app.assistant.provider.calls), 1)
        self.app.assistant.provider.reply = "Scripted reflection"
        self.assertEqual(self.app.assistant.reflect_raw("Routine observation"), "Scripted reflection")

    def test_multiline_history_and_dynamic_commands(self):
        text = self.run_session(":commands проект\n:paste\nпервая\n\nвторая\n:send\n:history\n:quit\n")
        self.assertIn("/pm ", text)
        self.assertIn("первая\n\nвторая", text)
        self.assertIn("echo: вторая", text)
        self.assertNotIn("\033", text)
        self.tick.assert_called_once()

    def test_eof_during_paste_discards_draft(self):
        self.run_session(":paste\nчерновик")
        self.assertEqual(self.app.assistant.history(), [])
        self.tick.assert_not_called()

    def test_explicit_attach_stores_owner_pdf_and_only_name_in_history(self):
        source = self.app.cfg.home / "контакт 01.PDF"
        data = b"%PDF-1.7\nfixture"
        source.write_bytes(data)
        text = self.run_session(f':attach "{source}"\n:history\n:help\n:quit\n')
        items = self.app.sent_files._index()
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["src"], items[0]["name"]), ("owner", source.name))
        self.assertEqual((self.app.sent_files.dir / items[0]["file"]).read_bytes(), data)
        self.assertIn("Вложение владельца", text)
        self.assertIn(":attach <файл.pdf>", text)
        history = self.app.assistant.history()
        self.assertIn(source.name, str(history))
        self.assertNotIn(str(source.parent), str(history))
        self.tick.assert_not_called()

    def test_attach_validates_input_before_saving(self):
        source = self.app.cfg.home / "fake.pdf"
        source.write_bytes(b"ordinary text")
        large = self.app.cfg.home / "large.pdf"
        large.write_bytes(b"%PDF-1.7\n012345")
        folder = self.app.cfg.home / "folder.pdf"
        folder.mkdir()
        with patch("apogeus.channels.terminal.MAX_ONE", 14):
            output = self.run_session(f":attach {source}\n:attach {large}\n:attach {folder}\n"
                                      ":attach\n:attach test.txt\n:attach //invalid-share/file.pdf\n:quit\n")
        for expected in ("заголовок PDF", "превышает", "обычный файл", ":attach <файл.pdf>"):
            self.assertIn(expected, output)
        self.assertEqual(self.app.sent_files._index(), [])
        self.assertEqual(self.app.assistant.history(), [])

    def test_pasted_text_never_triggers_attach(self):
        with patch.object(self.console, "attach") as attach:
            self.run_session(":paste\n:attach secret.pdf\n:send\n:quit\n")
        attach.assert_not_called()
        self.assertEqual(self.app.sent_files._index(), [])

    def test_pick_calls_core_once(self):
        text = self.run_session("/stop\n:pick 1\n:pick 1\n:quit\n")
        self.assertIn(":pick 1  Запустить", text)
        self.assertIn("Работаю.", text)
        self.assertIn("Нет такого действия", text)
        self.assertFalse(self.app.assistant.pause.paused)
        self.assertEqual(self.tick.call_count, 2)

    def test_links_notifications_and_sibling_actions(self):
        self.console.send("Ссылка", [[("Документ", "https://example.org")]])
        self.console.send("Выбор", [[("Да", "first"), ("Отмена", "second")]])
        self.console.notify("Другой запрос", [[("Подробнее", "third")]])
        self.console.flush()
        with patch.object(self.app.assistant, "handle_callback", return_value=(Reply("Принято"), "")) as cb:
            self.console.pick("2")
            self.console.pick("1")
            cb.assert_called_once_with("second")
        self.assertEqual(set(self.console.actions), {"3"})
        self.assertIn("https://example.org", self.output.getvalue())

    def test_delivery_keeps_distinct_attachments_inside_outbox(self):
        self.app.outbox.put(Reply("Отчёт", [Attachment("../report.md", b"first")]))
        self.console.flush()
        self.console.show_reply(Reply("Ещё", [Attachment("report.md", b"second")]))
        paths = list((self.app.cfg.data_dir / "outbox").glob("*.md"))
        self.assertEqual({p.read_bytes() for p in paths}, {b"first", b"second"})
        self.assertTrue(all(str(p) in self.output.getvalue() for p in paths))
        self.assertFalse((Path(self.app.cfg.data_dir) / "report.md").exists())

    def test_both_palettes_and_widths(self):
        for theme, style in DATA.items():
            for width in (30, 80, 120):
                with self.subTest(theme=theme, width=width), patch(
                    "shutil.get_terminal_size", return_value=os.terminal_size((width, 25))
                ):
                    output = io.StringIO()
                    self.console.theme = theme
                    self.console.color = True
                    with redirect_stdout(output):
                        self.console.welcome()
                        self.console.heading("имя\x1b[2J")
                    rendered = output.getvalue()
                    self.assertIn("─" * min(width, 64) + "\n", rendered)
                    self.assertEqual("HELION DOMESTIC SYSTEMS" in rendered, width >= 46)
                    self.assertIn(f"\x1b[{style}m", rendered)
                    self.assertNotIn("\x1b[2J", rendered)
